"""Replay local map snapshots without live network access or bus data."""
import io
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from deploy import aggregate_health as health


START = datetime(2027, 1, 1, 6, 0, tzinfo=timezone.utc)


def buses(now, total=12, timed=0, code="FBRI"):
    return [{"operatorRef": code, "vehicleRef": f"fixture-{n}", "line": "1",
             "hasSchedule": n < timed, "delayMinutes": 0 if n < timed else None,
             "recordedAt": now.isoformat()} for n in range(total)]


@pytest.fixture
def messages(tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr(health, "STATE", tmp_path)
    monkeypatch.setattr(health, "notify", lambda text: sent.append(text) or True)
    return sent


def test_loss_after_first_poll_and_one_recovery(messages, monkeypatch, tmp_path):
    # Outage begins just after 06:00. Both operators are still visible.
    for minute, timed in [(0, 71), (5, 0), (10, 0), (15, 0), (20, 12), (25, 67), (30, 71)]:
        now = START + timedelta(minutes=minute)
        payload = buses(now, 71, timed) + buses(now, 20, 20, "SCGL")

        def local(url, timeout):
            assert url == "http://127.0.0.1:5002/api/buses"
            assert timeout == 5
            return io.BytesIO(json.dumps({"buses": payload}).encode())

        monkeypatch.setattr(health.urllib.request, "urlopen", local)
        monkeypatch.setattr(health, "utcnow", lambda: now)
        assert health.timing_watch() == 0
        assert len(messages) == (0 if minute < 10 else 1 if minute < 25 else 2)
    assert "First Bristol" in messages[0] and "0 of 71" in messages[0]
    assert "5 minutes" in messages[0] and "Check today" in messages[0]
    assert "67 of 71" in messages[1]
    assert "fixture-" not in (tmp_path / "operator-timings.json").read_text()


def test_ignore_old_reports_waits_depots_duplicates_and_unknown_operators():
    rows = buses(START, 2, 1)
    for extra in [{"atDepot": True}, {"eventType": "waiting"}, {"waitingAtOrigin": True},
                  {"recordedAt": (START - timedelta(seconds=91)).isoformat()},
                  {"recordedAt": (START + timedelta(seconds=31)).isoformat()},
                  {"originAimedDep": (START + timedelta(minutes=5)).isoformat()},
                  {"operatorRef": "UNKNOWN"}, {"recordedAt": None}, {"line": None}]:
        rows.append(dict(rows[1], vehicleRef=str(len(rows)), **extra))
    assert health.timing_counts(rows + rows, START) == {
        "FBRI": {"total": 2, "matched": 1, "timed": 1}}


def test_quiet_service_short_loss_or_missed_check_does_not_alert(messages):
    for minute, total, timed in [(0, 9, 0), (5, 9, 0), (10, 10, 1),
                                 (15, 10, 9), (20, 10, 0), (30, 10, 0), (35, 10, 8)]:
        now = START + timedelta(minutes=minute)
        health.check_operator_timings(health.timing_counts(buses(now, total, timed), now), now)
    assert not messages


def test_retry_failed_warning_then_hold_through_unavailable_samples(messages, monkeypatch):
    def fail(url, timeout):
        raise TimeoutError

    monkeypatch.setattr(health.urllib.request, "urlopen", fail)
    monkeypatch.setattr(health, "notify", lambda text: messages.append(text) or len(messages) > 1)
    counts = {"SCGL": {"total": 10, "matched": 10, "timed": 1}}
    for minute in (0, 5, 10):
        health.check_operator_timings(counts, START + timedelta(minutes=minute))
    assert len(messages) == 2 and "Stagecoach West" in messages[0]
    assert "1 of 10" in messages[0] and "10 match" in messages[0]
    assert health.timing_watch() == 1
    health.check_operator_timings({}, START + timedelta(minutes=15))
    health.check_operator_timings(counts, START + timedelta(minutes=20))
    health.check_operator_timings(counts, START + timedelta(minutes=25))
    assert len(messages) == 2


def test_installer_enables_only_the_lightweight_entry_point():
    deploy = Path(__file__).resolve().parents[1]
    unit = (deploy / "systemd/bbb-timing-watch.service").read_text()
    timer = (deploy / "systemd/bbb-timing-watch.timer").read_text()
    assert "ExecStart=/usr/local/libexec/bbb-aggregate-health --timings-only" in unit
    assert "OnUnitActiveSec=5min" in timer
    assert "Unit=bbb-timing-watch.service" in timer
    assert "enable --now bbb-timing-watch.timer" in (
        deploy / "install_unified_deploy.sh").read_text(encoding="utf-8")
