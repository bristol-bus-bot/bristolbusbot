"""Match SIRI vehicle activity to a scheduled GTFS journey.

Candidates are scoped by operator, route, direction, service day and origin
time. Position data rejects candidates whose stop sequence does not pass near
the vehicle. The optional exact journey-code tier is disabled by default
because some operators publish journey references that are not GTFS codes.

Early-morning searches also consider after-midnight GTFS times from the
previous service day. Calendar-date additions and removals are applied before
matching. Ambiguous or geographically implausible candidates are left
unmatched.
"""
from __future__ import annotations

from collections.abc import Container
from dataclasses import dataclass
from datetime import datetime, timedelta

from .geo import haversine_m

# A matched trip must pass near the reported vehicle position.
MAX_MATCH_DISTANCE_M = 3000.0
DIAGNOSTIC_CANDIDATE_SCAN_LIMIT = 50
DIAGNOSTIC_ALTERNATIVE_LIMIT = 3

DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]

# Schedule rows returned to callers, everywhere in the collector:
# (stop_sequence, departure_time, timepoint, stop_code, stop_lat, stop_lon,
#  stop_name, arrival_time, pickup_type): later fields are appended at the end
#  so index-based consumers stay valid
_SCHEDULE_SQL = """
    SELECT st.stop_sequence, st.departure_time, st.timepoint,
           s.stop_code, s.stop_lat, s.stop_lon, s.stop_name,
           st.arrival_time, st.pickup_type
    FROM stop_times st
    JOIN stops s ON st.stop_id = s.stop_id
    WHERE st.trip_id = ?
    ORDER BY st.stop_sequence ASC
"""


@dataclass
class Match:
    trip_id: str
    route_short_name: str
    schedule: list  # rows as above
    tier: str       # 'exact' | 'fuzzy'


def _direction_id(direction_ref: str | None) -> int | None:
    dr = (direction_ref or "").lower().strip()
    if dr == "outbound":
        return 0
    if dr == "inbound":
        return 1
    return None


def _schedule_for(cur, trip_id: str) -> list:
    cur.execute(_SCHEDULE_SQL, (trip_id,))
    return cur.fetchall()


def _reversed_endpoints(cur, trip_id: str, origin_ref: str | None,
                        destination_ref: str | None) -> bool:
    """Reject only a proven reverse pair, not unknown refs or short workings.

    SIRI may identify a stop by its ATCO id or public stop code. Distinct
    endpoints are required: circular trips cannot establish a reversal.
    """
    if not origin_ref or not destination_ref:
        return False
    endpoints = []
    for order in ("ASC", "DESC"):
        cur.execute(f"""
            SELECT s.stop_id, s.stop_code FROM stop_times st
            JOIN stops s ON s.stop_id=st.stop_id
            WHERE st.trip_id=? ORDER BY st.stop_sequence {order} LIMIT 1
        """, (trip_id,))
        row = cur.fetchone()
        endpoints.append({str(value) for value in row if value} if row else set())
    first, last = endpoints
    return (first.isdisjoint(last) and origin_ref in last
            and destination_ref in first)


