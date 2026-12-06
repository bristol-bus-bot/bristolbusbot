from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

PIPELINE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PIPELINE))

import audit_rollup  # noqa: E402
from audit_operators import NETWORK_LABEL  # noqa: E402
from snapshot_quality import init_schema as init_snapshot_quality  # noqa: E402
from snapshot_quality import record_quality  # noqa: E402


def _make_db(path: Path | str = ":memory:") -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE timepoint_observations (
            service_date     TEXT NOT NULL,
            operator         TEXT NOT NULL,
            route            TEXT,
            trip_id          TEXT NOT NULL,
            siri_journey_ref TEXT,
            stop_sequence    INTEGER NOT NULL,
            stop_code        TEXT,
            scheduled_local  TEXT,
            observed_delay_s INTEGER,
            on_time          INTEGER,
            gps_distance_m   INTEGER,
            recorded_at      TEXT,
            vehicle_ref      TEXT,
            is_origin        INTEGER NOT NULL DEFAULT 0,
            match_tier       TEXT,
            is_final         INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (service_date, trip_id, stop_sequence)
        );
        CREATE TABLE expected_trips (
            service_date         TEXT NOT NULL,
            operator             TEXT NOT NULL,
            route                TEXT,
            trip_id              TEXT NOT NULL,
            siri_ref             TEXT,
            direction            INTEGER,
            first_departure      TEXT,
            route_id             TEXT,
            service_id           TEXT,
            block_id             TEXT,
            vehicle_journey_code TEXT,
            first_stop_id        TEXT,
            first_stop_code      TEXT,
            timetable_edition    TEXT,
            last_departure       TEXT,
            PRIMARY KEY (service_date, trip_id)
        );
        CREATE TABLE poll_log (
            poll_at TEXT PRIMARY KEY,
            ok INTEGER,
            vehicles_total INTEGER,
            candidates INTEGER,
            matched INTEGER,
            obs_written INTEGER,
            dropped_insane INTEGER,
            stale INTEGER NOT NULL DEFAULT 0
        );
        """
    )
    audit_rollup.init_summary_tables(conn)
    return conn


def _record_zero_quality(conn: sqlite3.Connection, date_str: str) -> None:
    record_quality(
        conn,
        date_str,
        "a" * 64,
        {
            "snapshot_sha256": "b" * 64,
            "trip_count": 0,
            "collision_groups": 0,
            "reasons": ["no_scheduled_trips"],
        },
    )
    conn.commit()


def _insert_expected_trip(
    conn: sqlite3.Connection,
    date_str: str,
    *,
    operator: str = "FBRI",
    trip_id: str = "trip-1",
) -> None:
    conn.execute(
        """INSERT INTO expected_trips (
               service_date, operator, route, trip_id, siri_ref, direction,
               first_departure, route_id, last_departure
           ) VALUES (?,?,?,?,?,?,?,?,?)""",
        (date_str, operator, "75", trip_id, "0800", 0, "08:00:00", "R75", "08:45:00"),
    )
    conn.commit()


def _insert_observation(
    conn: sqlite3.Connection,
    date_str: str,
    *,
    operator: str = "FBRI",
    trip_id: str = "trip-1",
    stop_sequence: int = 1,
    is_origin: int = 0,
) -> None:
    iso_day = f"{date_str[:4]}-{date_str[4:6]}-{date_str[6:]}"
    conn.execute(
        """INSERT INTO timepoint_observations (
               service_date, operator, route, trip_id, siri_journey_ref,
               stop_sequence, stop_code, scheduled_local, observed_delay_s,
               on_time, gps_distance_m, recorded_at, vehicle_ref,
               is_origin, match_tier, is_final
           ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            date_str,
            operator,
            "75",
            trip_id,
            "0800",
            stop_sequence,
            "STOP-1",
            f"{iso_day}T08:10:00+00:00",
            30,
            1,
            15,
            f"{iso_day}T08:10:30+00:00",
            f"{operator}-1",
            is_origin,
            "exact",
            0,
        ),
    )
    conn.commit()


def _insert_existing_summary(
    conn: sqlite3.Connection,
    date_str: str,
    operator: str = NETWORK_LABEL,
) -> None:
    conn.execute(
        "INSERT INTO daily_overall_summary VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (date_str, operator, 10, 8, 1, 1, 80.0, 20, 15, 10, 0, 10, 5, 5, 100.0),
    )
    conn.commit()


