"""The audit page's default view: every route over the last 28 published days.

One service day leaves out every route that didn't run that day (a Sunday
shows about 75 of 175) and gives most routes too few readings to rely on.
Pooling the last 28 published days fixes both. Figures are summed from the
same daily rollups the day view uses; medians come from the retained raw
readings for exactly those days. Journey coverage counts only days whose
trip coverage passed its health check, and leaves out route-days whose
coverage was withheld.
"""
from __future__ import annotations

import json
import sqlite3
import statistics
from collections import defaultdict

from audit_operators import NETWORK_LABEL, SHOW_OPERATORS, public_route
from audit_publication import final_stop_early_on_time, very_late_readings
from audit_scope import frequency_adherence, operator_composition
import route_split
from sample_quality import qualify_row
from snapshot_quality import withheld_routes

PERIOD_DAYS = 28
WARD_ROUTES = 3
DISTANCE_GATE_M = 150
OPERATOR_ORDER = [NETWORK_LABEL] + SHOW_OPERATORS


def _placeholders(values):
    return ",".join("?" for _ in values)


def _pct(part, whole):
    return round(100.0 * part / whole, 1) if whole else None


def _raw_medians(cur, window):
    """{label: {"overall": median, route: median}} from raw readings."""
    delays = defaultdict(lambda: defaultdict(list))
    try:
        rows = cur.execute(
            f"""SELECT operator, route, observed_delay_s, trip_id,
                       {route_split.column_or_null(cur.connection, "timepoint_observations", "stop_code")}
                  FROM timepoint_observations
                 WHERE service_date IN ({_placeholders(window)})
                   AND operator IN ({_placeholders(SHOW_OPERATORS)})
                   AND COALESCE(is_origin, 0) = 0
                   AND observed_delay_s IS NOT NULL
                   AND gps_distance_m IS NOT NULL AND gps_distance_m <= ?""",
            (*window, *SHOW_OPERATORS, DISTANCE_GATE_M))
    except sqlite3.OperationalError:
        return {}
    split = route_split.for_connection(cur.connection)
    for operator, route, delay, trip_id, stop_code in rows:
        route = split.route(operator, route, trip_id, stop_code)
        for label, pooled in ((operator, False), (NETWORK_LABEL, True)):
            delays[label][None].append(delay)
            if route is not None:
                delays[label][public_route(operator, route, pooled)].append(delay)
    return {label: {key: int(round(statistics.median(values)))
                    for key, values in by_key.items() if values}
            for label, by_key in delays.items()}


def _valid_days(cur, window, coverage_is_valid):
    return {day for day in window if coverage_is_valid(cur, day)}


def _overall(cur, window, operator, valid, medians):
    rows = cur.execute(
        f"""SELECT * FROM daily_overall_summary
             WHERE operator = ? AND service_date IN ({_placeholders(window)})""",
        (operator, *window)).fetchall()
    if not rows:
        return None
    total = defaultdict(int)
    weighted_mean = 0.0
    for r in rows:
        for column in ("on_time", "early", "late", "readings_in_gate", "readings_total", "excluded_distance"):
            total[column] += int(r[column] or 0)
        if r["mean_delay_s"] is not None:
            weighted_mean += r["mean_delay_s"] * int(r["readings_in_gate"] or 0)
        if r["service_date"] in valid and r["expected_trips"] is not None:
            total["expected_trips"] += int(r["expected_trips"] or 0)
            total["observed_trips"] += int(r["observed_trips"] or 0)
            total["coverage_days"] += 1
    in_gate = total["readings_in_gate"]
    covered = total["coverage_days"]
    ran = sorted(r["service_date"] for r in rows if int(r["readings_in_gate"] or 0) > 0)
    return ran, {
        "on_time": total["on_time"], "early": total["early"], "late": total["late"],
        "on_time_pct": _pct(total["on_time"], in_gate),
        "mean_delay_s": int(round(weighted_mean / in_gate)) if in_gate else None,
        "median_delay_s": medians.get(None),
        "readings_in_gate": in_gate, "readings_total": total["readings_total"],
        "excluded_distance": total["excluded_distance"], "median_gate_dist_m": None,
        "expected_trips": total["expected_trips"] if covered else None,
        "observed_trips": total["observed_trips"] if covered else None,
        "coverage_pct": _pct(total["observed_trips"], total["expected_trips"]) if covered else None,
        "very_late": very_late_readings(cur.connection, window, operator),
        "final_stop_early_on_time": final_stop_early_on_time(cur.connection, window, operator),
    }


