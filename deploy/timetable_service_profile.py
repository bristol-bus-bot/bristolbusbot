#!/usr/bin/env python3
"""Bounded semantic comparison of two production timetable databases.

The expensive part is reading each timetable's journeys and calendars
(read_service_tables). That happens once per timetable, on GitHub when it is
built, and travels with it as a small summary file. Comparing two summaries
(compare_service_summaries) is plain Python and takes seconds, so the Pi never
re-reads either database to decide whether a new timetable is safe.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import math
import sqlite3
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable, Iterable, Mapping
from zoneinfo import ZoneInfo


BRISTOL_TZ = ZoneInfo("Europe/London")
WEEKDAYS = (
    "monday", "tuesday", "wednesday", "thursday",
    "friday", "saturday", "sunday",
)
MAX_DATABASE_BYTES = 256 * 1024 * 1024  # matches timetable_delivery
SQLITE_CACHE_KIB = 8 * 1024
DEFAULT_DEADLINE_SECONDS = 8 * 60
MAX_RECORDED_FAILURES = 100
SERVICE_SUMMARY_VERSION = 1
SERVICE_SUMMARY_FILENAME = "service_summary.json.gz"
MAX_SERVICE_SUMMARY_BYTES = 32 * 1024 * 1024


@dataclass(frozen=True)
class AcceptancePolicy:
    """All acceptance thresholds live in one recorded policy."""

    version: str = "service-window-v6"  # v6: like-for-like inflation check
    near_term_days: int = 28
    minimum_forward_days: int = 180
    maximum_forward_days: int = 400
    daily_ratio: float = 0.85
    near_term_total_ratio: float = 0.90
    route_coverage_ratio: float = 0.80
    substantial_operator_ratio: float = 0.70
    substantial_operator_share: float = 0.01
    forward_coverage_ratio: float = 0.75
    raw_catastrophic_ratio: float = 0.25
    # A holiday shortfall further ahead than this is a warning with a review
    # date, not a refusal: operators often publish Christmas and bank holiday
    # services late, and the Pi checks for a new timetable every night.
    provisional_holiday_lead_days: int = 14
    # Shortfall gates cannot see duplicated or superseded service. A substantial
    # operator growing this much on several near-term days needs explanation.
    inflation_ratio: float = 1.25
    inflation_days: int = 3

    def record(self) -> dict[str, object]:
        return {
            "version": self.version,
            "near_term_days": self.near_term_days,
            "minimum_forward_days": self.minimum_forward_days,
            "maximum_forward_days": self.maximum_forward_days,
            "daily_ratio": self.daily_ratio,
            "near_term_total_ratio": self.near_term_total_ratio,
            "route_coverage_ratio": self.route_coverage_ratio,
            "substantial_operator_ratio": self.substantial_operator_ratio,
            "substantial_operator_share": self.substantial_operator_share,
            "forward_coverage_ratio": self.forward_coverage_ratio,
            "raw_catastrophic_ratio": self.raw_catastrophic_ratio,
            "provisional_holiday_lead_days": self.provisional_holiday_lead_days,
            "inflation_ratio": self.inflation_ratio,
            "inflation_days": self.inflation_days,
        }


DEFAULT_POLICY = AcceptancePolicy()


def special_service_date(day: date) -> bool:
    """Recurring England/Wales holidays plus Christmas/New Year eves.

    Gregorian Easter calculation matches pipeline/frequency_changes.py.
    Unknown one-off dates deliberately do not qualify for deferral.
    """
    year = day.year
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    h = (19*a + b - d - (b-(b+8)//25+1)//3 + 15) % 30
    i, k = divmod(c, 4)
    ell = (32 + 2*e + 2*i - h - k) % 7
    m = (a + 11*h + 22*ell) // 451
    easter = date(year, (h+ell-7*m+114)//31, (h+ell-7*m+114)%31+1)
    first_may = date(year, 5, 1)
    last_may = date(year, 5, 31)
    last_august = date(year, 8, 31)
    dates = {easter-timedelta(days=2), easter+timedelta(days=1),
             first_may+timedelta(days=(-first_may.weekday())%7),
             last_may-timedelta(days=last_may.weekday()),
             last_august-timedelta(days=last_august.weekday()),
             date(year, 12, 24), date(year, 12, 31)}
    for month, number in ((1, 1), (12, 25), (12, 26)):
        actual = date(year, month, number)
        dates.add(actual)
        if actual.weekday() >= 5:
            substitute = actual + timedelta(days=7-actual.weekday())
            if month == 12 and substitute.day == 26:
                substitute += timedelta(days=1)
            if number == 26 and actual.weekday() == 6:
                substitute += timedelta(days=1)
            dates.add(substitute)
    return day in dates


def pending_holiday_coverage(document: dict) -> list[dict]:
    """Read obligations from the last accepted release, even after failures."""
    accepted = document.get('last_accepted') or {}
    values = accepted.get('provisional_coverage', [])
    if not isinstance(values, list):
        raise ValueError('invalid provisional timetable coverage')
    for value in values:
        if (not isinstance(value, dict) or value.get('metric') not in {'trips', 'stop_times'}
                or not isinstance(value.get('minimum'), int) or value['minimum'] < 1
                or not isinstance(value.get('current'), int) or value['current'] < 1
                or not special_service_date(date.fromisoformat(value['date']))):
            raise ValueError('invalid provisional timetable requirement')
    return values


class ServiceProfileError(RuntimeError):
    """A bounded, safely reportable profile or comparison failure."""

    def __init__(self, code: str, message: str,
                 context: Mapping[str, object] | None = None):
        super().__init__(message)
        self.code = code
        self.context = dict(context or {})


@dataclass(frozen=True)
class TripVolume:
    operator: str
    route: str
    direction: int
    trips: int
    stop_times: int
    duplicate_trips: int = 0
    # Stable identity of one public journey across every calendar. None for
    # old schemas without schedule detail, where rows are counted as they are.
    journey: int | None = None


@dataclass
class ServiceProfile:
    start_date: date
    horizon_days: int
    daily: list[dict[str, object]]
    operator_totals: dict[str, dict[str, int]]
    route_totals: dict[tuple[str, str], dict[str, int]]
    route_direction_totals: dict[tuple[str, str, int], dict[str, int]]
    route_shapes: dict[tuple[str, str, int], set[str]]
    query_seconds: float
    peak_query_seconds: float
    duplicate_trips_removed: int = 0
    journey_identity: str = "database_rows"
    cross_calendar_duplicates: int = 0
    # Operator -> latest calendar start date used by its trips (an edition).
    latest_edition_starts: dict[str, date] = field(default_factory=dict)

    def summary(self) -> dict[str, object]:
        last_service = next((
            str(day["date"]) for day in reversed(self.daily)
            if int(day["trips"]) > 0
        ), None)
        return {
            "start_date": self.start_date.isoformat(),
            "horizon_days": self.horizon_days,
            "last_service_date": last_service,
            "query_seconds": round(self.query_seconds, 3),
            "peak_query_seconds": round(self.peak_query_seconds, 3),
            "journey_identity": self.journey_identity,
            "duplicate_trips_removed": self.duplicate_trips_removed,
            "cross_calendar_duplicates": self.cross_calendar_duplicates,
        }


ROW_VOLUME_SQL = """
WITH trip_stop_counts AS (
    SELECT trip_id, COUNT(*) AS stop_times
    FROM stop_times
    GROUP BY trip_id
)
SELECT t.service_id,
       COALESCE(NULLIF(a.agency_noc, ''), a.agency_id, 'unknown') AS operator,
       COALESCE(NULLIF(r.route_short_name, ''), r.route_id, 'unknown') AS route,
       COALESCE(t.direction_id, 0) AS direction_id,
       COUNT(*) AS trips,
       SUM(COALESCE(ts.stop_times, 0)) AS stop_times,
       0 AS duplicate_trips
