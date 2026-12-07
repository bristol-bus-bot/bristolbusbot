"""Integration tests for deploy/publish_to_github.sh using temporary git repos."""
from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "publish_to_github.sh"


def _git(cwd: Path, *args: str, env: dict[str, str] | None = None) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def _write_executable(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)


def _setup_publish_env(tmp_path: Path) -> dict[str, object]:
    origin_dir = tmp_path / "origin.git"
    subprocess.run(
        ["git", "init", "--bare", "-b", "main", str(origin_dir)],
        capture_output=True,
        text=True,
        check=True,
    )

    seed_dir = tmp_path / "seed"
    subprocess.run(
        ["git", "clone", str(origin_dir), str(seed_dir)],
        capture_output=True,
        text=True,
        check=True,
    )
    _git(seed_dir, "checkout", "-B", "main")
    _git(seed_dir, "config", "user.name", "Seed User")
    _git(seed_dir, "config", "user.email", "seed@example.com")
    (seed_dir / "docs").mkdir()
    (seed_dir / "docs" / ".gitkeep").write_text("seed\n", encoding="utf-8")
    _git(seed_dir, "add", "docs/.gitkeep")
    _git(seed_dir, "commit", "-m", "Initial commit")
    _git(seed_dir, "push", "-u", "origin", "main")

    repo_dir = tmp_path / "bus-audit-repo"
    subprocess.run(
        ["git", "clone", str(origin_dir), str(repo_dir)],
        capture_output=True,
        text=True,
        check=True,
    )
    _git(repo_dir, "config", "user.name", "Audit Publisher")
    _git(repo_dir, "config", "user.email", "publisher@example.com")

    remote_home = tmp_path / "remote_home"
    remote_home.mkdir()
    audit_dir = tmp_path / "pipeline"
    asset_dir = audit_dir / "audit_site_assets"
    fonts_dir = asset_dir / "fonts"
    fonts_dir.mkdir(parents=True)
    audit_site_dir = tmp_path / "audit_site"
    audit_site_dir.mkdir()

    pending_integration = tmp_path / "audit_integration.pending.json"
    pending_integration.write_text(
        json.dumps({"schema": 1, "status": "ok"}) + "\n",
        encoding="utf-8",
    )

    (audit_dir / "LICENSE").write_text("MIT\n", encoding="utf-8")
    (audit_dir / "AUDIT_METHODOLOGY.md").write_text(
        "Methodology\n", encoding="utf-8"
    )
    (asset_dir / "README.md").write_text("Audit repo README\n", encoding="utf-8")
    (asset_dir / "index.html").write_text(
        '<link rel="stylesheet" href="styles.css?v=__ASSET_VERSION__">\n',
        encoding="utf-8",
    )
    (asset_dir / "app.js").write_text("console.log('ok');\n", encoding="utf-8")
    (asset_dir / "styles.css").write_text("body{}\n", encoding="utf-8")
    (asset_dir / "favicon.svg").write_text("<svg/>\n", encoding="utf-8")
    (asset_dir / "places.json").write_text("{}\n", encoding="utf-8")
    (asset_dir / "robots.txt").write_text("User-agent: *\n", encoding="utf-8")
    (asset_dir / "sitemap.xml").write_text("<urlset/>\n", encoding="utf-8")
    (asset_dir / "og-card.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (fonts_dir / "overpass-latin.woff2").write_bytes(b"font1")
    (fonts_dir / "jetbrains-mono-latin.woff2").write_bytes(b"font2")

    next_data_path = audit_dir / "next_audit_data.json"
    next_data_path.write_text(json.dumps({"day": 1}) + "\n", encoding="utf-8")

    _write_executable(
        audit_dir / "venv" / "bin" / "python3",
        f"#!/bin/sh\nexec {shlex.quote(sys.executable)} \"$@\"\n",
    )

    (audit_dir / "audit_export.py").write_text(
        "import os, shutil\n"
        "from pathlib import Path\n"
        "src = Path(__file__).resolve().parent / 'next_audit_data.json'\n"
        "dst = Path(os.environ['BBB_AUDIT_SITE_DIR']) / 'audit_data.json'\n"
        "dst.parent.mkdir(parents=True, exist_ok=True)\n"
        "shutil.copyfile(src, dst)\n",
        encoding="utf-8",
    )

    promote_log = tmp_path / "promote.log"
    (audit_dir / "audit_promote.py").write_text(
        "import argparse, json, os, subprocess\n"
        "from pathlib import Path\n"
        "p = argparse.ArgumentParser()\n"
        "p.add_argument('--input', required=True)\n"
        "p.add_argument('--output', required=True)\n"
        "args = p.parse_args()\n"
        "Path(args.output).write_text("
        "Path(args.input).read_text(encoding='utf-8'), encoding='utf-8')\n"
        "entry = {\n"
        "    'input': args.input,\n"
        "    'output': args.output,\n"
        "    'local_head': subprocess.check_output(\n"
        "        ['git', '-C', os.environ['BBB_AUDIT_REPO_DIR'], "
        "'rev-parse', 'HEAD'], text=True).strip(),\n"
        "    'origin_main': subprocess.check_output(\n"
        "        ['git', '-C', os.environ['BBB_TEST_ORIGIN_DIR'], "
        "'rev-parse', 'refs/heads/main'], text=True).strip(),\n"
        "}\n"
        "with Path(os.environ['BBB_TEST_PROMOTE_LOG']).open('a', "
        "encoding='utf-8') as f:\n"
        "    f.write(json.dumps(entry) + '\\n')\n",
        encoding="utf-8",
    )

    notify_log = tmp_path / "notify.log"
    notify_script = tmp_path / "notify_slack.sh"
    _write_executable(
        notify_script,
        "#!/usr/bin/env bash\n"
        "printf '%s\\n' \"$1\" >> \"$BBB_TEST_NOTIFY_LOG\"\n",
    )

    env = os.environ.copy()
    env.update(
        {
            "BBB_REMOTE_HOME": str(remote_home),
            "BBB_PIPELINE_DIR": str(audit_dir),
            "BBB_AUDIT_SITE_DIR": str(audit_site_dir),
            "BBB_AUDIT_INTEGRATION_PENDING": str(pending_integration),
            "BBB_AUDIT_REPO_DIR": str(repo_dir),
            "BBB_AUDIT_DEPLOY_KEY": str(tmp_path / "unused_deploy_key"),
            "BBB_NOTIFY_SCRIPT": str(notify_script),
            "BBB_TEST_ORIGIN_DIR": str(origin_dir),
            "BBB_TEST_PROMOTE_LOG": str(promote_log),
            "BBB_TEST_NOTIFY_LOG": str(notify_log),
        }
    )

    # Initial baseline publish so repo_dir matches all exported assets on origin/main.
    baseline = _run_publish(env)
    assert baseline.returncode == 0, f"stdout={baseline.stdout}\nstderr={baseline.stderr}"
    assert "nightly publish OK" in baseline.stdout
    promote_log.unlink()
    if notify_log.exists():
        notify_log.unlink()

    return {
        "env": env,
        "origin_dir": origin_dir,
        "repo_dir": repo_dir,
        "audit_dir": audit_dir,
        "audit_site_dir": audit_site_dir,
        "next_data_path": next_data_path,
        "promote_log": promote_log,
        "notify_log": notify_log,
    }


def _run_publish(
    env: dict[str, str],
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(SCRIPT)],
        env=env,
        capture_output=True,
        text=True,
    )


