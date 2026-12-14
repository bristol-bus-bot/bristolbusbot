"""GTFS counts elapsed seconds from local noon minus twelve hours."""
import sqlite3
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from app.services.departures import _eta
from app.services.journeys import _by_route_now


LONDON = ZoneInfo("Europe/London")


@pytest.mark.parametrize("month, day, expected", [(3, 29, "T_OUT2"), (10, 25, "T_OUT")])
def test_nearest_journey_uses_elapsed_time(app, month, day, expected):
    # 00:15 UTC is GTFS 01:15 in spring and 00:15 in autumn.
    now = datetime(2026, month, day, 0, 15, tzinfo=timezone.utc)
    db = sqlite3.connect(app.config["BBB"].timetable_db)
    try:
        db.row_factory = sqlite3.Row
        db.execute("UPDATE calendar SET start_date='20260101', end_date='20261231'")
        db.execute("UPDATE stop_times SET departure_time='00:15:00' WHERE trip_id='T_OUT'")
        db.execute("UPDATE stop_times SET departure_time='01:15:00' WHERE trip_id='T_OUT2'")
        assert _by_route_now(db, "75", "outbound", "FBRI", now.astimezone(LONDON)) == expected
    finally:
        db.close()


@pytest.mark.parametrize("month, day, first, arrival", [
    (3, 29, "01:05:00", "01:15:00"),
    (10, 25, "00:05:00", "00:15:00"),
    (3, 29, "24:05:00", "24:15:00"),
    (10, 25, "25:05:00", "25:15:00"),
])
def test_board_keeps_elapsed_minutes_across_clock_changes(month, day, first, arrival):
    start = datetime(2026, month, day, 0, 5, tzinfo=timezone.utc)
    row = {"origin_aimed_departure": start.isoformat(), "first_departure": first,
           "arrival_time": arrival, "delay_seconds": 0}
    eta, minutes = _eta(row, start.astimezone(LONDON))
    assert minutes == 10
    assert eta.astimezone(timezone.utc) == start.replace(minute=15)