FROM trips AS t
JOIN routes AS r ON r.route_id = t.route_id
JOIN agency AS a ON a.agency_id = r.agency_id
LEFT JOIN trip_stop_counts AS ts ON ts.trip_id = t.trip_id
GROUP BY t.service_id, operator, route, direction_id
ORDER BY t.service_id, operator, route, direction_id
"""


CANONICAL_VOLUME_SQL = """
WITH trip_schedules AS (
    SELECT trip_id, COUNT(*) AS stop_times,
           GROUP_CONCAT(
               printf('%d:%d:%s:%d:%s:%d:%s',
                      stop_sequence,
                      length(COALESCE(stop_id, '')), COALESCE(stop_id, ''),
                      length(COALESCE(arrival_time, '')), COALESCE(arrival_time, ''),
                      length(COALESCE(departure_time, '')), COALESCE(departure_time, '')),
               '|' ORDER BY stop_sequence, COALESCE(stop_id, ''),
                            COALESCE(arrival_time, ''),
                            COALESCE(departure_time, '')
           ) AS stop_signature
    FROM stop_times
    GROUP BY trip_id
), trip_details AS (
    SELECT t.service_id,
           COALESCE(NULLIF(a.agency_noc, ''), a.agency_id, 'unknown') AS operator,
           COALESCE(NULLIF(r.route_short_name, ''), r.route_id, 'unknown') AS route,
           COALESCE(t.direction_id, 0) AS direction_id,
           COALESCE(t.trip_headsign, '') AS trip_headsign,
           schedule.stop_signature,
           schedule.stop_times
    FROM trips AS t
    JOIN routes AS r ON r.route_id = t.route_id
    JOIN agency AS a ON a.agency_id = r.agency_id
    JOIN trip_schedules AS schedule ON schedule.trip_id = t.trip_id
), unique_trips AS (
    SELECT service_id, operator, route, direction_id,
           bbb_journey(operator, route, direction_id, trip_headsign,
                       stop_signature) AS journey,
           stop_times, COUNT(*) AS source_rows
    FROM trip_details
    GROUP BY service_id, operator, route, direction_id, trip_headsign,
             stop_signature, stop_times
)
SELECT service_id, operator, route, direction_id, journey,
       1 AS trips, stop_times, source_rows - 1 AS duplicate_trips
FROM unique_trips
ORDER BY service_id, operator, route, direction_id, journey
"""


def _journey_identity(operator: object, route: object, direction: object,
                      headsign: object, signature: object) -> int:
    """64-bit identity of one public journey, independent of its calendar."""
    text = "\x1f".join(str(value) for value in (
        operator, route, direction, headsign, signature))
    return int.from_bytes(
        hashlib.blake2b(text.encode("utf-8"), digest_size=8).digest(),
        "big", signed=True)

CALENDAR_SQL = """
SELECT service_id, monday, tuesday, wednesday, thursday,
       friday, saturday, sunday, start_date, end_date
