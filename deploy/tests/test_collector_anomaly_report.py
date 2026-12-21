from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

from deploy import collector_anomaly_report as report


NOW = datetime(2026, 8, 11, 12, tzinfo=timezone.utc)


def databases(tmp_path):
    audit_path = tmp_path / "audit.db"
    timetable_path = tmp_path / "timetable.db"
    audit = sqlite3.connect(audit_path)
    audit.executescript("""
        CREATE TABLE timepoint_observations (
            service_date TEXT, operator TEXT, route TEXT, trip_id TEXT,
            stop_sequence INTEGER, stop_code TEXT, scheduled_local TEXT,
            observed_delay_s INTEGER, gps_distance_m INTEGER,
            recorded_at TEXT, vehicle_ref TEXT, is_origin INTEGER
        );
        CREATE TABLE poll_log (
            poll_at TEXT, ok INTEGER, vehicles_total INTEGER,
            candidates INTEGER, matched INTEGER, obs_written INTEGER,
            dropped_insane INTEGER, stale INTEGER
        );
    """)
    timetable = sqlite3.connect(timetable_path)
    timetable.execute(
        "CREATE TABLE stops (stop_code TEXT, stop_lat REAL, stop_lon REAL)")
    timetable.executemany("INSERT INTO stops VALUES (?,?,?)", [
        ("A", 51.4545, -2.5879),
        ("B", 51.5545, -2.5879),
        ("C", 51.4545, -2.3879),
    ])
    timetable.commit()
    timetable.close()
    return audit_path, timetable_path, audit


def add_observation(connection, *, minutes, trip, sequence, stop,
                    delay=0, distance=20, vehicle="vehicle-1", route="1"):
    recorded = NOW - timedelta(minutes=minutes)
    connection.execute(
        "INSERT INTO timepoint_observations VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        ("20260811", "FBRI", route, trip, sequence, stop, "12:00:00",
         delay, distance, recorded.isoformat(), vehicle, int(sequence == 0)))


def test_known_68_minute_delay_and_wrong_direction_are_detected(tmp_path):
    audit_path, timetable_path, audit = databases(tmp_path)
    add_observation(audit, minutes=20, trip="trip-1", sequence=8, stop="A",
                    delay=68 * 60)
    add_observation(audit, minutes=10, trip="trip-1", sequence=3, stop="B")
    audit.commit()
    audit.close()

    result = report.generate_report(audit_path, timetable_path, now=NOW)

    assert result["detectors"]["extreme_delays"]["count"] == 1
    assert result["detectors"]["extreme_delays"]["evidence"][0][
        "observed_delay_s"] == 68 * 60
    assert result["detectors"]["backwards_stop_progress"]["count"] == 1


def test_impossible_speed_overlap_and_poll_changes_are_reported(tmp_path):
    audit_path, timetable_path, audit = databases(tmp_path)
    add_observation(audit, minutes=15, trip="trip-a", sequence=1, stop="A")
    add_observation(audit, minutes=14, trip="trip-b", sequence=1, stop="C")
    add_observation(audit, minutes=13, trip="trip-a", sequence=2, stop="B")
    add_observation(audit, minutes=12, trip="trip-b", sequence=2, stop="B")
    audit.executemany("INSERT INTO poll_log VALUES (?,?,?,?,?,?,?,?)", [
        ((NOW - timedelta(hours=30)).isoformat(), 1, 10, 8, 4, 4, 1, 3),
        ((NOW - timedelta(hours=2)).isoformat(), 1, 10, 10, 8, 8, 0, 1),
    ])
    audit.commit()
    audit.close()

    result = report.generate_report(audit_path, timetable_path, now=NOW)

    assert result["detectors"]["timetable_stop_transition_speeds"]["count"] >= 1
    assert result["detectors"]["overlapping_vehicle_trips"]["count"] == 1
    metrics = result["poll_metrics"]
    assert metrics["older_half"]["match_rate"] == 0.5
    assert metrics["recent_half"]["match_rate"] == 0.8
    assert metrics["recent_minus_older"]["match_rate"] == 0.3


