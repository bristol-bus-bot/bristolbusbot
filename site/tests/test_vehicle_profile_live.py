"""Tests for single-vehicle live.db lookup on /vehicles/<slug>."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from collector import live_db

from app.services import buses as buses_svc
from app.services.fleet import Fleet

NOW = datetime(2026, 7, 1, 21, 0, 0, tzinfo=timezone.utc)
SLUG = "fbri-0123456789ab"


def _insert_vehicle(
    conn: sqlite3.Connection,
    ref: str,
    *,
    operator: str = "FBRI",
    line: str = "75",
    delay_s: int | None = 120,
    trip: str | None = "T_OUT",
    stop_code: str | None = "0100B",
    stop_seq: int | None = 2,
    lat: float = 51.4550,
    lon: float = -2.5890,
    updated: datetime | None = None,
    recorded: datetime | None = None,
) -> None:
    conn.execute(
        """INSERT INTO vehicles (
               vehicle_ref, operator_ref, line, direction, destination,
               journey_ref, trip_id, match_tier, origin_aimed_departure,
               recorded_at, lat, lon, bearing, block_ref, delay_seconds,
               low_confidence, event_type, stop_code, stop_sequence, updated_at
           ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            ref,
            operator,
            line,
            "outbound",
            "Cribbs Causeway",
            "2100",
            trip,
            "fuzzy",
            "2026-07-01T21:00:00+00:00",
            (recorded or NOW).isoformat(),
            lat,
            lon,
            185.0,
            "B1",
            delay_s,
            0,
            "punctual",
            stop_code,
            stop_seq,
            (updated or NOW).isoformat(),
        ),
    )


def _make_fleet(tmp_path: Path) -> Fleet:
    fleet_path = tmp_path / "fleet.json"
    fleet_path.write_text(
        json.dumps(
            {
                "36205": {
                    "reg": "YX23ABC",
                    "livery": {"name": "First Bristol", "left": "#e63946"},
                    "vehicle_type": {
                        "name": "Yutong E12",
                        "electric": True,
                        "double_decker": False,
                        "fuel": "electric",
                    },
                    "garage": {"name": "Hengrove"},
                }
            }
        ),
        encoding="utf-8",
    )
    desc_path = tmp_path / "desc.json"
    desc_path.write_text(
        json.dumps({"36205": "a fine electric bus", "30052": "limbering up"}),
        encoding="utf-8",
    )
    return Fleet(str(fleet_path), str(desc_path), str(desc_path), str(desc_path))


def _make_gtfs() -> sqlite3.Connection:
    gtfs = sqlite3.connect(":memory:")
    gtfs.execute(
        "CREATE TABLE stops (stop_id TEXT, stop_code TEXT, stop_name TEXT,"
        " stop_lat REAL, stop_lon REAL)"
    )
    gtfs.executemany(
        "INSERT INTO stops VALUES (?,?,?,?,?)",
        [
            ("S1", "0100A", "Origin Stop", 51.4600, -2.5890),
            ("S2", "0100B", "Middle Stop", 51.4550, -2.5890),
            ("S3", "0100C", "Terminal Stop", 51.4500, -2.5890),
        ],
    )
    gtfs.execute(
        "CREATE TABLE stop_times (trip_id TEXT, arrival_time TEXT,"
        " departure_time TEXT, stop_id TEXT, stop_sequence INT, timepoint INT)"
    )
    gtfs.executemany(
        "INSERT INTO stop_times VALUES (?,?,?,?,?,?)",
        [
            ("T_OUT", "22:00:00", "22:00:00", "S1", 1, 1),
            ("T_OUT", "22:05:00", "22:05:00", "S2", 2, 0),
            ("T_OUT", "22:10:00", "22:10:00", "S3", 3, 1),
            ("T_OUT2", "22:02:00", "22:02:00", "S1", 1, 1),
            ("T_OUT2", "22:12:00", "22:12:00", "S3", 2, 1),
        ],
    )
    gtfs.commit()
    return gtfs