def test_christmas_day_zero_service_with_snapshot_quality_skips_cleanly():
    conn = _make_db()
    _record_zero_quality(conn, "20261225")

    result = audit_rollup.rollup_public_day(conn, "20261225", False, {}, {})

    assert result["skipped_no_service"] is True
    assert result["reports"][NETWORK_LABEL] == {"skipped": True, "had_summary": False}
    assert result["geo_groups"] == 0
    assert result["fleet_models"] == 0
    assert result["frequent_routes"] == 0
    assert conn.in_transaction is False
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM daily_overall_summary WHERE service_date = '20261225'"
        ).fetchone()[0]
        == 0
    )


def test_christmas_day_zero_service_without_snapshot_quality_skips_cleanly():
    conn_without_table = _make_db()
    result = audit_rollup.rollup_public_day(
        conn_without_table, "20261225", False, {}, {}
    )
    assert result["skipped_no_service"] is True
    assert conn_without_table.in_transaction is False

    conn_without_row = _make_db()
    init_snapshot_quality(conn_without_row)
    conn_without_row.commit()
    result_without_row = audit_rollup.rollup_public_day(
        conn_without_row, "20261225", False, {}, {}
    )
    assert result_without_row["skipped_no_service"] is True
    assert conn_without_row.in_transaction is False


def test_non_christmas_day_certified_zero_service_skips_cleanly():
    conn = _make_db()
    _record_zero_quality(conn, "20261226")

    result = audit_rollup.rollup_public_day(conn, "20261226", False, {}, {})

    assert result["skipped_no_service"] is True
    assert conn.in_transaction is False
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM daily_overall_summary WHERE service_date = '20261226'"
        ).fetchone()[0]
        == 0
    )


def test_christmas_day_ignores_non_published_or_origin_only_observations():
    conn = _make_db()
    _record_zero_quality(conn, "20261225")
    _insert_observation(conn, "20261225", operator="NATX", trip_id="coach-1")
    _insert_observation(
        conn, "20261225", operator="FBRI", trip_id="origin-only", is_origin=1
    )

    result = audit_rollup.rollup_public_day(conn, "20261225", False, {}, {})

    assert result["skipped_no_service"] is True


def test_christmas_day_with_real_observations_still_rolls_up():
    conn = _make_db()
    _record_zero_quality(conn, "20261225")
    _insert_observation(conn, "20261225", operator="FBRI", trip_id="unplanned-1")

    result = audit_rollup.rollup_public_day(
        conn, "20261225", False, {"STOP-1": {"area": "Bristol", "ward": "Central"}}, {}
    )

    assert not result.get("skipped_no_service")
    assert result["reports"][NETWORK_LABEL]["readings_total"] == 1
    assert (
        conn.execute(
            "SELECT readings_total FROM daily_overall_summary "
            "WHERE service_date = '20261225' AND operator = ?",
            (NETWORK_LABEL,),
        ).fetchone()[0]
        == 1
    )


@pytest.mark.parametrize("date_str", ["20261225", "20260820"])
def test_zero_observations_with_scheduled_trips_still_raises(date_str: str):
    conn = _make_db()
    _insert_expected_trip(conn, date_str)

    with pytest.raises(RuntimeError, match="refusing public rollup"):
        audit_rollup.rollup_public_day(conn, date_str, False, {}, {})

    assert conn.in_transaction is False


def test_zero_observations_with_positive_snapshot_quality_count_still_raises():
    conn = _make_db()
    record_quality(
        conn,
        "20261225",
        "a" * 64,
        {
            "snapshot_sha256": "b" * 64,
            "trip_count": 4,
            "collision_groups": 0,
            "reasons": [],
        },
    )
    conn.commit()

    with pytest.raises(RuntimeError, match="refusing public rollup"):
        audit_rollup.rollup_public_day(conn, "20261225", False, {}, {})


def test_existing_summary_with_zero_observations_still_raises():
    conn = _make_db()
    _record_zero_quality(conn, "20261225")
    _insert_existing_summary(conn, "20261225", NETWORK_LABEL)

    with pytest.raises(RuntimeError, match="refusing public rollup"):
        audit_rollup.rollup_public_day(conn, "20261225", False, {}, {})

    assert (
        conn.execute(
            "SELECT readings_total FROM daily_overall_summary "
            "WHERE service_date = '20261225' AND operator = ?",
            (NETWORK_LABEL,),
        ).fetchone()[0]
        == 10
    )


def test_arbitrary_day_without_snapshot_certification_still_raises():
    conn_no_table = _make_db()
    with pytest.raises(RuntimeError, match="refusing public rollup"):
        audit_rollup.rollup_public_day(conn_no_table, "20260820", False, {}, {})

    conn_no_row = _make_db()
    init_snapshot_quality(conn_no_row)
    conn_no_row.commit()
    with pytest.raises(RuntimeError, match="refusing public rollup"):
        audit_rollup.rollup_public_day(conn_no_row, "20260820", False, {}, {})