def match_exact(cur, operator_noc: str, journey_ref: str,
                origin_local: datetime | None = None,
                line_name: str = "", origin_ref: str | None = None,
                destination_ref: str | None = None,
                vehicle_pos: tuple[float, float] | None = None) -> Match | None:
    """Tier 0: trips.vehicle_journey_code. Only meaningful for operators whose
    SIRI DatedVehicleJourneyRef is a real journey code (not the HHMM start).
    An HHMM-shaped ref ('1115') is refused outright: it would collide with
    unrelated codes."""
    ref = (journey_ref or "").strip()
    if not ref or not operator_noc or (len(ref) == 4 and ref.isdigit()):
        return None
    service_days = [(origin_local, False)] if origin_local else [(None, False)]
    if origin_local and origin_local.hour < 6:
        service_days.append((origin_local - timedelta(days=1), True))
    for service_day, post_midnight_only in service_days:
        active_sql = ""
        line_sql = "AND r.route_short_name = ?" if line_name else ""
        params: list[object] = [ref, operator_noc]
        if line_name:
            params.append(line_name)
        if service_day:
            date_str = service_day.strftime("%Y%m%d")
            day_col = DAYS[service_day.weekday()]
            active_sql = f"""
               AND (
                   EXISTS (
                       SELECT 1 FROM calendar c
                       WHERE c.service_id=t.service_id
                         AND c.{day_col}=1
                         AND c.start_date<=? AND c.end_date>=?
                         AND NOT EXISTS (
                             SELECT 1 FROM calendar_dates removed
                             WHERE removed.service_id=t.service_id
                               AND removed.date=? AND removed.exception_type=2
                         )
                   )
                   OR EXISTS (
                       SELECT 1 FROM calendar_dates added
                       WHERE added.service_id=t.service_id
                         AND added.date=? AND added.exception_type=1
                   )
               )
            """
            params.extend([date_str, date_str, date_str, date_str])
        cur.execute(
            f"""SELECT t.trip_id, r.route_short_name
                FROM trips t
                JOIN routes r ON t.route_id = r.route_id
                JOIN agency a ON r.agency_id = a.agency_id
                WHERE t.vehicle_journey_code = ? AND a.agency_noc = ?
                {line_sql}
                {active_sql}
                ORDER BY t.trip_id""",
            params,
        )
        for trip_id, route_short_name in cur.fetchall():
            schedule = _schedule_for(cur, trip_id)
            if not schedule:
                continue
            first_secs = _gtfs_secs(schedule[0][1])
            if post_midnight_only:
                if first_secs is None or first_secs < 86400:
                    continue
            elif origin_local and origin_local.hour < 6:
                if first_secs is not None and first_secs >= 86400:
                    continue
            if vehicle_pos is not None and not _route_near(schedule, *vehicle_pos):
                continue
            if _reversed_endpoints(cur, trip_id, origin_ref, destination_ref):
                continue
            return Match(trip_id=trip_id, route_short_name=route_short_name,
                         schedule=schedule, tier="exact")
    return None


def _gtfs_secs(t: str) -> int | None:
    try:
        h, m, sec = t.split(":")
        return int(h) * 3600 + int(m) * 60 + int(sec)
    except (ValueError, AttributeError):
        return None


def _route_near(schedule: list, lat: float, lon: float) -> bool:
    """Does this trip pass within MAX_MATCH_DISTANCE_M of the vehicle?"""
    distance = _nearest_route_distance(schedule, lat, lon)
    return distance is not None and distance <= MAX_MATCH_DISTANCE_M


def _nearest_route_distance(
        schedule: list, lat: float, lon: float) -> float | None:
    distances = [
        haversine_m(lat, lon, row[4], row[5])
        for row in schedule
        if row[4] is not None and row[5] is not None
    ]
    return min(distances) if distances else None


def _departure_windows(origin_local: datetime):
    """Keep the +/-10 minute window on one service-day time axis at midnight."""
    seconds = origin_local.hour * 3600 + origin_local.minute * 60 + origin_local.second
    def clock(value):
        hours, remainder = divmod(max(0, value), 3600)
        minutes, seconds = divmod(remainder, 60)
        return f"{hours:02d}:{minutes:02d}:{seconds:02d}"
    offsets = [0, -1] if origin_local.hour < 6 else [0]
    if seconds + 600 >= 86400:
        offsets.append(1)
    windows = []
    for offset in offsets:
        service_day = origin_local + timedelta(days=offset)
        target = seconds - offset * 86400
        windows.append((clock(target - 600), clock(target + 600),
                        DAYS[service_day.weekday()], service_day.strftime("%Y%m%d"), target))
    return windows


