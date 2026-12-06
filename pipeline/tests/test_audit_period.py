from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

PIPELINE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PIPELINE))

import audit_export  # noqa: E402
import audit_period  # noqa: E402
import audit_rollup  # noqa: E402
from sample_quality import write_day  # noqa: E402

# Monday 19 to Sunday 25 October 2026.
DAYS = [f"202610{d}" for d in range(19, 26)]
WEEKEND = {"20261024", "20261025"}


def database():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        """CREATE TABLE timepoint_observations (
               service_date TEXT NOT NULL, operator TEXT NOT NULL, route TEXT,
               trip_id TEXT NOT NULL, siri_journey_ref TEXT, stop_sequence INTEGER NOT NULL,
               stop_code TEXT, scheduled_local TEXT, observed_delay_s INTEGER,
               on_time INTEGER, gps_distance_m INTEGER, recorded_at TEXT,
               vehicle_ref TEXT, is_origin INTEGER NOT NULL DEFAULT 0, match_tier TEXT)""")
    audit_rollup.init_summary_tables(conn)
    return conn


def add_day(conn, day, route, delays):
    """One journey per delay value, three readings each; daily rows to match."""
    on_time = early = late = 0
    for n, delay in enumerate(delays):
        for seq in (2, 3, 4):
            conn.execute(
                """INSERT INTO timepoint_observations VALUES
                       (?,?,?,?,?,?,?,?,?,?,?,?,?,0,'exact')""",
                (day, "FBRI", route, f"{day}-{route}-{n}", f"J{n}", seq, f"S{seq}",
                 f"{day[:4]}-{day[4:6]}-{day[6:]} 08:0{seq}:00+01:00", delay, 1, 20,
                 f"{day[:4]}-{day[4:6]}-{day[6:]}T07:0{seq}:00+00:00", f"V{n}"))
            band = audit_rollup.delay_band(delay)
            on_time += band == "on_time"; early += band == "early"; late += band == "late"
    readings = 3 * len(delays)
    return {"readings": readings, "on_time": on_time, "early": early, "late": late}


def build(valid=lambda cur, day: True):
    conn = database()
    for day in DAYS:
        totals = {"readings": 0, "on_time": 0, "early": 0, "late": 0}
        routes = {"1": [0, 30, 600, -120, 45]}
        if day not in WEEKEND:
            routes["2"] = [0, 0, 400, 20, 10]
        for route, delays in routes.items():
            counts = add_day(conn, day, route, delays)
            conn.execute(
                """INSERT INTO daily_route_summary (service_date, operator, route,
                       readings_in_gate, on_time, early, late, on_time_pct, mean_delay_s,
                       median_delay_s, readings_total, excluded_distance, expected_trips,
                       observed_trips, coverage_pct)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (day, "FBRI", route, counts["readings"], counts["on_time"], counts["early"],
                 counts["late"], None, 100, None, counts["readings"], 0, 10, 9, 90.0))
            for key in totals:
                totals[key] += counts[key]
        conn.execute(
            """INSERT INTO daily_overall_summary (service_date, operator, readings_in_gate,
                   on_time, early, late, on_time_pct, mean_delay_s, median_delay_s,
                   readings_total, excluded_distance, median_gate_dist_m, expected_trips,
                   observed_trips, coverage_pct)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (day, "FBRI", totals["readings"], totals["on_time"], totals["early"],
             totals["late"], None, 100, None, totals["readings"], 0, None,
             10 * len(routes), 9 * len(routes), 90.0))
        write_day(conn, day, None)
    return conn, audit_period.build_period(conn.cursor(), DAYS, valid)


def test_every_route_that_ran_in_the_window_is_shown_with_pooled_numbers():
    _, period = build()
    assert (period["from"], period["to"], period["days"]) == ("20261019", "20261025", 7)
    routes = {r["route"]: r for r in period["by_operator"]["FBRI"]["routes"]}
    # Route 2 doesn't run at weekends, so the latest day (a Sunday) wouldn't show it.
    assert set(routes) == {"1", "2"}
    assert routes["1"]["readings_in_gate"] == 7 * 15 and routes["2"]["readings_in_gate"] == 5 * 15
    assert routes["2"]["on_time_pct"] == 80.0
    assert routes["2"]["service_days"] == 5


def test_a_weekday_only_route_is_judged_on_the_days_it_ran():
    _, period = build()
    routes = {r["route"]: r for r in period["by_operator"]["FBRI"]["routes"]}
    q = routes["2"]["qualification"]
    assert q["status"] != "unavailable"
    assert "sample_support_unavailable" not in (q.get("reasons") or [])
    assert q["service_days"] == 5


def test_medians_come_from_raw_readings_and_coverage_from_healthy_days_only():
    _, period = build(valid=lambda cur, day: day != "20261025")
    fbri = period["by_operator"]["FBRI"]
    routes = {r["route"]: r for r in fbri["routes"]}
    assert routes["1"]["median_delay_s"] == 30
    assert routes["2"]["median_delay_s"] == 10
    # Route 1 ran 7 days but only 6 had healthy coverage: 6 x 10 timetabled.
    assert (routes["1"]["expected_trips"], routes["1"]["observed_trips"]) == (60, 54)
    assert fbri["overall"]["readings_in_gate"] == 7 * 15 + 5 * 15
    assert period["coverage_days"] == 6


