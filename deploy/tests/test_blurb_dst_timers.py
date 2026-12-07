from datetime import datetime
from pathlib import Path
import shutil
import subprocess
from zoneinfo import ZoneInfo


SYSTEMD = Path(__file__).resolve().parents[1] / "systemd"
LONDON = ZoneInfo("Europe/London")


def _timer_calendar(name: str) -> str:
    for line in (SYSTEMD / name).read_text(encoding="utf-8").splitlines():
        if line.startswith("OnCalendar="):
            return line.split("=", 1)[1].strip()
    raise AssertionError(f"{name} has no OnCalendar=")


def test_blurb_timers_use_utc_and_clear_backup_in_both_gmt_and_bst():
    gen = _timer_calendar("bbb-blurb-generate.timer")
    promo = _timer_calendar("bbb-blurb-promote.timer")
    assert gen == "*-*-* 00:15:00 UTC"
    assert promo == "*-*-* 00:30:00 UTC"

    backup_cal = _timer_calendar("bbb-backup.timer")
    backup_time = backup_cal.split()[1]
    backup_h, backup_m = (int(part) for part in backup_time.split(":")[:2])
    backup_minutes = backup_h * 60 + backup_m

    # Verify >= 30 min clearance from 02:15 local backup on winter GMT and summer BST dates.
    for unit_cal in (gen, promo):
        hh, mm = (int(part) for part in unit_cal.split()[1].split(":")[:2])
        for year, month, day in ((2026, 12, 15), (2027, 7, 15)):
            utc_dt = datetime(year, month, day, hh, mm, tzinfo=ZoneInfo("UTC"))
            uk_dt = utc_dt.astimezone(LONDON)
            uk_minutes = uk_dt.hour * 60 + uk_dt.minute
            assert abs(uk_minutes - backup_minutes) >= 30, (
                f"{unit_cal} runs at {uk_dt:%H:%M %Z} near {backup_time}"
            )


def test_blurb_timers_do_not_skip_uk_spring_clock_change_or_repeat_autumn():
    if shutil.which("systemd-analyze") is None:
        return
    for name in ("bbb-blurb-generate.timer", "bbb-blurb-promote.timer"):
        cal = _timer_calendar(name)
        env = {"TZ": "Europe/London", "PATH": "/usr/bin:/bin"}
        spring = subprocess.run(
            [
                "systemd-analyze",
                "calendar",
                "--base-time=2027-03-27 02:00:00",
                cal,
            ],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        assert "2027-03-28" in spring.stdout, spring.stdout
        autumn = subprocess.run(
            [
                "systemd-analyze",
                "calendar",
                "--iterations=2",
                "--base-time=2027-10-31 00:00:00",
                cal,
            ],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        assert "2027-10-31" in autumn.stdout and "2027-11-01" in autumn.stdout, autumn.stdout
