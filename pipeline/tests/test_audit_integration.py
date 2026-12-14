from __future__ import annotations

import json
import sqlite3
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path


PIPELINE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PIPELINE))

import audit_integration as integration  # noqa: E402
import audit_promote  # noqa: E402


def database() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute(
        """CREATE TABLE daily_overall_summary (
               service_date TEXT NOT NULL, operator TEXT NOT NULL
           )"""
    )
    conn.execute(
        """CREATE TABLE timepoint_observations (
               service_date TEXT NOT NULL,
               operator TEXT NOT NULL,
               route TEXT,
               trip_id TEXT NOT NULL,
               stop_sequence INTEGER NOT NULL,
               stop_code TEXT,
               observed_delay_s INTEGER,
               gps_distance_m INTEGER,
               vehicle_ref TEXT,
               is_origin INTEGER NOT NULL DEFAULT 0,
               scheduled_local TEXT
           )"""
    )
    return conn


def add_completed(conn: sqlite3.Connection, dates: list[str]) -> None:
    conn.executemany(
        "INSERT INTO daily_overall_summary VALUES (?, 'ALL')",
        ((value,) for value in dates),
    )


def add_observation(conn: sqlite3.Connection, service_date: str, vehicle: str,
                    route: str, number: int, *, operator: str = "FBRI",
                    delay: int = 0, stop: str | None = None,
                    is_origin: bool = False, hour: int = 12) -> None:
    scheduled = (f"{service_date[:4]}-{service_date[4:6]}-{service_date[6:]} "
                 f"{hour:02d}:00:00+01:00")
    conn.execute(
        "INSERT INTO timepoint_observations VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (service_date, operator, route, f"{service_date}-{vehicle}-{route}-{number}",
         number, stop or f"STOP-{number}", delay, 25, vehicle,
         int(is_origin), scheduled),
    )


def dates_ending(value: date, count: int) -> list[str]:
    return [
        (value - timedelta(days=count - 1 - offset)).strftime("%Y%m%d")
        for offset in range(count)
    ]


def test_headline_is_count_weighted_and_profile_gate_is_enforced():
    conn = database()
    completed = ["20260714", "20260715", "20260716"]
    add_completed(conn, completed)
    for day in completed:
        for number in range(15):
            add_observation(conn, day, "FBRI-100", "75", number,
                            delay=0 if number < 10 else 600)
    # Plenty of readings but only one completed day: never publish a profile.
    for number in range(40):
        add_observation(conn, "20260716", "FBRI-ONE-DAY", "76", number)
    conn.commit()

    payload = integration.build_payload(
        conn, "20260716",
        now=datetime(2026, 7, 17, tzinfo=timezone.utc),
    )

    # Legacy archives without journey support keep counts, but cannot certify
    # the percentage merely because there are many stop readings.
    headline = dict(payload["headline"])
    assert headline.pop('sample_support') is None
    qualification = headline.pop("qualification")
    assert qualification["status"] == "unavailable"
    assert qualification["reasons"] == ["sample_support_unavailable"]
    assert headline == {
        "measurement_start": "20260714",
        "through_date": "20260716",
        "readings": 85,
        "on_time": 70,
        "early": 0,
        "late": 15,
        "on_time_pct": None,
        "minimum_readings": 0,
        "eligible": False,
    }
    assert [profile["vehicle_ref"] for profile in payload["profiles"]] == [
        "FBRI-100"
    ]
    profile = payload["profiles"][0]
    assert profile["observed_days"] == 3
    assert profile["readings"] == 45
    assert profile["slug"] == integration._slug("FBRI", "FBRI-100")
    assert profile["delay_bins_s"] == list(integration.DELAY_BIN_EDGES_S)
    assert profile["delay_counts"] == [
        0, 0, 0, 0, 0, 0, 30, 0, 0, 0, 0, 0, 0, 0, 15, 0, 0,
    ]
    assert sum(profile["delay_counts"]) == profile["readings"]
    assert profile["routes"] == [
        {
            "route": "75", "observed_days": 3, "readings": 45,
            "on_time": 30, "early": 0, "late": 15,
            "on_time_pct": 66.7,
            "delay_counts": [
                0, 0, 0, 0, 0, 0, 30, 0, 0, 0, 0, 0, 0, 0, 15, 0, 0,
            ],
            "comparison": profile["routes"][0]["comparison"],
            "days": [
                {"service_date": "20260716", "readings": 15,
                 "on_time": 10, "early": 0, "late": 5,
                 "on_time_pct": 66.7},
                {"service_date": "20260715", "readings": 15,
                 "on_time": 10, "early": 0, "late": 5,
                 "on_time_pct": 66.7},
                {"service_date": "20260714", "readings": 15,
                 "on_time": 10, "early": 0, "late": 5,
                 "on_time_pct": 66.7},
            ],
        }
    ]


