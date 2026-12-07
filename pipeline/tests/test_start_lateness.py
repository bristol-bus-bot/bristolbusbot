import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import start_lateness  # noqa: E402
from audit_operators import NETWORK_LABEL, public_route  # noqa: E402

DAYS = [f"202610{d:02d}" for d in range(1, 11)]


def database(route_delays):
    """route_delays: {route: {hour: delay_s}}; one bus per route, one trip per hour, every day."""
    conn = sqlite3.connect(":memory:")
    conn.execute("""CREATE TABLE timepoint_observations (
        service_date TEXT, operator TEXT, route TEXT, trip_id TEXT, stop_sequence INTEGER,
        stop_code TEXT, scheduled_local TEXT, observed_delay_s INTEGER, gps_distance_m INTEGER,
        vehicle_ref TEXT, is_origin INTEGER DEFAULT 0)""")
    for day in DAYS:
        for route, by_hour in route_delays.items():
            for hour, delay in by_hour.items():
                trip = f"{route}-{day}-{hour}"
                stamp = f"{day[:4]}-{day[4:6]}-{day[6:]} {hour:02d}:05:00+01:00"
                # The origin reading (a bus waiting) is ignored; the next one counts.
                conn.execute("INSERT INTO timepoint_observations VALUES (?,?,?,?,?,?,?,?,?,?,1)",
                             (day, "LEMB", route, trip, 1, "A", stamp, 900, 10, f"V{route}"))
                conn.execute("INSERT INTO timepoint_observations VALUES (?,?,?,?,?,?,?,?,?,?,0)",
                             (day, "LEMB", route, trip, 2, "B", stamp, delay, 10, f"V{route}"))
    return conn


def test_a_route_that_snowballs_and_one_that_does_not():
    conn = database({
        "20": {7: 30, 8: 60, 9: 60, 13: 540, 15: 600, 17: 600},
        "K1": {7: 120, 8: 120, 9: 120, 13: 150, 15: 120, 17: 120},
    })
    figures = start_lateness.build(conn, DAYS, public_route, NETWORK_LABEL)
    snowball = figures[("LEMB", "20")]
    assert snowball == {"morning_min": 1.0, "later_min": 10.0, "later_days": 10, "bus_days": 10}
    flat = figures[("LEMB", "K1")]
    assert flat["later_days"] == 0 and flat["later_min"] - flat["morning_min"] < 1
    # The network view files it under the tagged label.
    assert (NETWORK_LABEL, "20 Big Lemon") in figures


def test_too_little_data_gives_no_figure():
    conn = database({"20": {7: 30, 13: 600}})
    assert start_lateness.build(conn, DAYS[:2], public_route, NETWORK_LABEL) == {}


def test_figures_attach_to_period_route_rows():
    summary = {"period": {"by_operator": {"LEMB": {"routes": [{"route": "20"}, {"route": "K1"}]}}}}
    added = start_lateness.attach(summary, {("LEMB", "20"): {"morning_min": 1.0}})
    assert added == 1
    assert summary["period"]["by_operator"]["LEMB"]["routes"][0]["start_lateness"] == {"morning_min": 1.0}


def _insert_trips(conn, rows):
    for day, route, trip, stamp, delay, vehicle in rows:
        conn.execute("INSERT INTO timepoint_observations VALUES (?,?,?,?,?,?,?,?,?,?,1)",
                     (day, "LEMB", route, trip, 1, "A", stamp, 900, 10, vehicle))
        conn.execute("INSERT INTO timepoint_observations VALUES (?,?,?,?,?,?,?,?,?,?,0)",
                     (day, "LEMB", route, trip, 2, "B", stamp, delay, 10, vehicle))


def _empty_db():
    conn = sqlite3.connect(":memory:")
    conn.execute("""CREATE TABLE timepoint_observations (
        service_date TEXT, operator TEXT, route TEXT, trip_id TEXT, stop_sequence INTEGER,
        stop_code TEXT, scheduled_local TEXT, observed_delay_s INTEGER, gps_distance_m INTEGER,
        vehicle_ref TEXT, is_origin INTEGER DEFAULT 0)""")
    return conn


def test_same_hour_trips_sort_by_timestamp_not_delay():
    conn = _empty_db()
    rows = []
    for day in DAYS:
        day_iso = f"{day[:4]}-{day[4:6]}-{day[6:]}"
        schedule = [
            ("01", f"{day_iso} 08:05:00+01:00", 60),
            ("02", f"{day_iso} 08:45:00+01:00", 60),
            ("03", f"{day_iso} 14:05:00+01:00", 300),
            ("04", f"{day_iso} 14:20:00+01:00", 300),
            ("05", f"{day_iso} 14:35:00+01:00", 60),
            ("06", f"{day_iso} 14:50:00+01:00", 60),
        ]
        for suffix, stamp, delay in schedule:
            rows.append((day, "20", f"20-{day}-{suffix}", stamp, delay, "V20"))
    _insert_trips(conn, rows)

    figures = start_lateness.build(conn, DAYS, public_route, NETWORK_LABEL)
    assert figures[("LEMB", "20")]["bus_days"] == 10
    assert figures[("LEMB", "20")]["later_days"] == 0