def match_fuzzy(cur, operator_noc: str, line_name: str, direction_ref: str | None,
                origin_local: datetime,
                vehicle_pos: tuple[float, float] | None = None,
                origin_ref: str | None = None,
                destination_ref: str | None = None,
                taken_trips: Container[str] = ()) -> Match | None:
    """Tier 1: fuzzy matching, with deterministic
    candidate selection (nearest departure-time gap) and, when vehicle_pos
    is given, a route-proximity gate (see module docstring).

    ``taken_trips`` are journeys another bus is already following. When the
    chosen journey is one of them the bus is left unmatched: a fuzzy match
    never puts a second bus on a journey (planning #156)."""
    if not line_name or line_name in ("Unknown", "") or not operator_noc:
        return None

    direction_id = _direction_id(direction_ref)

    search_sets = _departure_windows(origin_local)

    for use_direction in (True, False):
        for lower, upper, day_col, date_str, target_secs in search_sets:
            eff_dir = direction_id if use_direction else None
            dir_clause = "AND t.direction_id = ?" if eff_dir is not None else ""
            sql = f"""
                SELECT t.trip_id, r.route_short_name, st.departure_time
                FROM trips t
                JOIN routes r ON t.route_id = r.route_id
                JOIN agency a ON r.agency_id = a.agency_id
                JOIN stop_times st ON t.trip_id = st.trip_id
                WHERE r.route_short_name = ? AND a.agency_noc = ?
                {dir_clause}
                AND (
                    EXISTS (
                        SELECT 1 FROM calendar c
                        WHERE c.service_id=t.service_id
                          AND c.{day_col}=1
                          AND c.start_date<=? AND c.end_date>=?
                          AND NOT EXISTS (
                              SELECT 1 FROM calendar_dates removed
                              WHERE removed.service_id=t.service_id
                                AND removed.date=?
                                AND removed.exception_type=2
                          )
                    )
                    OR EXISTS (
                        SELECT 1 FROM calendar_dates added
                        WHERE added.service_id=t.service_id
                          AND added.date=? AND added.exception_type=1
                    )
                )
                AND st.stop_sequence = (
                    SELECT MIN(first_stop.stop_sequence)
                    FROM stop_times first_stop
                    WHERE first_stop.trip_id = t.trip_id
                )
                AND st.departure_time BETWEEN ? AND ?
            """
            params = [line_name, operator_noc]
            if eff_dir is not None:
                params.append(eff_dir)
            params.extend([
                date_str, date_str, date_str, date_str, lower, upper])
            cur.execute(sql, params)
            rows = cur.fetchall()
            if not rows:
                continue
            # nearest departure-time gap first
            def gap(row):
                secs = _gtfs_secs(row[2])
                return abs(secs - target_secs) if secs is not None else 10**9
            for row in sorted(rows, key=gap):
                schedule = _schedule_for(cur, row[0])
                if not schedule:
                    continue
                if vehicle_pos is not None and \
                        not _route_near(schedule, *vehicle_pos):
                    continue  # same line number, different town
                if _reversed_endpoints(cur, row[0], origin_ref, destination_ref):
                    continue
                if row[0] in taken_trips:
                    # The best candidate is another bus's journey. Leave this
                    # bus unmatched rather than try the next journey or the
                    # other direction, which would usually be wrong too.
                    return None
                return Match(trip_id=row[0], route_short_name=row[1],
                             schedule=schedule, tier="fuzzy")
    return None


def match_vehicle(cur, operator_noc: str, line_name: str, direction_ref: str | None,
                  origin_local: datetime, journey_ref: str = "",
                  enable_exact: bool = False,
                  vehicle_pos: tuple[float, float] | None = None,
                  origin_ref: str | None = None,
                  destination_ref: str | None = None,
                  taken_trips: Container[str] = ()) -> Match | None:
    """The one entry point. Exact tier only when explicitly enabled.

    ``taken_trips`` applies to the fuzzy tier only: an exact journey code
    from the operator is trusted even when another bus holds the journey."""
    if enable_exact:
        m = match_exact(
            cur, operator_noc, journey_ref, origin_local, line_name,
            origin_ref=origin_ref, destination_ref=destination_ref,
            vehicle_pos=vehicle_pos)
        if m:
            return m
    return match_fuzzy(cur, operator_noc, line_name, direction_ref, origin_local,
                       vehicle_pos=vehicle_pos, origin_ref=origin_ref,
                       destination_ref=destination_ref,
                       taken_trips=taken_trips)