FROM calendar
ORDER BY service_id
"""

CALENDAR_DATES_SQL = """
SELECT service_id, date, exception_type
FROM calendar_dates
ORDER BY date, service_id
"""

SHAPES_SQL = """
SELECT operator_noc, route_name, COALESCE(direction_id, 0), points_json
FROM route_shapes
ORDER BY operator_noc, route_name, direction_id, variant
"""


def bristol_today(now: datetime | None = None) -> date:
    current = now or datetime.now(BRISTOL_TZ)
    if current.tzinfo is None:
        current = current.replace(tzinfo=BRISTOL_TZ)
    return current.astimezone(BRISTOL_TZ).date()


def _parse_service_date(value: object, field: str) -> date:
    try:
        return datetime.strptime(str(value), "%Y%m%d").date()
    except ValueError as exc:
        raise ServiceProfileError(
            "malformed_calendar", f"invalid {field} service date") from exc


def _open_database(path: Path, deadline: float,
                   monotonic: Callable[[], float]) -> sqlite3.Connection:
    try:
        details = path.stat()
    except OSError as exc:
        raise ServiceProfileError(
            "database_unavailable", "timetable database is unavailable") from exc
    if not path.is_file() or details.st_size <= 0:
        raise ServiceProfileError(
            "database_unavailable", "timetable database is not a regular file")
    if details.st_size > MAX_DATABASE_BYTES:
        raise ServiceProfileError(
            "database_too_large", "timetable database exceeds the comparison limit",
            {"bytes": details.st_size, "maximum": MAX_DATABASE_BYTES})
    uri = path.resolve().as_uri() + "?mode=ro&immutable=1"
    try:
        connection = sqlite3.connect(uri, uri=True, timeout=5)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only=ON")
        connection.execute(f"PRAGMA cache_size=-{SQLITE_CACHE_KIB}")
        connection.execute("PRAGMA temp_store=FILE")
        connection.execute("PRAGMA busy_timeout=5000")
        connection.set_progress_handler(
            lambda: 1 if monotonic() >= deadline else 0, 10_000)
        connection.create_function(
            "bbb_journey", 5, _journey_identity, deterministic=True)
        return connection
    except sqlite3.Error as exc:
        raise ServiceProfileError(
            "database_profile_failed", "timetable database could not be opened") from exc


def _table_columns(connection: sqlite3.Connection, table: str) -> set[str]:
    return {
        str(row[1])
        for row in connection.execute(f"PRAGMA table_info({table})")
    }


def _volume_query(connection: sqlite3.Connection) -> tuple[str, str]:
    """Choose exact journey identity when the production columns exist.

    Old test or recovery databases can still be profiled using raw rows. The
    production schema has enough schedule detail to collapse only journeys
    that share the same service, operator, public route, direction, headsign,
    and complete ordered stop/time sequence. Source trip IDs and route IDs are
    omitted deliberately because BODS can publish the same journey twice
    under different source identities.
    """
    trips = _table_columns(connection, "trips")
    stop_times = _table_columns(connection, "stop_times")
    if {"trip_headsign"}.issubset(trips) and {
            "arrival_time", "departure_time"}.issubset(stop_times):
        return CANONICAL_VOLUME_SQL, "canonical_schedule"
    return ROW_VOLUME_SQL, "database_rows"


def _timed_rows(connection: sqlite3.Connection, sql: str, deadline: float,
                monotonic: Callable[[], float]) -> tuple[list[sqlite3.Row], float]:
    started = monotonic()
    try:
        rows = list(connection.execute(sql))
    except sqlite3.OperationalError as exc:
        if monotonic() >= deadline or "interrupted" in str(exc).lower():
            raise ServiceProfileError(
                "database_profile_timeout", "timetable comparison exceeded its deadline") from exc
        raise ServiceProfileError(
            "database_profile_failed", "timetable database could not be profiled") from exc
    except sqlite3.Error as exc:
        raise ServiceProfileError(
            "database_profile_failed", "timetable database could not be profiled") from exc
    return rows, monotonic() - started


def _active_services(day: date,
                     calendars: Iterable[tuple[str, date, date, tuple[int, ...]]],
                     exceptions: Mapping[date, Mapping[str, int]]) -> set[str]:
    """calendars are (service_id, start, end, weekday flags), parsed once."""
    weekday = day.weekday()
    active = {
        service_id
        for service_id, start, end, flags in calendars
        if start <= day <= end and flags[weekday] == 1
    }
    for service_id, exception_type in exceptions.get(day, {}).items():
        if exception_type == 1:
            active.add(service_id)
        elif exception_type == 2:
            active.discard(service_id)
        else:
            raise ServiceProfileError(
                "malformed_calendar", "calendar exception type is invalid")
    return active


def read_service_tables(path: Path, *,
                        deadline_seconds: float = DEFAULT_DEADLINE_SECONDS,
                        monotonic: Callable[[], float] = time.monotonic) -> dict[str, object]:
    """Read the fixed aggregates a profile is derived from: the heavy part.

    The result is plain JSON-ready data, so it can be computed once (on
    GitHub, when the timetable is built) and compared later without the
    database.
    """
    started = monotonic()
    deadline = started + deadline_seconds
    connection = _open_database(path, deadline, monotonic)
    durations: list[float] = []
    try:
        volume_sql, journey_identity = _volume_query(connection)
        volume_rows, elapsed = _timed_rows(
            connection, volume_sql, deadline, monotonic)
        durations.append(elapsed)
        calendar_rows, elapsed = _timed_rows(
            connection, CALENDAR_SQL, deadline, monotonic)
        durations.append(elapsed)
        exception_rows, elapsed = _timed_rows(
            connection, CALENDAR_DATES_SQL, deadline, monotonic)
        durations.append(elapsed)
        shape_rows, elapsed = _timed_rows(
            connection, SHAPES_SQL, deadline, monotonic)
        durations.append(elapsed)
    finally:
        connection.close()
    return {
        "version": SERVICE_SUMMARY_VERSION,
        "journey_identity": journey_identity,
        "volumes": [[
            str(row["service_id"] or ""), str(row["operator"]), str(row["route"]),
            int(row["direction_id"]), int(row["trips"]), int(row["stop_times"]),
            int(row["duplicate_trips"] or 0),
            (int(row["journey"])
             if "journey" in row.keys() and row["journey"] is not None else None),
        ] for row in volume_rows],
        "calendars": [[row["service_id"], *(row[field] for field in WEEKDAYS),
                       row["start_date"], row["end_date"]] for row in calendar_rows],
        "exceptions": [[row["service_id"], row["date"], row["exception_type"]]
                       for row in exception_rows],
        # A digest stands in for each shape's points, which is all a
        # comparison needs and keeps the summary small.
        "shapes": [[str(operator), str(route), int(direction),
                    hashlib.sha256(str(points).encode("utf-8")).hexdigest()]
                   for operator, route, direction, points in shape_rows
                   if points is not None],
        "query_seconds": round(monotonic() - started, 3),
        "peak_query_seconds": round(max(durations, default=0.0), 3),
    }


def _checked_tables(tables: object) -> dict[str, object]:
    """Refuse a summary that isn't the shape read_service_tables writes."""
    if (not isinstance(tables, dict) or tables.get("version") != SERVICE_SUMMARY_VERSION
            or tables.get("journey_identity") not in {"canonical_schedule", "database_rows"}
            or not all(isinstance(tables.get(key), list)
                       for key in ("volumes", "calendars", "exceptions", "shapes"))
            or not all(isinstance(row, list) and len(row) == 8 for row in tables["volumes"])
            or not all(isinstance(row, list) and len(row) == 10 for row in tables["calendars"])
            or not all(isinstance(row, list) and len(row) == 3 for row in tables["exceptions"])
            or not all(isinstance(row, list) and len(row) == 4 for row in tables["shapes"])):
        raise ServiceProfileError(
            "invalid_service_summary", "timetable service summary is not usable")
    return tables


