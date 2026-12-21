"""Feed quality checks use only aggregate counts, never vehicle details."""
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from deploy import aggregate_health as health


START = datetime(2026, 12, 13, 23, 55, tzinfo=timezone.utc)
NORMAL = (1, 48, 331)
OLD = (1, 4, 375)
FAILED = (0, 0, 0)


def polls(samples):
    return [((START + timedelta(seconds=30 * i)).isoformat(), *sample)
            for i, sample in enumerate(samples)]


def detect(samples):
    return health.feed_gaps(polls(samples), START + timedelta(seconds=30 * len(samples)))


def test_successful_downloads_can_be_stale_even_over_midnight():
    gap = detect([NORMAL] * 6 + [(1, 19, 360)] + [OLD] * 7)
    assert gap["active_loss"]
    assert gap["position_losses"] == [{
        "start": "2026-12-13T23:58:30+00:00", "end": "2026-12-14T00:01:30+00:00",
        "before": 48, "local": 4}]
    assert not gap["download_failures"]
    assert health.health_status(["feed:positions"]) == "warning"
    assert health.health_status(["feed:positions", "feed:siri-vm"]) == "error"


@pytest.mark.parametrize("samples", [
    [NORMAL] * 6 + [OLD] * 6 + [NORMAL],
    [(1, 8, 372)] * 6 + [(1, 1, 379)] * 12,
    [NORMAL] * 6 + [(1, 4, 332)] * 15,
    [NORMAL] * 6 + [(1, 15, 365)] * 12,
    [NORMAL] * 6 + [OLD] * 3 + [FAILED] * 2 + [OLD] * 4,
    [(1, n, 380 - n) for n in range(48, 0, -1)],
])
def test_short_dip_or_quiet_night_does_not_alert(samples):
    result = detect(samples)
    assert not result["active_loss"]
    assert health.feed_gap_notes(result) == []


def test_count_failed_downloads_separately_and_remember_after_recovery():
    samples = [NORMAL] * 6 + [OLD] * 12 + [FAILED] * 16 + [OLD] * 10
    assert detect(samples)["active_loss"]
    recovered = detect(samples + [NORMAL])
    assert not recovered["active_loss"]
    assert len(recovered["position_losses"]) == 1
    assert len(recovered["download_failures"]) == 1
    positions, downloads = health.feed_gap_notes(recovered)
    assert "48 down to 4" in positions
    assert "Fresh positions returned" in positions
    assert "16 failed polls" in downloads
    assert not detect([NORMAL] * 6 + [FAILED] * 16)["position_losses"]


def test_missing_polls_do_not_count_towards_sustained_loss():
    rows = polls([NORMAL] * 6 + [OLD] * 10)
    assert not health.feed_gaps(rows[:8] + rows[12:], START + timedelta(minutes=8))["active_loss"]
    assert not health.feed_gaps(rows, START + timedelta(minutes=15))["active_loss"]


def test_indexed_read_is_bounded_and_does_not_create_missing_db(tmp_path, monkeypatch):
    path = tmp_path / "audit.db"
    now = START + timedelta(minutes=7)
    monkeypatch.setattr(health, "AUDIT_DB", path)
    monkeypatch.setattr(health, "utcnow", lambda: now)
    assert health.recent_feed_gaps() == {"unavailable": True}
    assert not path.exists()
    db = sqlite3.connect(path)
    try:
        db.execute("CREATE TABLE poll_log(poll_at TEXT PRIMARY KEY, ok, candidates, stale)")
        db.executemany("INSERT INTO poll_log VALUES (?,?,?,?)",
                       polls([NORMAL] * 6 + [OLD] * 8))
        db.execute("INSERT INTO poll_log VALUES (?,?,?,?)",
                   ((now + timedelta(seconds=15)).isoformat(), *NORMAL))
        db.commit()
    finally:
        db.close()
    assert health.recent_feed_gaps()["active_loss"]
    monkeypatch.setattr(health, "utcnow", lambda: now + timedelta(days=2))
    assert health.recent_feed_gaps() == {"unavailable": True}