def _read_promotions(promote_log: Path) -> list[dict[str, str]]:
    if not promote_log.exists():
        return []
    return [
        json.loads(line)
        for line in promote_log.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_retry_pushes_unpushed_commit_before_running_promote(tmp_path: Path) -> None:
    ctx = _setup_publish_env(tmp_path)
    repo_dir = ctx["repo_dir"]
    origin_dir = ctx["origin_dir"]
    next_data_path = ctx["next_data_path"]
    promote_log = ctx["promote_log"]
    env = ctx["env"]

    # Create an unpushed commit on local main ahead of origin/main matching
    # the exported data, as happens when git commit succeeds and git push fails.
    new_payload = json.dumps({"day": 2}) + "\n"
    next_data_path.write_text(new_payload, encoding="utf-8")
    (repo_dir / "docs" / "audit_data.json").write_text(
        new_payload, encoding="utf-8"
    )
    _git(repo_dir, "add", "docs/audit_data.json")
    _git(repo_dir, "commit", "-m", "Data update unpushed")

    local_head = _git(repo_dir, "rev-parse", "HEAD")
    assert _git(repo_dir, "rev-list", "--count", "origin/main..HEAD") == "1"
    assert _git(origin_dir, "rev-parse", "refs/heads/main") != local_head

    # Run publish again with no further data change.
    res = _run_publish(env)
    assert res.returncode == 0, res.stderr
    assert "Published." in res.stdout
    assert "Bristol Bus Audit: nightly publish OK." in res.stdout

    # Leftover commit must now be on origin/main and origin/main == HEAD.
    assert _git(repo_dir, "rev-list", "--count", "origin/main..HEAD") == "0"
    assert _git(origin_dir, "rev-parse", "refs/heads/main") == local_head
    assert _git(repo_dir, "rev-parse", "origin/main") == local_head

    # Promotion must have run only after origin/main matched HEAD.
    promotions = _read_promotions(promote_log)
    assert len(promotions) == 1
    assert promotions[0]["local_head"] == local_head
    assert promotions[0]["origin_main"] == local_head


def test_failed_push_of_unpushed_commit_blocks_promote_and_notifies(
    tmp_path: Path,
) -> None:
    ctx = _setup_publish_env(tmp_path)
    repo_dir = ctx["repo_dir"]
    origin_dir = ctx["origin_dir"]
    next_data_path = ctx["next_data_path"]
    promote_log = ctx["promote_log"]
    notify_log = ctx["notify_log"]
    env = ctx["env"]

    # Run 1: data changes, commit succeeds, origin rejects push via pre-receive hook.
    pre_receive = origin_dir / "hooks" / "pre-receive"
    _write_executable(pre_receive, "#!/bin/sh\nexit 1\n")

    next_data_path.write_text(json.dumps({"day": 2}) + "\n", encoding="utf-8")
    res1 = _run_publish(env)
    assert res1.returncode != 0
    assert _git(repo_dir, "rev-list", "--count", "origin/main..HEAD") == "1"
    assert _read_promotions(promote_log) == []
    assert "nightly publish FAILED" in notify_log.read_text(encoding="utf-8")

    # Run 2: no data change, push is still rejected -> must still fail & block promote.
    notify_log.unlink()
    res2 = _run_publish(env)
    assert res2.returncode != 0
    assert _git(repo_dir, "rev-list", "--count", "origin/main..HEAD") == "1"
    assert _git(origin_dir, "rev-parse", "refs/heads/main") != _git(
        repo_dir, "rev-parse", "HEAD"
    )
    assert _read_promotions(promote_log) == []
    assert "nightly publish FAILED" in notify_log.read_text(encoding="utf-8")

    # Run 3: remote recovers, no data change -> retry pushes commit and promotes.
    pre_receive.unlink()
    notify_log.unlink()
    res3 = _run_publish(env)
    assert res3.returncode == 0, res3.stderr
    local_head = _git(repo_dir, "rev-parse", "HEAD")
    assert _git(repo_dir, "rev-list", "--count", "origin/main..HEAD") == "0"
    assert _git(origin_dir, "rev-parse", "refs/heads/main") == local_head
    promotions = _read_promotions(promote_log)
    assert len(promotions) == 1
    assert promotions[0]["origin_main"] == local_head
    assert not notify_log.exists()


def test_normal_no_change_run_promotes_without_new_commit(tmp_path: Path) -> None:
    ctx = _setup_publish_env(tmp_path)
    repo_dir = ctx["repo_dir"]
    origin_dir = ctx["origin_dir"]
    promote_log = ctx["promote_log"]
    notify_log = ctx["notify_log"]
    env = ctx["env"]

    head_before = _git(repo_dir, "rev-parse", "HEAD")
    res = _run_publish(env)
    assert res.returncode == 0, res.stderr
    assert "No change, nothing to push." in res.stdout
    assert "Bristol Bus Audit: ran OK, no data change." in res.stdout

    head_after = _git(repo_dir, "rev-parse", "HEAD")
    assert head_after == head_before
    assert _git(origin_dir, "rev-parse", "refs/heads/main") == head_before
    assert _git(repo_dir, "rev-list", "--count", "origin/main..HEAD") == "0"
    assert not notify_log.exists()
    promotions = _read_promotions(promote_log)
    assert len(promotions) == 1
    assert promotions[0]["local_head"] == head_before
    assert promotions[0]["origin_main"] == head_before


def test_defense_in_depth_blocks_promote_if_ahead_after_push(
    tmp_path: Path,
) -> None:
    ctx = _setup_publish_env(tmp_path)
    repo_dir = ctx["repo_dir"]
    next_data_path = ctx["next_data_path"]
    promote_log = ctx["promote_log"]
    notify_log = ctx["notify_log"]
    env = dict(ctx["env"])

    # Leave an unpushed commit on local main.
    new_payload = json.dumps({"day": 2}) + "\n"
    next_data_path.write_text(new_payload, encoding="utf-8")
    (repo_dir / "docs" / "audit_data.json").write_text(
        new_payload, encoding="utf-8"
    )
    _git(repo_dir, "add", "docs/audit_data.json")
    _git(repo_dir, "commit", "-m", "Data update unpushed")

    # Simulate a broken git push that exits 0 without updating origin/main.
    real_git = shutil.which("git")
    assert real_git is not None
    fake_bin = tmp_path / "fake_bin"
    _write_executable(
        fake_bin / "git",
        "#!/bin/sh\n"
        "if [ \"${1:-}\" = \"push\" ]; then\n"
        "    exit 0\n"
        "fi\n"
        f"exec {shlex.quote(real_git)} \"$@\"\n",
    )
    env["PATH"] = f"{fake_bin}:{env['PATH']}"

    res = _run_publish(env)
    assert res.returncode != 0
    assert "Refusing promotion" in res.stderr
    assert _read_promotions(promote_log) == []
    assert "nightly publish FAILED" in notify_log.read_text(encoding="utf-8")


def test_diverged_origin_with_unpushed_commit_fails_without_promote(
    tmp_path: Path,
) -> None:
    ctx = _setup_publish_env(tmp_path)
    repo_dir = ctx["repo_dir"]
    origin_dir = ctx["origin_dir"]
    next_data_path = ctx["next_data_path"]
    promote_log = ctx["promote_log"]
    notify_log = ctx["notify_log"]
    env = ctx["env"]

    # Local unpushed commit on main.
    new_payload = json.dumps({"day": 2}) + "\n"
    next_data_path.write_text(new_payload, encoding="utf-8")
    (repo_dir / "docs" / "audit_data.json").write_text(
        new_payload, encoding="utf-8"
    )
    _git(repo_dir, "add", "docs/audit_data.json")
    _git(repo_dir, "commit", "-m", "Local unpushed commit")

    # Another clone advances origin/main independently.
    other_dir = tmp_path / "other"
    subprocess.run(
        ["git", "clone", str(origin_dir), str(other_dir)],
        capture_output=True,
        text=True,
        check=True,
    )
    _git(other_dir, "config", "user.name", "Other User")
    _git(other_dir, "config", "user.email", "other@example.com")
    (other_dir / "other.txt").write_text("remote advance\n", encoding="utf-8")
    _git(other_dir, "add", "other.txt")
    _git(other_dir, "commit", "-m", "Remote advance")
    _git(other_dir, "push", "origin", "main")

    res = _run_publish(env)
    assert res.returncode != 0
    assert _read_promotions(promote_log) == []
    assert "nightly publish FAILED" in notify_log.read_text(encoding="utf-8")
