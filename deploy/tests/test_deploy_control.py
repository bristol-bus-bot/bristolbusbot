import grp
import os
import pwd
import re
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

DEPLOY = Path(__file__).resolve().parents[1]
CONTROL = DEPLOY / "deploy_control.sh"

VALID_BOT_TOKEN = "a" * 32 + "-_09AZ"
VALID_CARTO_KEY = "carto.key_~-0123456789"


def _current_user() -> str:
    return pwd.getpwuid(os.getuid()).pw_name


def _section(text: str, action: str) -> str:
    marker = f"    {action}:)"
    assert marker in text, f"missing action {action}"
    after = text.split(marker, 1)[1]
    return after.split("\n        ;;", 1)[0]


def _extract_stage_helper() -> str:
    text = CONTROL.read_text(encoding="utf-8")
    match = re.search(
        r"stage_incoming_nofollow\s*\(\)\s*\{.*?<<\s*'PY'\n(.*?)\nPY\n",
        text,
        re.DOTALL,
    )
    assert match is not None, "stage_incoming_nofollow inline python helper not found"
    return match.group(1)


def _run_helper(
    source: Path,
    dest: Path,
    deploy_user: str,
    require_0600: str = "1",
    env_var: str = "",
) -> subprocess.CompletedProcess[str]:
    code = _extract_stage_helper()
    return subprocess.run(
        [
            sys.executable,
            "-c",
            code,
            str(source),
            str(dest),
            deploy_user,
            require_0600,
            env_var,
        ],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )


def _exec_helper(
    monkeypatch,
    source: Path,
    dest: Path,
    deploy_user: str,
    require_0600: str = "1",
    env_var: str = "",
) -> int:
    code = _extract_stage_helper()
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "stage_incoming_nofollow",
            str(source),
            str(dest),
            deploy_user,
            require_0600,
            env_var,
        ],
    )
    try:
        exec(compile(code, "stage_incoming_nofollow", "exec"), {"__name__": "__main__"})
    except SystemExit as exc:
        if exc.code is None:
            return 0
        assert isinstance(exc.code, int)
        return exc.code
    return 0


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell syntax is checked on Linux")
def test_deploy_control_has_valid_posix_shell_syntax():
    subprocess.run(["sh", "-n", str(CONTROL)], check=True)


def test_promote_actions_stage_without_passing_source_to_install_or_cloudflared():
    text = CONTROL.read_text(encoding="utf-8")
    assert "@BBB_DEPLOY_USER@" in text
    assert "@BBB_DEPLOY_BASE@" in text
    assert "stage_incoming_nofollow()" in text

    helper_code = _extract_stage_helper()
    assert "os.O_RDONLY | os.O_NOFOLLOW" in helper_code
    assert "os.fstat(" in helper_code
    assert "os.O_WRONLY | os.O_CREAT | os.O_EXCL" in helper_code
    assert "os.replace(" in helper_code

    for action in ("bot-token-promote", "carto-key-promote", "tunnel-promote"):
        section = _section(text, action)
        assert "stage_incoming_nofollow" in section
        for line in section.splitlines():
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            if "install " in stripped or stripped.startswith("install"):
                assert '"$source"' not in stripped, f"{action}: {stripped}"
            if "cloudflared" in stripped:
                assert '"$source"' not in stripped, f"{action}: {stripped}"

    bot_section = _section(text, "bot-token-promote")
    assert bot_section.index(
        'stage_incoming_nofollow "$source" "$candidate" 1 API_AUTH_TOKEN'
    ) < bot_section.index('bbb-validate-config bot --file "$candidate"')

    carto_section = _section(text, "carto-key-promote")
    assert carto_section.index(
        'stage_incoming_nofollow "$source" "$candidate" 1 BBB_CARTO_BASEMAP_KEY'
    ) < carto_section.index("bbb-validate-config site")

    tunnel_section = _section(text, "tunnel-promote")
    stage_idx = tunnel_section.index(
        'stage_incoming_nofollow "$source" "$target.new" 0'
    )
    validate_idx = tunnel_section.index(
        '/usr/local/bin/cloudflared tunnel ingress validate --config "$target.new"'
    )
    cleanup_idx = tunnel_section.index('rm -f "$target.new"', validate_idx)
    backup_idx = tunnel_section.index('cp -p "$target" "$previous"')
    move_idx = tunnel_section.index('mv -f "$target.new" "$target"')
    assert stage_idx < validate_idx < cleanup_idx < backup_idx < move_idx