def test_delay_histogram_respects_signed_on_time_boundaries():
    conn = database()
    completed = ["20260714", "20260715"]
    add_completed(conn, completed)
    delays = [
        -601, -600, -61, -60, -1, 0, 59, 60,
        299, 300, 359, 360, 599, 600, 1200,
    ]
    for day in completed:
        for number, delay in enumerate(delays):
            add_observation(conn, day, "FBRI-BOUNDARY", "75", number,
                            delay=delay)
    conn.commit()

    profile = integration.build_payload(conn, completed[-1])["profiles"][0]

    assert profile["readings"] == 30
    assert profile["early"] == 6
    assert profile["on_time"] == 16
    assert profile["late"] == 8
    assert profile["delay_counts"] == [
        2, 2, 0, 0, 2, 4, 4, 2, 0, 0, 2, 4, 2, 2, 2, 0, 2,
    ]
    assert sum(profile["delay_counts"]) == profile["readings"]


def test_origin_layovers_are_excluded_from_published_headline_and_profiles():
    conn = database()
    completed = ["20260714", "20260715"]
    add_completed(conn, completed)
    for day in completed:
        for number in range(15):
            add_observation(conn, day, "FBRI-100", "75", number)
        add_observation(
            conn, day, "FBRI-100", "75", 100, delay=-900,
            is_origin=True)
    conn.commit()

    payload = integration.build_payload(conn, completed[-1])

    assert payload["headline"]["readings"] == 30
    assert payload["headline"]["early"] == 0
    assert payload["profiles"][0]["readings"] == 30
    assert payload["measurement_method"]["version"] == 2


def test_vehicle_profile_includes_only_posts_with_exact_operator_identity(tmp_path):
    conn = database()
    completed = ["20260714", "20260715"]
    add_completed(conn, completed)
    for day in completed:
        for number in range(15):
            add_observation(conn, day, "FBRI-100", "75", number)
    conn.commit()

    bot_db = tmp_path / "app_data.db"
    bot = sqlite3.connect(bot_db)
    bot.execute(
        """CREATE TABLE engagement_analytics (
               operator_ref TEXT, vehicle_ref TEXT, post_uri TEXT,
               post_content TEXT, post_type TEXT, timestamp TEXT, line TEXT
           )""")
    bot.executemany("INSERT INTO engagement_analytics VALUES (?,?,?,?,?,?,?)", [
        ("FBRI", "FBRI-100", "at://did:plc:test/app.bsky.feed.post/newest",
         "Exact published text", "delay", "2026-07-15T12:00:00Z", "75"),
        ("OTHER", "FBRI-100", "at://did:plc:test/app.bsky.feed.post/wrong",
         "Wrong operator", "delay", "2026-07-15T11:00:00Z", "75"),
    ])
    bot.commit()
    bot.close()

    profile = integration.build_payload(
        conn, completed[-1], bot_db=bot_db)["profiles"][0]
    assert profile["bot_mentions"] == [{
        "post_url": "https://bsky.app/profile/bristolbusbot.live/post/newest",
        "text": "Exact published text",
        "posted_at": "2026-07-15T12:00:00Z",
        "route": "75",
        "post_type": "delay",
    }]


def test_rare_detector_fails_closed_without_56_prior_completed_days():
    conn = database()
    completed = dates_ending(date(2026, 10, 18), 56)
    add_completed(conn, completed)
    conn.commit()

    payload = integration.build_payload(conn, completed[-1])

    assert payload["rare_workings"]["status"] == "insufficient_baseline"
    assert payload["rare_workings"]["baseline_days"] == 55
    assert payload["rare_workings"]["events"] == []