def _route_matches_withheld(route_label, op, raw_route, pooled, split):
    """True when a daily_route_summary label belongs to (op, raw_route)."""
    if not raw_route or not route_label:
        return False
    suffix = public_route(op, raw_route, True)[len(raw_route):] if pooled else ""
    if suffix:
        if not route_label.endswith(suffix):
            return False
        base = route_label[:-len(suffix)]
    else:
        base = route_label
    if base == raw_route:
        return True
    areas = set(route_split.AREA_LABELS.values()) | set(
        split.area_routes.get((op, raw_route), {}).values())
    return any(base == f"{raw_route} {area}" for area in areas)


def _match_withheld_reasons(route_label, withheld_items, pooled, split):
    matched = [
        reason
        for op, raw_route, reasons in withheld_items
        if _route_matches_withheld(route_label, op, raw_route, pooled, split)
        for reason in reasons
    ]
    return list(dict.fromkeys(matched)) if matched else None


def _withheld_route_labels(routes, withheld_items, pooled, split):
    labels = set()
    for op, raw_route, _ in withheld_items:
        matched = [
            route["route"] for route in routes
            if _route_matches_withheld(route["route"], op, raw_route, pooled, split)
        ]
        if matched:
            labels.update(matched)
        elif (op, raw_route) in split.area_routes:
            labels.update(
                public_route(op, f"{raw_route} {area}", pooled)
                for area in split.area_routes[(op, raw_route)].values()
            )
        else:
            labels.add(public_route(op, raw_route, pooled))
    return sorted(labels)


def _routes(cur, window, operator, valid, medians):
    pooled = operator == NETWORK_LABEL
    split = route_split.for_connection(cur.connection)
    withheld_by_day = {
        day: [
            (op, route, reasons)
            for (op, route), reasons in withheld_routes(cur.connection, day).items()
            if route and (pooled or op == operator)
        ]
        for day in window}
    acc = defaultdict(lambda: defaultdict(float))
    ran_days = defaultdict(set)
    withheld_reasons = {}
    for r in cur.execute(
            f"""SELECT * FROM daily_route_summary
                 WHERE operator = ? AND route IS NOT NULL
                   AND service_date IN ({_placeholders(window)})""",
            (operator, *window)):
        a = acc[r["route"]]
        if int(r["readings_in_gate"] or 0) > 0:
            ran_days[r["route"]].add(r["service_date"])
        for column in ("on_time", "early", "late", "readings_in_gate"):
            a[column] += int(r[column] or 0)
        if r["mean_delay_s"] is not None:
            a["mean_weighted"] += r["mean_delay_s"] * int(r["readings_in_gate"] or 0)
        reasons = _match_withheld_reasons(
            r["route"], withheld_by_day[r["service_date"]], pooled, split)
        if reasons:
            a["withheld_days"] += 1
            withheld_reasons[r["route"]] = reasons
        elif r["service_date"] in valid and r["expected_trips"] is not None:
            a["expected_trips"] += int(r["expected_trips"] or 0)
            a["observed_trips"] += int(r["observed_trips"] or 0)
            a["coverage_days"] += 1
        a["days"] += 1
    # 20+ minutes late, from the delay histogram the rollup already keeps.
    very_late = defaultdict(int)
    try:
        for r in cur.execute(
                f"""SELECT route, SUM(n) AS n FROM daily_delay_histogram
                     WHERE operator = ? AND bucket = 'late_20plus' AND route IS NOT NULL
                       AND service_date IN ({_placeholders(window)})
                     GROUP BY route""",
                (operator, *window)):
            very_late[r["route"]] = int(r["n"] or 0)
    except sqlite3.OperationalError:
        pass
    frequent = {}
    try:
        for r in cur.execute(
                f"""SELECT route, frequent FROM daily_route_class
                     WHERE operator = ? AND service_date IN ({_placeholders(window)})
                     ORDER BY service_date""",
                (operator, *window)):
            if r["frequent"] is not None:
                frequent[r["route"]] = bool(r["frequent"])
    except sqlite3.OperationalError:
        pass
    routes = []
    for route, a in acc.items():
        in_gate = int(a["readings_in_gate"])
        # Mostly withheld: coverage is too uncertain to show at all.
        withheld = withheld_reasons.get(route) if a["withheld_days"] * 2 > a["days"] else None
        covered = a["coverage_days"] and not withheld
        routes.append({
            "route": route,
            "on_time_pct": _pct(a["on_time"], in_gate),
            "mean_delay_s": int(round(a["mean_weighted"] / in_gate)) if in_gate else None,
            "median_delay_s": medians.get(route),
            "readings_in_gate": in_gate, "on_time": int(a["on_time"]),
            "early": int(a["early"]), "late": int(a["late"]),
            "very_late": min(very_late[route], int(a["late"])),
            "expected_trips": int(a["expected_trips"]) if covered else None,
            "observed_trips": int(a["observed_trips"]) if covered else None,
            "coverage_pct": _pct(a["observed_trips"], a["expected_trips"]) if covered else None,
            "coverage_withheld": withheld,
            "frequent": frequent.get(route),
            "service_days": int(a["days"]),
            "_ran": sorted(ran_days[route]),
        })
    routes.sort(key=lambda r: -r["readings_in_gate"])
    return routes, sorted(r["route"] for r in routes if r["coverage_withheld"])