def test_main_christmas_day_skips_segments_prunes_old_raw_and_exits_zero(
    monkeypatch, tmp_path, capsys
):
    db_path = tmp_path / "audit.db"
    conn = _make_db(db_path)
    _record_zero_quality(conn, "20261225")
    # Raw row older than retention window must still be pruned.
    _insert_observation(conn, "20250101", operator="FBRI", trip_id="old-trip")
    conn.execute(
        "INSERT INTO poll_log (poll_at, ok) VALUES (?, ?)",
        ("2025-01-01T08:00:00+00:00", 1),
    )
    conn.commit()
    conn.close()

    monkeypatch.setattr(audit_rollup, "AUDIT_DB", str(db_path))
    monkeypatch.setattr(audit_rollup, "load_geo_index", lambda: {})
    monkeypatch.setattr(audit_rollup, "load_fleet_index", lambda: {})
    monkeypatch.setattr(audit_rollup, "open_timetable", lambda: object())

    def fail_segments(*_args, **_kwargs):
        raise AssertionError("rollup_segments_day should not run on 0-service day")

    monkeypatch.setattr(audit_rollup, "rollup_segments_day", fail_segments)
    monkeypatch.setattr(sys, "argv", ["audit_rollup.py", "20261225"])

    rc = audit_rollup.main()
    out = capsys.readouterr().out

    assert rc == 0
    assert "skipped, no scheduled service" in out

    verify = sqlite3.connect(db_path)
    try:
        assert (
            verify.execute(
                "SELECT COUNT(*) FROM timepoint_observations WHERE service_date = '20250101'"
            ).fetchone()[0]
            == 0
        )
        assert verify.execute("SELECT COUNT(*) FROM poll_log").fetchone()[0] == 0
        assert (
            verify.execute(
                "SELECT COUNT(*) FROM daily_overall_summary WHERE service_date = '20261225'"
            ).fetchone()[0]
            == 0
        )
        coverage_row = verify.execute(
            "SELECT is_valid, scheduled_trips, observed_trips "
            "FROM daily_trip_coverage_days WHERE service_date = '20261225'"
        ).fetchone()
        assert coverage_row == (0, 0, 0)
    finally:
        verify.close()


def test_missing_expected_trips_table_fails_closed():
    conn = sqlite3.connect(":memory:")
    conn.execute(
        """CREATE TABLE timepoint_observations (
               service_date TEXT NOT NULL,
               operator TEXT NOT NULL,
               route TEXT,
               trip_id TEXT NOT NULL,
               stop_sequence INTEGER NOT NULL,
               stop_code TEXT,
               scheduled_local TEXT,
               observed_delay_s INTEGER,
               gps_distance_m INTEGER,
               is_origin INTEGER NOT NULL DEFAULT 0,
               is_final INTEGER NOT NULL DEFAULT 0
           )"""
    )
    audit_rollup.init_summary_tables(conn)

    with pytest.raises(RuntimeError, match="refusing public rollup"):
        audit_rollup.rollup_public_day(conn, "20261225", False, {}, {})

    assert conn.in_transaction is False


def test_operator_only_existing_summary_with_zero_observations_still_raises():
    conn = _make_db()
    _record_zero_quality(conn, "20261225")
    _insert_existing_summary(conn, "20261225", "FBRI")

    with pytest.raises(RuntimeError, match="refusing public rollup"):
        audit_rollup.rollup_public_day(conn, "20261225", False, {}, {})


def test_main_outage_with_scheduled_trips_still_raises_and_skips_prune(
    monkeypatch, tmp_path
):
    db_path = tmp_path / "audit.db"
    conn = _make_db(db_path)
    _insert_expected_trip(conn, "20260820")
    _insert_observation(conn, "20250101", operator="FBRI", trip_id="old-trip")
    conn.close()

    monkeypatch.setattr(audit_rollup, "AUDIT_DB", str(db_path))
    monkeypatch.setattr(audit_rollup, "load_geo_index", lambda: {})
    monkeypatch.setattr(audit_rollup, "load_fleet_index", lambda: {})
    monkeypatch.setattr(sys, "argv", ["audit_rollup.py", "20260820"])

    with pytest.raises(RuntimeError, match="refusing public rollup"):
        audit_rollup.main()

    verify = sqlite3.connect(db_path)
    try:
        assert (
            verify.execute(
                "SELECT COUNT(*) FROM timepoint_observations WHERE service_date = '20250101'"
            ).fetchone()[0]
            == 1
        )
    finally:
        verify.close()