def _diagnostic_rows(cur, operator_noc: str, line_name: str,
                     direction_id: int | None, origin_local: datetime) -> tuple[list, bool]:
    """Return a bounded superset of the fuzzy candidates for one anomaly.

    This deliberately does not participate in choosing the live match. It is
    only called after a reading has been identified as suspicious, keeping the
    ordinary poll path unchanged and making the receipt observational only.
    """
    search_sets = _departure_windows(origin_local)

    unique: dict[tuple[str, str], tuple] = {}
    truncated = False
    for lower, upper, day_col, date_str, target_secs in search_sets:
        dir_clause = "AND t.direction_id = ?" if direction_id is not None else ""
        sql = f"""
            SELECT t.trip_id, t.route_id, t.service_id, t.direction_id,
                   t.block_id, t.vehicle_journey_code, r.route_short_name,
                   st.departure_time,
                   (SELECT c.start_date FROM calendar c
                     WHERE c.service_id=t.service_id LIMIT 1),
                   (SELECT c.end_date FROM calendar c
                     WHERE c.service_id=t.service_id LIMIT 1)
            FROM trips t
            JOIN routes r ON t.route_id = r.route_id
            JOIN agency a ON r.agency_id = a.agency_id
            JOIN stop_times st ON t.trip_id = st.trip_id
            WHERE r.route_short_name = ? AND a.agency_noc = ?
            {dir_clause}
            AND (
                EXISTS (
                    SELECT 1 FROM calendar c
                    WHERE c.service_id=t.service_id
                      AND c.{day_col}=1
                      AND c.start_date<=? AND c.end_date>=?
                      AND NOT EXISTS (
                          SELECT 1 FROM calendar_dates removed
                          WHERE removed.service_id=t.service_id
                            AND removed.date=? AND removed.exception_type=2
                      )
                )
                OR EXISTS (
                    SELECT 1 FROM calendar_dates added
                    WHERE added.service_id=t.service_id
                      AND added.date=? AND added.exception_type=1
                )
            )
            AND st.stop_sequence = (
                SELECT MIN(first_stop.stop_sequence)
                FROM stop_times first_stop
                WHERE first_stop.trip_id = t.trip_id
            )
            AND st.departure_time BETWEEN ? AND ?
            ORDER BY st.departure_time, t.trip_id
            LIMIT ?
        """
        params: list[object] = [line_name, operator_noc]
        if direction_id is not None:
            params.append(direction_id)
        params.extend([
            date_str, date_str, date_str, date_str, lower, upper,
            DIAGNOSTIC_CANDIDATE_SCAN_LIMIT + 1])
        cur.execute(sql, params)
        rows = cur.fetchall()
        if len(rows) > DIAGNOSTIC_CANDIDATE_SCAN_LIMIT:
            truncated = True
        for row in rows[:DIAGNOSTIC_CANDIDATE_SCAN_LIMIT]:
            unique[(str(row[0]), str(row[7]))] = (*row, target_secs, date_str)
    def diagnostic_gap(row: tuple) -> int:
        departure_secs = _gtfs_secs(row[7])
        return (abs(departure_secs - row[10])
                if departure_secs is not None else 10**9)

    ordered = sorted(
        unique.values(),
        key=lambda row: (diagnostic_gap(row), str(row[0])))
    if len(ordered) > DIAGNOSTIC_CANDIDATE_SCAN_LIMIT:
        truncated = True
        ordered = ordered[:DIAGNOSTIC_CANDIDATE_SCAN_LIMIT]
    return ordered, truncated


def _table_exists(cur, table: str) -> bool:
    cur.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,))
    return cur.fetchone() is not None


def _edition_for(cur, route_id: str, calendar_start: str | None,
                 has_editions: bool) -> str | None:
    # A route can legitimately retain several overlapping calendar cohorts.
    # Label this trip's cohort, not the newest cohort active on the date.
    if not has_editions or not calendar_start:
        return None
    cur.execute(
        """SELECT edition_start FROM route_service_editions
           WHERE route_id=? AND edition_start=? LIMIT 1""",
        (route_id, calendar_start))
    row = cur.fetchone()
    return str(row[0]) if row else None


def _candidate_detail(cur, row: tuple, vehicle_pos: tuple[float, float],
                      has_editions: bool) -> dict | None:
    schedule = _schedule_for(cur, str(row[0]))
    if not schedule:
        return None
    distance = _nearest_route_distance(schedule, *vehicle_pos)
    if distance is None or distance > MAX_MATCH_DISTANCE_M:
        return None
    dep_secs = _gtfs_secs(row[7])
    target_secs = int(row[10])
    return {
        "trip_id": str(row[0])[:256],
        "route_id": str(row[1])[:256],
        "service_id": str(row[2])[:256],
        "direction_id": row[3],
        "block_id": str(row[4])[:256] if row[4] is not None else None,
        "vehicle_journey_code": (
            str(row[5])[:256] if row[5] is not None else None),
        "route": str(row[6])[:256],
        "origin_departure": str(row[7])[:32],
        "calendar_start": str(row[8])[:8] if row[8] is not None else None,
        "calendar_end": str(row[9])[:8] if row[9] is not None else None,
        "departure_gap_s": (
            abs(dep_secs - target_secs) if dep_secs is not None else None),
        "gps_distance_m": int(round(distance)),
        "timetable_edition": _edition_for(
            cur, str(row[1]), row[8], has_editions),
    }


