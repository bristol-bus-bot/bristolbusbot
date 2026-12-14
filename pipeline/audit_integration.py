#!/usr/bin/env python3
"""Build the audit products consumed by the live site and rare-event handoff.

This runs immediately after the completed-day rollup while the audit job is
networkless.  It is the only process that queries raw audit observations for
these products.  The live site and bot receive a small materialised JSON file;
neither queries the audit archive in its request/posting path.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3

import audit_writer
import tempfile
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from audit_operators import NETWORK_LABEL, OPERATOR_NAMES, SHOW_OPERATORS
import route_split
from audit_publication import publication_exclusions
from on_time_rule import ON_TIME_HIGH_S, ON_TIME_LOW_S, early_sql, on_time_sql


DISTANCE_GATE_M = 150
INITIAL_START = "20260714"
PROFILE_DAYS = 56
PROFILE_MIN_DAYS = 2
PROFILE_MIN_READINGS = 30
# Signed delay buckets used by the live site's deviation strip.  The edges are
# deliberately denser around the on-time window and coarser in the tails.  A
# histogram remains aggregate data and is far smaller than exporting readings.
DELAY_BIN_EDGES_S = (
    -600, -300, -180, -120, -60, 0, 60, 120, 180,
    240, 300, 360, 480, 600, 900, 1200,
)
RARE_LOOKBACK_DAYS = 56
RARE_MIN_VEHICLE_DAYS = 20
RARE_MIN_ROUTE_DAYS = 10
RARE_MAX_PAIR_DAYS = 2
RARE_ABSENT_DAYS = 14
RARE_MIN_READINGS = 3
RARE_MIN_POINTS = 3
# Planning #67, "visitor": a rare working from another part of the network.
# A route's regular buses are those that worked it on at least this many days
# of the 56; the bus's usual route is the one it worked on most days.
VISITOR_REGULAR_DAYS = 3
# Under this share of the route's regular buses also work the bus's usual
# route: the two routes don't share a pool of buses.
VISITOR_MAX_SHARED_PCT = 5.0
# This many or more buses from the same usual route on the same route that
# day is a reallocation, not a visit.
VISITOR_MOVED_TOGETHER = 3
# The bus must really have a usual route: worked on at least this many days.
VISITOR_MIN_USUAL_DAYS = 15

HERE = Path(__file__).resolve().parent
DEFAULT_AUDIT_DB = Path(os.getenv("BBB_AUDIT_DB", HERE / "audit.db"))
DEFAULT_BOT_DB = Path(os.getenv(
    "BBB_BOT_APP_DATA_DB", "/var/lib/bristolbusbot/bot/app_data.db"))
DEFAULT_OUTPUT = Path(os.getenv(
    "BBB_AUDIT_INTEGRATION_PENDING",
    "/var/lib/bristolbusbot/collector/audit_integration.pending.json",
))


def _final_column(cur: sqlite3.Cursor) -> str:
    return route_split.column_or_null(
        cur.connection, "timepoint_observations", "is_final")


def _placeholders(values) -> str:
    return ",".join("?" for _ in values)


def _slug(operator: str, vehicle_ref: str) -> str:
    digest = hashlib.sha256(
        f"{operator}\0{vehicle_ref}".encode("utf-8")
    ).hexdigest()[:12]
    return f"{operator.lower()}-{digest}"


def _event_id(service_date: str, operator: str, vehicle_ref: str,
              route: str) -> str:
    return hashlib.sha256(
        f"{service_date}\0{operator}\0{vehicle_ref}\0{route}".encode("utf-8")
    ).hexdigest()[:24]


def _month_start(through_date: str) -> str:
    # The first measurement month begins on the initial complete service date.
    if through_date.startswith("202607"):
        return INITIAL_START
    return through_date[:6] + "01"


def _completed_dates(cur: sqlite3.Cursor, through_date: str) -> list[str]:
    rows = cur.execute(
        """SELECT DISTINCT service_date FROM daily_overall_summary
           WHERE operator = 'ALL' AND service_date <= ?
           ORDER BY service_date""",
        (through_date,),
    ).fetchall()
    dates = [row[0] for row in rows]
    excluded = publication_exclusions(cur.connection, dates)
    return [d for d in dates if d not in excluded]


def _headline(cur: sqlite3.Cursor, start_date: str,
              through_date: str) -> dict:
    ops = _placeholders(SHOW_OPERATORS)
    days=[r[0] for r in cur.execute("SELECT DISTINCT service_date FROM daily_overall_summary WHERE operator='ALL' AND service_date BETWEEN ? AND ?",(start_date,through_date))]
    excluded = publication_exclusions(cur.connection, days)
    days=[day for day in days if day not in excluded]
    dates_sql = _placeholders(days) or 'NULL'
    final = _final_column(cur)
    row = cur.execute(
        f"""SELECT COUNT(*) AS readings,
                   SUM(CASE WHEN {on_time_sql(final=final)} THEN 1 ELSE 0 END) AS on_time,
                   SUM(CASE WHEN {early_sql(final=final)} THEN 1 ELSE 0 END) AS early,
                   SUM(CASE WHEN observed_delay_s > ? THEN 1 ELSE 0 END) AS late
            FROM timepoint_observations
            WHERE service_date BETWEEN ? AND ?
              AND service_date IN ({dates_sql})
              AND operator IN ({ops})
              AND COALESCE(is_origin, 0) = 0
              AND observed_delay_s IS NOT NULL
              AND gps_distance_m IS NOT NULL AND gps_distance_m <= ?""",
        (ON_TIME_HIGH_S,
         start_date, through_date, *days, *SHOW_OPERATORS, DISTANCE_GATE_M),
    ).fetchone()
    readings = int(row["readings"] or 0)
    on_time = int(row["on_time"] or 0)
    result = {
        "measurement_start": start_date,
        "through_date": through_date,
        "readings": readings,
        "on_time": on_time,
        "early": int(row["early"] or 0),
        "late": int(row["late"] or 0),
        "on_time_pct": round(100 * on_time / readings, 1) if readings else None,
        "minimum_readings": 0,  # legacy field; eligibility uses journey support
        "eligible": False,
    }
    from sample_quality import qualify_row
    q=qualify_row(cur.connection,days,NETWORK_LABEL,result)
    result['eligible']=q['status']!='unavailable'
    return result


def _profile_dates(completed_dates: list[str]) -> list[str]:
    eligible = [value for value in completed_dates if value >= INITIAL_START]
    return eligible[-PROFILE_DAYS:]


def _histogram_select_sql(column: str = "observed_delay_s") -> str:
    conditions = [f"{column} < {DELAY_BIN_EDGES_S[0]}"]
    conditions.extend(
        f"{column} >= {low} AND {column} < {high}"
        for low, high in zip(DELAY_BIN_EDGES_S, DELAY_BIN_EDGES_S[1:])
    )
    conditions.append(f"{column} >= {DELAY_BIN_EDGES_S[-1]}")
    return ",\n                   ".join(
        f"SUM(CASE WHEN {condition} THEN 1 ELSE 0 END) AS delay_bin_{index}"
        for index, condition in enumerate(conditions)
    )


def _histogram_from_row(row: sqlite3.Row) -> list[int]:
    return [
        int(row[f"delay_bin_{index}"] or 0)
        for index in range(len(DELAY_BIN_EDGES_S) + 1)
    ]


def _add_counts(target: list[int], source: list[int]) -> None:
    for index, value in enumerate(source):
        target[index] += value


def _empty_delay_counts() -> list[int]:
    return [0] * (len(DELAY_BIN_EDGES_S) + 1)


def _post_url(post_uri: object) -> str | None:
    value = str(post_uri or "")
    if not value.startswith("at://") or "/app.bsky.feed.post/" not in value:
        return None
    rkey = value.rsplit("/", 1)[-1]
    if not rkey or any(char not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-_~" for char in rkey):
        return None
    return f"https://bsky.app/profile/bristolbusbot.live/post/{rkey}"


def _bot_mentions(path: Path | None) -> dict[tuple[str, str], list[dict]]:
    """Read up to ten known public posts per vehicle from the bot's database."""
    if path is None or not path.is_file():
        return {}
    connection = None
    try:
        connection = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
        connection.row_factory = sqlite3.Row
        columns = {
            row[1] for row in connection.execute(
                "PRAGMA table_info(engagement_analytics)")
        }
        required = {
            "operator_ref", "vehicle_ref", "post_uri", "post_content",
            "post_type", "timestamp", "line",
        }
        if not required.issubset(columns):
            return {}
        rows = connection.execute(
            """SELECT operator_ref, vehicle_ref, post_uri, post_content,
                      post_type, timestamp, line
                 FROM engagement_analytics
                WHERE operator_ref IS NOT NULL AND trim(operator_ref) != ''
                  AND vehicle_ref IS NOT NULL AND trim(vehicle_ref) != ''
                  AND post_uri IS NOT NULL AND trim(post_uri) != ''
                  AND post_content IS NOT NULL AND trim(post_content) != ''
                ORDER BY timestamp DESC"""
        ).fetchall()
    except sqlite3.Error:
        return {}
    finally:
        if connection is not None:
            connection.close()

    mentions: dict[tuple[str, str], list[dict]] = {}
    for row in rows:
        key = (str(row["operator_ref"]), str(row["vehicle_ref"]))
        target = mentions.setdefault(key, [])
        if len(target) >= 10:
            continue
        url = _post_url(row["post_uri"])
        if not url:
            continue
        target.append({
            "post_url": url,
            "text": str(row["post_content"])[:400],
            "posted_at": str(row["timestamp"]),
            "route": str(row["line"] or "")[:20],
            "post_type": str(row["post_type"] or "")[:30],
        })
    return mentions