def test_rare_detector_retains_evidence_and_applies_cooldown():
    conn = database()
    completed = dates_ending(date(2026, 10, 18), 57)
    add_completed(conn, completed)
    prior, candidate = completed[:-1], completed[-1]

    # Vehicle V1 is established on another route for 20 service days.
    for day_index, day in enumerate(prior[:20]):
        for point in range(2):
            add_observation(conn, day, "FBRI-V1", "75", day_index * 10 + point)
    # Route X is established for this operator, but normally uses other buses.
    for day_index, day in enumerate(prior[:10]):
        add_observation(conn, day, f"FBRI-OTHER-{day_index}", "X", 1000 + day_index)
    # The target pair occurred only once, well outside the most recent 14 days.
    add_observation(conn, prior[0], "FBRI-V1", "X", 2000)
    # Three separate timing points corroborate today's rare allocation.
    for point in range(3):
        add_observation(conn, candidate, "FBRI-V1", "X", 3000 + point,
                        stop=f"X-{point}")
    conn.commit()

    payload = integration.build_payload(
        conn, candidate,
        now=datetime(2026, 10, 19, tzinfo=timezone.utc),
    )

    rare = payload["rare_workings"]
    assert rare["status"] == "ready"
    assert rare["baseline_days"] == 56
    assert len(rare["events"]) == 1
    event = rare["events"][0]
    assert event["route"] == "X"
    assert event["evidence"]["vehicle_days"] == 20
    assert event["evidence"]["route_days"] == 10
    assert event["evidence"]["pair_days"] == 1
    assert event["evidence"]["recent_pair_days"] == 0
    assert event["evidence"]["candidate_points"] == 3
    stored = conn.execute(
        "SELECT queued, evidence_json FROM rare_working_evidence"
    ).fetchone()
    assert stored[0] == 1
    assert json.loads(stored[1])["cooldown_passed"] is True

    # A rerun is idempotent: it exposes the same one materialised event and
    # does not create another evidence row.
    second = integration.build_payload(conn, candidate)
    assert [item["event_id"] for item in second["rare_workings"]["events"]] == [
        event["event_id"]
    ]
    assert conn.execute("SELECT COUNT(*) FROM rare_working_evidence").fetchone()[0] == 1


def test_promote_sets_publish_time_only_after_input_is_valid(tmp_path):
    pending = tmp_path / "pending.json"
    published = tmp_path / "published.json"
    pending.write_text(json.dumps({"schema": 1, "published_at": None}),
                       encoding="utf-8")

    assert audit_promote.main([
        "--input", str(pending), "--output", str(published)
    ]) == 0
    result = json.loads(published.read_text(encoding="utf-8"))
    assert datetime.fromisoformat(result["published_at"]).tzinfo is not None


def test_each_bus_is_compared_with_other_buses_at_the_same_route_day_and_hour():
    conn = database()
    conn.row_factory = sqlite3.Row
    days = ["20261020", "20261021"]
    for day in days:
        for n in range(20):
            # Bus A runs the 8am journeys: half late. Other buses at 8am on
            # the same route are mostly late too; at noon everyone is on time.
            add_observation(conn, day, "A", "43", n, hour=8, delay=600 if n % 2 else 0)
            add_observation(conn, day, "B", "43", 100 + n, hour=8, delay=600 if n % 4 else 0)
            add_observation(conn, day, "C", "43", 200 + n, hour=12, delay=0)
    by_vehicle, by_route, hours = integration._fair_comparison(conn.cursor(), days)
    expected, compared = by_vehicle[("FBRI", "A")]
    # A is compared with B only (same route, day and hour), never with C.
    assert compared == 40 and round(100 * expected / compared) == 25
    assert ("FBRI", "C") not in by_vehicle  # nobody else ran at noon
    assert by_route[("FBRI", "A", "43")][1] == 40
    assert hours[("FBRI", "A")][8] == [20, 0, 20]
    assert integration._comparison(by_vehicle[("FBRI", "A")]) == {
        "others_on_time_pct": 25.0, "compared_readings": 40}
    assert integration._comparison([5.0, 10]) is None  # too few readings