def _chosen_detail(cur, match: Match, vehicle_pos: tuple[float, float],
                   service_date: str, has_editions: bool) -> dict:
    cur.execute(
        """SELECT t.trip_id, t.route_id, t.service_id, t.direction_id,
                  t.block_id, t.vehicle_journey_code, r.route_short_name,
                  st.departure_time,
                  (SELECT c.start_date FROM calendar c
                    WHERE c.service_id=t.service_id LIMIT 1),
                  (SELECT c.end_date FROM calendar c
                    WHERE c.service_id=t.service_id LIMIT 1)
           FROM trips t
           JOIN routes r ON t.route_id=r.route_id
           JOIN stop_times st ON st.trip_id=t.trip_id
           WHERE t.trip_id=?
             AND st.stop_sequence=(
                 SELECT MIN(first_stop.stop_sequence) FROM stop_times first_stop
                 WHERE first_stop.trip_id=t.trip_id)
           LIMIT 1""",
        (match.trip_id,))
    row = cur.fetchone()
    distance = _nearest_route_distance(match.schedule, *vehicle_pos)
    if not row:
        return {
            "trip_id": match.trip_id[:256],
            "route": match.route_short_name[:256],
            "gps_distance_m": (
                int(round(distance)) if distance is not None else None),
            "timetable_edition": None,
        }
    return {
        "trip_id": match.trip_id[:256],
        "route_id": str(row[1])[:256],
        "service_id": str(row[2])[:256],
        "direction_id": row[3],
        "block_id": str(row[4])[:256] if row[4] is not None else None,
        "vehicle_journey_code": (
            str(row[5])[:256] if row[5] is not None else None),
        "route": match.route_short_name[:256],
        "origin_departure": str(row[7])[:32],
        "calendar_start": str(row[8])[:8] if row[8] is not None else None,
        "calendar_end": str(row[9])[:8] if row[9] is not None else None,
        "gps_distance_m": (
            int(round(distance)) if distance is not None else None),
        "timetable_edition": _edition_for(
            cur, str(row[1]), row[8], has_editions),
    }


def explain_match(cur, match: Match, operator_noc: str, line_name: str,
                  direction_ref: str | None, origin_local: datetime,
                  vehicle_pos: tuple[float, float], service_date: str) -> dict:
    """Describe a chosen match and a few plausible alternatives.

    Receipts call this only for anomalous readings. The returned dictionary is
    deliberately made of bounded, non-sensitive timetable and vehicle-match
    facts suitable for the private audit database.
    """
    has_editions = _table_exists(cur, "route_service_editions")
    direction_id = _direction_id(direction_ref)
    rows, truncated = _diagnostic_rows(
        cur, operator_noc, line_name, direction_id, origin_local)
    details = [
        detail for row in rows
        if (detail := _candidate_detail(cur, row, vehicle_pos, has_editions))
        is not None
    ]
    if not details and direction_id is not None:
        rows, fallback_truncated = _diagnostic_rows(
            cur, operator_noc, line_name, None, origin_local)
        truncated = truncated or fallback_truncated
        details = [
            detail for row in rows
            if (detail := _candidate_detail(
                cur, row, vehicle_pos, has_editions)) is not None
        ]
    chosen = _chosen_detail(
        cur, match, vehicle_pos, service_date, has_editions)
    chosen_in_candidates = any(
        detail["trip_id"] == match.trip_id for detail in details)
    alternatives = [
        detail for detail in details if detail["trip_id"] != match.trip_id
    ][:DIAGNOSTIC_ALTERNATIVE_LIMIT]
    return {
        "chosen": chosen,
        "candidate_count": len(details) + int(not chosen_in_candidates),
        "candidates_truncated": truncated,
        "alternatives": alternatives,
    }