def test_active_bus_matches_active_buses_and_enforces_filters(
    tmp_path: Path,
) -> None:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(live_db.SCHEMA)
    _insert_vehicle(conn, "FBRI-36205")
    _insert_vehicle(
        conn,
        "FBRI-30052",
        delay_s=-120,
        trip="T_OUT2",
        stop_code="0100A",
        stop_seq=1,
        lat=51.4600,
    )
    _insert_vehicle(
        conn,
        "FBRI-DEPOT",
        delay_s=None,
        trip=None,
        lat=51.4205,
        lon=-2.5868,
        stop_code=None,
        stop_seq=None,
    )
    _insert_vehicle(conn, "FBRI-OLD", updated=NOW - timedelta(seconds=600))
    _insert_vehicle(conn, "FBRI-GHOST", recorded=NOW - timedelta(seconds=700))
    _insert_vehicle(conn, "NATX-36205", operator="NATX")
    conn.commit()

    fleet = _make_fleet(tmp_path)
    gtfs = _make_gtfs()
    try:
        all_buses = {
            (b["operatorRef"], b["vehicleRef"]): b
            for b in buses_svc.active_buses(
                conn, fleet, stale_seconds=90, now_utc=NOW, gtfs_conn=gtfs
            )
        }
        assert len(all_buses) == 4

        for op, ref in (("FBRI", "FBRI-36205"), ("FBRI", "FBRI-30052"), ("FBRI", "FBRI-DEPOT")):
            single = buses_svc.active_bus(
                conn, fleet, op, ref, stale_seconds=90, now_utc=NOW, gtfs_conn=gtfs
            )
            assert single == all_buses[(op, ref)]

        assert (
            buses_svc.active_bus(
                conn, fleet, "FBRI", "FBRI-OLD", stale_seconds=90, now_utc=NOW
            )
            is None
        )
        assert (
            buses_svc.active_bus(
                conn, fleet, "FBRI", "FBRI-GHOST", stale_seconds=90, now_utc=NOW
            )
            is None
        )
        assert (
            buses_svc.active_bus(
                conn, fleet, "NATX", "FBRI-36205", stale_seconds=90, now_utc=NOW
            )
            is None
        )
        assert (
            buses_svc.active_bus(
                conn, fleet, "FBRI", "FBRI-MISSING", stale_seconds=90, now_utc=NOW
            )
            is None
        )

        # Verify module-level `datetime.now` monkeypatching still controls staleness.
        with patch("app.services.buses.datetime") as mocked_dt:
            mocked_dt.now.return_value = NOW + timedelta(seconds=30)
            assert (
                buses_svc.active_bus(conn, fleet, "FBRI", "FBRI-36205", stale_seconds=90)
                == all_buses[("FBRI", "FBRI-36205")]
            )
            mocked_dt.now.return_value = NOW + timedelta(seconds=120)
            assert (
                buses_svc.active_bus(conn, fleet, "FBRI", "FBRI-36205", stale_seconds=90)
                is None
            )
    finally:
        gtfs.close()
        conn.close()


def test_active_bus_uses_primary_key_lookup_and_skips_unrelated_vehicles(
    tmp_path: Path,
) -> None:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(live_db.SCHEMA)
    _insert_vehicle(conn, "FBRI-36205")
    for idx in range(50):
        _insert_vehicle(conn, f"FBRI-OTHER-{idx}", delay_s=-120, trip="T_OUT2")
    conn.commit()

    class SpyConn:
        def __init__(self, inner: sqlite3.Connection) -> None:
            self._inner = inner
            self.queries: list[tuple[str, tuple]] = []

        def execute(self, sql: str, params: tuple = ()):
            self.queries.append((sql, tuple(params)))
            return self._inner.execute(sql, params)

    spy_conn = SpyConn(conn)
    fleet = _make_fleet(tmp_path)
    orig_details = fleet.details
    details_calls: list[tuple[str, str]] = []

    def tracked_details(ref: str, operator: str) -> dict:
        details_calls.append((ref, operator))
        return orig_details(ref, operator)

    fleet.details = tracked_details  # type: ignore[method-assign]
    gtfs = _make_gtfs()
    try:
        bus = buses_svc.active_bus(
            spy_conn,
            fleet,
            "FBRI",
            "FBRI-36205",
            stale_seconds=90,
            now_utc=NOW,
            gtfs_conn=gtfs,
        )
        assert bus is not None and bus["vehicleRef"] == "FBRI-36205"
        assert details_calls == [("FBRI-36205", "FBRI")]
        assert len(spy_conn.queries) == 1

        sql, params = spy_conn.queries[0]
        plan_rows = conn.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()
        plan_text = " | ".join(str(row[3]) for row in plan_rows)
        assert "SEARCH vehicles" in plan_text
        assert "vehicle_ref=?" in plan_text
        assert "SCAN vehicles" not in plan_text

        # Missing vehicle must not invoke fleet.details at all.
        details_calls.clear()
        missing = buses_svc.active_bus(
            spy_conn,
            fleet,
            "FBRI",
            "FBRI-MISSING",
            stale_seconds=90,
            now_utc=NOW,
            gtfs_conn=gtfs,
        )
        assert missing is None
        assert details_calls == []
    finally:
        gtfs.close()
        conn.close()