def test_bus_profiles_use_the_town_labels_for_shared_route_numbers(monkeypatch):
    """A bus on Bath's 4 is listed under "4 Bath", like the rest of the audit."""
    conn = database()
    completed = ["20260714", "20260715"]
    add_completed(conn, completed)
    for day in completed:
        for number in range(15):
            add_observation(conn, day, "FBRI-BATH", "4", number, stop=f"bth{number}")
            add_observation(conn, day, "FBRI-BRIS", "4", number, stop=f"bst{number}")
    conn.commit()

    class Split:
        def route(self, operator, route, trip_id=None, stop_code=None):
            if route != "4":
                return route
            return "4 Bath" if str(stop_code).startswith("bth") else "4 Bristol"

    monkeypatch.setattr(integration.route_split, "for_connection", lambda conn, *a: Split())
    payload = integration.build_payload(conn, completed[-1])
    routes = {p["vehicle_ref"]: [r["route"] for r in p["routes"]] for p in payload["profiles"]}
    assert routes == {"FBRI-BATH": ["4 Bath"], "FBRI-BRIS": ["4 Bristol"]}


def test_one_scan_gives_the_same_working_days_as_four():
    """#112: the rare-workings counts come from one scan, not four."""
    conn = database()
    conn.row_factory = sqlite3.Row
    days = dates_ending(date(2026, 11, 13), 20)
    for index, day in enumerate(days):
        add_observation(conn, day, "FBRI-1", "75", 1)
        add_observation(conn, day, "FBRI-1", "75", 2)
        if index % 3 == 0:
            add_observation(conn, day, "FBRI-1", "76", 3)
            add_observation(conn, day, "FBRI-2", "76", 4)
    cur = conn.cursor()
    recent = days[-14:]
    expected = (
        integration._group_days(cur, days, "operator,vehicle_ref", "operator,vehicle_ref"),
        integration._group_days(cur, days, "operator,route", "operator,route"),
        integration._group_days(cur, days, "operator,vehicle_ref,route", "operator,vehicle_ref,route"),
        integration._group_days(cur, recent, "operator,vehicle_ref,route", "operator,vehicle_ref,route"),
    )
    assert integration._working_days(cur, days, recent) == expected
    assert expected[2][("FBRI", "FBRI-1", "76")] == 7
    assert integration._working_days(cur, [], []) == ({}, {}, {}, {})


def _visitor_case(*, usual_days=20, shared=0, moved=1, pair_once=False):
    """V1 usually works 75; route X has its own regular buses."""
    conn = database()
    completed = dates_ending(date(2026, 10, 18), 57)
    add_completed(conn, completed)
    prior, candidate = completed[:-1], completed[-1]
    for day_index, day in enumerate(prior[:20]):          # 20 days in service
        route = "75" if day_index < usual_days else f"Y{day_index}"
        add_observation(conn, day, "FBRI-V1", route, day_index * 10)
    for bus in range(10):
        for day_index, day in enumerate(prior[:10]):
            add_observation(conn, day, f"FBRI-X{bus}", "X", 1000 + bus * 10 + day_index)
    for bus in range(shared):                # X regulars that also work 75
        for day_index, day in enumerate(prior[:4]):
            add_observation(conn, day, f"FBRI-X{bus}", "75", 3000 + bus * 10 + day_index)
    if pair_once:
        add_observation(conn, prior[0], "FBRI-V1", "X", 4000)
    for bus in range(1, moved):              # other 75 regulars out on X today
        name = f"FBRI-M{bus}"
        for day_index, day in enumerate(prior[:20]):
            add_observation(conn, day, name, "75", 5000 + bus * 100 + day_index)
        for point in range(3):
            add_observation(conn, candidate, name, "X", 6000 + bus * 10 + point, stop=f"X-{point}")
    for point in range(3):
        add_observation(conn, candidate, "FBRI-V1", "X", 7000 + point, stop=f"X-{point}")
    conn.commit()
    payload = integration.build_payload(conn, candidate, now=datetime(2026, 10, 19, tzinfo=timezone.utc))
    return {e["vehicle_ref"]: e["evidence"] for e in payload["rare_workings"]["events"]}


