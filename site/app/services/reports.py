"""Rebuild the evidence for a stop both when listing and at the instant of a tap."""
from datetime import timedelta, timezone
from hashlib import sha256

from collector.geo import haversine_m
from collector.timeparse import parse_iso_utc

from .notices import _published
from .stops import DAYS, LDN, _gtfs_time_today

WINDOW = timedelta(minutes=15)
VEHICLE_FIELDS = ("vehicle_ref", "recorded_at", "lat", "lon", "delay_seconds",
                  "match_tier", "low_confidence", "journey_ref", "origin_aimed_departure")


def _services(gtfs, day):
    stamp = day.strftime("%Y%m%d")
    weekday = DAYS[day.weekday()]
    return {row[0] for row in gtfs.execute(f"""
        SELECT service_id FROM calendar
        WHERE {weekday}=1 AND start_date<=? AND end_date>=?
        EXCEPT SELECT service_id FROM calendar_dates WHERE date=? AND exception_type=2
        UNION SELECT service_id FROM calendar_dates WHERE date=? AND exception_type=1
    """, (stamp,) * 4)}


def _calls(gtfs, stop, local):
    # Include yesterday's 24:xx calls and tomorrow's early departures.
    days = [local - timedelta(days=1), local]
    if (local + WINDOW).date() != local.date():
        days.append(local + timedelta(days=1))
    active = [(day, _services(gtfs, day)) for day in days]
    rows = gtfs.execute("""
        SELECT st.trip_id, st.stop_sequence, st.departure_time, st.pickup_type,
               t.service_id, t.trip_headsign, t.direction_id,
               r.route_short_name, a.agency_noc
        FROM stop_times st JOIN trips t USING(trip_id)
        JOIN routes r USING(route_id) JOIN agency a USING(agency_id)
        WHERE st.stop_id=?
    """, (stop["stop_id"],))
    for row in rows:
        for day, services in active:
            if row["service_id"] in services:
                scheduled = _gtfs_time_today(row["departure_time"], day)
                if scheduled:
                    yield row, day, scheduled.astimezone(timezone.utc)


def _tracking(vehicle, call, scheduled, now):
    if not vehicle:
        return None
    origin = parse_iso_utc(vehicle["origin_aimed_departure"])
    if origin and not timedelta(0) <= scheduled - origin < timedelta(days=1):
        return None
    passed = (vehicle["stop_sequence"] is not None and
              vehicle["stop_sequence"] > call["stop_sequence"])
    updated = parse_iso_utc(vehicle["updated_at"])
    if not updated or now - updated > WINDOW:
        return None
    if passed:
        return "passed"
    # A quiet tracker is still evidence, but its position isn't current.
    recorded = parse_iso_utc(vehicle["recorded_at"]) or updated
    if now - min(updated, recorded) > timedelta(seconds=90):
        return "last known"
    return "live"


def buses(gtfs, live, fleet, code, now):
    stop = gtfs.execute("SELECT * FROM stops WHERE stop_code=?", (code,)).fetchone()
    if not stop:
        return {}
    vehicles = {}
    for row in live.execute("""
        SELECT * FROM vehicles WHERE trip_id IS NOT NULL AND updated_at>=?
        ORDER BY updated_at
    """, ((now - WINDOW).isoformat(),)):
        vehicles[row["trip_id"]] = row

    result = {}
    for call, day, scheduled in _calls(gtfs, stop, now.astimezone(LDN)):
        vehicle = vehicles.get(call["trip_id"])
        kind = _tracking(vehicle, call, scheduled, now)
        delay = vehicle["delay_seconds"] if kind else None
        due = scheduled + timedelta(seconds=delay or 0)
        # An old delay must not hide a departure inside the timetable window.
        if kind == "last known" and abs(now - scheduled) <= WINDOW:
            due = scheduled
        if abs(now - due) > WINDOW or (not kind and call["pickup_type"] == 1):
            continue
        vehicle = dict(vehicle) if kind else {}
        kind = kind or "scheduled only"
        first = gtfs.execute("""
            SELECT st.stop_id, st.departure_time FROM stop_times st
            WHERE trip_id=? ORDER BY stop_sequence LIMIT 1
        """, (call["trip_id"],)).fetchone()
        start = _gtfs_time_today(first["departure_time"], day)
        if not start:
            continue
        operator, route = call["agency_noc"], call["route_short_name"]
        key = f"{operator}|{route}|{first['stop_id']}|{start.isoformat()}"
        # Stable across a timetable rebuild and distinct on a loop route.
        choice = sha256(f"{key}|{code}|{scheduled.isoformat()}".encode()).hexdigest()
        if choice in result and not vehicle:
            continue
        minutes = None
        if kind == "passed" and delay is not None:
            minutes = max(0, round((now - due).total_seconds() / 60))
        distance = None
        if all(v is not None for v in (vehicle.get("lat"), vehicle.get("lon"),
                                       stop["stop_lat"], stop["stop_lon"])):
            distance = round(haversine_m(vehicle["lat"], vehicle["lon"],
                                         stop["stop_lat"], stop["stop_lon"]))
        number = fleet.details(vehicle["vehicle_ref"], vehicle["operator_ref"])["fleetNumber"] if vehicle else None
        result[choice] = dict(
            stop_code=code, stop_name=stop["stop_name"], row_type=kind,
            journey_key=key, scheduled=scheduled.astimezone(LDN).isoformat(),
            operator=operator, route=route, destination=call["trip_headsign"],
            direction=vehicle.get("direction") or {0: "outbound", 1: "inbound"}.get(call["direction_id"]),
            fleet_number=number, distance_m=distance, minutes_since_passed=minutes,
            delay_minutes=round(delay / 60) if delay is not None else None,
            **{field: vehicle.get(field) for field in VEHICLE_FIELDS})
    return result


def disruptions(live, bus, now):
    matches = []
    for row, affected, status, _ in _published(live, now):
        if status == "current" and any(
            line.get("operator") == bus["operator"] and line.get("line") == bus["route"]
            for line in affected.get("lines", []) if isinstance(line, dict)
        ):
            matches.append(" · ".join(filter(None, (row["situation_number"], row["summary"],
                                                    row["description"], row["advice"]))))
    return "\n".join(matches) or "none"
