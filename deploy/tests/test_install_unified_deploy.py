from pathlib import Path
import subprocess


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


def test_run_backup_wrapper_is_checked_backed_up_and_installed_when_staged():
    source = INSTALLER.read_text(encoding="utf-8")
    changed_index = source.index("changed=1")
    assert 'if [ -f "$stage/run_backup.sh" ]' in source
    assert '/bin/sh -n "$stage/run_backup.sh"' in source
    assert source.index('/bin/sh -n "$stage/run_backup.sh"') < changed_index
    assert "backup_file /usr/local/libexec/bbb-backup-run" in source
    assert (
        'install -o root -g root -m 0755 "$stage/run_backup.sh" '
        "/usr/local/libexec/bbb-backup-run"
    ) in source