@pytest.mark.parametrize(
    ("require_0600", "env_var"),
    [
        ("1", "API_AUTH_TOKEN"),
        ("1", "BBB_CARTO_BASEMAP_KEY"),
        ("0", ""),
    ],
)
def test_stage_helper_rejects_symlink_source_without_creating_dest_or_temps(
    tmp_path, require_0600, env_var
):
    secret = tmp_path / "restic-passphrase"
    secret.write_text("do-not-leak-this-secret\n", encoding="utf-8")
    secret.chmod(0o600)

    incoming = tmp_path / "incoming"
    incoming.mkdir()
    source = incoming / "candidate"
    try:
        source.symlink_to(secret)
    except OSError:
        pytest.skip("symlinks are unavailable in this test environment")

    dest_dir = tmp_path / "etc"
    dest_dir.mkdir()
    dest = dest_dir / "staged.out"

    result = _run_helper(source, dest, _current_user(), require_0600, env_var)
    assert result.returncode != 0
    assert not dest.exists()
    assert list(dest_dir.iterdir()) == []


def test_stage_helper_rejects_non_regular_source_files(tmp_path):
    incoming = tmp_path / "incoming"
    incoming.mkdir()
    dest_dir = tmp_path / "etc"
    dest_dir.mkdir()
    dest = dest_dir / "staged.out"

    source_dir = incoming / "dir-source"
    source_dir.mkdir()
    dir_result = _run_helper(source_dir, dest, _current_user(), "0", "")
    assert dir_result.returncode != 0
    assert not dest.exists()
    assert list(dest_dir.iterdir()) == []

    fifo = incoming / "fifo-source"
    os.mkfifo(fifo, 0o600)
    fifo_result = _run_helper(fifo, dest, _current_user(), "0", "")
    assert fifo_result.returncode != 0
    assert not dest.exists()
    assert list(dest_dir.iterdir()) == []


@pytest.mark.parametrize("bad_mode", [0o644, 0o640, 0o400, 0o666])
def test_stage_helper_rejects_wrong_mode_when_require_0600_is_enabled(
    tmp_path, bad_mode
):
    incoming = tmp_path / "incoming"
    incoming.mkdir()
    source = incoming / "bot.env.token-new"
    source.write_text(f"PORT=3010\nAPI_AUTH_TOKEN={VALID_BOT_TOKEN}\n", encoding="utf-8")
    source.chmod(bad_mode)

    dest_dir = tmp_path / "etc"
    dest_dir.mkdir()
    dest = dest_dir / "bot.env.token-new"

    result = _run_helper(source, dest, _current_user(), "1", "API_AUTH_TOKEN")
    assert result.returncode not in (0, 65)
    assert not dest.exists()
    assert list(dest_dir.iterdir()) == []


def test_stage_helper_rejects_wrong_owner_uid(monkeypatch, tmp_path):
    incoming = tmp_path / "incoming"
    incoming.mkdir()
    source = incoming / "bot.env.token-new"
    source.write_text(f"API_AUTH_TOKEN={VALID_BOT_TOKEN}\n", encoding="utf-8")
    source.chmod(0o600)

    dest_dir = tmp_path / "etc"
    dest_dir.mkdir()
    dest = dest_dir / "bot.env.token-new"

    real_uid = os.getuid()
    monkeypatch.setattr(
        pwd,
        "getpwnam",
        lambda _name: SimpleNamespace(pw_uid=real_uid + 1000, pw_gid=os.getgid()),
    )

    code = _exec_helper(monkeypatch, source, dest, _current_user(), "1", "API_AUTH_TOKEN")
    assert code not in (0, 65)
    assert not dest.exists()
    assert list(dest_dir.iterdir()) == []


def test_stage_helper_rejects_oversized_file(tmp_path):
    incoming = tmp_path / "incoming"
    incoming.mkdir()
    source = incoming / "tunnel-config.yml"
    source.write_bytes(b"x" * (1024 * 1024 + 1))
    source.chmod(0o644)

    dest_dir = tmp_path / "etc"
    dest_dir.mkdir()
    dest = dest_dir / "config.yml.new"

    result = _run_helper(source, dest, _current_user(), "0", "")
    assert result.returncode not in (0, 65)
    assert not dest.exists()
    assert list(dest_dir.iterdir()) == []


