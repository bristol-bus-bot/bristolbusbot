#!/usr/bin/env python3
"""One safe deployment command for every BristolBusBot production component."""
from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import logging
import os
import re
import signal
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Iterable, TextIO

from local_config import DeploySettings, LocalConfigError, load_deploy_settings


REPO = Path(__file__).resolve().parent.parent
DEPLOY = REPO / "deploy"
MARKER = "/etc/bristolbusbot/unified-deploy-layout"
DURABLE_ENRICHMENT_DIRECTORY = PurePosixPath(
    "/var/lib/bristolbusbot/enrichment")
DURABLE_FLEET_FILE = DURABLE_ENRICHMENT_DIRECTORY / "fbribuses.json"
BOT_ENRICHMENT_FILES = (
    "fbribuses.json",
    "stop_localities.json",
    "stop_enrichment.json",
    "local_flavour.json",
    "route_details.json",
)
SAFE_ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,79}")
CORE_CODE_COMPONENTS = ("pipeline", "collector", "site", "bot")
CODE_COMPONENTS = (*CORE_CODE_COMPONENTS, "social")
# --all intentionally remains the live core stack. Social has separate
# attended gates and must always be deployed explicitly.
ALL_COMPONENTS = (*CORE_CODE_COMPONENTS, "tunnel")
CHOICES = (*ALL_COMPONENTS, "social")
FORBIDDEN_NAMES = {
    ".env", "live.db", "audit.db", "app_data.db", "timetable.db",
}
SKIP_PARTS = {
    ".git", ".pytest_cache", "__pycache__", "node_modules", "venv",
    ".venv", "tests", "_legacy",
}
SSH_CONNECT_TIMEOUT_SECONDS = 15
SSH_PREFLIGHT_TIMEOUT_SECONDS = 20
SSH_PREFLIGHT_ATTEMPTS = 2
REMOTE_COMMAND_TIMEOUT_SECONDS = 15 * 60
# Planning #143: heavy remote steps wait for the shared heavy-I/O lock (up to
# 30 minutes, behind a backup or rollup) and then run at idle priority, so they
# get the lock wait plus twice the 15 minutes a full-speed step was allowed.
HEAVY_LOCK = "/run/lock/bristolbusbot/heavy-io.lock"
HEAVY_LOCK_WAIT_SECONDS = 30 * 60
HEAVY_COMMAND_TIMEOUT_SECONDS = HEAVY_LOCK_WAIT_SECONDS + 30 * 60
# A gap longer than this between two collector polls means a poll was missed.
MISSED_POLL_GAP_SECONDS = 45
UPLOAD_TIMEOUT_SECONDS = 30 * 60
PROCESS_STOP_TIMEOUT_SECONDS = 5
SSH_ANCHOR_READY = "bbb-deploy-anchor-ready"

log = logging.getLogger("bbb-push")


@dataclass(frozen=True)
class BuiltRelease:
    component: str
    release: str
    archive: Path
    sha256: str


class BoundedProcessTimeout(RuntimeError):
    """A child command exceeded its wall-clock limit and was stopped."""

    def __init__(self, command: list[str], timeout: float,
                 stdout: str, stderr: str) -> None:
        self.command = command
        self.timeout = timeout
        self.stdout = stdout
        self.stderr = stderr
        super().__init__(f"command timed out after {timeout:g} seconds")


def _captured_text(stream: TextIO | None) -> str:
    if stream is None:
        return ""
    stream.flush()
    stream.seek(0)
    return stream.read()


class _WindowsJob:
    """An exact Windows child tree that can be terminated as one unit."""

    def __init__(self, process: subprocess.Popen[str]) -> None:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.restype = ctypes.c_void_p
        kernel32.AssignProcessToJobObject.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p]
        kernel32.TerminateJobObject.argtypes = [
            ctypes.c_void_p, ctypes.c_uint]
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel32.CreateJobObjectW(None, None)
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        self._kernel32 = kernel32
        self._handle = handle
        process_handle = ctypes.c_void_p(int(process._handle))  # type: ignore[attr-defined]
        if not kernel32.AssignProcessToJobObject(handle, process_handle):
            error = ctypes.get_last_error()
            kernel32.CloseHandle(handle)
            self._handle = None
            raise ctypes.WinError(error)

    def terminate(self) -> None:
        if self._handle is not None and not self._kernel32.TerminateJobObject(
                self._handle, 1):
            raise ctypes.WinError(ctypes.get_last_error())

    def close(self) -> None:
        if self._handle is not None:
            self._kernel32.CloseHandle(self._handle)
            self._handle = None


def _stop_process_tree(process: subprocess.Popen[str],
                       windows_job: _WindowsJob | None = None) -> None:
    """Stop only the private process group/tree created for one command."""
    if os.name == "nt":
        if windows_job is None:
            raise RuntimeError("timed-out Windows process has no private job")
        windows_job.terminate()
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    try:
        process.wait(timeout=PROCESS_STOP_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired as exc:
        if process.poll() is None:
            process.kill()
        try:
            process.wait(timeout=PROCESS_STOP_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired as final_exc:
            raise RuntimeError(
                f"could not stop timed-out child process {process.pid}"
            ) from final_exc
        raise RuntimeError(
            f"timed-out child process tree {process.pid} needed fallback cleanup"
        ) from exc


def run_bounded_process(command: list[str], *, timeout: float,
                        capture_output: bool = True
                        ) -> subprocess.CompletedProcess[str]:
    """Run without PIPEs so inherited output handles cannot block cleanup."""
    if timeout <= 0:
        raise ValueError("process timeout must be positive")
    with ExitStack() as stack:
        stdout_stream = None
        stderr_stream = None
        if capture_output:
            stdout_stream = stack.enter_context(tempfile.TemporaryFile(
                mode="w+", encoding="utf-8", errors="replace"))
            stderr_stream = stack.enter_context(tempfile.TemporaryFile(
                mode="w+", encoding="utf-8", errors="replace"))
        creationflags = (
            subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0)
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=stdout_stream,
            stderr=stderr_stream,
            text=True,
            start_new_session=os.name != "nt",
            creationflags=creationflags,
        )
        windows_job = None
        if os.name == "nt":
            try:
                windows_job = _WindowsJob(process)
            except OSError:
                process.kill()
                process.wait(timeout=PROCESS_STOP_TIMEOUT_SECONDS)
                raise
        try:
            try:
                returncode = process.wait(timeout=timeout)
            except subprocess.TimeoutExpired as exc:
                _stop_process_tree(process, windows_job)
                stdout = _captured_text(stdout_stream)
                stderr = _captured_text(stderr_stream)
                raise BoundedProcessTimeout(
                    command, timeout, stdout, stderr) from exc
            stdout = _captured_text(stdout_stream)
            stderr = _captured_text(stderr_stream)
            return subprocess.CompletedProcess(
                command, returncode, stdout=stdout, stderr=stderr)
        finally:
            if windows_job is not None:
                windows_job.close()


def q(value: str | PurePosixPath) -> str:
    return shlex.quote(str(value))


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def git_short_sha() -> str:
    result = subprocess.run(
        ["git", "rev-parse", "--short=8", "HEAD"], cwd=REPO,
        capture_output=True, text=True, check=True,
    )
    return result.stdout.strip().lower()


def require_clean_tree() -> None:
    result = subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=all"], cwd=REPO,
        capture_output=True, text=True, check=True,
    )
    if result.stdout.strip():
        raise RuntimeError(
            "working tree is not clean; commit the reviewed files before a "
            "production deploy so every release maps to one Git commit"
        )