def test_visitor_is_a_bus_far_from_its_usual_route():
    """#67: usual route 75 (20 days), route X shares none of its regulars."""
    evidence = _visitor_case()["FBRI-V1"]
    assert evidence["usual_route"] == "75" and evidence["usual_route_days"] == 20
    assert evidence["shared_regulars_pct"] == 0.0
    assert evidence["visitor"] is True


def test_visitor_needs_routes_that_share_no_pool_a_real_usual_route_and_no_group_move():
    assert _visitor_case(shared=1)["FBRI-V1"]["visitor"] is False          # 10% shared
    assert _visitor_case(usual_days=14)["FBRI-V1"]["visitor"] is False     # a floater
    assert _visitor_case(pair_once=True)["FBRI-V1"]["visitor"] is False    # worked X before
    moved = _visitor_case(moved=3)
    assert moved["FBRI-V1"]["moved_together"] == 3
    assert moved["FBRI-V1"]["visitor"] is False                            # reallocation


def _add_summary_day(conn: sqlite3.Connection, service_date: str,
                     readings: int, *, mismatch: bool = False) -> None:
    conn.execute(
        "INSERT INTO daily_overall_summary VALUES (?,?,?,?,?,?,?,?)",
        (service_date, "FBRI", readings, readings, readings, 0, 0, 0),
    )
    all_readings = readings + 1 if mismatch else readings
    conn.execute(
        "INSERT INTO daily_overall_summary VALUES (?,?,?,?,?,?,?,?)",
        (service_date, "ALL", all_readings, all_readings, readings,
         0, 1 if mismatch else 0, 0),
    )


def _consistency_database() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute(
        """CREATE TABLE daily_overall_summary (
               service_date TEXT NOT NULL,
               operator TEXT NOT NULL,
               readings_in_gate INTEGER,
               readings_total INTEGER,
               on_time INTEGER,
               early INTEGER,
               late INTEGER,
               excluded_distance INTEGER
           )"""
    )
    conn.execute(
        """CREATE TABLE timepoint_observations (
               service_date TEXT NOT NULL,
               operator TEXT NOT NULL,
               route TEXT,
               trip_id TEXT NOT NULL,
               stop_sequence INTEGER NOT NULL,
               stop_code TEXT,
               observed_delay_s INTEGER,
               gps_distance_m INTEGER,
               vehicle_ref TEXT,
               is_origin INTEGER NOT NULL DEFAULT 0,
               scheduled_local TEXT
           )"""
    )
    return conn


def test_excluded_days_never_leak_into_vehicle_profiles():
    conn = _consistency_database()
    for day in ("20260714", "20260716"):
        _add_summary_day(conn, day, 15)
        for number in range(15):
            add_observation(conn, day, "FBRI-100", "75", number)
    for excluded_day in ("20260715", "20260717"):
        _add_summary_day(conn, excluded_day, 15, mismatch=True)
        for number in range(15):
            add_observation(conn, excluded_day, "FBRI-100", "75", number)
    for number in range(15):
        add_observation(conn, "20260714", "FBRI-EXCLUDED", "76", 100 + number)
        add_observation(conn, "20260715", "FBRI-EXCLUDED", "76", 100 + number)
    conn.commit()

    payload = integration.build_payload(
        conn, "20260717",
        now=datetime(2026, 7, 18, tzinfo=timezone.utc),
    )

    assert payload["headline"]["through_date"] == "20260716"
    assert [p["vehicle_ref"] for p in payload["profiles"]] == ["FBRI-100"]
    profile = payload["profiles"][0]
    assert profile["observed_days"] == 2
    assert profile["readings"] == 30
    assert profile["through_date"] == "20260716"
    assert [day["service_date"] for day in profile["routes"][0]["days"]] == [
        "20260716", "20260714",
    ]