@pytest.mark.parametrize(
    ("env_var", "payload"),
    [
        ("API_AUTH_TOKEN", b"PORT=3010\n"),
        (
            "API_AUTH_TOKEN",
            f"API_AUTH_TOKEN={VALID_BOT_TOKEN}\nAPI_AUTH_TOKEN={VALID_BOT_TOKEN}\n".encode(),
        ),
        ("API_AUTH_TOKEN", b"API_AUTH_TOKEN=short_token_under_32_chars\n"),
        ("API_AUTH_TOKEN", f"API_AUTH_TOKEN={'a' * 31}!bad\n".encode()),
        ("API_AUTH_TOKEN", f"API_AUTH_TOKEN={VALID_BOT_TOKEN}\r\n".encode()),
        ("API_AUTH_TOKEN", b"API_AUTH_TOKEN=" + b"a" * 32 + b"\xff\n"),
        ("API_AUTH_TOKEN", b"API_AUTH_TOKEN=" + b"a" * 32 + b"\x00\n"),
        ("BBB_CARTO_BASEMAP_KEY", b"BBB_ENFORCE_HTTPS=true\n"),
        (
            "BBB_CARTO_BASEMAP_KEY",
            f"BBB_CARTO_BASEMAP_KEY={VALID_CARTO_KEY}\n"
            f"BBB_CARTO_BASEMAP_KEY={VALID_CARTO_KEY}\n".encode(),
        ),
        ("BBB_CARTO_BASEMAP_KEY", b"BBB_CARTO_BASEMAP_KEY=too_short_15chr\n"),
        ("BBB_CARTO_BASEMAP_KEY", f"BBB_CARTO_BASEMAP_KEY={'k' * 513}\n".encode()),
        ("BBB_CARTO_BASEMAP_KEY", f"BBB_CARTO_BASEMAP_KEY={VALID_CARTO_KEY}$bad\n".encode()),
        ("BBB_CARTO_BASEMAP_KEY", f"BBB_CARTO_BASEMAP_KEY={VALID_CARTO_KEY}\r\n".encode()),
        ("BBB_CARTO_BASEMAP_KEY", b"BBB_CARTO_BASEMAP_KEY=" + b"k" * 16 + b"\xff\n"),
    ],
)
def test_stage_helper_returns_65_for_invalid_secret_content(tmp_path, env_var, payload):
    incoming = tmp_path / "incoming"
    incoming.mkdir()
    source = incoming / "candidate.env"
    source.write_bytes(payload)
    source.chmod(0o600)

    dest_dir = tmp_path / "etc"
    dest_dir.mkdir()
    dest = dest_dir / "candidate.env"

    result = _run_helper(source, dest, _current_user(), "1", env_var)
    assert result.returncode == 65
    assert not dest.exists()
    assert list(dest_dir.iterdir()) == []
    assert VALID_BOT_TOKEN not in result.stdout + result.stderr
    assert VALID_CARTO_KEY not in result.stdout + result.stderr


@pytest.mark.parametrize(
    ("mode", "require_0600", "env_var", "content"),
    [
        (
            0o600,
            "1",
            "API_AUTH_TOKEN",
            f"PORT=3010\nAPI_AUTH_TOKEN={VALID_BOT_TOKEN}\nTEST_MODE=false\n".encode(),
        ),
        (
            0o600,
            "1",
            "BBB_CARTO_BASEMAP_KEY",
            f"BBB_ENFORCE_HTTPS=true\nBBB_CARTO_BASEMAP_KEY={VALID_CARTO_KEY}\n".encode(),
        ),
        (
            0o644,
            "0",
            "",
            b"tunnel: da61e550-dead-4bad-8dad-da4cface0001\ningress:\n  - service: http_status:404\n",
        ),
    ],
)
def test_stage_helper_writes_exact_bytes_atomically_with_0640_mode(
    tmp_path, mode, require_0600, env_var, content
):
    incoming = tmp_path / "incoming"
    incoming.mkdir()
    source = incoming / "staged-source"
    source.write_bytes(content)
    source.chmod(mode)

    dest_dir = tmp_path / "etc"
    dest_dir.mkdir()
    dest = dest_dir / "staged-dest"
    dest.write_bytes(b"previous-stale-file\n")

    result = _run_helper(source, dest, _current_user(), require_0600, env_var)
    assert result.returncode == 0
    assert not dest.is_symlink()
    assert dest.read_bytes() == content
    assert stat.S_IMODE(dest.lstat().st_mode) == 0o640
    assert [entry.name for entry in dest_dir.iterdir()] == [dest.name]


def test_stage_helper_fchowns_to_root_and_deploy_group_when_euid_is_zero(
    monkeypatch, tmp_path
):
    incoming = tmp_path / "incoming"
    incoming.mkdir()
    source = incoming / "tunnel-config.yml"
    payload = b"ingress:\n  - service: http_status:404\n"
    source.write_bytes(payload)
    source.chmod(0o644)

    dest_dir = tmp_path / "etc"
    dest_dir.mkdir()
    dest = dest_dir / "config.yml.new"

    fchown_calls = []
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(grp, "getgrnam", lambda _name: SimpleNamespace(gr_gid=4242))
    monkeypatch.setattr(
        os, "fchown", lambda fd, uid, gid: fchown_calls.append((fd, uid, gid))
    )

    code = _exec_helper(monkeypatch, source, dest, _current_user(), "0", "")
    assert code == 0
    assert len(fchown_calls) == 1
    assert fchown_calls[0][1:] == (0, 4242)
    assert dest.read_bytes() == payload
    assert stat.S_IMODE(dest.lstat().st_mode) == 0o640
    assert [entry.name for entry in dest_dir.iterdir()] == [dest.name]