def _geography(cur, window, operator):
    geography = {"area": [], "ward": []}
    try:
        rows = cur.execute(
            f"""SELECT geo_type, geo_key, SUM(readings_in_gate) AS readings,
                       SUM(on_time) AS on_time,
                       GROUP_CONCAT(CASE WHEN readings_in_gate > 0 THEN service_date END) AS ran
                  FROM daily_geo_summary
                 WHERE operator = ? AND service_date IN ({_placeholders(window)})
                 GROUP BY geo_type, geo_key ORDER BY readings DESC""",
            (operator, *window)).fetchall()
    except sqlite3.OperationalError:
        return geography
    for r in rows:
        if r["geo_type"] in geography:
            geography[r["geo_type"]].append({
                "key": r["geo_key"], "readings_in_gate": int(r["readings"] or 0),
                "on_time": int(r["on_time"] or 0),
                "on_time_pct": _pct(int(r["on_time"] or 0), int(r["readings"] or 0)),
                "median_delay_s": None, "mean_delay_s": None,
                "_ran": sorted(set((r["ran"] or "").split(",")) - {""}),
            })
    _ward_routes(cur, window, operator, geography["ward"])
    return geography


def _ward_routes(cur, window, operator, wards, top=WARD_ROUTES):
    """Add the routes behind each ward's figure: the busiest few by readings,
    each with its on-time share in that ward, from the route-by-ward rollup."""
    by_ward = defaultdict(lambda: defaultdict(lambda: [0, 0]))
    try:
        rows = cur.execute(
            f"""SELECT geo_key, source_operator, route, SUM(readings_in_gate), SUM(on_time)
                  FROM daily_geo_route_summary
                 WHERE operator = ? AND geo_type = 'ward'
                   AND service_date IN ({_placeholders(window)})
                 GROUP BY geo_key, source_operator, route""",
            (operator, *window)).fetchall()
    except sqlite3.OperationalError:
        return
    pooled = operator == NETWORK_LABEL
    for key, source, route, readings, on_time in rows:
        acc = by_ward[key][public_route(source, route, pooled)]
        acc[0] += int(readings or 0)
        acc[1] += int(on_time or 0)
    for ward in wards:
        routes = sorted(by_ward.get(ward["key"], {}).items(), key=lambda item: -item[1][0])
        ward["routes"] = [
            {"route": route, "readings_in_gate": readings, "on_time_pct": _pct(on_time, readings)}
            for route, (readings, on_time) in routes[:top] if readings]