def test_excluded_days_never_enter_rare_workings_baseline_or_candidates():
    # Manual cutover exclusion (20260701) cannot fill the 56-day baseline.
    conn = _consistency_database()
    prior_valid = dates_ending(date(2026, 8, 25), 55)
    candidate = "20260826"
    for day in ["20260701", *prior_valid, candidate]:
        _add_summary_day(conn, day, 10)
    for day_index, day in enumerate(["20260701", *prior_valid[:19]]):
        add_observation(conn, day, "FBRI-V1", "75", day_index)
    for day_index, day in enumerate(prior_valid[:10]):
        add_observation(conn, day, f"FBRI-OTHER-{day_index}", "X", 100 + day_index)
    for point in range(3):
        add_observation(conn, candidate, "FBRI-V1", "X", 300 + point, stop=f"X-{point}")
    conn.commit()

    payload = integration.build_payload(
        conn, candidate,
        now=datetime(2026, 8, 27, tzinfo=timezone.utc),
    )
    assert payload["rare_workings"]["status"] == "insufficient_baseline"
    assert payload["rare_workings"]["baseline_days"] == 55
    assert payload["rare_workings"]["events"] == []
    conn.close()

    # An inconsistent day at the end is excluded and never evaluated as candidate_date.
    conn = _consistency_database()
    prior = dates_ending(date(2026, 8, 25), 56)
    valid_latest = "20260826"
    excluded_day = "20260827"
    for day in [*prior, valid_latest]:
        _add_summary_day(conn, day, 10)
    _add_summary_day(conn, excluded_day, 10, mismatch=True)
    for day_index, day in enumerate(prior[:20]):
        add_observation(conn, day, "FBRI-V1", "75", day_index)
    for day_index, day in enumerate(prior[:10]):
        add_observation(conn, day, f"FBRI-OTHER-{day_index}", "X", 100 + day_index)
    for point in range(3):
        add_observation(conn, excluded_day, "FBRI-V1", "X", 300 + point, stop=f"X-{point}")
    conn.commit()

    payload = integration.build_payload(
        conn, excluded_day,
        now=datetime(2026, 8, 28, tzinfo=timezone.utc),
    )
    assert payload["rare_workings"]["candidate_date"] == valid_latest
    assert payload["rare_workings"]["events"] == []
    assert conn.execute("SELECT COUNT(*) FROM rare_working_evidence").fetchone()[0] == 0
    conn.close()


def _add_expected_trip(conn: sqlite3.Connection, service_date: str,
                       trip_id: str, route: str, route_id: str,
                       first_stop: str, operator: str = "FBRI") -> None:
    conn.execute(
        "INSERT INTO expected_trips VALUES (?,?,?,?,?,?)",
        (service_date, operator, route, trip_id, route_id, first_stop),
    )


def _add_trip_observation(conn: sqlite3.Connection, service_date: str,
                          vehicle: str, route: str, trip_id: str,
                          number: int, stop: str, *, delay: int = 0,
                          hour: int = 8, operator: str = "FBRI") -> None:
    scheduled = (f"{service_date[:4]}-{service_date[4:6]}-{service_date[6:]} "
                 f"{hour:02d}:00:00+01:00")
    conn.execute(
        "INSERT INTO timepoint_observations VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (service_date, operator, route, trip_id, number, stop, delay, 25,
         vehicle, 0, scheduled),
    )


def _split_database() -> sqlite3.Connection:
    conn = database()
    conn.execute(
        """CREATE TABLE expected_trips (
               service_date TEXT NOT NULL,
               operator TEXT NOT NULL,
               route TEXT,
               trip_id TEXT NOT NULL,
               route_id TEXT,
               first_stop_code TEXT
           )"""
    )
    return conn


