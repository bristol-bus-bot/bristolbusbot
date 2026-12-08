from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest


SYSTEMD = Path(__file__).resolve().parents[1] / "systemd"
ONCALENDAR_RE = re.compile(
    r"^(?:(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)\s+)?\*-\*-\*\s+(\d{2}):(\d{2}):\d{2}(?:\s+UTC)?$"
)


def _oncalendar_minutes(timer_text: str, timer_name: str) -> list[int]:
    minutes: list[int] = []
    for raw_line in timer_text.splitlines():
        line = raw_line.strip()
        if not line.startswith("OnCalendar="):
            continue
        spec = line.split("=", 1)[1].strip()
        match = ONCALENDAR_RE.fullmatch(spec)
        assert match is not None, f"{timer_name} has unparsed OnCalendar={spec!r}"
        hour, minute = int(match.group(1)), int(match.group(2))
        minutes.append(hour * 60 + minute)
    assert minutes, f"{timer_name} has no OnCalendar= schedule"
    return minutes


def test_backup_check_service_has_memory_caps_cgroup_gate_and_lock_timeout():
    backup = (SYSTEMD / "bbb-backup.service").read_text(encoding="utf-8")
    check = (SYSTEMD / "bbb-backup-check.service").read_text(encoding="utf-8")
    check_lines = set(check.splitlines())
    backup_lines = set(backup.splitlines())

    expected_lines = (
        "ExecStartPre=/usr/bin/grep -qw memory /sys/fs/cgroup/cgroup.controllers",
        "MemoryHigh=256M",
        "MemoryMax=384M",
        "MemorySwapMax=128M",
        "Environment=GOGC=20",
    )
    for line in expected_lines:
        assert line in backup_lines, f"expected {line!r} in bbb-backup.service"
        assert line in check_lines, f"missing {line!r} in bbb-backup-check.service"

    assert (
        "ExecStart=/usr/local/libexec/bbb-run-recorded-job --name backup-check -- "
        "/usr/bin/flock -w 900 -E 73 /run/lock/bristolbusbot/heavy-io.lock "
        "/usr/local/sbin/bbb-backup check"
    ) in check_lines
    assert "flock -n -E 75" not in check


def test_backup_check_timer_runs_sunday_morning_after_backup_and_digest_window():
    timer = (SYSTEMD / "bbb-backup-check.timer").read_text(encoding="utf-8")
    lines = set(timer.splitlines())
    assert "OnCalendar=Sun *-*-* 09:00:00" in lines
    assert "04:30:00" not in timer
    assert "Persistent=true" in lines
    assert "Unit=bbb-backup-check.service" in lines
    assert "WantedBy=timers.target" in lines


def test_all_heavy_io_timers_stay_at_least_30_minutes_from_backup():
    backup_minutes = _oncalendar_minutes(
        (SYSTEMD / "bbb-backup.timer").read_text(encoding="utf-8"),
        "bbb-backup.timer",
    )
    assert backup_minutes == [2 * 60 + 15]
    backup_minute = backup_minutes[0]

    checked_timers: set[str] = set()
    for timer_path in sorted(SYSTEMD.glob("*.timer")):
        if timer_path.name == "bbb-backup.timer":
            continue
        timer_text = timer_path.read_text(encoding="utf-8")
        unit = next(
            (
                line.split("=", 1)[1].strip()
                for line in timer_text.splitlines()
                if line.startswith("Unit=")
            ),
            timer_path.name.replace(".timer", ".service"),
        )
        service_path = SYSTEMD / unit
        if not service_path.exists():
            continue
        if "heavy-io.lock" not in service_path.read_text(encoding="utf-8"):
            continue
        checked_timers.add(timer_path.name)
        for start in _oncalendar_minutes(timer_text, timer_path.name):
            diff = abs(start - backup_minute)
            circular_diff = min(diff, 24 * 60 - diff)
            assert circular_diff >= 30, (
                f"{timer_path.name} ({start // 60:02d}:{start % 60:02d}) "
                f"is too close to bbb-backup.timer (02:15)"
            )

    assert "bbb-backup-check.timer" in checked_timers
    assert "bbb-fleet-refresh.timer" in checked_timers


def test_backup_check_units_pass_systemd_analyze_verify(tmp_path):
    analyzer = shutil.which("systemd-analyze")
    if analyzer is None:
        pytest.skip("systemd-analyze not installed")

    timer_path = SYSTEMD / "bbb-backup-check.timer"
    service_path = SYSTEMD / "bbb-backup-check.service"

    verify_cmd = [analyzer, "--recursive-errors=no", "--man=no", "verify"]

    timer_result = subprocess.run(
        [*verify_cmd, str(timer_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert timer_result.returncode == 0, timer_result.stderr
    assert not timer_result.stdout.strip(), timer_result.stdout
    assert not timer_result.stderr.strip(), timer_result.stderr

    combined = subprocess.run(
        [*verify_cmd, str(service_path), str(timer_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    unexpected = [
        line
        for line in (combined.stdout + "\n" + combined.stderr).splitlines()
        if line.strip()
        and "Command /usr/local/libexec/bbb-run-recorded-job is not executable" not in line
    ]
    assert not unexpected, unexpected

    true_bin = shutil.which("true")
    if true_bin is not None:
        staged_service = tmp_path / "bbb-backup-check.service"
        staged_timer = tmp_path / "bbb-backup-check.timer"
        staged_service.write_text(
            service_path.read_text(encoding="utf-8").replace(
                "/usr/local/libexec/bbb-run-recorded-job", true_bin
            ),
            encoding="utf-8",
        )
        staged_timer.write_text(
            timer_path.read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        staged_result = subprocess.run(
            [*verify_cmd, str(staged_service), str(staged_timer)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert staged_result.returncode == 0, staged_result.stderr
        assert not staged_result.stdout.strip(), staged_result.stdout
        assert not staged_result.stderr.strip(), staged_result.stderr