def _fair_comparison(cur: sqlite3.Cursor, dates: list[str]) -> tuple[dict, dict, dict]:
    """How other buses did on the same route, day and hour as each bus.

    For every reading a bus made, the comparison is the on-time share of the
    other buses' readings on the same route, service day and scheduled hour.
    Weighting by the bus's own readings means it is compared like for like:
    a bus that mostly ran the 08:00 school-run journeys is compared with 8am
    on those routes, not with a quiet Sunday afternoon.

    Returns expected on-time readings and compared readings per vehicle and
    per vehicle and route, and the vehicle's own [on time, early, late]
    counts by scheduled hour.
    """
    date_ph = _placeholders(dates)
    op_ph = _placeholders(SHOW_OPERATORS)
    final = _final_column(cur)
    split = route_split.for_connection(cur.connection)
    rows = cur.execute(
        f"""SELECT operator, vehicle_ref, route, service_date,
                   CAST(substr(scheduled_local, 12, 2) AS INTEGER) AS hour,
                   MIN(trip_id) AS trip_id, MIN(stop_code) AS stop_code,
                   COUNT(*) AS readings,
                   SUM(CASE WHEN {on_time_sql(final=final)} THEN 1 ELSE 0 END) AS on_time,
                   SUM(CASE WHEN {early_sql(final=final)} THEN 1 ELSE 0 END) AS early
            FROM timepoint_observations
            WHERE service_date IN ({date_ph})
              AND operator IN ({op_ph})
              AND COALESCE(is_origin, 0) = 0
              AND vehicle_ref IS NOT NULL AND trim(vehicle_ref) != ''
              AND route IS NOT NULL AND trim(route) != ''
              AND scheduled_local IS NOT NULL
              AND observed_delay_s IS NOT NULL
              AND gps_distance_m IS NOT NULL AND gps_distance_m <= ?
            GROUP BY operator, vehicle_ref, route, service_date, hour""",
        (*dates, *SHOW_OPERATORS, DISTANCE_GATE_M),
    ).fetchall()
    cells: dict[tuple, list[int]] = {}
    resolved: list[tuple[sqlite3.Row, str]] = []
    for row in rows:
        route_name = split.route(
            row["operator"], row["route"], row["trip_id"], row["stop_code"])
        resolved.append((row, route_name))
        cell = cells.setdefault(
            (row["operator"], route_name, row["service_date"], row["hour"]), [0, 0])
        cell[0] += int(row["on_time"] or 0)
        cell[1] += int(row["readings"])
    by_vehicle: dict[tuple, list[float]] = {}
    by_route: dict[tuple, list[float]] = {}
    hours: dict[tuple, dict[int, list[int]]] = {}
    for row, route_name in resolved:
        operator, vehicle = row["operator"], row["vehicle_ref"]
        readings, on_time = int(row["readings"]), int(row["on_time"] or 0)
        early = int(row["early"] or 0)
        if row["hour"] is not None and 0 <= row["hour"] <= 23:
            hour = hours.setdefault((operator, vehicle), {}).setdefault(row["hour"], [0, 0, 0])
            hour[0] += on_time
            hour[1] += early
            hour[2] += readings - on_time - early
        cell_on, cell_total = cells[(operator, route_name, row["service_date"], row["hour"])]
        others = cell_total - readings
        if others <= 0:
            continue
        expected = readings * (cell_on - on_time) / others
        for target, key in ((by_vehicle, (operator, vehicle)),
                            (by_route, (operator, vehicle, route_name))):
            entry = target.setdefault(key, [0.0, 0])
            entry[0] += expected
            entry[1] += readings
    return by_vehicle, by_route, hours