def release_id() -> str:
    now = datetime.now(timezone.utc)
    stamp = now.strftime("%Y%m%dt%H%M%S") + f"{now.microsecond:06d}z"
    value = f"{stamp}-{git_short_sha()}"
    if not SAFE_ID.fullmatch(value):
        raise RuntimeError("could not create a safe release identifier")
    return value


def npm_command() -> str:
    return "npm.cmd" if os.name == "nt" else "npm"


def test_python() -> str:
    candidate = REPO / ".venv" / ("Scripts" if os.name == "nt" else "bin") / (
        "python.exe" if os.name == "nt" else "python"
    )
    return str(candidate) if candidate.exists() else sys.executable


def run_local(command: list[str], *, cwd: Path = REPO,
              env: dict[str, str] | None = None) -> None:
    log.info("local gate: %s", " ".join(command))
    result = subprocess.run(command, cwd=cwd, env=env, text=True,
                            capture_output=True)
    if result.returncode:
        raise RuntimeError(
            f"local command failed: {' '.join(command)}\n"
            f"{result.stdout}\n{result.stderr}")


def run_gates(component: str) -> None:
    python = test_python()
    # The system temp folder, not the repo, so a failed clean-up on Windows
    # cannot leave .bbb-pytest-* folders in the checkout.
    with tempfile.TemporaryDirectory(prefix="bbb-pytest-", ignore_cleanup_errors=True) as test_temp:
        pytest_env = {
            **os.environ,
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
            "TEMP": test_temp,
            "TMP": test_temp,
        }
        pytest = [python, "-m", "pytest", "-p", "no:cacheprovider",
                  "--basetemp", test_temp]
        if component == "collector":
            run_local([*pytest, "collector/tests"], env=pytest_env)
        elif component == "site":
            run_local([*pytest, "site/tests"], env=pytest_env)
            run_local([npm_command(), "test"], cwd=REPO / "site")
        elif component == "bot":
            run_local([npm_command(), "ci", "--no-audit", "--no-fund"], cwd=REPO / "bot")
            run_local([npm_command(), "run", "typecheck"], cwd=REPO / "bot")
            run_local([npm_command(), "test"], cwd=REPO / "bot")
        elif component == "pipeline":
            run_local([*pytest, "pipeline/tests"], env=pytest_env)
        elif component == "social":
            run_local([*pytest, "social/tests"], env=pytest_env)
            run_local(
                [npm_command(), "ci", "--no-audit", "--no-fund"],
                cwd=REPO / "social")
            run_local([npm_command(), "test"], cwd=REPO / "social")
        else:
            raise RuntimeError(f"no local gate is defined for {component}")


def should_skip(path: Path) -> bool:
    return (
        any(part in SKIP_PARTS for part in path.parts)
        or path.name in FORBIDDEN_NAMES
        or path.suffix in {".pyc", ".log", ".db"}
    )


