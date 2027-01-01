from pathlib import Path
import subprocess

import pytest


DEPLOY = Path(__file__).resolve().parents[1]
INSTALLER = DEPLOY / "install_unified_deploy.sh"


def test_installer_shell_syntax_is_valid():
    subprocess.run(["sh", "-n", str(INSTALLER)], check=True)


def test_wait_collector_skips_audit_quick_check():
    source = INSTALLER.read_text(encoding="utf-8")
    wait_fn = source.split("wait_collector() {", 1)[1].split("wait_site() {", 1)[0]
    assert "/usr/local/libexec/bbb-verify-collector-state" in wait_fn
    assert "--skip-audit-check" in wait_fn


def test_timetable_allowances_validated_before_mutation_and_backed_up_for_rollback():
    source = INSTALLER.read_text(encoding="utf-8")
    changed_index = source.index("changed=1")
    validate_stmt = (
        '/usr/bin/python3 -c \'import json,sys; json.load(open(sys.argv[1]))\' '
        '"$stage/timetable_allowances.json"'
    )
    assert validate_stmt in source
    assert source.index(validate_stmt) < changed_index
    install_stmt = (
        'install -o root -g root -m 0644 "$stage/timetable_allowances.json" '
        "/usr/local/libexec/bristolbusbot-timetable/timetable_allowances.json"
    )
    assert install_stmt in source
    assert source.index(validate_stmt) < source.index(install_stmt)

    backup_block = source.split("for destination in \\", 1)[1].split("rollback() {", 1)[0]
    assert "/usr/local/libexec/bbb-audit-final-backfill" in backup_block
    assert "/usr/local/libexec/bristolbusbot-timetable/timetable_allowances.json" in backup_block


def test_run_backup_wrapper_is_checked_backed_up_and_installed_before_use():
    source = INSTALLER.read_text(encoding="utf-8")
    changed_index = source.index("mkdir -p")
    assert 'if [ -f "$stage/run_backup.sh" ]' not in source
    assert '/bin/sh -n "$stage/run_backup.sh"' in source
    assert source.index('/bin/sh -n "$stage/run_backup.sh"') < changed_index
    assert "backup_file /usr/local/libexec/bbb-backup-run" in source
    assert (
        'install -o root -g root -m 0755 "$stage/run_backup.sh" '
        "/usr/local/libexec/bbb-backup-run"
    ) in source


@pytest.mark.parametrize("content", [None, "", "if then"])
def test_bad_backup_runner_stops_before_bootstrap(tmp_path, content):
    source = INSTALLER.read_text(encoding="utf-8")
    checks = source.split("stage=${1:-}", 1)[1].split("deploy_user=", 1)[0]
    (tmp_path / "systemd").mkdir()
    (tmp_path / "deploy_control.sh").touch()
    if content is not None:
        (tmp_path / "run_backup.sh").write_text(content, encoding="utf-8")
    result = subprocess.run(["sh", "-ec", 'stage=$1\n' + checks + '\ntouch started',
                             "sh", str(tmp_path)], cwd=tmp_path)
    assert result.returncode != 0
    assert not (tmp_path / "started").exists()


@pytest.mark.parametrize("upgrade", [False, True])
def test_runner_install_and_file_rollback(tmp_path, upgrade):
    # Exercise the installer fragments without touching system paths or services.
    source = INSTALLER.read_text(encoding="utf-8")
    runner = "/usr/local/libexec/bbb-backup-run"
    install = next(line for line in source.splitlines() if line.startswith("install ")
                   and line.endswith(" " + runner))
    save = source[source.index("backup_file() {"):source.index("for destination in")]
    restore = source[source.index('if [ -f "$backup/file-map" ]'):source.index(
        "/usr/bin/systemctl daemon-reload", source.index('if [ -f "$backup/file-map" ]'))]
    (tmp_path / "backup/files").mkdir(parents=True)
    target = tmp_path / "runner"
    if upgrade:
        target.write_text("original", encoding="utf-8")
    # Only replace the destination and privileged ownership flags.
    command = install.replace("-o root -g root ", "").replace(runner, "runner")
    setup = 'backup=backup\nstage=$1\n'
    subprocess.run(["sh", "-ec", setup + save + "\nbackup_file runner\n" + command,
                    "sh", str(DEPLOY)], cwd=tmp_path, check=True)
    assert target.read_bytes() == (DEPLOY / "run_backup.sh").read_bytes()
    assert target.stat().st_mode & 0o777 == 0o755
    subprocess.run(["sh", "-ec", "backup=backup\n" + restore], cwd=tmp_path, check=True)
    if upgrade:
        assert target.read_text(encoding="utf-8") == "original"
    else:
        assert not target.exists()