def test_evidence_is_bounded_but_full_count_is_retained(tmp_path):
    audit_path, timetable_path, audit = databases(tmp_path)
    for index in range(report.EVIDENCE_LIMIT + 7):
        add_observation(
            audit, minutes=index + 1, trip=f"trip-{index}", sequence=1,
            stop="A", delay=61 * 60, vehicle=f"vehicle-{index}")
    audit.commit()
    audit.close()

    result = report.generate_report(audit_path, timetable_path, now=NOW)
    extreme = result["detectors"]["extreme_delays"]

    assert extreme["count"] == report.EVIDENCE_LIMIT + 7
    assert len(extreme["evidence"]) == report.EVIDENCE_LIMIT
    assert extreme["evidence_truncated"] is True
    assert extreme["evidence_selection"] == "evenly_spaced_across_time"
    assert extreme["breakdowns"]["operator"] == {"FBRI": 107}
    evidence_times = [item["recorded_at"] for item in extreme["evidence"]]
    assert min(evidence_times) < max(evidence_times)


def test_zero_length_trip_overlap_is_not_an_incident(tmp_path):
    audit_path, timetable_path, audit = databases(tmp_path)
    add_observation(audit, minutes=15, trip="trip-a", sequence=1, stop="A")
    add_observation(audit, minutes=15, trip="trip-b", sequence=1, stop="A")
    audit.commit()
    audit.close()

    result = report.generate_report(audit_path, timetable_path, now=NOW)

    assert result["detectors"]["overlapping_vehicle_trips"]["count"] == 0


def test_origin_layover_is_informational_not_an_extreme_delay(tmp_path):
    audit_path, timetable_path, audit = databases(tmp_path)
    add_observation(
        audit, minutes=10, trip="trip-origin", sequence=0, stop="A",
        delay=-900)
    audit.commit()
    audit.close()

    result = report.generate_report(audit_path, timetable_path, now=NOW)

    assert result["detectors"]["extreme_delays"]["count"] == 0
    origin = result["detectors"]["excluded_origin_timing_points"]
    assert origin["count"] == 1
    assert origin["evidence"][0]["observed_delay_s"] == -900


def test_previous_week_period_is_reported_separately(tmp_path):
    audit_path, timetable_path, audit = databases(tmp_path)
    audit.executemany("INSERT INTO poll_log VALUES (?,?,?,?,?,?,?,?)", [
        ((NOW - timedelta(days=7, hours=2)).isoformat(), 1, 10, 10, 5, 5, 0, 4),
        ((NOW - timedelta(hours=2)).isoformat(), 1, 10, 10, 8, 8, 2, 1),
    ])
    audit.commit()
    audit.close()

    result = report.generate_report(audit_path, timetable_path, now=NOW)

    metrics = result["poll_metrics"]
    assert metrics["same_period_previous_week"]["match_rate"] == 0.5
    assert metrics["recent_half"]["match_rate"] == 0.8
    assert metrics["recent_minus_same_period_previous_week"]["stale"] == -3