def _comparison(entry: list[float] | None) -> dict | None:
    if not entry or entry[1] < PROFILE_MIN_READINGS:
        return None
    return {"others_on_time_pct": round(100 * entry[0] / entry[1], 1),
            "compared_readings": entry[1]}


def _profiles(cur: sqlite3.Cursor, completed_dates: list[str],
              mentions: dict[tuple[str, str], list[dict]] | None = None) -> list[dict]:
    dates = _profile_dates(completed_dates)
    if not dates:
        return []
    date_ph = _placeholders(dates)
    op_ph = _placeholders(SHOW_OPERATORS)
    histogram_sql = _histogram_select_sql()
    final = _final_column(cur)
    day_rows = cur.execute(
        f"""SELECT operator, vehicle_ref, route, service_date,
                   MIN(trip_id) AS trip_id, MIN(stop_code) AS stop_code,
                   COUNT(*) AS readings,
                   SUM(CASE WHEN {on_time_sql(final=final)} THEN 1 ELSE 0 END) AS on_time,
                   SUM(CASE WHEN {early_sql(final=final)} THEN 1 ELSE 0 END) AS early,
                   SUM(CASE WHEN observed_delay_s > ? THEN 1 ELSE 0 END) AS late,
                   {histogram_sql}
            FROM timepoint_observations
            WHERE service_date IN ({date_ph})
              AND operator IN ({op_ph})
              AND COALESCE(is_origin, 0) = 0
              AND vehicle_ref IS NOT NULL AND trim(vehicle_ref) != ''
              AND route IS NOT NULL AND trim(route) != ''
              AND observed_delay_s IS NOT NULL
              AND gps_distance_m IS NOT NULL AND gps_distance_m <= ?
            GROUP BY operator, vehicle_ref, route, service_date
            ORDER BY operator, vehicle_ref, route, service_date DESC""",
        (ON_TIME_HIGH_S,
         *dates, *SHOW_OPERATORS, DISTANCE_GATE_M),
    ).fetchall()

    # A number shared between towns ("4" in Bath and in Bristol) gets the same
    # label as everywhere else in the audit ("4 Bath"). One bus works one
    # town's route on a given day, so that day's first journey decides.
    split = route_split.for_connection(cur.connection)
    candidates: dict[tuple[str, str], dict] = {}
    for row in day_rows:
        operator = row["operator"]
        vehicle_ref = row["vehicle_ref"]
        route_name = split.route(operator, row["route"], row["trip_id"], row["stop_code"])
        service_date = row["service_date"]
        readings = int(row["readings"])
        on_time = int(row["on_time"] or 0)
        early = int(row["early"] or 0)
        late = int(row["late"] or 0)
        delay_counts = _histogram_from_row(row)

        profile = candidates.setdefault((operator, vehicle_ref), {
            "operator": operator,
            "vehicle_ref": vehicle_ref,
            "dates": set(),
            "readings": 0,
            "on_time": 0,
            "early": 0,
            "late": 0,
            "delay_counts": _empty_delay_counts(),
            "routes": {},
        })
        profile["dates"].add(service_date)
        profile["readings"] += readings
        profile["on_time"] += on_time
        profile["early"] += early
        profile["late"] += late
        _add_counts(profile["delay_counts"], delay_counts)

        route = profile["routes"].setdefault(route_name, {
            "route": route_name,
            "dates": set(),
            "readings": 0,
            "on_time": 0,
            "early": 0,
            "late": 0,
            "delay_counts": _empty_delay_counts(),
            "days": [],
        })
        route["dates"].add(service_date)
        route["readings"] += readings
        route["on_time"] += on_time
        route["early"] += early
        route["late"] += late
        _add_counts(route["delay_counts"], delay_counts)
        route["days"].append({
            "service_date": service_date,
            "readings": readings,
            "on_time": on_time,
            "early": early,
            "late": late,
            "on_time_pct": round(100 * on_time / readings, 1),
        })

    fair_vehicle, fair_route, vehicle_hours = _fair_comparison(cur, dates)
    profiles: list[dict] = []
    slugs: set[str] = set()
    for (operator, vehicle_ref), candidate in sorted(candidates.items()):
        observed_dates = sorted(candidate["dates"])
        readings = candidate["readings"]
        if (len(observed_dates) < PROFILE_MIN_DAYS
                or readings < PROFILE_MIN_READINGS):
            continue
        slug = _slug(operator, vehicle_ref)
        if slug in slugs:
            raise RuntimeError(f"vehicle profile slug collision: {slug}")
        slugs.add(slug)
        routes = []
        sorted_routes = sorted(
            candidate["routes"].values(),
            key=lambda item: (-item["readings"], item["route"]),
        )
        for route in sorted_routes:
            route_readings = route["readings"]
            if sum(route["delay_counts"]) != route_readings:
                raise RuntimeError(
                    f"delay histogram mismatch: {operator}/{vehicle_ref}/{route['route']}")
            routes.append({
                "route": route["route"],
                "observed_days": len(route["dates"]),
                "readings": route_readings,
                "on_time": route["on_time"],
                "early": route["early"],
                "late": route["late"],
                "on_time_pct": round(
                    100 * route["on_time"] / route_readings, 1),
                "delay_counts": route["delay_counts"],
                "comparison": _comparison(
                    fair_route.get((operator, vehicle_ref, route["route"]))),
                "days": sorted(
                    route["days"],
                    key=lambda item: item["service_date"], reverse=True),
            })
        if sum(candidate["delay_counts"]) != readings:
            raise RuntimeError(
                f"delay histogram mismatch: {operator}/{vehicle_ref}")
        profiles.append({
            "slug": slug,
            "operator": operator,
            "operator_name": OPERATOR_NAMES.get(operator, operator),
            # This materialised file stays on the Pi.  The ref is needed to
            # join the aggregate to fresh live state; no movements are exposed.
            "vehicle_ref": vehicle_ref,
            "measurement_start": observed_dates[0],
            "through_date": observed_dates[-1],
            "observed_days": len(observed_dates),
            "readings": readings,
            "on_time": candidate["on_time"],
            "early": candidate["early"],
            "late": candidate["late"],
            "on_time_pct": round(100 * candidate["on_time"] / readings, 1),
            "delay_bins_s": list(DELAY_BIN_EDGES_S),
            "delay_counts": candidate["delay_counts"],
            "routes": routes,
            "comparison": _comparison(fair_vehicle.get((operator, vehicle_ref))),
            "hours": {
                str(hour): counts for hour, counts in
                sorted(vehicle_hours.get((operator, vehicle_ref), {}).items())},
            "bot_mentions": (mentions or {}).get((operator, vehicle_ref), []),
        })
    return profiles