def test_the_page_summary_is_small_and_keeps_the_latest_day():
    conn, _ = build()
    payload = {"area": "WECA", "operators": [{"code": "FBRI", "name": "First"}],
               "days": [{"service_date": d, "by_operator": {"FBRI": {"overall": {"on_time_pct": 50}}}}
                        for d in DAYS]}
    summary = audit_export.build_summary(conn.cursor(), payload, DAYS)
    assert "days" not in summary
    assert summary["latest_day"]["service_date"] == "20261025"
    assert [d["service_date"] for d in summary["days_index"]] == DAYS
    assert summary["period"]["by_operator"]["FBRI"]["routes"]
    assert summary["full_history"] == "audit_data.json"


def test_routes_report_how_many_readings_were_20_minutes_or_more_late():
    conn = database()
    for day in DAYS[:2]:
        counts = add_day(conn, day, "1", [0, 1500, 600])
        conn.execute(
            """INSERT INTO daily_route_summary (service_date, operator, route,
                   readings_in_gate, on_time, early, late, on_time_pct, mean_delay_s,
                   median_delay_s, readings_total, excluded_distance, expected_trips,
                   observed_trips, coverage_pct)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (day, "FBRI", "1", counts["readings"], counts["on_time"], counts["early"],
             counts["late"], None, 100, None, counts["readings"], 0, 10, 9, 90.0))
        # One journey 25 min late (3 readings) and one 10 min late per day.
        conn.execute("INSERT INTO daily_delay_histogram VALUES (?,?,?,?,?)",
                     (day, "FBRI", "1", "late_20plus", 3))
        conn.execute("INSERT INTO daily_delay_histogram VALUES (?,?,?,?,?)",
                     (day, "FBRI", "1", "late_6_10", 3))
    routes, _ = audit_period._routes(conn.cursor(), DAYS[:2], "FBRI", set(DAYS[:2]), {})
    route = next(r for r in routes if r["route"] == "1")
    assert route["late"] == 12
    assert route["very_late"] == 6


def test_each_ward_names_its_busiest_routes_and_how_they_do_there():
    conn = database()
    for day in DAYS[:2]:
        conn.execute("INSERT INTO daily_overall_summary (service_date, operator, readings_in_gate, on_time) VALUES (?,?,?,?)",
                     (day, "FBRI", 100, 50))
        conn.execute("INSERT INTO daily_geo_summary VALUES (?,?,?,?,?,?,?,?,?)",
                     (day, "FBRI", "ward", "Portishead East", 100, 40, 40.0, None, None))
        for route, readings, on_time in (("X4", 60, 20), ("X5", 30, 15), ("A2", 6, 3), ("X3", 4, 2)):
            conn.execute(
                "INSERT INTO daily_geo_route_summary VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (day, "FBRI", "FBRI", "ward", "Portishead East", route, readings, on_time,
                 0, 0, None, None, None))
    geography = audit_period._geography(conn.cursor(), DAYS[:2], "FBRI")
    ward = geography["ward"][0]
    assert [r["route"] for r in ward["routes"]] == ["X4", "X5", "A2"]
    assert ward["routes"][0] == {"route": "X4", "readings_in_gate": 120, "on_time_pct": 33.3}
    assert sum(r["readings_in_gate"] for r in ward["routes"]) <= ward["readings_in_gate"]


def test_network_ward_routes_use_the_network_route_labels():
    conn = database()
    conn.execute("INSERT INTO daily_geo_summary VALUES (?,?,?,?,?,?,?,?,?)",
                 (DAYS[0], "ALL", "ward", "Central", 50, 25, 50.0, None, None))
    for source in ("FBRI", "SSWL"):
        conn.execute(
            "INSERT INTO daily_geo_route_summary VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (DAYS[0], "ALL", source, "ward", "Central", "13", 20, 10, 0, 0, None, None, None))
    routes = audit_period._geography(conn.cursor(), DAYS[:1], "ALL")["ward"][0]["routes"]
    assert {r["route"] for r in routes} == {"13", audit_period.public_route("SSWL", "13", True)}


def test_headline_reports_very_late_for_the_operator_in_both_views():
    """#123: the overall row carries very_late from the route-NULL histogram."""
    conn, _period = build()
    for day in DAYS:
        conn.execute("INSERT INTO daily_delay_histogram VALUES (?,?,NULL,?,?)",
                     (day, "FBRI", "late_20plus", 2))
        conn.execute("INSERT INTO daily_delay_histogram VALUES (?,?,NULL,?,?)",
                     (day, "FBRI", "on_time", 9))
    period = audit_period.build_period(conn.cursor(), DAYS, lambda cur, day: True)
    overall = period["by_operator"]["FBRI"]["overall"]
    assert overall["very_late"] == 2 * len(DAYS)
    assert overall["very_late"] <= overall["late"]
    assert overall["early"] + overall["on_time"] + overall["late"] == overall["readings_in_gate"]
    day = audit_export.build_operator(conn.cursor(), DAYS[0], "FBRI")
    assert day["overall"]["very_late"] == 2


def test_very_late_is_none_without_a_histogram():
    from audit_publication import very_late_readings
    conn = database()
    assert very_late_readings(conn, DAYS, "FBRI") is None
    assert very_late_readings(conn, [], "FBRI") is None


def test_six_bands_are_exported_per_route_operator_and_day():
    """#124: all six bands, in the lazily loaded per-operator file."""
    conn, _period = build()
    for day in DAYS:
        for route, bucket, n in ((None, "early_5plus", 1), (None, "on_time", 8),
                                 (None, "late_10_20", 2), ("1", "late_20plus", 3)):
            conn.execute("INSERT INTO daily_delay_histogram VALUES (?,?,?,?,?)",
                         (day, "FBRI", route, bucket, n))
    bands = audit_export.build_bands(conn.cursor(), DAYS, "FBRI")
    assert bands["order"] == list(audit_export.DELAY_BANDS)
    assert bands["window"] == [7, 0, 56, 0, 14, 0]
    assert bands["days"][DAYS[0]] == [1, 0, 8, 0, 2, 0]
    assert bands["routes"]["1"] == [0, 0, 0, 0, 0, 21]
    assert audit_export.build_bands(database().cursor(), DAYS, "FBRI") is None


def test_a_day_whose_bands_do_not_add_up_is_not_published():
    from audit_publication import day_consistency_reasons
    conn, _period = build()
    day = DAYS[0]
    readings, on_time = conn.execute(
        "SELECT readings_in_gate, on_time FROM daily_overall_summary WHERE service_date = ?",
        (day,)).fetchone()
    conn.execute("INSERT INTO daily_overall_summary (service_date, operator, readings_in_gate, "
                 "on_time) VALUES (?, 'ALL', ?, ?)", (day, readings, on_time))
    conn.execute("INSERT INTO daily_delay_histogram VALUES (?, 'FBRI', NULL, 'on_time', ?)",
                 (day, on_time))
    conn.execute("INSERT INTO daily_delay_histogram VALUES (?, 'FBRI', NULL, 'late_6_10', ?)",
                 (day, readings - on_time))
    band_reasons = {"delay_bands_do_not_add_up_to_readings", "on_time_band_does_not_equal_on_time"}
    assert band_reasons.isdisjoint(day_consistency_reasons(conn, day, ["FBRI"]))
    conn.execute("UPDATE daily_delay_histogram SET n = n + 1 WHERE bucket = 'late_6_10'")
    assert "delay_bands_do_not_add_up_to_readings" in day_consistency_reasons(conn, day, ["FBRI"])


def test_period_fleet_aggregates_route_pairs_handles_strings_and_caps_at_eight():
    import json

    conn = database()
    rows = [
        (DAYS[0], "FBRI", "StreetDeck", 0, "diesel", 5, 14, 10, 71.4, 20, 15,
         json.dumps([["75", 10], ["1", 4]])),
        (DAYS[1], "FBRI", "StreetDeck", 0, "diesel", 6, 13, 10, 76.9, 10, 10,
         json.dumps([["75", 5], ["2", 8]])),
        (DAYS[0], "FBRI", "LegacyStrings", 0, "diesel", 2, 3, 3, 100.0, 0, 0,
         json.dumps(["75", "1", "75"])),
        (DAYS[0], "FBRI", "ManyRoutes", 1, "electric", 4, 55, 50, 90.9, 0, 0,
         json.dumps([[f"R{i}", i + 1] for i in range(10)])),
        (DAYS[0], "FBRI", "BrokenJson", 0, "diesel", 1, 2, 2, 100.0, 0, 0,
         "{not-json"),
    ]
    conn.executemany(
        "INSERT INTO daily_fleet_summary VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        rows,
    )
    for day in DAYS[:2]:
        conn.execute(
            "INSERT INTO daily_overall_summary (service_date, operator, readings_in_gate, on_time) "
            "VALUES (?,?,?,?)",
            (day, "FBRI", 20, 15),
        )
        write_day(conn, day, None)

    fleet = {item["model"]: item for item in audit_period._fleet(conn.cursor(), DAYS[:2], "FBRI")}
    assert fleet["StreetDeck"]["routes"] == [["75", 15], ["2", 8], ["1", 4]]
    assert fleet["LegacyStrings"]["routes"] == [["75", 2], ["1", 1]]
    assert fleet["ManyRoutes"]["routes"] == [[f"R{i}", i + 1] for i in range(9, 1, -1)]
    assert len(fleet["ManyRoutes"]["routes"]) == 8
    assert fleet["BrokenJson"]["routes"] == []

    period = audit_period.build_period(conn.cursor(), DAYS[:2], lambda cur, day: True)
    period_fleet = {item["model"]: item for item in period["by_operator"]["FBRI"]["fleet"]}
    assert period_fleet["StreetDeck"]["routes"] == [["75", 15], ["2", 8], ["1", 4]]