def test_queries_use_indexed_range_scans_and_handle_post_midnight_london_dates(
        tmp_path, monkeypatch):
    from collector.audit_db import SCHEMA

    audit_path = tmp_path / "audit.db"
    timetable_path = tmp_path / "timetable.db"
    audit = sqlite3.connect(audit_path)
    audit.executescript(SCHEMA)

    # Window: 2026-08-09 00:30 UTC (01:30 BST) .. 2026-08-11 00:30 UTC (01:30 BST).
    # A post-midnight trip on service_date 20260808 at 2026-08-09 01:45 BST
    # (00:45 UTC) falls inside the window and must be retained by the 2-day
    # service_date margin, while stale 20260701 data must be ignored.
    window_end = datetime(2026, 8, 11, 0, 30, tzinfo=timezone.utc)
    audit.executemany(
        """INSERT INTO timepoint_observations
               (service_date, operator, route, trip_id, stop_sequence,
                stop_code, scheduled_local, observed_delay_s, gps_distance_m,
                recorded_at, vehicle_ref, is_origin)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        [
            ("20260701", "FBRI", "1", "stale-trip", 1, "A", "12:00:00",
             70 * 60, 20, "2026-07-01T12:00:00+00:00", "vehicle-stale", 0),
            ("20260808", "FBRI", "1", "post-midnight-trip", 1, "A", "25:45:00",
             65 * 60, 20, "2026-08-09T01:45:00+01:00", "vehicle-night", 0),
        ],
    )
    audit.executemany(
        """INSERT INTO poll_log
               (poll_at, ok, vehicles_total, candidates, matched,
                obs_written, dropped_insane, stale)
           VALUES (?,?,?,?,?,?,?,?)""",
        [
            ("2026-07-01T12:00:00+00:00", 1, 10, 10, 1, 1, 0, 0),
            ("2026-08-03T12:00:00Z", 1, 10, 10, 5, 5, 0, 2),
            ("2026-08-10T13:00:00+01:00", 1, 10, 10, 8, 8, 0, 1),
        ],
    )
    audit.commit()
    audit.close()

    timetable = sqlite3.connect(timetable_path)
    timetable.execute(
        "CREATE TABLE stops (stop_code TEXT, stop_lat REAL, stop_lon REAL)")
    timetable.execute("INSERT INTO stops VALUES ('A', 51.4545, -2.5879)")
    timetable.commit()
    timetable.close()

    traced_sql: list[str] = []
    real_open = report.open_read_only

    def tracing_open(path):
        connection = real_open(path)
        if path == audit_path:
            connection.set_trace_callback(traced_sql.append)
        return connection

    monkeypatch.setattr(report, "open_read_only", tracing_open)

    result = report.generate_report(audit_path, timetable_path, now=window_end)

    assert result["coverage"]["observations"] == 1
    assert result["coverage"]["polls"] == 1
    assert result["detectors"]["extreme_delays"]["count"] == 1
    assert result["detectors"]["extreme_delays"]["evidence"][0][
        "service_date"] == "20260808"
    assert result["poll_metrics"]["same_period_previous_week"]["match_rate"] == 0.5
    assert result["poll_metrics"]["full_window"]["match_rate"] == 0.8

    obs_sql = next(
        sql for sql in traced_sql if "FROM timepoint_observations" in sql)
    poll_sql = next(sql for sql in traced_sql if "FROM poll_log" in sql)
    with real_open(audit_path) as check:
        obs_plan = [row[3] for row in check.execute(
            f"EXPLAIN QUERY PLAN {obs_sql}")]
        poll_plan = [row[3] for row in check.execute(
            f"EXPLAIN QUERY PLAN {poll_sql}")]

    assert any("SEARCH timepoint_observations" in step for step in obs_plan), obs_plan
    assert not any("SCAN timepoint_observations" in step for step in obs_plan), obs_plan
    assert any("SEARCH poll_log" in step for step in poll_plan), poll_plan
    assert not any("SCAN poll_log" in step for step in poll_plan), poll_plan



def test_early_final_arrivals_are_diagnostic_only(tmp_path):
    audit_path, timetable_path, audit = databases(tmp_path)
    for i, delay in enumerate((-600, 3600, -601, -602)):
        add_observation(audit, minutes=10+i, trip=str(i), sequence=1,
                        stop="A", delay=delay, vehicle=str(i))
    audit.execute("ALTER TABLE timepoint_observations ADD COLUMN is_final INTEGER")
    audit.execute("UPDATE timepoint_observations SET is_final=1 WHERE trip_id IN ('0','1')")
    audit.execute("UPDATE timepoint_observations SET is_final=0 WHERE trip_id='2'")
    audit.commit()
    audit.close()
    result = report.generate_report(audit_path, timetable_path, now=NOW)
    detectors = result["detectors"]
    assert detectors["excluded_early_finals"]["count"] == 1
    assert {item["trip_id"] for item in detectors["extreme_delays"]["evidence"]} == {"1", "2", "3"}