def copy_file(source: Path, destination: Path) -> None:
    if should_skip(source):
        raise RuntimeError(f"refusing forbidden release input: {source}")
    if source.is_symlink() or not source.is_file():
        raise RuntimeError(f"release input must be a regular file: {source}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, destination)


def copy_tree(source: Path, destination: Path) -> None:
    if source.is_symlink() or not source.is_dir():
        raise RuntimeError(f"release input must be a real directory: {source}")
    for path in source.rglob("*"):
        relative = path.relative_to(source)
        if should_skip(relative):
            continue
        if path.is_dir():
            continue
        copy_file(path, destination / relative)


def populate_release(component: str, root: Path) -> None:
    if component == "collector":
        copy_file(REPO / "collector/pyproject.toml", root / "pyproject.toml")
        copy_file(REPO / "collector/requirements.lock", root / "requirements.lock")
        copy_tree(REPO / "collector/src", root / "src")
        copy_file(REPO / "pipeline/check_collector_freshness.py",
                  root / "check_collector_freshness.py")
        copy_file(REPO / "pipeline/compare_collectors.py",
                  root / "compare_collectors.py")
        copy_file(REPO / "pipeline/status_digest.py", root / "status_digest.py")
    elif component == "site":
        for name in ("pyproject.toml", "wsgi.py", "requirements.lock"):
            copy_file(REPO / "site" / name, root / name)
        for name in ("app", "templates", "static"):
            copy_tree(REPO / "site" / name, root / name)
        for pattern in ("*.json", "*.geojson"):
            for path in (REPO / "site").glob(pattern):
                if path.name in {"tsconfig.check.json", "package-lock.json"}:
                    continue
                copy_file(path, root / path.name)
        copy_file(REPO / "collector/pyproject.toml", root / "_collector/pyproject.toml")
        copy_tree(REPO / "collector/src", root / "_collector/src")
    elif component == "bot":
        if not (REPO / "bot/dist/index.js").is_file():
            raise RuntimeError("bot build did not produce dist/index.js")
        copy_tree(REPO / "bot/dist", root / "dist")
        for name in ("package.json", "package-lock.json"):
            copy_file(REPO / "bot" / name, root / name)
    elif component == "social":
        copy_file(REPO / "pipeline/sample_rules.py", root / "sample_rules.py")
        for name in ("package.json", "package-lock.json"):
            copy_file(REPO / "social" / name, root / name)
        for pattern in ("*.py", "*.mjs"):
            for path in (REPO / "social").glob(pattern):
                copy_file(path, root / path.name)
        copy_tree(REPO / "social/fonts", root / "fonts")
        copy_tree(REPO / "social/examples", root / "examples")
    elif component == "pipeline":
        for pattern in ("*.py", "*.json", "*.geojson", "requirements-runtime.txt",
                        "requirements.lock"):
            for path in (REPO / "pipeline").glob(pattern):
                if path.name == "fbribuses.json":
                    continue
                copy_file(path, root / path.name)
        # Geography is an audited, versioned input.  Pin the site's canonical
        # copy into the pipeline release so the networkless rollup cannot
        # silently depend on another component's live symlink.
        copy_file(REPO / "site/stop_localities.json",
                  root / "stop_localities.json")
        copy_tree(REPO / "audit-site", root / "audit_site_assets")
        copy_file(REPO / "LICENSE", root / "LICENSE")
        copy_file(REPO / "audit-site/AUDIT_METHODOLOGY.md",
                  root / "AUDIT_METHODOLOGY.md")
        copy_file(DEPLOY / "publish_to_github.sh", root / "publish_to_github.sh")
        # The nightly export (#152) runs the repository's secret scan on its files.
        copy_file(REPO / "scripts/scan_secrets.py", root / "scan_secrets.py")
    else:
        raise RuntimeError(f"cannot build release for {component}")


def build_release(component: str, workspace: Path,
                  *, release: str | None = None) -> BuiltRelease:
    release = release or release_id()
    if not SAFE_ID.fullmatch(component) or not SAFE_ID.fullmatch(release):
        raise RuntimeError("unsafe component or release identifier")
    root = workspace / f"{component}-{release}"
    root.mkdir()
    populate_release(component, root)
    files: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise RuntimeError(f"release contains a symlink: {path}")
        if path.is_file():
            relative = path.relative_to(root).as_posix()
            if path.name in FORBIDDEN_NAMES:
                raise RuntimeError(f"release contains forbidden file: {relative}")
            files[relative] = sha256_file(path)
    if not files:
        raise RuntimeError(f"{component} release is empty")
    manifest = {
        "schema": 1,
        "component": component,
        "release": release,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "git_commit": git_short_sha(),
        "files": files,
    }
    (root / "release.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    archive = workspace / f"{component}-{release}.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        for path in sorted(root.rglob("*")):
            tar.add(path, arcname=path.relative_to(root).as_posix(), recursive=False)
    return BuiltRelease(component, release, archive, sha256_file(archive))


class Remote:
    def __init__(
        self,
        settings: DeploySettings,
        *,
        preflight_timeout: float = SSH_PREFLIGHT_TIMEOUT_SECONDS,
        command_timeout: float = REMOTE_COMMAND_TIMEOUT_SECONDS,
        upload_timeout: float = UPLOAD_TIMEOUT_SECONDS,
    ) -> None:
        self.settings = settings
        self.host = settings.host
        self.user = settings.user
        self.target = f"{settings.user}@{settings.host}"
        self.preflight_timeout = preflight_timeout
        self.command_timeout = command_timeout
        self.upload_timeout = upload_timeout
        self.options = [
            "-o", "StrictHostKeyChecking=yes",
            "-o", "BatchMode=yes",
            "-o", f"ConnectTimeout={SSH_CONNECT_TIMEOUT_SECONDS}",
            "-o", "ServerAliveInterval=15",
            "-o", "ServerAliveCountMax=2",
        ]
        self._client_options = [*self.options, "-o", "StdinNull=yes"]
        self._anchor: subprocess.Popen[str] | None = None
        self._anchor_job: _WindowsJob | None = None
        self._anchor_stdout: TextIO | None = None
        self._anchor_stderr: TextIO | None = None

    def _open_anchor(self) -> None:
        self._anchor_stdout = tempfile.TemporaryFile(
            mode="w+", encoding="utf-8", errors="replace")
        self._anchor_stderr = tempfile.TemporaryFile(
            mode="w+", encoding="utf-8", errors="replace")
        creationflags = (
            subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0)
        self._anchor = subprocess.Popen(
            [
                "ssh", *self.options, self.target,
                f"/bin/sh -c 'printf {SSH_ANCHOR_READY}; "
                "exec >/dev/null 2>&1; IFS= read -r _ || true'",
            ],
            stdin=subprocess.PIPE,
            stdout=self._anchor_stdout,
            stderr=self._anchor_stderr,
            text=True,
            start_new_session=os.name != "nt",
            creationflags=creationflags,
        )
        if os.name == "nt":
            try:
                self._anchor_job = _WindowsJob(self._anchor)
            except OSError:
                self._anchor.kill()
                self._anchor.wait(timeout=PROCESS_STOP_TIMEOUT_SECONDS)
                raise

        deadline = time.monotonic() + self.preflight_timeout
        while time.monotonic() < deadline:
            if self._anchor.poll() is not None:
                error = _captured_text(self._anchor_stderr)
                raise RuntimeError(
                    "SSH refused the connection or host key. Connect once "
                    f"with ssh {self.target}, verify the fingerprint, then "
                    f"retry.\n{error}"
                )
            if SSH_ANCHOR_READY in _captured_text(self._anchor_stdout):
                return
            time.sleep(0.1)
        raise RuntimeError(
            f"SSH session setup timed out after "
            f"{self.preflight_timeout:g} seconds. Nothing was uploaded and no "
            "release was switched. The deployer will stop only its own SSH "
            f"process tree.\n{_captured_text(self._anchor_stderr)}"
        )

    def _close_anchor(self) -> None:
        anchor = self._anchor
        try:
            if anchor is not None and anchor.poll() is None:
                if anchor.stdin is not None:
                    try:
                        anchor.stdin.close()
                    except OSError:
                        pass
                try:
                    anchor.wait(timeout=PROCESS_STOP_TIMEOUT_SECONDS)
                except subprocess.TimeoutExpired:
                    _stop_process_tree(anchor, self._anchor_job)
        finally:
            if self._anchor_job is not None:
                self._anchor_job.close()
            if self._anchor_stdout is not None:
                self._anchor_stdout.close()
            if self._anchor_stderr is not None:
                self._anchor_stderr.close()
            self._anchor = None
            self._anchor_job = None
            self._anchor_stdout = None
            self._anchor_stderr = None

    def __enter__(self) -> "Remote":
        try:
            self._open_anchor()
        except Exception:
            self._close_anchor()
            raise
        command = [
            "ssh", *self._client_options, self.target,
            "/bin/sh -c 'exec </dev/null >/dev/null 2>&1; true'",
        ]
        try:
            for attempt in range(SSH_PREFLIGHT_ATTEMPTS):
                try:
                    result = run_bounded_process(
                        command, timeout=self.preflight_timeout)
                except BoundedProcessTimeout as exc:
                    if attempt + 1 < SSH_PREFLIGHT_ATTEMPTS:
                        log.warning(
                            "SSH preflight did not close within %g seconds; "
                            "its private process tree was stopped before any "
                            "upload. Retrying once on the same authenticated "
                            "connection after first-login services started.",
                            self.preflight_timeout,
                        )
                        continue
                    raise RuntimeError(
                        f"SSH preflight timed out on both bounded attempts "
                        f"({self.preflight_timeout:g} seconds each). Nothing "
                        "was uploaded and no release was switched. The "
                        "deployer stopped only its own SSH process trees. "
                        "Check the Pi and the recovery steps in "
                        "deploy/README.md, then retry the unchanged command."
                    ) from exc
                if result.returncode:
                    raise RuntimeError(
                        f"SSH preflight command failed ({result.returncode}). "
                        "Nothing was uploaded and no release was switched.\n"
                        f"{result.stderr}"
                    )
                return self
            raise AssertionError("SSH preflight attempts were not executed")
        except Exception:
            self._close_anchor()
            raise

    def __exit__(self, exc_type: object, *_: object) -> None:
        try:
            self._close_anchor()
        except Exception:
            if exc_type is None:
                raise
            log.exception("could not close the private SSH session cleanly")

    def _run_ssh(self, command: str,
                 *, timeout: float | None = None) -> subprocess.CompletedProcess[str]:
        limit = self.command_timeout if timeout is None else timeout
        try:
            return run_bounded_process(
                ["ssh", *self._client_options, self.target, command],
                timeout=limit,
            )
        except BoundedProcessTimeout as exc:
            output = exc.stdout + exc.stderr
            raise RuntimeError(
                f"remote command timed out after "
                f"{limit:g} seconds; its private SSH process "
                f"tree was stopped and the deployment will not continue: "
                f"{command}\n{output}"
            ) from exc

    def run(self, command: str, *, check: bool = True,
            timeout: float | None = None) -> str:
        result = self._run_ssh(command, timeout=timeout)
        if check and result.returncode:
            raise RuntimeError(
                f"remote command failed ({result.returncode}): {command}\n"
                f"{result.stdout}{result.stderr}"
            )
        return result.stdout + result.stderr

    def succeeds(self, command: str, *, timeout: float | None = None) -> bool:
        return self._run_ssh(command, timeout=timeout).returncode == 0

    def upload(self, source: Path, destination: PurePosixPath,
               *, progress: bool = False) -> None:
        if progress:
            log.info("uploading %.1f MiB; scp will report transfer progress",
                     source.stat().st_size / 1024 / 1024)
        try:
            result = run_bounded_process(
                ["scp", *self.options, str(source),
                 f"{self.target}:{destination}"],
                timeout=self.upload_timeout,
                capture_output=not progress,
            )
        except BoundedProcessTimeout as exc:
            raise RuntimeError(
                f"upload timed out after {self.upload_timeout:g} seconds; "
                "its private scp process tree was stopped and the deployer "
                "did not continue to a release switch"
            ) from exc
        if result.returncode:
            raise RuntimeError(
                f"scp failed for {source.name}\n"
                f"{result.stdout}{result.stderr}")


def notify(remote: Remote, message: str) -> None:
    script = remote.settings.notify_script
    remote.run(
        f"if test -x {q(script)}; then "
        f"{q(script)} {q(message)} >/dev/null 2>&1 || true; fi",
        check=False,
    )


# Each Python venv installs only what its committed, hashed lock names (built
# for the Pi: Linux ARM64, Python 3.13). Local packages are then installed
# without dependencies or build isolation, so pip downloads nothing else.
LOCKED_INSTALL = "venv/bin/pip install -q --require-hashes --no-deps -r requirements.lock"
LOCAL_INSTALL = "venv/bin/pip install -q --no-deps --no-build-isolation"
# The venv is built from the Pi's system python3, which apt updates. Record the
# interpreter, its SQLite and the installed libraries beside release.json, so a
# change after an OS upgrade can be told apart from a library change.
RUNTIME_RECORD = (
    "venv/bin/python -c "
    + shlex.quote(
        "import json, platform, sqlite3, sys; "
        "from importlib import metadata; "
        "json.dump({'python': platform.python_version(), "
        "'sqlite': sqlite3.sqlite_version, 'machine': platform.machine(), "
        "'libc': '-'.join(platform.libc_ver()), "
        "'packages': sorted({f\"{d.metadata['Name']}=={d.version}\" "
        "for d in metadata.distributions()})}, "
        "open('runtime.json', 'w'), indent=2, sort_keys=True)")
)


PYTHON_COMPONENTS = ("collector", "site", "pipeline")
# Where a venv keeps its installed packages, relative to the venv.
SITE_PACKAGES = ("venv/bin/python -c \"import os, sys, sysconfig; "
                 "print(os.path.relpath(sysconfig.get_paths()['purelib'], sys.prefix))\"")


def reuse_packages(previous: str) -> str:
    """Copy the replaced release's installed packages into the new venv.

    Used only when requirements.lock is unchanged, so the heavy, memory-hungry
    pip install of the whole lock is skipped (#150). Only installed package
    files are copied, never the old venv's scripts, whose first lines name the
    old release's path; every service runs ``venv/bin/python -m``."""
    old = q(f"{previous}/venv")
    # If the copy can't be made, fall back to the full install, not a failure.
    return (f"{{ packages=$({SITE_PACKAGES}) && test -d {old}/\"$packages\" && "
            f"cp -a {old}/\"$packages\"/. venv/\"$packages\"/; }} || {{ {LOCKED_INSTALL}; }}")


def setup_command(component: str, release_dir: PurePosixPath,
                  reuse_from: str | None = None) -> str:
    cd = f"cd {q(release_dir)}"
    if reuse_from and component in PYTHON_COMPONENTS:
        packages = reuse_packages(reuse_from)
        local = f"{LOCAL_INSTALL} --force-reinstall"   # our own code always changes
    else:
        packages, local = LOCKED_INSTALL, LOCAL_INSTALL
    if component == "collector":
        return (f"{cd} && python3 -m venv venv && {packages} && "
                f"{local} . && {RUNTIME_RECORD}")
    if component == "site":
        return (
            f"{cd} && python3 -m venv venv && {packages} && "
            f"{local} ./_collector . && {RUNTIME_RECORD}"
        )
    if component == "bot":
        return f"{cd} && npm ci --omit=dev --no-audit --no-fund"
    if component == "social":
        return f"{cd} && npm ci --omit=dev --no-audit --no-fund"
    if component == "pipeline":
        return (
            f"{cd} && python3 -m venv venv && {packages} && "
            f"{RUNTIME_RECORD} && "
            "venv/bin/python3 -c 'from audit_geo import load_geo_index; "
            "load_geo_index()' && "
            f"BBB_FLEET_FILE={q(DURABLE_FLEET_FILE)} "
            "venv/bin/python3 -c 'from audit_fleet import load_fleet_index; "
            "load_fleet_index()' && "
            "chmod 0755 publish_to_github.sh"
        )
    raise RuntimeError(f"no setup command for {component}")


def lock_unchanged(remote: Remote, previous: str, release_dir: PurePosixPath) -> bool:
    """True when the release being replaced has the same requirements.lock
    and a venv to copy from."""
    if not previous:
        return False
    output = remote.run(
        f"cmp -s {q(previous + '/requirements.lock')} {q(release_dir / 'requirements.lock')} "
        f"&& test -d {q(previous + '/venv')} && echo same", check=False)
    return output.strip() == "same"


def low_priority(command: str) -> str:
    """Run a heavy deploy step under the shared heavy-I/O lock,
    at idle disk and lowest CPU priority (planning #143)."""
    return (f"/usr/bin/flock -w {HEAVY_LOCK_WAIT_SECONDS} -E 75 {HEAVY_LOCK} "
            f"/usr/bin/ionice -c 3 /usr/bin/nice -n 19 /bin/sh -c {q(command)}")


def lock_taking_units() -> set[str]:
    """Scheduled units that take the heavy-I/O lock, from this repository."""
    return {path.name for path in (DEPLOY / "systemd").glob("*.service")
            if HEAVY_LOCK in path.read_text(encoding="utf-8")}


SCHEDULE_QUERY = (
    "systemctl list-timers --all --output=json --no-pager 'bbb-*' && echo ---- && "
    "systemctl list-units --state=active,activating --no-legend --plain 'bbb-*.service'"
)


# Planning estimates only. Keep the lock wait and remote timeouts independent.
SCHEDULE_MINUTES = {
    "site": 5, "bot": 5, "collector": 10, "pipeline": 10,
    "all": 20, "layout": 30, "timetable": 60, "social": 60,
}


def jobs_in_the_way(output: str, now_usec: int, units: set[str],
                    minutes: int) -> tuple[list[str], list[str]]:
    """Lock-taking jobs running now, or due before a deploy could finish."""
    timers_text, separator, active_text = output.partition("----")
    try:
        timers = json.loads(timers_text)
        if not separator or not isinstance(timers, list) or not all(isinstance(t, dict) for t in timers):
            raise ValueError("incomplete schedule")
    except ValueError as exc:
        raise RuntimeError("could not read the Pi's job schedule; deploy not started") from exc
    template = {unit.split("@", 1)[0] + "@" for unit in units if "@" in unit}

    def takes_lock(name: str) -> bool:
        return name in units or any(name.startswith(prefix) for prefix in template)

    running, upcoming = [], []
    for line in active_text.splitlines():
        name = line.split()[0] if line.split() else ""
        if takes_lock(name):
            running.append(f"{name} is running now")
    horizon = now_usec + minutes * 60_000_000
    for timer in timers:
        unit, due = str(timer.get("activates") or ""), timer.get("next")
        if not takes_lock(unit) or due is None:
            continue
        if type(due) is not int:
            raise RuntimeError(f"could not read the timer for {unit}; deploy not started")
        if 0 < due <= now_usec:
            running.append(f"{unit} is due now")
        elif now_usec < due <= horizon:
            remaining = (due - now_usec + 59_999_999) // 60_000_000
            upcoming.append(f"{unit} is due in {remaining} minutes")
    return running, upcoming


def ensure_no_scheduled_heavy_job(remote: Remote, operation: str, *, override: bool = False) -> None:
    """Only a future clash can be overridden. Always check the current Pi schedule."""
    window = SCHEDULE_MINUTES[operation]
    output = remote.run(f"date +%s%6N && echo ---- && {SCHEDULE_QUERY}")
    now_text, _, rest = output.partition("----")
    try:
        now = int(now_text.strip())
    except ValueError as exc:
        raise RuntimeError("could not read the Pi's clock; deploy not started") from exc
    running, upcoming = jobs_in_the_way(rest.lstrip("\n"), now, lock_taking_units(), window)
    if running or (upcoming and not override):
        raise RuntimeError(
            f"deploy not started ({operation}, {window}-minute window): "
            + "; ".join(running + upcoming) + ". Try again after the jobs finish.")
    if upcoming:
        log.warning("Overriding the %d-minute schedule check for %s: %s. "
                    "A scheduled job could be delayed or skipped.",
                    window, operation, "; ".join(upcoming))


def remote_now(remote: Remote) -> str:
    return remote.run("date -u +%Y-%m-%dT%H:%M:%S+00:00").strip()


# Polls from the last one before the deploy began, so even a deploy shorter
# than one poll interval covers at least one whole gap (#150).
POLL_GAP_QUERY = (
    "import sqlite3, sys\n"
    "from datetime import datetime\n"
    "c = sqlite3.connect('file:/var/lib/bristolbusbot/collector/audit.db?mode=ro', uri=True)\n"
    "first = c.execute('SELECT MAX(poll_at) FROM poll_log WHERE poll_at < ?', (sys.argv[1],)).fetchone()[0]\n"
    "rows = [r[0] for r in c.execute("
    "'SELECT poll_at FROM poll_log WHERE poll_at >= ? ORDER BY poll_at', (first or sys.argv[1],))]\n"
    "print(len(rows))\n"
    "times = [datetime.fromisoformat(r.replace('Z', '+00:00')) for r in rows]\n"
    "for a, b, at in zip(times, times[1:], rows):\n"
    "    print(at, round((b - a).total_seconds()))\n"
    "print('last', rows[-1] if rows else '-')\n"
)
POLL_WAIT_SECONDS = 60
POLL_WAIT_STEP_SECONDS = 10


def poll_gaps(output: str) -> tuple[int, list[tuple[str, int]], str | None]:
    """(polls, gaps over the limit, the latest poll) from the query's output."""
    lines = [line.split() for line in output.strip().splitlines() if line.strip()]
    if not lines:
        return 0, [], None
    count = int(lines[0][0])
    latest = None
    gaps = []
    for parts in lines[1:]:
        if parts[0] == "last":
            latest = None if parts[1] == "-" else parts[1]
        elif int(parts[1]) > MISSED_POLL_GAP_SECONDS:
            gaps.append((parts[0], int(parts[1])))
    return count, gaps, latest


def report_collector_polls(remote: Remote, since: str, *,
                           wait_seconds: float = POLL_WAIT_SECONDS,
                           sleep=time.sleep) -> bool:
    """Say plainly whether the collector missed a poll during a deploy.

    The window starts at the last poll before ``since`` and the report waits
    (up to ``wait_seconds``) for a poll after the deploy ended, so it always
    judges at least one real gap. Never "none missed" on no evidence (#150)."""
    ended = remote_now(remote)
    waited = 0.0
    while True:
        output = remote.run(
            f"/usr/bin/python3 -c {q(POLL_GAP_QUERY)} {q(since)}", check=False)
        try:
            count, gaps, latest = poll_gaps(output)
        except (ValueError, IndexError):
            log.warning("could not read the collector's polls after this deploy: %s",
                        output.strip()[:300])
            return False
        if latest is not None and latest > ended:
            break
        if waited >= wait_seconds:
            log.warning("THE COLLECTOR RECORDED NO POLL in the %ds after this deploy ended "
                        "(last poll %s); check it is running", int(wait_seconds), latest or "none")
            return False
        sleep(POLL_WAIT_STEP_SECONDS)
        waited += POLL_WAIT_STEP_SECONDS
    if gaps:
        log.warning(
            "THE COLLECTOR MISSED POLLS during this deploy: %s",
            ", ".join(f"{seconds}s gap after {at}" for at, seconds in gaps))
        return False
    log.info("collector: %d polls from the last one before %s to after the deploy, none missed",
             count, since)
    return True


def atomic_switch(remote: Remote, component: str, target: str) -> None:
    current = remote.settings.remote_base / "current" / component
    temporary = remote.settings.remote_base / "current" / f".{component}.next"
    remote.run(
        f"rm -f {q(temporary)} && ln -s {q(target)} {q(temporary)} && "
        f"mv -Tf {q(temporary)} {q(current)}"
    )


def healthy(remote: Remote, component: str) -> bool:
    pipeline = remote.settings.remote_base / "current" / "pipeline"
    social = remote.settings.remote_base / "current" / "social"
    commands = {
        "collector": (
            "systemctl is-active --quiet bbb-collector.service && "
            "/usr/local/libexec/bbb-verify-collector-state --max-poll-age 180 --skip-audit-check >/dev/null"
        ),
        "site": (
            "systemctl is-active --quiet bbb-site.service && "
            "python3 -c 'import json,urllib.request; d=json.load(urllib.request.urlopen("
            "\"http://127.0.0.1:5002/healthz\",timeout=10)); assert d.get(\"status\") "
            "in (\"ok\",\"warn\")'"
        ),
        "bot": (
            "/usr/local/libexec/bbb-enrichment-layout validate --quiet && "
            "systemctl is-active --quiet bbb-bot.service && "
            "python3 -c 'import json,urllib.request; d=json.load(urllib.request.urlopen("
            "\"http://127.0.0.1:3010/api/health\",timeout=10)); h=d[\"details\"][\"healthData\"]; "
            "e=h[\"application\"][\"enrichmentData\"]; "
            "assert d.get(\"success\") is True and d.get(\"runtime\")==\"systemd\" "
            "and h[\"database\"][\"timetable\"][\"connected\"] is True "
            "and h[\"database\"][\"appData\"][\"connected\"] is True "
            "and e[\"fleet\"][\"loaded\"] is True "
            "and e[\"fleet\"][\"records\"] == "
            "h[\"application\"][\"state\"][\"busDetailsLoaded\"] "
            "and e[\"localities\"][\"loaded\"] is True "
            "and e[\"localities\"][\"records\"] > 0'"
        ),
        "pipeline": (
            f"test -x {q(pipeline / 'venv/bin/python3')} && "
            f"cd {q(pipeline)} && "
            f"{q(pipeline / 'venv/bin/python3')} -m py_compile "
            f"{q(pipeline / 'audit_snapshot.py')} "
            f"{q(pipeline / 'audit_rollup.py')} "
            f"{q(pipeline / 'audit_export.py')} "
            f"{q(pipeline / 'audit_integration.py')} "
            f"{q(pipeline / 'audit_promote.py')} "
            f"{q(pipeline / 'evidence_pack.py')} && "
            f"BBB_FLEET_FILE={q(DURABLE_FLEET_FILE)} "
            f"{q(pipeline / 'venv/bin/python3')} -c "
            "'import reportlab; from audit_fleet import load_fleet_index; "
            "load_fleet_index()' && "
            "systemctl is-active --quiet bbb-audit-snapshot.timer "
            "bbb-audit-rollup.timer bbb-audit-publish.timer"
        ),
        "tunnel": (
            "systemctl is-active --quiet bbb-tunnel.service && "
            "curl -fsS --max-time 20 https://bristolbuses.live/healthz >/dev/null"
        ),
        "social": (
            "set -eu; output=$(mktemp -d /tmp/bbb-social-health.XXXXXX); "
            "trap 'rm -rf -- \"$output\"' EXIT INT TERM; "
            f"cd {q(social)}; "
            "node generate-pack.mjs --input examples/demo-pack.json "
            "--output \"$output\" --card bot-said >/dev/null; "
            "file \"$output/01-the-bot-said.jpg\" | "
            "grep -q 'JPEG image data.*1080x1350'"
        ),
    }
    return remote.succeeds(commands[component])


def wait_healthy(remote: Remote, component: str, attempts: int = 12) -> bool:
    for attempt in range(attempts):
        if healthy(remote, component):
            return True
        if attempt + 1 < attempts:
            time.sleep(5 if component == "collector" else 2)
    return False


def restart(remote: Remote, component: str) -> None:
    if component in {"pipeline", "social"}:
        return
    remote.run(f"sudo -n /usr/local/sbin/bbb-deploy-control restart {component}")


def deploy_release(remote: Remote, built: BuiltRelease, *,
                   notify_success: bool = True, full_start: bool = False,
                   override_schedule: bool = False) -> None:
    component = built.component
    remote_base = remote.settings.remote_base
    release_dir = remote_base / "releases" / component / built.release
    incoming = remote_base / "incoming" / built.archive.name
    previous = remote.run(
        f"test -L {q(remote_base / 'current' / component)} && "
        f"readlink -f {q(remote_base / 'current' / component)}",
        check=False,
    ).strip()
    switched = False
    ensure_no_scheduled_heavy_job(remote, "all" if full_start else component,
                                  override=override_schedule)
    started = remote_now(remote)
    try:
        remote.run(f"test -f {MARKER}")
        if component != "social":
            remote.run(f"/usr/local/libexec/bbb-validate-config {component}")
        remote.run(
            f"mkdir -p {q(release_dir.parent)} {q(remote_base / 'incoming')} && "
            f"test ! -e {q(release_dir)} && mkdir {q(release_dir)}"
        )
        remote.upload(built.archive, PurePosixPath(f"{incoming}.part"))
        remote.run(low_priority(
            f"test \"$(sha256sum {q(str(incoming) + '.part')} | cut -d' ' -f1)\" = "
            f"{q(built.sha256)} && mv -f {q(str(incoming) + '.part')} {q(incoming)} && "
            f"tar --no-same-owner --no-same-permissions -xzf {q(incoming)} -C {q(release_dir)} && "
            f"rm -f {q(incoming)}"
        ), timeout=HEAVY_COMMAND_TIMEOUT_SECONDS)
        remote.run(low_priority(
            f"/usr/local/libexec/bbb-verify-release {q(release_dir)} "
            f"{q(component)} {q(built.release)}"
        ), timeout=HEAVY_COMMAND_TIMEOUT_SECONDS)
        reuse = component in PYTHON_COMPONENTS and lock_unchanged(remote, previous, release_dir)
        if reuse:
            log.info("%s: requirements.lock unchanged; reusing the installed packages", component)
        remote.run(low_priority(setup_command(component, release_dir,
                                              previous if reuse else None)),
                   timeout=HEAVY_COMMAND_TIMEOUT_SECONDS)
        atomic_switch(remote, component, str(release_dir))
        switched = True
        restart(remote, component)
        if not wait_healthy(remote, component):
            raise RuntimeError(f"{component} failed its production health gate")
    except Exception:
        if switched:
            if previous:
                log.error("%s failed health; restoring %s", component, previous)
                atomic_switch(remote, component, previous)
                restart(remote, component)
                if not wait_healthy(remote, component):
                    notify(remote, f":rotating_light: BristolBusBot {component} deploy and rollback both failed")
                    raise RuntimeError(
                        f"CRITICAL: {component} rollback did not recover health"
                    )
            elif component == "social":
                current = remote.settings.remote_base / "current" / "social"
                remote.run(f"test -L {q(current)} && rm -f {q(current)}")
            else:
                raise RuntimeError(
                    f"CRITICAL: {component} had no previous release to restore")
        notify(remote, f":warning: BristolBusBot {component} deploy failed; previous release retained")
        raise
    if notify_success:
        notify(remote, f":white_check_mark: BristolBusBot {component} deployed {built.release}")
    log.info("%s deployed and healthy (%s)", component, built.release)
    report_collector_polls(remote, started)


def render_template(source: Path, destination: Path,
                    settings: DeploySettings) -> None:
    text = source.read_text(encoding="utf-8")
    for token, value in settings.render_tokens().items():
        text = text.replace(token, value)
    unresolved = sorted(set(re.findall(r"@BBB_[A-Z0-9_]+@", text)))
    if unresolved:
        raise RuntimeError(
            f"unresolved deployment template values in {source}: "
            + ", ".join(unresolved)
        )
    destination.write_text(text, encoding="utf-8", newline="\n")


def deploy_tunnel(remote: Remote, workspace: Path, *,
                  notify_success: bool = True) -> None:
    template = DEPLOY / "cloudflared/config.yml"
    source = workspace / "cloudflared-config.yml"
    render_template(template, source, remote.settings)
    if not source.is_file():
        raise RuntimeError("canonical tunnel config is missing")
    remote.run(f"test -f {MARKER} && /usr/local/libexec/bbb-validate-config tunnel")
    destination = remote.settings.remote_base / "incoming" / "tunnel-config.yml"
    remote.upload(source, PurePosixPath(f"{destination}.part"))
    remote.run(f"mv -f {q(str(destination) + '.part')} {q(destination)}")
    try:
        remote.run("sudo -n /usr/local/sbin/bbb-deploy-control tunnel-promote")
        if not wait_healthy(remote, "tunnel"):
            raise RuntimeError("tunnel failed its public health gate")
    except Exception:
        remote.run("sudo -n /usr/local/sbin/bbb-deploy-control tunnel-rollback", check=False)
        if not wait_healthy(remote, "tunnel"):
            notify(remote, ":rotating_light: BristolBusBot tunnel deploy and rollback both failed")
            raise RuntimeError("CRITICAL: tunnel rollback did not recover public health")
        notify(remote, ":warning: BristolBusBot tunnel deploy failed; previous config restored")
        raise
    if notify_success:
        notify(remote, ":white_check_mark: BristolBusBot tunnel config deployed")
    log.info("tunnel config deployed and public health is good")


def validate_local_timetable(path: Path) -> None:
    if path.is_symlink() or not path.is_file():
        raise RuntimeError(f"timetable is not a regular file: {path}")
    sys.path.insert(0, str(DEPLOY))
    from timetable_control import validate  # pylint: disable=import-outside-toplevel
    result = validate(path)
    log.info("local timetable valid: %s", result)


def deploy_timetable(remote: Remote, source: Path, *, override_schedule: bool = False) -> None:
    validate_local_timetable(source)
    ensure_no_scheduled_heavy_job(remote, "timetable", override=override_schedule)
    started = remote_now(remote)
    remote.run(f"test -f {MARKER} && /usr/local/libexec/bbb-validate-config pipeline")
    upload = PurePosixPath("/var/lib/bristolbusbot/pipeline/.timetable.db.upload")
    remote.upload(source, PurePosixPath(f"{upload}.part"), progress=True)
    digest = sha256_file(source)
    remote.run(low_priority(
        f"test \"$(sha256sum {q(str(upload) + '.part')} | cut -d' ' -f1)\" = {q(digest)} && "
        f"mv -f {q(str(upload) + '.part')} {q(upload)}"
    ), timeout=HEAVY_COMMAND_TIMEOUT_SECONDS)
    promoted = False
    try:
        remote.run(
            low_priority("sudo -n /usr/local/sbin/bbb-deploy-control timetable-promote"),
            timeout=HEAVY_COMMAND_TIMEOUT_SECONDS,
        )
        promoted = True
        for component in ("collector", "site", "bot"):
            restart(remote, component)
            if not wait_healthy(remote, component):
                raise RuntimeError(f"{component} rejected the new timetable")
    except Exception:
        if promoted:
            remote.run(
                low_priority("sudo -n /usr/local/sbin/bbb-deploy-control timetable-rollback"),
                timeout=HEAVY_COMMAND_TIMEOUT_SECONDS,
            )
            for component in ("collector", "site", "bot"):
                restart(remote, component)
            recovered = all(wait_healthy(remote, name) for name in ("collector", "site", "bot"))
            if not recovered:
                notify(remote, ":rotating_light: BristolBusBot timetable rollback did not recover all consumers")
                raise RuntimeError("CRITICAL: timetable rollback did not recover all consumers")
        notify(remote, ":warning: BristolBusBot timetable rejected; previous database restored")
        raise
    log.info("timetable deployed; collector, site and bot are healthy")
    report_collector_polls(remote, started)


def install_payload(workspace: Path, settings: DeploySettings) -> Path:
    root = workspace / "unified-layout"
    root.mkdir()
    for name in (
        "install_unified_deploy.sh", "deploy_control.sh", "backup.py", "run_backup.sh",
        "timetable_control.py",
        "timetable_delivery.py", "timetable_promote.py",
        "timetable_service_profile.py", "timetable_allowances.json",
        "validate_production_config.py", "verify_release.py",
        "verify_collector_state.py", "run_audit_rollup.sh", "publish_to_github.sh",
        "run_recorded_job.py", "aggregate_health.py", "sample_resources.py",
        "data_health.py", "collector_anomaly_report.py", "evidence_pack.py",
        "collector_research_export.py",
        "audit_origin_backfill.py", "audit_final_backfill.py",
        "configure_timetable_delivery.py", "configure_social_curation.py",
        "configure_blurb_generation.py", "blurb_automation.py",
        "blurb_review.sh",
        "enrichment_layout.py", "data_promotion.py",
        "enrichment_contracts.py", "enrichment_promote.py",
        "fleet_candidate_stage.py", "locality_candidate_stage.py",
        "editorial_context.py", "editorial_fetch.py", "editorial_promote.py",
    ):
        copy_file(DEPLOY / name, root / name)
    copy_file(REPO / "bot/data/editorial-context.json",
              root / "editorial-context.json")
    copy_file(REPO / "pipeline/model-context.json",
              root / "model-context.json")
    copy_file(REPO / "pipeline/audit_operators.py", root / "audit_operators.py")
    copy_file(REPO / "pipeline/timetable_manifest.py", root / "timetable_manifest.py")
    copy_file(REPO / "pipeline/timetable_editions.py", root / "timetable_editions.py")
    copy_file(REPO / "pipeline/update_fleet_data.py", root / "update_fleet_data.py")
    copy_file(REPO / "pipeline/geocode_stops.py", root / "geocode_stops.py")
    copy_tree(DEPLOY / "systemd", root / "systemd")
    copy_tree(DEPLOY / "sudoers", root / "sudoers")
    copy_tree(DEPLOY / "tmpfiles", root / "tmpfiles")
    copy_tree(DEPLOY / "udev", root / "udev")
    for path in root.rglob("*"):
        if path.is_file():
            render_template(path, path, settings)
    archive = workspace / "unified-layout.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        for path in sorted(root.rglob("*")):
            tar.add(path, arcname=path.relative_to(root).as_posix(), recursive=False)
    return archive


def install_layout(remote: Remote, workspace: Path, *, override_schedule: bool = False) -> None:
    archive = install_payload(workspace, remote.settings)
    release = release_id()
    remote_dir = PurePosixPath(f"/tmp/bbb-unified-layout-{release}")
    remote_archive = PurePosixPath(f"{remote_dir}.tar.gz")
    ensure_no_scheduled_heavy_job(remote, "layout", override=override_schedule)
    started = remote_now(remote)
    remote.upload(archive, PurePosixPath(f"{remote_archive}.part"))
    remote.run(
        f"mv -f {q(str(remote_archive) + '.part')} {q(remote_archive)} && "
        f"mkdir {q(remote_dir)} && tar -xzf {q(remote_archive)} -C {q(remote_dir)}"
    )
    # The installer takes the heavy-I/O lock and lowers its own priority.
    remote.run(
        f"sudo -n /bin/sh {q(remote_dir / 'install_unified_deploy.sh')} {q(remote_dir)}",
        timeout=HEAVY_COMMAND_TIMEOUT_SECONDS,
    )
    remote.run(f"test -f {MARKER}")
    log.info("unified deployment layout installed and live health checks passed")
    report_collector_polls(remote, started)


LAYOUT_INSTALL_LINE = re.compile(
    r'^install -o root -g root -m [0-7]{4} "\$stage/([^"/]+)" (/usr/local/\S+)$')


def layout_targets(root: Path) -> dict[str, str]:
    """Map each helper installed verbatim by the layout script to its source."""
    script = (root / "install_unified_deploy.sh").read_text(encoding="utf-8")
    targets: dict[str, str] = {}
    for line in script.splitlines():
        match = LAYOUT_INSTALL_LINE.match(line.strip())
        if match and (root / match.group(1)).is_file():
            targets[match.group(2)] = match.group(1)
    return targets


def compare_layout(expected: dict[str, str], remote_output: str) -> list[str]:
    """Return one line per installed helper that differs from this checkout."""
    installed: dict[str, str] = {}
    for line in remote_output.splitlines():
        digest, _, path = line.strip().partition("  ")
        if len(digest) == 64 and path:
            installed[path.strip()] = digest
    drift = []
    for path, digest in sorted(expected.items()):
        found = installed.get(path)
        if found is None:
            drift.append(f"MISSING  {path}")
        elif found != digest:
            drift.append(f"DIFFERS  {path}")
    return drift


def check_layout(remote: Remote, workspace: Path) -> list[str]:
    """Read-only: compare the Pi's installed helpers with this checkout."""
    install_payload(workspace, remote.settings)
    root = workspace / "unified-layout"
    targets = layout_targets(root)
    expected = {
        path: hashlib.sha256((root / name).read_bytes()).hexdigest()
        for path, name in targets.items()
    }
    output = remote.run(
        "sha256sum " + " ".join(q(path) for path in sorted(expected)) + " 2>/dev/null; true",
        check=False)
    return compare_layout(expected, output)


def refresh_timetable(no_download: bool) -> Path:
    command = [sys.executable, str(REPO / "pipeline/build_timetable.py"), "--skip-deploy"]
    if no_download:
        command.append("--no-download")
    run_local(command)
    value = os.environ.get("BBB_TIMETABLE_DB")
    return Path(value) if value else REPO / "pipeline/timetable.db"


def command_plan(args: argparse.Namespace) -> list[str]:
    if args.install_layout:
        return [
            "Install or update the exact sudo allowlist, helpers and release-aware systemd units.",
            "Create any missing current symlinks while preserving existing live release selections.",
            "Restart and health-check all four live services, restoring the old units on failure.",
        ]
    if args.check_layout:
        return [
            "Read-only: compare the Pi's installed helper programs with this checkout.",
            "Uses SSH but changes nothing on the Pi and restarts nothing.",
        ]
    if args.timetable:
        return [
            f"Validate and upload timetable: {args.timetable}",
            "Atomically replace only /var/lib/bristolbusbot/pipeline/timetable.db.",
            "Restart collector, site and bot; restore the previous timetable if any rejects it.",
        ]
    if args.refresh_timetable:
        return [
            "Build and validate a fresh timetable locally.",
            "Deploy that database atomically, then restart and check collector, site and bot.",
            "Do not change any application code or production secret.",
        ]
    components = list(ALL_COMPONENTS) if args.all else [args.component]
    if components == ["social"]:
        return [
            "Run the social Python/JavaScript gates and prepare one immutable release.",
            "Switch only current/social after an ARM64 1080x1350 render succeeds.",
            "Do not start the curation service, enable its timer or contact Slack.",
            "Do not overwrite credentials or durable delivery state.",
        ]
    return [
        f"Run local gates and prepare immutable releases for: {', '.join(components)}.",
        "Switch only the affected current symlink and restart only that service.",
        "Health-check after every switch and automatically restore the previous release on failure.",
        "Do not overwrite .env files, credentials or durable SQLite databases.",
    ]


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(
        description=__doc__, allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Commands and scope:
  --component collector  collector code + monitoring scripts; restarts collector
  --component site       website + pinned collector snapshot; restarts site
  --component bot        locally built bot + runtime JSON; restarts bot
  --component pipeline   scheduled audit job code; restarts no long-running service
  --component tunnel     public non-secret tunnel config; restarts tunnel
  --component social     isolated renderer/curation code; leaves timer disabled
  --all                  pipeline, collector, site, bot and tunnel code/config;
                         does NOT rebuild or replace the timetable database
  --timetable PATH       only a known timetable; restarts collector, site and bot
  --refresh-timetable    builds locally, then performs --timetable deployment
  --install-layout       install/update symlink, systemd and sudo layout; no app code
  --check-layout         read-only: list Pi helper programs that differ from this checkout
  --dry-run              prints the exact scope; no build, SSH or live change

Every code release is staged and verified before its atomic switch. Production
secrets stay in /etc/bristolbusbot and durable data stays in /var/lib/bristolbusbot.
""",
    )
    action = result.add_mutually_exclusive_group(required=True)
    action.add_argument("--component", choices=CHOICES)
    action.add_argument("--all", action="store_true")
    action.add_argument("--timetable", type=Path, metavar="PATH")
    action.add_argument("--refresh-timetable", action="store_true")
    action.add_argument("--install-layout", action="store_true", help=argparse.SUPPRESS)
    action.add_argument("--check-layout", action="store_true",
                        help="read-only: report Pi helpers that differ from this checkout")
    result.add_argument("--dry-run", action="store_true")
    result.add_argument("--override-schedule", action="store_true",
                        help="emergency only: allow clashes with upcoming jobs for this run")
    result.add_argument("--no-download", action="store_true",
                        help="with --refresh-timetable, reuse the existing local GTFS")
    result.add_argument("--host", help=argparse.SUPPRESS)
    result.add_argument("--user", help=argparse.SUPPRESS)
    result.add_argument("--remote-home", help=argparse.SUPPRESS)
    return result


def main(argv: Iterable[str] | None = None) -> int:
    args = parser().parse_args(argv)
    if args.no_download and not args.refresh_timetable:
        raise SystemExit("--no-download is valid only with --refresh-timetable")
    operation = ("all" if args.all else "layout" if args.install_layout else
                 "timetable" if args.timetable or args.refresh_timetable else args.component)
    if args.override_schedule and operation not in SCHEDULE_MINUTES:
        raise SystemExit("--override-schedule needs a deployment with a schedule check")
    if operation in SCHEDULE_MINUTES:
        print(f"- Check {SCHEDULE_MINUTES[operation]} minutes ahead for scheduled work.")
    if args.override_schedule:
        print("WARNING: --override-schedule allows clashes with upcoming jobs for this run. "
              "Jobs may be delayed or skipped. Running jobs still block deployment.", flush=True)
    for line in command_plan(args):
        print(f"- {line}")
    if args.dry_run:
        print("DRY RUN COMPLETE: no build, SSH connection or live change was made.")
        return 0
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if args.check_layout:
        settings = load_deploy_settings().with_overrides(
            user=args.user, host=args.host, remote_home=args.remote_home)
        with tempfile.TemporaryDirectory(prefix=".bbb-check-", dir=REPO) as temp:
            with Remote(settings) as remote:
                drift = check_layout(remote, Path(temp))
        if not drift:
            print("LAYOUT OK: every installed helper matches this checkout.")
            return 0
        print("LAYOUT DIFFERS from this checkout (nothing was changed):")
        for line in drift:
            print(f"  {line}")
        print("Only matters if the checkout is current main. Install reviewed "
              "helpers deliberately; see the operations one-pager.")
        return 1
    try:
        require_clean_tree()
        settings = load_deploy_settings().with_overrides(
            user=args.user, host=args.host, remote_home=args.remote_home)
        with tempfile.TemporaryDirectory(prefix=".bbb-push-", dir=REPO) as temp:
            workspace = Path(temp)
            if args.install_layout:
                with Remote(settings) as remote:
                    install_layout(remote, workspace, override_schedule=args.override_schedule)
                return 0

            timetable = args.timetable
            if args.refresh_timetable:
                timetable = refresh_timetable(args.no_download)
            if timetable is not None:
                validate_local_timetable(timetable)
                with Remote(settings) as remote:
                    deploy_timetable(remote, timetable, override_schedule=args.override_schedule)
                return 0

            components = list(ALL_COMPONENTS) if args.all else [args.component]
            built: dict[str, BuiltRelease] = {}
            common_release = release_id()
            for component in components:
                if component in CODE_COMPONENTS:
                    run_gates(component)
                    built[component] = build_release(
                        component, workspace, release=common_release)
            run_local([test_python(), str(REPO / "scripts/scan_secrets.py")])
            run_local([
                test_python(), str(REPO / "scripts/scan_public_metadata.py")])
            with Remote(settings) as remote:
                # Allow time for the whole release at the start, then check
                # each remaining heavy component against a fresh schedule.
                for index, component in enumerate(components):
                    if component == "tunnel":
                        deploy_tunnel(
                            remote, workspace, notify_success=False)
                    else:
                        deploy_release(
                            remote, built[component], notify_success=False,
                            full_start=args.all and index == 0,
                            override_schedule=args.override_schedule)
            return 0
    except (OSError, RuntimeError, LocalConfigError,
            subprocess.SubprocessError) as exc:
        log.error("deployment stopped safely: %s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