def _init_evidence_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS rare_working_evidence (
               event_id TEXT PRIMARY KEY,
               evaluated_at TEXT NOT NULL,
               service_date TEXT NOT NULL,
               operator TEXT NOT NULL,
               vehicle_ref TEXT NOT NULL,
               route TEXT NOT NULL,
               profile_slug TEXT,
               vehicle_days INTEGER NOT NULL,
               route_days INTEGER NOT NULL,
               pair_days INTEGER NOT NULL,
               recent_pair_days INTEGER NOT NULL,
               candidate_readings INTEGER NOT NULL,
               candidate_points INTEGER NOT NULL,
               queued INTEGER NOT NULL,
               evidence_json TEXT NOT NULL
           )"""
    )
    conn.execute(
        """CREATE INDEX IF NOT EXISTS idx_rare_working_pair_date
           ON rare_working_evidence
              (operator, vehicle_ref, route, service_date)"""
    )
    conn.commit()


def _working_days(cur: sqlite3.Cursor, dates: list[str],
                  recent: list[str]) -> tuple[dict, dict, dict, dict]:
    """Days each vehicle, route and vehicle-route pair worked, in one scan.

    The same counts as four ``_group_days`` calls, which each scanned the
    whole window (#112: 13 of the job's 38 seconds on the PC)."""
    if not dates:
        return {}, {}, {}, {}
    rows = cur.execute(
        f"""SELECT service_date, operator, vehicle_ref, route,
                   MIN(trip_id) AS trip_id, MIN(stop_code) AS stop_code
            FROM timepoint_observations
            WHERE service_date IN ({_placeholders(dates)})
              AND operator IN ({_placeholders(SHOW_OPERATORS)})
              AND COALESCE(is_origin, 0) = 0
              AND vehicle_ref IS NOT NULL AND trim(vehicle_ref) != ''
              AND route IS NOT NULL AND trim(route) != ''
              AND observed_delay_s IS NOT NULL
              AND gps_distance_m IS NOT NULL AND gps_distance_m <= ?
            GROUP BY service_date, operator, vehicle_ref, route""",
        (*dates, *SHOW_OPERATORS, DISTANCE_GATE_M),
    ).fetchall()
    split = route_split.for_connection(cur.connection)
    recent_set = set(recent)
    vehicle, route, pair, recent_pair = (defaultdict(set) for _ in range(4))
    for row in rows:
        day, operator = row["service_date"], row["operator"]
        vehicle_ref = row["vehicle_ref"]
        route_name = split.route(operator, row["route"], row["trip_id"], row["stop_code"])
        vehicle[(operator, vehicle_ref)].add(day)
        route[(operator, route_name)].add(day)
        pair[(operator, vehicle_ref, route_name)].add(day)
        if day in recent_set:
            recent_pair[(operator, vehicle_ref, route_name)].add(day)
    return tuple({key: len(days) for key, days in counts.items()}
                 for counts in (vehicle, route, pair, recent_pair))


def _group_days(cur: sqlite3.Cursor, dates: list[str], columns: str,
                group_by: str) -> dict[tuple, int]:
    if not dates:
        return {}
    rows = cur.execute(
        f"""SELECT {columns}, COUNT(DISTINCT service_date) AS days
            FROM timepoint_observations
            WHERE service_date IN ({_placeholders(dates)})
              AND operator IN ({_placeholders(SHOW_OPERATORS)})
              AND COALESCE(is_origin, 0) = 0
              AND vehicle_ref IS NOT NULL AND trim(vehicle_ref) != ''
              AND route IS NOT NULL AND trim(route) != ''
              AND observed_delay_s IS NOT NULL
              AND gps_distance_m IS NOT NULL AND gps_distance_m <= ?
            GROUP BY {group_by}""",
        (*dates, *SHOW_OPERATORS, DISTANCE_GATE_M),
    ).fetchall()
    return {tuple(row[name.strip()] for name in columns.split(",")):
            int(row["days"]) for row in rows}


def _rare_workings(conn: sqlite3.Connection, completed_dates: list[str],
                   profiles: list[dict], now_iso: str) -> dict:
    _init_evidence_table(conn)
    if not completed_dates:
        return {"mode": "shadow", "status": "no_completed_day",
                "baseline_days": 0, "events": []}

    candidate_date = completed_dates[-1]
    prior = completed_dates[:-1][-RARE_LOOKBACK_DAYS:]
    base = {
        "mode": "shadow",
        "candidate_date": candidate_date,
        "baseline_days": len(prior),
        "required_baseline_days": RARE_LOOKBACK_DAYS,
        "events": [],
    }
    if len(prior) < RARE_LOOKBACK_DAYS:
        base["status"] = "insufficient_baseline"
        return base

    cur = conn.cursor()
    op_ph = _placeholders(SHOW_OPERATORS)
    candidates = cur.execute(
        f"""SELECT operator, vehicle_ref, route,
                   MIN(trip_id) AS trip_id, MIN(stop_code) AS stop_code,
                   COUNT(*) AS readings,
                   COUNT(DISTINCT stop_code) AS points
            FROM timepoint_observations
            WHERE service_date = ? AND operator IN ({op_ph})
              AND COALESCE(is_origin, 0) = 0
              AND vehicle_ref IS NOT NULL AND trim(vehicle_ref) != ''
              AND route IS NOT NULL AND trim(route) != ''
              AND stop_code IS NOT NULL AND trim(stop_code) != ''
              AND observed_delay_s IS NOT NULL
              AND gps_distance_m IS NOT NULL AND gps_distance_m <= ?
            GROUP BY operator, vehicle_ref, route
            HAVING COUNT(*) >= ? AND COUNT(DISTINCT stop_code) >= ?""",
        (candidate_date, *SHOW_OPERATORS, DISTANCE_GATE_M,
         RARE_MIN_READINGS, RARE_MIN_POINTS),
    ).fetchall()

    split = route_split.for_connection(conn)
    resolved_candidates = [
        (row, split.route(row["operator"], row["route"], row["trip_id"], row["stop_code"]))
        for row in candidates
    ]
    vehicle_days, route_days, pair_days, recent_pair_days = _working_days(
        cur, prior, prior[-RARE_ABSENT_DAYS:])
    profile_slugs = {
        (p["operator"], p["vehicle_ref"]): p["slug"] for p in profiles
    }

    # Planning #67: each bus's usual route and each route's regular buses,
    # from the same 56 days of dated readings (no fleet or livery claims).
    regulars = defaultdict(set)
    usual = {}
    for (operator, vehicle_ref, route_name), days in pair_days.items():
        if days >= VISITOR_REGULAR_DAYS:
            regulars[(operator, route_name)].add(vehicle_ref)
        best = usual.get((operator, vehicle_ref))
        if best is None or (days, route_name) > (best[1], best[0]):
            usual[(operator, vehicle_ref)] = (route_name, days)
    moved = defaultdict(int)
    for row, route_name in resolved_candidates:
        home = usual.get((row["operator"], row["vehicle_ref"]))
        if home:
            moved[(row["operator"], route_name, home[0])] += 1

    def visitor_check(operator, vehicle_ref, route_name, pair):
        home = usual.get((operator, vehicle_ref))
        regular = regulars.get((operator, route_name), set())
        if not home or not regular or home[0] == route_name:
            return {"usual_route": home[0] if home else None,
                    "usual_route_days": home[1] if home else 0,
                    "shared_regulars_pct": None, "moved_together": 0,
                    "visitor": False}
        shared = len(regular & regulars.get((operator, home[0]), set()))
        pct = round(100.0 * shared / len(regular), 1)
        together = moved[(operator, route_name, home[0])]
        return {"usual_route": home[0], "usual_route_days": home[1],
                "shared_regulars_pct": pct, "moved_together": together,
                "visitor": (pair == 0 and pct < VISITOR_MAX_SHARED_PCT
                            and together < VISITOR_MOVED_TOGETHER
                            and home[1] >= VISITOR_MIN_USUAL_DAYS)}

    accepted = 0
    for row, route in resolved_candidates:
        operator, vehicle_ref = row["operator"], row["vehicle_ref"]
        key = (operator, vehicle_ref, route)
        stats = {
            "vehicle_days": vehicle_days.get((operator, vehicle_ref), 0),
            "route_days": route_days.get((operator, route), 0),
            "pair_days": pair_days.get(key, 0),
            "recent_pair_days": recent_pair_days.get(key, 0),
            "candidate_readings": int(row["readings"]),
            "candidate_points": int(row["points"]),
        }
        if not (
            stats["vehicle_days"] >= RARE_MIN_VEHICLE_DAYS
            and stats["route_days"] >= RARE_MIN_ROUTE_DAYS
            and stats["pair_days"] <= RARE_MAX_PAIR_DAYS
            and stats["recent_pair_days"] == 0
        ):
            continue

        event_id = _event_id(candidate_date, operator, vehicle_ref, route)
        cooldown_start = (
            datetime.strptime(candidate_date, "%Y%m%d").date()
            - timedelta(days=6)
        ).strftime("%Y%m%d")
        prior_queued = cur.execute(
            """SELECT 1 FROM rare_working_evidence
               WHERE operator = ? AND vehicle_ref = ? AND route = ?
                 AND queued = 1 AND service_date BETWEEN ? AND ?
                 AND event_id != ? LIMIT 1""",
            (operator, vehicle_ref, route, cooldown_start,
             candidate_date, event_id),
        ).fetchone()
        queued = 0 if prior_queued else 1
        evidence = {
            "service_date": candidate_date,
            "operator": operator,
            "vehicle_ref": vehicle_ref,
            "route": route,
            "baseline_dates": [prior[0], prior[-1]],
            **stats,
            "thresholds": {
                "lookback_days": RARE_LOOKBACK_DAYS,
                "minimum_vehicle_days": RARE_MIN_VEHICLE_DAYS,
                "minimum_route_days": RARE_MIN_ROUTE_DAYS,
                "maximum_pair_days": RARE_MAX_PAIR_DAYS,
                "absent_days": RARE_ABSENT_DAYS,
                "minimum_readings": RARE_MIN_READINGS,
                "minimum_points": RARE_MIN_POINTS,
                "visitor_regular_days": VISITOR_REGULAR_DAYS,
                "visitor_max_shared_pct": VISITOR_MAX_SHARED_PCT,
                "visitor_moved_together": VISITOR_MOVED_TOGETHER,
                "visitor_min_usual_days": VISITOR_MIN_USUAL_DAYS,
            },
            "cooldown_passed": bool(queued),
            **visitor_check(operator, vehicle_ref, route, stats["pair_days"]),
        }
        cur.execute(
            """INSERT INTO rare_working_evidence
                   (event_id, evaluated_at, service_date, operator, vehicle_ref,
                    route, profile_slug, vehicle_days, route_days, pair_days,
                    recent_pair_days, candidate_readings, candidate_points,
                    queued, evidence_json)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(event_id) DO UPDATE SET
                   evaluated_at=excluded.evaluated_at,
                   profile_slug=excluded.profile_slug,
                   evidence_json=excluded.evidence_json""",
            (event_id, now_iso, candidate_date, operator, vehicle_ref, route,
             profile_slugs.get((operator, vehicle_ref)),
             stats["vehicle_days"], stats["route_days"], stats["pair_days"],
             stats["recent_pair_days"], stats["candidate_readings"],
             stats["candidate_points"], queued,
             json.dumps(evidence, sort_keys=True, separators=(",", ":"))),
        )
        accepted += 1

    conn.commit()
    event_rows = cur.execute(
        """SELECT event_id, service_date, operator, vehicle_ref, route,
                  profile_slug, evidence_json
           FROM rare_working_evidence
           WHERE service_date = ? AND queued = 1 ORDER BY operator, route""",
        (candidate_date,),
    ).fetchall()
    base.update({
        "status": "ready",
        "evaluated_candidates": len(candidates),
        "accepted_candidates": accepted,
        "events": [{
            "event_id": row["event_id"],
            "service_date": row["service_date"],
            "operator": row["operator"],
            "vehicle_ref": row["vehicle_ref"],
            "route": row["route"],
            "profile_slug": row["profile_slug"],
            "evidence": json.loads(row["evidence_json"]),
        } for row in event_rows],
    })
    return base


def build_payload(conn: sqlite3.Connection, through_date: str,
                  *, now: datetime | None = None,
                  bot_db: Path | None = None) -> dict:
    conn.row_factory = sqlite3.Row
    completed = _completed_dates(conn.cursor(), through_date)
    if not completed:
        raise RuntimeError(f"no completed audit rollup on or before {through_date}")
    actual_through = completed[-1]
    profiles = _profiles(conn.cursor(), completed, _bot_mentions(bot_db))
    generated = (now or datetime.now(timezone.utc)).astimezone(
        timezone.utc).isoformat()
    return {
        "schema": 1,
        "generated_at": generated,
        "published_at": None,
        "source": "independent WECA timing-point audit",
        "audit_url": "https://bristol-bus-bot.github.io/weca-bus-audit/",
        "live_url": "https://bristolbuses.live/",
        "on_time_definition": {"minimum_delay_s": ON_TIME_LOW_S,
                               "maximum_delay_s": ON_TIME_HIGH_S,
                               "early_at_final_stop": "on_time"},
        "distance_gate_m": DISTANCE_GATE_M,
        "measurement_method": {
            "version": 2,
            "origin_timing_points": "excluded_until_departure_can_be_detected",
            "final_timing_points": "early_arrival_counts_as_on_time",
        },
        "headline": _headline(conn.cursor(), _month_start(actual_through),
                              actual_through),
        "profiles": profiles,
        "rare_workings": _rare_workings(conn, completed, profiles, generated),
    }


def write_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.",
                                     dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o644)
        os.replace(temporary, path)
    except Exception:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--through", required=True,
                        help="latest completed service date (YYYYMMDD)")
    parser.add_argument("--audit-db", type=Path, default=DEFAULT_AUDIT_DB)
    parser.add_argument("--bot-db", type=Path, default=DEFAULT_BOT_DB)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args(argv)
    datetime.strptime(args.through, "%Y%m%d")
    # The collector writes to this database all day; wait for it rather than
    # failing the nightly job on a busy moment.
    conn = audit_writer.connect(args.audit_db)
    try:
        payload = build_payload(conn, args.through, bot_db=args.bot_db)
    finally:
        conn.close()
    write_atomic(args.output, payload)
    print(
        f"Wrote {args.output}: {payload['headline']['readings']} headline "
        f"readings, {len(payload['profiles'])} profiles, rare status "
        f"{payload['rare_workings']['status']}."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