def build_service_profile(path: Path, *, start_date: date,
                          policy: AcceptancePolicy = DEFAULT_POLICY,
                          deadline_seconds: float = DEFAULT_DEADLINE_SECONDS,
                          monotonic: Callable[[], float] = time.monotonic) -> ServiceProfile:
    """Read fixed aggregates once, then derive dated service entirely in Python."""
    started = monotonic()
    tables = read_service_tables(
        path, deadline_seconds=deadline_seconds, monotonic=monotonic)
    return profile_from_tables(
        tables, start_date=start_date, policy=policy,
        deadline_seconds=deadline_seconds - (monotonic() - started),
        monotonic=monotonic)


def profile_from_tables(tables: Mapping[str, object], *, start_date: date,
                        policy: AcceptancePolicy = DEFAULT_POLICY,
                        deadline_seconds: float = DEFAULT_DEADLINE_SECONDS,
                        monotonic: Callable[[], float] = time.monotonic) -> ServiceProfile:
    """Derive dated service from a timetable's aggregates: no database needed."""
    tables = _checked_tables(tables)
    deadline = monotonic() + deadline_seconds
    journey_identity = str(tables["journey_identity"])
    volume_rows = [dict(zip(
        ("service_id", "operator", "route", "direction_id", "trips",
         "stop_times", "duplicate_trips", "journey"), row)) for row in tables["volumes"]]
    calendar_rows = [dict(zip(("service_id", *WEEKDAYS, "start_date", "end_date"), row))
                     for row in tables["calendars"]]
    exception_rows = [dict(zip(("service_id", "date", "exception_type"), row))
                      for row in tables["exceptions"]]

    volumes: dict[str, list[TripVolume]] = defaultdict(list)
    for row in volume_rows:
        service_id = str(row["service_id"] or "")
        if not service_id:
            raise ServiceProfileError(
                "malformed_calendar", "trip has no service identity")
        volumes[service_id].append(TripVolume(
            operator=str(row["operator"]),
            route=str(row["route"]),
            direction=int(row["direction_id"]),
            trips=int(row["trips"]),
            stop_times=int(row["stop_times"]),
            duplicate_trips=int(row["duplicate_trips"] or 0),
            journey=(int(row["journey"]) if row["journey"] is not None else None),
        ))

    exceptions: dict[date, dict[str, int]] = defaultdict(dict)
    latest_date = start_date + timedelta(days=policy.minimum_forward_days - 1)
    calendars: list[tuple[str, date, date, tuple[int, ...]]] = []
    for row in calendar_rows:
        service_id = str(row["service_id"] or "")
        start = _parse_service_date(row["start_date"], "calendar start")
        end = _parse_service_date(row["end_date"], "calendar end")
        try:
            weekday_values = [int(row[field]) for field in WEEKDAYS]
        except (TypeError, ValueError) as exc:
            raise ServiceProfileError(
                "malformed_calendar", "calendar weekday flag is invalid") from exc
        if not service_id or start > end \
                or any(value not in {0, 1} for value in weekday_values):
            raise ServiceProfileError(
                "malformed_calendar", "calendar service definition is invalid")
        # Parsed once here, not once per calendar per day: that repeated
        # parsing was nine-tenths of the comparison's time.
        calendars.append((service_id, start, end, tuple(weekday_values)))
        latest_date = max(
            latest_date,
            end)
    latest_edition_starts: dict[str, date] = {}
    for service_id, start, _end, _days in calendars:
        for volume in volumes.get(service_id, ()):
            if start > latest_edition_starts.get(volume.operator, date.min):
                latest_edition_starts[volume.operator] = start
    for row in exception_rows:
        service_day = _parse_service_date(row["date"], "calendar exception")
        service_id = str(row["service_id"] or "")
        try:
            exception_type = int(row["exception_type"])
        except (TypeError, ValueError) as exc:
            raise ServiceProfileError(
                "malformed_calendar", "calendar exception type is invalid") from exc
        if not service_id or service_id in exceptions[service_day] \
                or exception_type not in {1, 2}:
            raise ServiceProfileError(
                "malformed_calendar", "calendar exception identity is invalid")
        exceptions[service_day][service_id] = exception_type
        latest_date = max(latest_date, service_day)

    requested_horizon = max(
        policy.minimum_forward_days,
        (latest_date - start_date).days + 1,
    )
    horizon_days = min(policy.maximum_forward_days, requested_horizon)
    route_shapes: dict[tuple[str, str, int], set[str]] = defaultdict(set)
    for operator, route, direction, digest in tables["shapes"]:
        route_shapes[(str(operator), str(route), int(direction))].add(str(digest))

    operator_totals: dict[str, dict[str, int]] = defaultdict(
        lambda: {"trips": 0, "stop_times": 0})
    route_totals: dict[tuple[str, str], dict[str, int]] = defaultdict(
        lambda: {"trips": 0, "stop_times": 0})
    route_direction_totals: dict[tuple[str, str, int], dict[str, int]] = defaultdict(
        lambda: {"trips": 0, "stop_times": 0})
    daily: list[dict[str, object]] = []
    for offset in range(horizon_days):
        if monotonic() >= deadline:
            raise ServiceProfileError(
                "database_profile_timeout", "timetable comparison exceeded its deadline")
        service_day = start_date + timedelta(days=offset)
        active = _active_services(service_day, calendars, exceptions)
        trips = stop_times = 0
        routes: set[tuple[str, str]] = set()
        # Per-route trips for the near-term days, for like-for-like comparisons.
        route_trips: dict[tuple[str, str], int] = defaultdict(int)
        day_operators: dict[str, dict[str, int]] = defaultdict(
            lambda: {"trips": 0, "stop_times": 0})
        # The same public journey can be listed under several calendars that
        # are all active today. It runs once, so it is counted once; the
        # surplus is recorded so duplicated candidates are refused explicitly.
        seen_journeys: set[int] = set()
        day_duplicates: dict[str, int] = defaultdict(int)
        for service_id in sorted(active):
            for volume in volumes.get(service_id, ()):
                if volume.journey is not None:
                    if volume.journey in seen_journeys:
                        day_duplicates[volume.operator] += 1
                        continue
                    seen_journeys.add(volume.journey)
                trips += volume.trips
                stop_times += volume.stop_times
                routes.add((volume.operator, volume.route))
                for target in (day_operators[volume.operator],):
                    target["trips"] += volume.trips
                    target["stop_times"] += volume.stop_times
                if offset < policy.near_term_days:
                    route_trips[(volume.operator, volume.route)] += volume.trips
                    for target in (
                        operator_totals[volume.operator],
                        route_totals[(volume.operator, volume.route)],
                        route_direction_totals[(
                            volume.operator, volume.route, volume.direction)],
                    ):
                        target["trips"] += volume.trips
                        target["stop_times"] += volume.stop_times
        daily.append({
            "date": service_day.isoformat(),
            "trips": trips,
            "stop_times": stop_times,
            "routes": routes,
            "route_trips": dict(route_trips),
            "operators": dict(day_operators),
            "duplicates": dict(day_duplicates),
            "active_service_ids": len(active),
        })
    return ServiceProfile(
        start_date=start_date,
        horizon_days=horizon_days,
        daily=daily,
        operator_totals=dict(operator_totals),
        route_totals=dict(route_totals),
        route_direction_totals=dict(route_direction_totals),
        route_shapes=dict(route_shapes),
        query_seconds=float(tables.get("query_seconds") or 0.0),
        peak_query_seconds=float(tables.get("peak_query_seconds") or 0.0),
        duplicate_trips_removed=sum(
            volume.duplicate_trips
            for service_volumes in volumes.values()
            for volume in service_volumes
        ),
        journey_identity=journey_identity,
        cross_calendar_duplicates=sum(
            sum(day["duplicates"].values())
            for day in daily[:policy.near_term_days]),
        latest_edition_starts=latest_edition_starts,
    )


