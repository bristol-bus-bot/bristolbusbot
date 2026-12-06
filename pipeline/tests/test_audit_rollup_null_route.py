"""Regression test: NULL-route rows must not overwrite/duplicate route=NULL network sentinels."""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

PIPELINE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PIPELINE))

import audit_export  # noqa: E402
import audit_publication  # noqa: E402
import audit_rollup  # noqa: E402


DAY = "20261020"


def _make_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.executescript("""
        CREATE TABLE timepoint_observations (
            service_date TEXT, operator TEXT, route TEXT, trip_id TEXT,
            siri_journey_ref TEXT, stop_sequence INTEGER, stop_code TEXT,
            scheduled_local TEXT, observed_delay_s INTEGER, on_time INTEGER,
            gps_distance_m INTEGER, recorded_at TEXT, vehicle_ref TEXT,
            is_origin INTEGER NOT NULL DEFAULT 0,
            is_final INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE expected_trips (
            service_date TEXT, operator TEXT, route TEXT, trip_id TEXT,
            direction INTEGER, first_departure TEXT
        );
    """)
    audit_rollup.init_summary_tables(conn)

    # Normal route "75": two am_peak readings (one intermediate on-time, one final late).
    # NULL route trip: one am_peak reading (final early -> counted as on_time).
    rows = [
        ("75", "t1", 2, 30, 0),
        ("75", "t1", 9, 420, 1),
        (None, "t-null", 5, -120, 1),
    ]
    for idx, (route, trip, seq, delay, is_final) in enumerate(rows):
        conn.execute(
            "INSERT INTO expected_trips VALUES (?,?,?,?,?,?)",
            (DAY, "FBRI", route, trip, 0, f"08:{idx:02d}:00"),
        )
        conn.execute(
            "INSERT INTO timepoint_observations "
            "(service_date, operator, route, trip_id, siri_journey_ref, stop_sequence, "
            "stop_code, scheduled_local, observed_delay_s, on_time, gps_distance_m, "
            "recorded_at, vehicle_ref, is_origin, is_final) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                DAY, "FBRI", route, trip, f"J-{trip}", seq, f"S{seq}",
                f"2026-10-20T08:{idx:02d}:00+01:00", delay, int(-60 <= delay <= 359),
                20, f"2026-10-20T07:{idx:02d}:30+00:00", "FBRI-1", 0, is_final,
            ),
        )
    return conn


def test_null_route_observations_do_not_duplicate_network_sentinel_rows():
    conn = _make_db()

    audit_rollup.rollup(conn, DAY, ["FBRI"], "FBRI")
    audit_rollup.rollup(conn, DAY, ["FBRI", "SCGL"], "ALL")

    for op in ("FBRI", "ALL"):
        hist_total = conn.execute(
            "SELECT SUM(n) FROM daily_delay_histogram "
            "WHERE service_date = ? AND operator = ? AND route IS NULL",
            (DAY, op),
        ).fetchone()[0]
        assert hist_total == 3

        peak_rows = conn.execute(
            "SELECT readings_in_gate FROM daily_peak_summary "
            "WHERE service_date = ? AND operator = ? AND route IS NULL AND peak_band = 'am_peak'",
            (DAY, op),
        ).fetchall()
        assert peak_rows == [(3,)]

        final_rows = conn.execute(
            "SELECT final_readings, final_early_on_time FROM daily_final_stop_summary "
            "WHERE service_date = ? AND operator = ? AND route IS NULL",
            (DAY, op),
        ).fetchall()
        assert final_rows == [(2, 1)]

    assert audit_publication.day_consistency_reasons(conn, DAY, ["FBRI"]) == []
    bands = audit_export.build_bands(conn.cursor(), [DAY], "FBRI")
    assert bands is not None
    assert sum(bands["window"]) == 3