def test_town_split_routes_keep_fair_comparison_per_town(monkeypatch):
    conn = _split_database()
    days = ["20261020", "20261021"]
    add_completed(conn, days)
    geo = {
        "bath1": {"area": "Bath and North East Somerset", "ward": "Westmoreland"},
        "bris1": {"area": "Bristol", "ward": "Central"},
    }
    for day in days:
        for tag, vehicle, route_id, stop, delay in (
            ("BATH-A", "FBRI-BATH-A", "R-BATH", "bath1", 0),
            ("BATH-B", "FBRI-BATH-B", "R-BATH", "bath1", 0),
            ("BRIS-A", "FBRI-BRIS-A", "R-BRIS", "bris1", 600),
            ("BRIS-B", "FBRI-BRIS-B", "R-BRIS", "bris1", 600),
        ):
            trip_id = f"{day}-{tag}"
            _add_expected_trip(conn, day, trip_id, "4", route_id, stop)
            for number in range(15):
                _add_trip_observation(
                    conn, day, vehicle, "4", trip_id, number, stop,
                    delay=delay, hour=8,
                )
    conn.commit()

    monkeypatch.setattr(integration.route_split, "load_geo_index", lambda: geo)
    integration.route_split._cache.clear()
    payload = integration.build_payload(
        conn, "20261021", now=datetime(2026, 10, 22, tzinfo=timezone.utc),
    )
    by_ref = {p["vehicle_ref"]: p for p in payload["profiles"]}

    bath = by_ref["FBRI-BATH-A"]
    assert bath["routes"][0]["route"] == "4 Bath"
    assert bath["routes"][0]["comparison"] == {
        "others_on_time_pct": 100.0, "compared_readings": 30,
    }
    assert bath["comparison"] == {
        "others_on_time_pct": 100.0, "compared_readings": 30,
    }

    bris = by_ref["FBRI-BRIS-A"]
    assert bris["routes"][0]["route"] == "4 Bristol"
    assert bris["routes"][0]["comparison"] == {
        "others_on_time_pct": 0.0, "compared_readings": 30,
    }
    assert bris["comparison"] == {
        "others_on_time_pct": 0.0, "compared_readings": 30,
    }


def test_town_split_routes_stay_separate_in_rare_workings(monkeypatch):
    conn = _split_database()
    completed = dates_ending(date(2026, 10, 18), 57)
    add_completed(conn, completed)
    prior, candidate = completed[:-1], completed[-1]
    geo = {
        "bath1": {"area": "Bath and North East Somerset", "ward": "Westmoreland"},
        "bris1": {"area": "Bristol", "ward": "Central"},
        "bris2": {"area": "Bristol", "ward": "Clifton"},
        "bris3": {"area": "Bristol", "ward": "Redland"},
    }
    for day in prior[:20]:
        trip_id = f"{day}-BATH-VIS"
        _add_expected_trip(conn, day, trip_id, "4", "R-BATH", "bath1")
        _add_trip_observation(conn, day, "FBRI-BATH-VIS", "4", trip_id, 1, "bath1")
    for day in prior[:10]:
        for bus in range(10):
            bath_trip = f"{day}-BATH-REG-{bus}"
            _add_expected_trip(conn, day, bath_trip, "4", "R-BATH", "bath1")
            _add_trip_observation(
                conn, day, f"FBRI-B-REG-{bus}", "4", bath_trip, 1, "bath1",
            )
            bris_trip = f"{day}-BRIS-REG-{bus}"
            _add_expected_trip(conn, day, bris_trip, "4", "R-BRIS", "bris1")
            _add_trip_observation(
                conn, day, f"FBRI-R-REG-{bus}", "4", bris_trip, 1, "bris1",
            )
    visit_trip = f"{candidate}-BRIS-VIS"
    _add_expected_trip(conn, candidate, visit_trip, "4", "R-BRIS", "bris1")
    for point, stop in enumerate(("bris1", "bris2", "bris3")):
        _add_trip_observation(
            conn, candidate, "FBRI-BATH-VIS", "4", visit_trip, point, stop,
        )
    conn.commit()

    monkeypatch.setattr(integration.route_split, "load_geo_index", lambda: geo)
    integration.route_split._cache.clear()
    payload = integration.build_payload(
        conn, candidate, now=datetime(2026, 10, 19, tzinfo=timezone.utc),
    )

    events = payload["rare_workings"]["events"]
    assert len(events) == 1
    event = events[0]
    assert event["vehicle_ref"] == "FBRI-BATH-VIS"
    assert event["route"] == "4 Bristol"
    assert event["evidence"]["usual_route"] == "4 Bath"
    assert event["evidence"]["usual_route_days"] == 20
    assert event["evidence"]["route_days"] == 10
    assert event["evidence"]["pair_days"] == 0
    assert event["evidence"]["shared_regulars_pct"] == 0.0
    assert event["evidence"]["visitor"] is True