def _minimum(current: int, ratio: float) -> int:
    return math.ceil(current * ratio)


def _gate(metric: str, current: int, candidate: int, ratio: float,
          **identity: object) -> dict[str, object]:
    minimum = _minimum(current, ratio) if current > 0 else 0
    return {
        **identity,
        "metric": metric,
        "current": current,
        "candidate": candidate,
        "minimum": minimum,
        "ratio": round(candidate / current, 6) if current else None,
        "passed": candidate >= minimum,
    }


def _biggest_losses(live_day: Mapping[str, object], new_day: Mapping[str, object],
                    metric: str, limit: int = 5) -> list[dict[str, object]]:
    """The operators losing the most service on one day, worst first."""
    live = live_day.get("operators") or {}
    new = new_day.get("operators") or {}
    losses = []
    for operator, volume in live.items():
        current = int(volume.get(metric, 0))
        candidate = int(new.get(operator, {}).get(metric, 0))
        if candidate < current:
            losses.append({"operator": str(operator), "current": current,
                           "candidate": candidate})
    losses.sort(key=lambda item: (item["candidate"] - item["current"], item["operator"]))
    return losses[:limit]


def _compatible_transfers(current: ServiceProfile, candidate: ServiceProfile,
                          operator: str,
                          used: set[tuple[str, str, int]]) \
        -> tuple[dict[str, int], list[dict[str, object]]]:
    transferred = {"trips": 0, "stop_times": 0}
    warnings: list[dict[str, object]] = []
    for live_key, live_volume in current.route_direction_totals.items():
        live_operator, route, direction = live_key
        if live_operator != operator:
            continue
        live_shapes = current.route_shapes.get(live_key, set())
        if not live_shapes:
            continue
        matches = []
        for candidate_key, candidate_volume in candidate.route_direction_totals.items():
            candidate_operator, candidate_route, candidate_direction = candidate_key
            if candidate_operator == operator or candidate_key in used:
                continue
            if candidate_route != route or candidate_direction != direction:
                continue
            if live_shapes.isdisjoint(candidate.route_shapes.get(candidate_key, set())):
                continue
            matches.append((candidate_key, candidate_volume))
        if not matches:
            continue
        candidate_key, candidate_volume = max(
            matches, key=lambda item: int(item[1]["stop_times"]))
        used.add(candidate_key)
        for metric in ("trips", "stop_times"):
            transferred[metric] += min(
                int(live_volume[metric]), int(candidate_volume[metric]))
        warnings.append({
            "code": "operator_transfer",
            "from_operator": operator,
            "to_operator": candidate_key[0],
            "route": route,
            "direction": direction,
            "trips": min(int(live_volume["trips"]),
                         int(candidate_volume["trips"])),
            "stop_times": min(int(live_volume["stop_times"]),
                              int(candidate_volume["stop_times"])),
        })
    return transferred, warnings


ALLOWANCES_FILE = Path(__file__).resolve().with_name("timetable_allowances.json")