def test_vehicle_profile_route_uses_single_vehicle_lookup(
    app, client, tmp_path: Path
) -> None:
    from app.services.audit_integration import AuditIntegration

    snapshot = tmp_path / "audit_integration.json"
    snapshot.write_text(
        json.dumps(
            {
                "schema": 1,
                "published_at": datetime.now(timezone.utc).isoformat(),
                "audit_url": "https://bristol-bus-bot.github.io/weca-bus-audit/",
                "headline": {
                    "measurement_start": "20260714",
                    "through_date": "20260716",
                    "readings": 45,
                    "on_time_pct": 66.7,
                    "minimum_readings": 30,
                    "eligible": True,
                    "qualification": {
                        "status": "supported",
                        "journeys": 15,
                        "service_days": 3,
                    },
                },
                "profiles": [
                    {
                        "slug": SLUG,
                        "operator": "FBRI",
                        "operator_name": "First Bristol",
                        "vehicle_ref": "FBRI-36205",
                        "measurement_start": "20260714",
                        "through_date": "20260716",
                        "observed_days": 3,
                        "readings": 45,
                        "on_time": 30,
                        "early": 5,
                        "late": 10,
                        "on_time_pct": 66.7,
                        "delay_bins_s": [
                            -600, -300, -180, -120, -60, 0, 60, 120, 180,
                            240, 300, 360, 480, 600, 900, 1200,
                        ],
                        "delay_counts": [
                            0, 0, 0, 0, 5, 0, 30, 0, 0, 0, 0, 0, 0, 0, 10, 0, 0,
                        ],
                        "routes": [
                            {
                                "route": "75",
                                "observed_days": 3,
                                "readings": 45,
                                "on_time": 30,
                                "early": 5,
                                "late": 10,
                                "on_time_pct": 66.7,
                                "delay_counts": [
                                    0, 0, 0, 0, 5, 0, 30, 0, 0, 0, 0, 0, 0, 0, 10, 0, 0,
                                ],
                                "days": [],
                            }
                        ],
                    }
                ],
                "rare_workings": {"mode": "shadow", "events": []},
            }
        ),
        encoding="utf-8",
    )
    app.extensions["bbb_audit_integration"] = AuditIntegration(str(snapshot))

    with (
        patch(
            "app.routes.pages.buses_svc.active_buses",
            side_effect=AssertionError("vehicle_profile must not scan all active buses"),
        ),
        patch("app.services.buses.datetime") as mocked_dt,
    ):
        mocked_dt.now.return_value = NOW + timedelta(seconds=30)
        live_resp = client.get(f"/vehicles/{SLUG}")
        assert live_resp.status_code == 200
        live_text = " ".join(live_resp.get_data(as_text=True).split())
        assert "Live now:" in live_text
        assert "route 75 to Cribbs Causeway" in live_text
        assert "2 min from schedule" in live_text

        mocked_dt.now.return_value = NOW + timedelta(seconds=600)
        stale_resp = client.get(f"/vehicles/{SLUG}")
        assert stale_resp.status_code == 200
        assert "Live now:" not in stale_resp.get_data(as_text=True)