def _fleet(cur, window, operator):
    models = {}
    try:
        rows = cur.execute(
            f"""SELECT * FROM daily_fleet_summary
                 WHERE operator = ? AND service_date IN ({_placeholders(window)})""",
            (operator, *window)).fetchall()
    except sqlite3.OperationalError:
        return []
    for r in rows:
        m = models.setdefault(r["model"], {
            "model": r["model"], "electric": bool(r["electric"]), "fuel": r["fuel"],
            "vehicles": 0, "readings_in_gate": 0, "on_time": 0, "routes": defaultdict(int), "_ran": set()})
        if int(r["readings_in_gate"] or 0) > 0:
            m["_ran"].add(r["service_date"])
        m["vehicles"] = max(m["vehicles"], int(r["vehicles"] or 0))
        m["readings_in_gate"] += int(r["readings_in_gate"] or 0)
        m["on_time"] += int(r["on_time"] or 0)
        try:
            parsed_routes = json.loads(r["routes_json"]) if r["routes_json"] else []
        except (ValueError, TypeError):
            parsed_routes = []
        if isinstance(parsed_routes, list):
            for item in parsed_routes:
                if (isinstance(item, (list, tuple)) and len(item) >= 2
                        and isinstance(item[0], str)
                        and isinstance(item[1], (int, float))
                        and not isinstance(item[1], bool)):
                    m["routes"][item[0]] += int(item[1])
                elif isinstance(item, str):
                    m["routes"][item] += 1
    fleet = []
    for m in models.values():
        top_routes = [
            list(pair)
            for pair in sorted(m["routes"].items(), key=lambda kv: (-kv[1], str(kv[0])))[:8]
        ]
        fleet.append({**m, "routes": top_routes, "_ran": sorted(m["_ran"]),
                      "on_time_pct": _pct(m["on_time"], m["readings_in_gate"]),
                      "median_delay_s": None})
    fleet.sort(key=lambda m: -m["readings_in_gate"])
    return fleet


def build_period(cur, dates, coverage_is_valid):
    """Pooled view of the last PERIOD_DAYS published days, or None."""
    window = list(dates[-PERIOD_DAYS:])
    if not window:
        return None
    valid = _valid_days(cur, window, coverage_is_valid)
    medians = _raw_medians(cur, window)
    by_operator = {}
    for operator in OPERATOR_ORDER:
        found = _overall(cur, window, operator, valid, medians.get(operator, {}))
        if found is None:
            continue
        ran, overall = found
        routes, withheld = _routes(cur, window, operator, valid, medians.get(operator, {}))
        geography = _geography(cur, window, operator)
        fleet = _fleet(cur, window, operator)
        # Sample support exists only for days a route (or place, or model)
        # actually ran, so each is qualified over its own days in the window.
        conn = cur.connection
        qualify_row(conn, ran, operator, overall, coverage_verified=bool(valid))
        for item in routes:
            qualify_row(conn, item.pop("_ran"), operator, item, "route", item["route"],
                        coverage_verified=bool(valid) and not item["coverage_withheld"])
        for scope, items in geography.items():
            for item in items:
                qualify_row(conn, item.pop("_ran"), operator, item, scope, item["key"],
                            coverage_verified=bool(valid))
        for item in fleet:
            qualify_row(conn, item.pop("_ran"), operator, item, "fleet", item["model"],
                        coverage_verified=bool(valid))
        by_operator[operator] = {
            "overall": overall, "routes": routes, "geography": geography, "fleet": fleet,
            "coverage_withheld_routes": withheld,
            "frequency_adherence": frequency_adherence(routes),
        }
    if not by_operator:
        return None
    return {
        "from": window[0], "to": window[-1], "days": len(window),
        "coverage_days": len(valid),
        "by_operator": by_operator,
        "operator_composition": operator_composition({
            op: values["overall"]["readings_in_gate"] for op, values in by_operator.items()
            if op != NETWORK_LABEL}),
    }