def test_post_midnight_trips_sort_at_end_of_service_day():
    conn = _empty_db()
    rows = []
    for idx, day in enumerate(DAYS):
        day_iso = f"{day[:4]}-{day[4:6]}-{day[6:]}"
        next_iso = f"2026-10-{idx + 2:02d}"
        # Route 20 recovers after midnight: [0, 300, 300, 0] -> half1 med 150, half2 med 150 -> rose=False
        for suffix, stamp, delay in [
            ("01", f"{day_iso} 08:00:00+01:00", 0),
            ("02", f"{day_iso} 14:00:00+01:00", 300),
            ("03", f"{day_iso} 20:00:00+01:00", 300),
            ("04", f"{next_iso} 00:15:00+01:00", 0),
        ]:
            rows.append((day, "20", f"20-{day}-{suffix}", stamp, delay, "V20-a"))
        # Supply the morning/later trip count gate with a second vehicle (< 4 trips/day)
        rows.append((day, "20", f"20-{day}-05", f"{day_iso} 09:00:00+01:00", 0, "V20-b"))
        rows.append((day, "20", f"20-{day}-06", f"{day_iso} 15:00:00+01:00", 0, "V20-b"))

        # Route K1 genuinely worsens into post-midnight: [0, 0, 300, 300] -> rose=True
        for suffix, stamp, delay in [
            ("01", f"{day_iso} 08:00:00+01:00", 0),
            ("02", f"{day_iso} 14:00:00+01:00", 0),
            ("03", f"{day_iso} 20:00:00+01:00", 300),
            ("04", f"{next_iso} 00:15:00+01:00", 300),
        ]:
            rows.append((day, "K1", f"K1-{day}-{suffix}", stamp, delay, "VK1-a"))
        rows.append((day, "K1", f"K1-{day}-05", f"{day_iso} 09:00:00+01:00", 0, "VK1-b"))
        rows.append((day, "K1", f"K1-{day}-06", f"{day_iso} 15:00:00+01:00", 0, "VK1-b"))

    _insert_trips(conn, rows)
    figures = start_lateness.build(conn, DAYS, public_route, NETWORK_LABEL)
    assert figures[("LEMB", "20")]["later_days"] == 0
    assert figures[("LEMB", "K1")]["later_days"] == 10


def test_clock_change_night_sorts_by_utc_timestamp():
    conn = _empty_db()
    rows = []
    days = [f"202610{d:02d}" for d in range(15, 25)]
    for day in days[:9]:
        day_iso = f"{day[:4]}-{day[4:6]}-{day[6:]}"
        for suffix, stamp in [
            ("01", f"{day_iso} 08:05:00+01:00"),
            ("02", f"{day_iso} 09:05:00+01:00"),
            ("03", f"{day_iso} 14:05:00+01:00"),
            ("04", f"{day_iso} 15:05:00+01:00"),
        ]:
            rows.append((day, "20", f"20-{day}-{suffix}", stamp, 0, "V20"))
    # On 2026-10-24 (autumn clock change), 01:45+01:00 (00:45Z) precedes 01:15+00:00 (01:15Z):
    # UTC order delays = [0, 0, 300, 300] -> rose=True (1 later day).
    for suffix, stamp, delay in [
        ("01", "2026-10-24T22:00:00+01:00", 0),
        ("02", "2026-10-25T01:45:00+01:00", 0),
        ("03", "2026-10-25T01:15:00+00:00", 300),
        ("04", "2026-10-25T02:30:00+00:00", 300),
    ]:
        rows.append(("20261024", "20", f"20-20261024-x{suffix}", stamp, delay, "V20-night"))
    for suffix, stamp in [
        ("m1", "2026-10-24T08:05:00+01:00"),
        ("m2", "2026-10-24T09:05:00+01:00"),
        ("l1", "2026-10-24T14:05:00+01:00"),
        ("l2", "2026-10-24T15:05:00+01:00"),
    ]:
        rows.append(("20261024", "20", f"20-20261024-{suffix}", stamp, 0, "V20-extra"))

    _insert_trips(conn, rows)
    figures = start_lateness.build(conn, days, public_route, NETWORK_LABEL)
    assert figures[("LEMB", "20")]["bus_days"] == 11
    assert figures[("LEMB", "20")]["later_days"] == 1


def test_equal_timestamps_and_non_iso_hour_fallback():
    conn = _empty_db()
    rows = []
    for day in DAYS:
        day_iso = f"{day[:4]}-{day[4:6]}-{day[6:]}"
        # Equal timestamps inserted as [300, 300, 60, 60] must not be reordered by delay
        for suffix, delay in [("01", 300), ("02", 300), ("03", 60), ("04", 60)]:
            rows.append((day, "20", f"20-{day}-{suffix}", f"{day_iso} 08:05:00+01:00", delay, "V20-eq"))
        # Non-ISO hour-only timestamps still fall back cleanly without crashing
        for suffix, stamp, delay in [
            ("05", f"{day_iso} 09", 0),
            ("06", f"{day_iso} 14", 0),
            ("07", f"{day_iso} 15", 0),
            ("08", f"{day_iso} 16", 0),
        ]:
            rows.append((day, "20", f"20-{day}-{suffix}", stamp, delay, "V20-fallback"))

    _insert_trips(conn, rows)
    figures = start_lateness.build(conn, DAYS, public_route, NETWORK_LABEL)
    assert figures[("LEMB", "20")]["bus_days"] == 20
    assert figures[("LEMB", "20")]["later_days"] == 0


def test_missing_observations_table_returns_empty_but_bugs_propagate(monkeypatch):
    import pytest

    assert start_lateness.build(sqlite3.connect(":memory:"), DAYS, public_route, NETWORK_LABEL) == {}

    conn = database({"20": {7: 30}})

    class BrokenSplit:
        def route(self, *args, **kwargs):
            raise TypeError("broken split")

    monkeypatch.setattr(start_lateness.route_split, "for_connection", lambda c: BrokenSplit())
    with pytest.raises(TypeError, match="broken split"):
        start_lateness.build(conn, DAYS, public_route, NETWORK_LABEL)