def forward_coverage_allowances(today: date | None = None,
                                path: Path | None = None) -> list[dict]:
    """Reviewed allowances for forward-coverage failures that are still in force.

    Each entry names a known source fault and who approved it. It only ever
    applies to forward-coverage dates on or after its ``from_date``; near-term
    checks and earlier dates are never relaxed. It lapses by itself (#138): at
    its hard ``expires`` date, and, when it names ``lapses_when_edition_after``
    for an ``operator``, as soon as the candidate has an edition of that
    operator starting after that date (checked in compare_service_profiles)."""
    today = today or bristol_today()
    try:
        entries = json.loads((path or ALLOWANCES_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    active = []
    for entry in entries if isinstance(entries, list) else []:
        try:
            if (entry.get("kind") == "forward_coverage"
                    and all(entry.get(key) for key in ("reason", "reference", "approved_by", "operator"))
                    and today <= date.fromisoformat(entry["expires"])):
                active.append(dict(entry, from_date=date.fromisoformat(entry["from_date"])))
        except (AttributeError, KeyError, TypeError, ValueError):
            continue
    return active


def allowance_lapsed_by_edition(entry: Mapping, candidate: "ServiceProfile") -> bool:
    """The fault an allowance covers is gone: the operator has a later edition."""
    after = entry.get("lapses_when_edition_after")
    operator = entry.get("operator")
    if not after or not operator:
        return False
    latest = candidate.latest_edition_starts.get(str(operator))
    return latest is not None and latest > date.fromisoformat(str(after))


def compare_service_profiles(current: ServiceProfile, candidate: ServiceProfile,
                             *, policy: AcceptancePolicy = DEFAULT_POLICY,
                             provisional_requirements: Iterable[dict] = (),
                             allowances: Iterable[dict] | None = None) -> dict[str, object]:
    allowances = [entry for entry in
                  (forward_coverage_allowances() if allowances is None else allowances)
                  if not allowance_lapsed_by_edition(entry, candidate)]
    if current.start_date != candidate.start_date:
        raise ServiceProfileError(
            "profile_identity_mismatch", "service profiles use different start dates")
    if len(current.daily) < policy.minimum_forward_days \
            or len(candidate.daily) < policy.minimum_forward_days:
        raise ServiceProfileError(
            "future_coverage_short", "service profile does not cover the required horizon")

    near_term: list[dict[str, object]] = []
    failures: list[dict[str, object]] = []
    for offset in range(policy.near_term_days):
        live_day = current.daily[offset]
        new_day = candidate.daily[offset]
        for metric in ("trips", "stop_times"):
            gate = _gate(
                metric, int(live_day[metric]), int(new_day[metric]),
                policy.daily_ratio, kind="near_term_day",
                date=live_day["date"])
            near_term.append(gate)
            if not gate["passed"] and len(failures) < MAX_RECORDED_FAILURES:
                failures.append(dict(gate, operators=_biggest_losses(
                    live_day, new_day, metric)))

    totals: list[dict[str, object]] = []
    for metric in ("trips", "stop_times"):
        live_total = sum(int(day[metric]) for day in current.daily[:policy.near_term_days])
        candidate_total = sum(
            int(day[metric]) for day in candidate.daily[:policy.near_term_days])
        gate = _gate(
            metric, live_total, candidate_total,
            policy.near_term_total_ratio, kind="near_term_total",
            days=policy.near_term_days)
        totals.append(gate)
        if not gate["passed"] and len(failures) < MAX_RECORDED_FAILURES:
            failures.append(gate)

    live_routes = {
        route for day in current.daily[:policy.near_term_days]
        for route in day["routes"]
    }
    candidate_routes = {
        route for day in candidate.daily[:policy.near_term_days]
        for route in day["routes"]
    }
    covered_routes = live_routes.intersection(candidate_routes)
    for live_operator, route in live_routes - covered_routes:
        live_directions = {
            direction: shapes
            for (operator, route_name, direction), shapes
            in current.route_shapes.items()
            if operator == live_operator and route_name == route
        }
        if live_directions and all(any(
                candidate_route == route
                and candidate_direction == direction
                and candidate_operator != live_operator
                and not shapes.isdisjoint(candidate_shapes)
                for (candidate_operator, candidate_route, candidate_direction),
                candidate_shapes in candidate.route_shapes.items()
            ) for direction, shapes in live_directions.items()):
            covered_routes.add((live_operator, route))
    route_gate = _gate(
        "operator_routes", len(live_routes), len(covered_routes),
        policy.route_coverage_ratio, kind="route_coverage",
        candidate_total=len(candidate_routes),
        missing=len(live_routes - covered_routes))

    live_stop_times = sum(
        int(day["stop_times"]) for day in current.daily[:policy.near_term_days])
    substantial_minimum = _minimum(
        live_stop_times, policy.substantial_operator_share)
    operators: list[dict[str, object]] = []
    warnings: list[dict[str, object]] = []
    used_transfers: set[tuple[str, str, int]] = set()
    for operator, live_volume in sorted(current.operator_totals.items()):
        if int(live_volume["stop_times"]) < substantial_minimum:
            continue
        candidate_volume = candidate.operator_totals.get(
            operator, {"trips": 0, "stop_times": 0})
        transferred, transfer_warnings = _compatible_transfers(
            current, candidate, operator, used_transfers)
        adjusted = {
            metric: int(candidate_volume[metric]) + int(transferred[metric])
            for metric in ("trips", "stop_times")
        }
        operator_result = {
            "operator": operator,
            "substantial_minimum_stop_times": substantial_minimum,
            "transferred": transferred,
            "gates": [],
        }
        for metric in ("trips", "stop_times"):
            gate = _gate(
                metric, int(live_volume[metric]), adjusted[metric],
                policy.substantial_operator_ratio, kind="operator",
                operator=operator,
                direct_candidate=int(candidate_volume[metric]),
                compatible_transfer=int(transferred[metric]))
            operator_result["gates"].append(gate)
            if not gate["passed"] and len(failures) < MAX_RECORDED_FAILURES:
                failures.append(gate)
        if transfer_warnings and all(
                bool(gate["passed"]) for gate in operator_result["gates"]):
            warnings.extend(transfer_warnings)
        operators.append(operator_result)

    # An operator vanishing entirely is invisible to the share-based gates when
    # it is small, yet every local operator must stay in the public audit.
    # Report it as a warning so it is alerted, without stalling every other
    # operator's update behind one publisher's upstream gap.
    for operator, live_volume in sorted(current.operator_totals.items()):
        if int(live_volume["trips"]) <= 0:
            continue
        if int(candidate.operator_totals.get(operator, {}).get("trips", 0)) > 0:
            continue
        routes = sorted(route for op, route in live_routes if op == operator)
        transferred = all(
            (operator, route) in covered_routes for route in routes) and routes
        if transferred:
            continue
        warnings.append({
            "code": "operator_missing", "operator": operator,
            "current": int(live_volume["trips"]), "candidate": 0,
            "metric": "trips", "routes": routes[:20],
        })

    if not route_gate["passed"] and len(failures) < MAX_RECORDED_FAILURES:
        failures.append(route_gate)

    # A journey listed more than once on the same day is duplicated data, not
    # extra service. The builder removes these for every operator, so any left
    # in a candidate means the source changed shape and needs a human look.
    duplicate_gates = []
    by_operator: dict[str, list[dict[str, object]]] = defaultdict(list)
    for day in candidate.daily:
        for operator, count in sorted(day.get("duplicates", {}).items()):
            if count:
                by_operator[operator].append({"date": day["date"], "candidate": count})
    for operator, days in sorted(by_operator.items()):
        gate = {"kind": "duplicate_journeys", "operator": operator,
                "metric": "duplicate_trips", "days": len(days),
                "examples": days[:5], "passed": False}
        duplicate_gates.append(gate)
    if duplicate_gates:
        worst = max(duplicate_gates, key=lambda gate: sum(
            int(day["candidate"]) for day in gate["examples"]))
        failures.insert(0, dict(worst, date=worst["examples"][0]["date"],
                                candidate=worst["examples"][0]["candidate"]))

    # Inflation, like for like: for each operator and near-term day, compare
    # only the routes that both timetables run that day. A route the live
    # timetable does not run that day (a new route, or one the live timetable
    # has already ended) is left out of that day's comparison rather than
    # excusing the whole day, so a doubled route is still caught on a day
    # when a new route also appears.
    inflation = []
    for operator in sorted(current.operator_totals):
        if int(current.operator_totals[operator]["stop_times"]) < substantial_minimum:
            continue
        days = []
        for offset in range(policy.near_term_days):
            live_routes_today = {route: trips for (op, route), trips
                                 in current.daily[offset].get("route_trips", {}).items()
                                 if op == operator}
            new_routes_today = {route: trips for (op, route), trips
                                in candidate.daily[offset].get("route_trips", {}).items()
                                if op == operator}
            shared = sorted(set(live_routes_today) & set(new_routes_today))
            live_trips = sum(live_routes_today[route] for route in shared)
            new_trips = sum(new_routes_today[route] for route in shared)
            if live_trips and new_trips > live_trips * policy.inflation_ratio:
                days.append({"date": current.daily[offset]["date"],
                             "current": live_trips, "candidate": new_trips,
                             "routes": shared[:10]})
        gate = {"kind": "operator_inflation", "operator": operator,
                "metric": "trips", "days": len(days),
                "ratio_limit": policy.inflation_ratio, "examples": days[:5],
                "comparison": "routes both timetables run that day",
                "passed": len(days) < policy.inflation_days}
        inflation.append(gate)
        if not gate["passed"] and len(failures) < MAX_RECORDED_FAILURES:
            failures.append(dict(gate, date=days[0]["date"], current=days[0]["current"],
                                 candidate=days[0]["candidate"]))

    forward: list[dict[str, object]] = []
    pending = {(item['date'], item['metric']): item for item in provisional_requirements}
    provisional = {}

    def record_forward(gate, live_day=None, new_day=None):
        if gate['passed']:
            return
        day = date.fromisoformat(str(gate['date']))
        # The gate is network-wide. Only waive a loss attributable to the
        # named operator alone. A carried floor has no per-operator baseline.
        allowed = None
        metric = gate["metric"]
        if (gate.get("kind") == "forward_coverage" and live_day and new_day
                and gate["current"] == live_day[metric]):
            losses = _biggest_losses(live_day, new_day, metric, limit=2)
            if len(losses) == 1:
                allowed = next((entry for entry in allowances
                                if entry.get("operator") == losses[0]["operator"]
                                and day >= entry["from_date"]), None)
        if ((day - candidate.start_date).days > policy.provisional_holiday_lead_days
                and special_service_date(day)):
            warning = dict(gate, code='provisional_holiday_coverage',
                           review_by=(day-timedelta(days=policy.provisional_holiday_lead_days)).isoformat())
            key = (gate['date'], gate['metric'])
            if int(warning['minimum']) >= int(provisional.get(key, {}).get('minimum', 0)):
                provisional[key] = warning
        elif allowed is not None:
            # A reviewed, dated allowance (timetable_allowances.json); only
            # dates on or after its from_date, and only until it expires.
            warnings.append(dict(gate, code='forward_coverage_allowed', operator=allowed['operator'],
                                 reference=allowed['reference'], expires=allowed['expires']))
        elif len(failures) < MAX_RECORDED_FAILURES:
            failures.append(gate)
    forward_days = min(len(current.daily), len(candidate.daily))
    for offset in range(policy.near_term_days, forward_days):
        live_day = current.daily[offset]
        new_day = candidate.daily[offset]
        for metric in ("trips", "stop_times"):
            if int(live_day[metric]) <= 0:
                continue
            gate = _gate(
                metric, int(live_day[metric]), int(new_day[metric]),
                policy.forward_coverage_ratio, kind="forward_coverage",
                date=live_day["date"])
            previous = pending.get((gate['date'], metric))
            if previous and int(previous['minimum']) > int(gate['minimum']):
                gate.update(minimum=previous['minimum'], current=previous['current'],
                            ratio=round(int(new_day[metric])/int(previous['current']), 6),
                            passed=int(new_day[metric]) >= int(previous['minimum']))
            record_forward(gate, live_day, new_day)
            forward.append(gate)

    # Carry the original floor across updates: a sparse accepted holiday must
    # not become its own evidence of adequate coverage on the next comparison.
    by_date = {day['date']: day for day in candidate.daily}
    for (day, metric), previous in pending.items():
        if date.fromisoformat(day) < candidate.start_date:
            continue
        count = int(by_date.get(day, {}).get(metric, 0))
        gate = dict(previous, candidate=count,
                    ratio=round(count/int(previous['current']), 6),
                    passed=count >= int(previous['minimum']))
        record_forward(gate)
    warnings.extend(provisional.values())

    if failures:
        first = failures[0]
        kind = str(first.get("kind"))
        if kind == "duplicate_journeys":
            code = "candidate_duplicate_journeys"
        elif kind == "operator_inflation":
            code = "candidate_service_inflation"
        elif kind == "operator":
            code = "candidate_operator_collapse"
        elif kind == "forward_coverage":
            code = "candidate_future_coverage_cliff"
        else:
            code = "candidate_service_collapse"
        context = {
            key: first[key]
            for key in (
                "kind", "metric", "date", "operator", "current",
                "candidate", "minimum", "ratio", "operators",
            ) if key in first
        }
        context["policy_version"] = policy.version
        context["days"] = first.get("days")
        context = {key: value for key, value in context.items() if value is not None}
        messages = {
            "candidate_duplicate_journeys":
                "candidate lists the same journey more than once on one day",
            "candidate_service_inflation":
                "candidate usable service is inflated beyond the live timetable",
        }
        raise ServiceProfileError(
            code, messages.get(code, "candidate usable service is below the safe minimum"),
            context)

    worst_forward = sorted(
        forward,
        key=lambda gate: float(gate["ratio"])
        if gate["ratio"] is not None else 1.0,
    )[:10]
    return {
        "policy": policy.record(),
        "current_profile": current.summary(),
        "candidate_profile": candidate.summary(),
        "near_term_daily": near_term,
        "near_term_totals": totals,
        "route_coverage": route_gate,
        "operators": operators,
        "inflation": inflation,
        "duplicates": duplicate_gates,
        "forward_worst": worst_forward,
        "warnings": warnings,
        "status": "pass",
    }


def compare_databases(current_path: Path, candidate_path: Path, *,
                      start_date: date | None = None,
                      policy: AcceptancePolicy = DEFAULT_POLICY,
                      deadline_seconds: float = DEFAULT_DEADLINE_SECONDS,
                      provisional_requirements: Iterable[dict] = (),
                      monotonic: Callable[[], float] = time.monotonic) -> dict[str, object]:
    """Build both profiles under one deadline and apply the recorded policy."""
    effective_start = start_date or bristol_today()
    started = monotonic()
    current = build_service_profile(
        current_path,
        start_date=effective_start,
        policy=policy,
        deadline_seconds=deadline_seconds,
        monotonic=monotonic,
    )
    remaining = deadline_seconds - (monotonic() - started)
    if remaining <= 0:
        raise ServiceProfileError(
            "database_profile_timeout", "timetable comparison exceeded its deadline")
    candidate = build_service_profile(
        candidate_path,
        start_date=effective_start,
        policy=policy,
        deadline_seconds=remaining,
        monotonic=monotonic,
    )
    result = compare_service_profiles(current, candidate, policy=policy,
                                      provisional_requirements=provisional_requirements)
    result["duration_seconds"] = round(monotonic() - started, 3)
    return result


def compare_service_summaries(current: Mapping[str, object], candidate: Mapping[str, object], *,
                              start_date: date | None = None,
                              policy: AcceptancePolicy = DEFAULT_POLICY,
                              deadline_seconds: float = DEFAULT_DEADLINE_SECONDS,
                              provisional_requirements: Iterable[dict] = (),
                              monotonic: Callable[[], float] = time.monotonic) -> dict[str, object]:
    """compare_databases, from two timetables' summaries instead of the files."""
    effective_start = start_date or bristol_today()
    started = monotonic()
    profiles = [
        profile_from_tables(tables, start_date=effective_start, policy=policy,
                            deadline_seconds=deadline_seconds, monotonic=monotonic)
        for tables in (current, candidate)
    ]
    result = compare_service_profiles(*profiles, policy=policy,
                                      provisional_requirements=provisional_requirements)
    result["duration_seconds"] = round(monotonic() - started, 3)
    return result


def write_service_summary(path: Path, tables: Mapping[str, object]) -> None:
    """Save a timetable's summary as compact, deterministic gzipped JSON."""
    data = json.dumps(_checked_tables(dict(tables)), separators=(",", ":"),
                      sort_keys=True).encode("utf-8")
    with open(path, "wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as output:
        output.write(data)


def load_service_summary(path: Path) -> dict[str, object]:
    try:
        if path.stat().st_size > MAX_SERVICE_SUMMARY_BYTES:
            raise ServiceProfileError(
                "invalid_service_summary", "timetable service summary is too large")
        with gzip.open(path, "rb") as source:
            data = source.read(16 * MAX_SERVICE_SUMMARY_BYTES + 1)
        if len(data) > 16 * MAX_SERVICE_SUMMARY_BYTES:
            raise ServiceProfileError(
                "invalid_service_summary", "timetable service summary expands too far")
        return _checked_tables(json.loads(data.decode("utf-8")))
    except (OSError, EOFError, ValueError) as exc:
        raise ServiceProfileError(
            "invalid_service_summary", "timetable service summary is unreadable") from exc


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    summarise = commands.add_parser(
        "summarise", help="write a timetable's service summary (the heavy read)")
    summarise.add_argument("database", type=Path)
    summarise.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    tables = read_service_tables(args.database, deadline_seconds=30 * 60)
    write_service_summary(args.output, tables)
    print(f"{args.output.name}: {args.output.stat().st_size} bytes, "
          f"{len(tables['volumes'])} journeys, read in {tables['query_seconds']}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
