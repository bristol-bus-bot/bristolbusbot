#!/usr/bin/env python3
"""Build renderer input from published audit data and successful bot posts."""
from __future__ import annotations

import argparse
import bisect
import json
import math
import sqlite3
import statistics
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

try:
    from sample_rules import qualification
except ModuleNotFoundError:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'pipeline'))
    from sample_rules import qualification


def weekly_qualification(overall, service_days=None):
    supports = [item.get('sample_support') for item in overall]
    if any(not item for item in supports):
        return qualification(None)
    combined = {key: sum(item.get(key,0) for item in supports)
                for key in set().union(*(item.keys() for item in supports))}
    combined['service_days'] = len(overall) if service_days is None else service_days
    combined['rollup_mismatch'] = any(
        item['readings'] != row['readings_in_gate'] or item['on_time'] != row['on_time']
        for item,row in zip(supports,overall))
    return qualification(combined, coverage_verified=all(
        item.get('coverage_pct') is not None for item in overall))


DELAY_BIN_EDGES_S = (
    -600, -300, -180, -120, -60, 0, 60, 120, 180,
    240, 300, 360, 480, 600, 900, 1200,
)

# Mirrors pipeline/audit_operators.py SHOW_OPERATORS (checked by a pipeline test).
DEFAULT_OPERATOR_NAMES = {
    "FBRI": "First Bristol",
    "SSWL": "Stagecoach South Wales",
    "SCGL": "Stagecoach West",
    "FSRV": "Faresaver",
    "LEMB": "The Big Lemon",
    "KEMT": "Kempsford Transport",
    "ABUS": "Abus",
    "CTCO": "CT Coaches",
    "TYSW": "Taylors Travel",
    "LTRV": "Libra Travel",
    "FRMN": "FromeBus",
    "NWPT": "Newport Bus",
    "TDTR": "Swindon's Bus Company",
    "PULH": "Pulhams Coaches",
    "COAC": "Coachstyle",
    "EUTX": "Eurocoaches",
    "BDOL": "Bakers Dolphin",
}

DELAY_BUCKETS = (
    "early_5plus",
    "early_1_5",
    "on_time",
    "late_6_10",
    "late_10_20",
    "late_20plus",
)

POST_PROVENANCE_COLUMNS = {
    "id", "operator_ref", "vehicle_ref", "line", "journey_ref",
    "event_timestamp", "delay_seconds", "stop_code", "stop_name",
    "post_uri", "post_content", "low_confidence",
}


def _service_date(value: str) -> datetime:
    return datetime.strptime(value, "%Y%m%d").replace(tzinfo=timezone.utc)


def _operator_name(audit: dict, operator: str) -> str:
    for item in audit.get("operators") or []:
        if item.get("code") == operator and item.get("name"):
            return str(item["name"])
    return "WECA network" if operator == "ALL" else operator


def _operator_names(audit: dict) -> dict[str, str]:
    return {
        str(item["code"]): str(item["name"])
        for item in audit.get("operators") or []
        if item.get("code") and item.get("name")
    }


def _operator_comparison(audit: dict, days: list[dict]) -> list[dict]:
    comparison = []
    for item in audit.get("operators") or []:
        operator = str(item.get("code") or "")
        if not operator or operator == "ALL":
            continue
        readings = on_time = 0
        qualified_days = []
        for day in days:
            overall = (((day.get("by_operator") or {}).get(operator) or {})
                       .get("overall") or {})
            readings += int(overall.get("readings_in_gate") or 0)
            on_time += int(overall.get("on_time") or 0)
            qualified_days.append(overall)
        if readings and weekly_qualification(qualified_days)['status'] != 'unavailable':
            comparison.append({
                "operatorCode": operator,
                "operatorName": str(item.get("name") or operator),
                "readings": readings,
                "onTime": on_time,
                "onTimePct": round(100 * on_time / readings, 1),
            })
    return comparison


def _powertrain_summary(days: list[dict], operator: str,
                        total_readings: int) -> dict:
    groups = {
        "electric": {"readings": 0, "onTime": 0},
        "dieselOther": {"readings": 0, "onTime": 0},
    }
    support_rows = {key:[] for key in groups}
    for day in days:
        fleet = ((day.get("by_operator") or {}).get(operator) or {}).get(
            "fleet") or []
        for row in fleet:
            readings = int(row.get("readings_in_gate") or 0)
            if readings <= 0:
                continue
            group_key = "electric" if row.get("electric") else "dieselOther"
            group = groups[group_key]
            support_rows[group_key].append(row)
            on_time = row.get("on_time")
            if on_time is None:
                on_time = round(
                    readings * float(row.get("on_time_pct") or 0) / 100)
            group["readings"] += readings
            group["onTime"] += int(on_time)

    identified = sum(group["readings"] for group in groups.values())
    if identified <= 0:
        raise ValueError("Bus Week has no fleet-matched readings")
    if identified > total_readings:
        raise ValueError(
            "Bus Week fleet readings exceed the operator total: "
            f"{identified} > {total_readings}")
    for key,group in groups.items():
        readings = group["readings"]
        group['qualification'] = weekly_qualification(support_rows[key],len(days))
        if readings and group['qualification']['status']=='unavailable':
            raise ValueError('Bus Week powertrain sample is unavailable: '+key)
        group["sharePct"] = round(100 * readings / identified, 1)
        group["onTimePct"] = round(
            100 * group["onTime"] / readings, 1) if readings else None
    electric_pct = groups["electric"]["onTimePct"]
    other_pct = groups["dieselOther"]["onTimePct"]
    return {
        "identifiedReadings": identified,
        "unidentifiedReadings": total_readings - identified,
        **groups,
        "onTimeDifferencePoints": round(electric_pct - other_pct, 1),
    }


def _is_zero_service_christmas(day: dict, day_date: date, operator: str) -> bool:
    if (day_date.month, day_date.day) != (12, 25):
        return False
    by_operator = day.get("by_operator") or {}
    op_overall = (by_operator.get(operator) or {}).get("overall")
    if isinstance(op_overall, dict):
        return (op_overall.get("readings_in_gate") == 0
                and op_overall.get("on_time_pct") is None)
    all_overall = (by_operator.get("ALL") or {}).get("overall")
    if isinstance(all_overall, dict):
        return (all_overall.get("readings_in_gate") == 0
                and all_overall.get("on_time_pct") is None)
    return False


def build_week(audit: dict, operator: str | None = None) -> dict:
    operator = operator or audit.get("operator") or "ALL"
    published = sorted(
        audit.get("days") or [],
        key=lambda day: day.get("service_date", ""),
    )
    if not published:
        raise ValueError("Bus Week requires seven published daily rollups")
    all_dates: dict[date, dict] = {}
    by_date: dict[date, dict] = {}
    for day in published:
        day_date = _service_date(day["service_date"]).date()
        all_dates[day_date] = day
        if not _is_zero_service_christmas(day, day_date, operator):
            by_date[day_date] = day
    latest_date = max(all_dates)
    cal_dates = [
        latest_date - timedelta(days=offset)
        for offset in range(6, -1, -1)
    ]
    missing = [d for d in cal_dates if d not in by_date]
    if not missing:
        days = [by_date[d] for d in cal_dates]
    elif (len(missing) == 1
          and missing[0].month == 12
          and missing[0].day == 25):
        days = [by_date[d] for d in cal_dates if d in by_date]
    elif len(published) < 7:
        raise ValueError("Bus Week requires seven published daily rollups")
    else:
        raise ValueError(
            "the latest seven audit rollups are not consecutive days")

    overall = []
    overall_by_date: dict[date, dict] = {}
    for day in days:
        operator_rollup = (day.get("by_operator") or {}).get(operator)
        values = (operator_rollup or {}).get("overall") if operator_rollup else None
        if not isinstance(values, dict):
            raise ValueError(
                f"{day['service_date']} has no {operator} operator rollup")
        if any(values.get(field) is None for field in
               ("readings_in_gate", "on_time", "on_time_pct")):
            raise ValueError(f"{day['service_date']} lacks exact weekly count fields")
        overall.append(values)
        overall_by_date[_service_date(day["service_date"]).date()] = values

    readings = sum(int(item["readings_in_gate"]) for item in overall)
    on_time = sum(int(item["on_time"]) for item in overall)
    if readings < 1000:
        raise ValueError("Bus Week requires at least 1,000 timing-point readings")
    sample = weekly_qualification(overall)
    if sample['status'] == 'unavailable':
        raise ValueError('Bus Week sample is unavailable: ' + ', '.join(sample['reasons']))
    if audit.get("current_target_pct") is None:
        raise ValueError(
            "WECA has not published a punctuality target for "
            f"{audit.get('current_target_financial_year', 'this year')} yet; add it to "
            "pipeline/audit_targets.py before building a Bus Week pack")
    target_pct = float(audit["current_target_pct"])
    target_financial_year = str(audit["current_target_financial_year"])
    target_source = str(audit["current_target_source"])
    target_source_short = str(audit["current_target_source_short"])
    target_source_url = str(audit["current_target_source_url"])
    target_starts_on = date.fromisoformat(audit["current_target_starts_on"])
    target_ends_on = date.fromisoformat(audit["current_target_ends_on"])
    if cal_dates[0] < target_starts_on or cal_dates[-1] > target_ends_on:
        raise ValueError(
            "Bus Week crosses WECA punctuality target periods; choose seven "
            "days covered by one published financial-year target"
        )
    long_term_target_pct = float(audit.get("target_pct", 95))
    target_year = int(audit.get("target_year", 2030))
    on_time_pct = round(100 * on_time / readings, 1)
    week = {
        "operatorCode": operator,
        "operatorName": _operator_name(audit, operator),
        "startDate": cal_dates[0].isoformat(),
        "endDate": cal_dates[-1].isoformat(),
        "onTimePct": on_time_pct,
        "onTimeReadings": on_time,
        "readings": readings,
        "serviceDays": len(days),
        "qualification": sample,
        "daily": [
            float(overall_by_date[d]["on_time_pct"]) if d in overall_by_date else None
            for d in cal_dates
        ],
        "targetPct": target_pct,
        "targetLabel": f"WECA {target_financial_year} area target",
        "targetFinancialYear": target_financial_year,
        "targetSource": target_source,
        "targetSourceShort": target_source_short,
        "targetSourceUrl": target_source_url,
        "targetStartsOn": target_starts_on.isoformat(),
        "targetEndsOn": target_ends_on.isoformat(),
        "targetGapPoints": round(target_pct - on_time_pct, 1),
        "longTermTargetPct": long_term_target_pct,
        "longTermTargetLabel": f"WECA {target_year} goal",
        "longTermTargetGapPoints": round(
            long_term_target_pct - on_time_pct, 1),
    }
    week["powertrain"] = _powertrain_summary(days, operator, readings)
    week["operatorComparison"] = _operator_comparison(audit, days)
    return week


def _percentile(values: list[int], quantile: float) -> int:
    if not values:
        raise ValueError("cannot calculate a percentile without readings")
    position = (len(values) - 1) * quantile
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return int(values[lower])
    fraction = position - lower
    return int(round(values[lower] + (values[upper] - values[lower]) * fraction))


def _delay_bucket(delay_s: int) -> str:
    if delay_s < -300:
        return "early_5plus"
    if delay_s < -60:
        return "early_1_5"
    if delay_s <= 359:
        return "on_time"
    if delay_s <= 600:
        return "late_6_10"
    if delay_s <= 1200:
        return "late_10_20"
    return "late_20plus"


def _reconcile_frozen_delays(
        conn: sqlite3.Connection, audit: dict, week: dict,
        operators: list[str]) -> tuple[list[int], int]:
    """Match mutable raw rows to the published daily broad histograms.

    A small number of observations can settle after the daily rollup. The
    published daily summaries are the public record, so retain the oldest raw
    rows in each day/bucket and exclude only the newest count surplus. Any
    shortage or inconsistent frozen histogram fails closed.
    """
    histogram_table = conn.execute(
        """SELECT 1 FROM sqlite_master
            WHERE type='table' AND name='daily_delay_histogram'"""
    ).fetchone()
    columns = {
        str(row[1])
        for row in conn.execute("PRAGMA table_info(timepoint_observations)")
    }
    if histogram_table is None or "recorded_at" not in columns:
        raise ValueError(
            "weekly histogram/raw reading mismatch and frozen reconciliation "
            "data is unavailable")

    start_key = week["startDate"].replace("-", "")
    end_key = week["endDate"].replace("-", "")
    selected_operator = week.get("operatorCode") or "ALL"
    frozen = {
        (str(service_date), str(bucket)): int(count)
        for service_date, bucket, count in conn.execute(
            """SELECT service_date, bucket, SUM(n)
                 FROM daily_delay_histogram
                WHERE service_date BETWEEN ? AND ?
                  AND operator = ? AND route IS NULL
                GROUP BY service_date, bucket""",
            (start_key, end_key, selected_operator),
        )
    }

    published_days = {
        str(day.get("service_date")): int(
            ((((day.get("by_operator") or {}).get(selected_operator) or {})
              .get("overall") or {}).get("readings_in_gate") or 0)
        )
        for day in audit.get("days") or []
        if start_key <= str(day.get("service_date") or "") <= end_key
    }
    expected_dates = [
        (datetime.strptime(start_key, "%Y%m%d") + timedelta(days=index))
        .strftime("%Y%m%d")
        for index in range(7)
    ]
    for service_date in expected_dates:
        published = published_days.get(service_date)
        frozen_total = sum(
            frozen.get((service_date, bucket), 0)
            for bucket in DELAY_BUCKETS)
        if (published is None
                and service_date.endswith("1225")
                and frozen_total == 0):
            continue
        if published is None or frozen_total != published:
            raise ValueError(
                "weekly frozen histogram does not match the published daily "
                f"total for {service_date}: {frozen_total} != {published}")

    placeholders = ",".join("?" for _ in operators)
    rows = conn.execute(
        f"""SELECT rowid, service_date, observed_delay_s, recorded_at
              FROM timepoint_observations
             WHERE service_date BETWEEN ? AND ?
               AND operator IN ({placeholders})
               AND observed_delay_s IS NOT NULL
               AND gps_distance_m IS NOT NULL AND gps_distance_m <= 150""",
        (start_key, end_key, *operators),
    ).fetchall()
    grouped: dict[tuple[str, str], list[tuple[str, int, int]]] = {}
    for rowid, service_date, delay_s, recorded_at in rows:
        key = (str(service_date), _delay_bucket(int(delay_s)))
        grouped.setdefault(key, []).append(
            (str(recorded_at or ""), int(rowid), int(delay_s)))

    reconciled: list[int] = []
    excluded = 0
    for service_date in expected_dates:
        for bucket in DELAY_BUCKETS:
            values = sorted(grouped.get((service_date, bucket), []))
            keep = frozen.get((service_date, bucket), 0)
            if len(values) < keep:
                raise ValueError(
                    "weekly raw rows are below the frozen histogram for "
                    f"{service_date}/{bucket}: {len(values)} < {keep}")
            reconciled.extend(value[2] for value in values[:keep])
            excluded += len(values) - keep
    return sorted(reconciled), excluded


def build_distribution(conn: sqlite3.Connection, audit: dict,
                       week: dict) -> dict:
    start_key = week["startDate"].replace("-", "")
    end_key = week["endDate"].replace("-", "")
    selected_operator = week.get("operatorCode") or "ALL"
    operators = ([selected_operator] if selected_operator != "ALL" else
                 sorted({
                     operator
                     for day in audit.get("days") or []
                     if start_key <= str(day.get("service_date") or "") <= end_key
                     for operator in (day.get("by_operator") or {})
                     if operator != "ALL"
                 }))
    if not operators:
        raise ValueError("weekly delay distribution has no operators")
    placeholders = ",".join("?" for _ in operators)
    rows = conn.execute(
        f"""SELECT observed_delay_s
              FROM timepoint_observations
             WHERE service_date BETWEEN ? AND ?
               AND operator IN ({placeholders})
               AND observed_delay_s IS NOT NULL
               AND gps_distance_m IS NOT NULL AND gps_distance_m <= 150""",
        (start_key, end_key, *operators),
    ).fetchall()
    delays = sorted(int(row[0]) for row in rows)
    excluded_post_rollup = 0
    if len(delays) != week["readings"]:
        delays, excluded_post_rollup = _reconcile_frozen_delays(
            conn, audit, week, operators)
        if len(delays) != week["readings"]:
            raise ValueError(
                "weekly reconciled/raw reading mismatch: "
                f"{len(delays)} != {week['readings']}")
    on_time = sum(-60 <= value <= 359 for value in delays)
    if on_time != week["onTimeReadings"]:
        raise ValueError(
            "weekly histogram/on-time mismatch: "
            f"{on_time} != {week['onTimeReadings']}")
    counts = [0] * (len(DELAY_BIN_EDGES_S) + 1)
    for delay in delays:
        counts[bisect.bisect_right(DELAY_BIN_EDGES_S, delay)] += 1
    return {
        "binEdgesSeconds": list(DELAY_BIN_EDGES_S),
        "counts": counts,
        "medianDelaySeconds": int(round(statistics.median(delays))),
        "p10DelaySeconds": _percentile(delays, .10),
        "p90DelaySeconds": _percentile(delays, .90),
        "postRollupExtrasExcluded": excluded_post_rollup,
    }


def _recent_departures(conn: sqlite3.Connection | None, post: dict,
                       limit: int = 20) -> list[dict]:
    current = {
        "delaySeconds": int(post.get("delaySeconds") or 0),
        "isCurrent": True,
    }
    stop_code = post.get("stopCode")
    if conn is None or not stop_code:
        return [current]
    cols = {
        str(row[1])
        for row in conn.execute("PRAGMA table_info(timepoint_observations)")
    }
    event_ts = post.get("eventTimestamp")
    clauses = [
        "stop_code = ?",
        "observed_delay_s IS NOT NULL",
        "gps_distance_m IS NOT NULL AND gps_distance_m <= 150",
        "(recorded_at IS NULL OR julianday(recorded_at) <= julianday(?))",
    ]
    params: list[object] = [stop_code, event_ts]
    if "service_date" in cols and event_ts:
        try:
            parsed = datetime.fromisoformat(
                str(event_ts).replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            from zoneinfo import ZoneInfo
            anchor_day = parsed.astimezone(ZoneInfo("Europe/London")).date()
        except ValueError:
            anchor_day = None
        if anchor_day is not None:
            start_day = (anchor_day - timedelta(days=2)).strftime("%Y%m%d")
            end_day = (anchor_day + timedelta(days=1)).strftime("%Y%m%d")
            clauses.append("service_date BETWEEN ? AND ?")
            params.extend((start_day, end_day))
    if "is_origin" in cols:
        clauses.append("COALESCE(is_origin, 0) = 0")
    where_sql = "\n              AND ".join(clauses)
    rows = conn.execute(
        f"""SELECT observed_delay_s, siri_journey_ref, vehicle_ref
              FROM timepoint_observations
             WHERE {where_sql}
             ORDER BY recorded_at DESC
             LIMIT ?""",
        (*params, limit),
    ).fetchall()
    values = []
    matched = False
    for delay_seconds, journey_ref, vehicle_ref in reversed(rows):
        is_current = bool(
            not matched
            and journey_ref == post.get("journeyRef")
            and vehicle_ref == post.get("vehicleRef")
        )
        matched = matched or is_current
        values.append({
            "delaySeconds": int(delay_seconds),
            **({"isCurrent": True} if is_current else {}),
        })
    if not matched:
        values.append(current)
    return values[-limit:]


def build_bot_said(recent: dict,
                   audit_conn: sqlite3.Connection | None = None,
                   operator_names: dict[str, str] | None = None) -> dict:
    posts = recent.get("posts") if isinstance(recent, dict) else None
    if not isinstance(posts, list):
        raise ValueError("recent-post input has no posts list")
    for post in posts:
        required = ("postText", "postUrl", "line", "eventTimestamp",
                    "operatorRef", "vehicleRef", "journeyRef")
        if not isinstance(post, dict) or not all(post.get(key) for key in required):
            continue
        stop = post.get("stopName") or post.get("stopCode")
        if not stop:
            continue
        seconds = int(post.get("delaySeconds") or 0)
        result = {
            "postText": str(post["postText"]),
            "postUrl": str(post["postUrl"]),
            "route": str(post["line"]),
            "stop": str(stop),
            "observedAt": str(post["eventTimestamp"]),
            # Match JavaScript Math.round for signed values.
            "delayMinutes": math.floor(seconds / 60 + 0.5),
            "vehicleRef": str(post["vehicleRef"]),
            "operatorRef": str(post["operatorRef"]),
            "operatorName": (operator_names or {}).get(
                str(post["operatorRef"]), str(post["operatorRef"])),
            "journeyRef": str(post["journeyRef"]),
            "stopCode": str(post.get("stopCode") or ""),
        }
        result["recentDepartures"] = _recent_departures(
            audit_conn, post)
        return result
    raise ValueError("no recent post has complete exact-journey and stop provenance")


def read_bot_post(path: Path, post_uri: str, post_url: str,
                  audit_conn: sqlite3.Connection | None = None,
                  operator_names: dict[str, str] | None = None) -> dict:
    """Build one card only from the bot's stored successful-post provenance."""
    if not path.is_file():
        raise FileNotFoundError(path)
    if not post_uri.startswith("at://") or \
            "/app.bsky.feed.post/" not in post_uri:
        raise ValueError("post URI is not a full Bluesky post AT URI")
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        columns = {
            str(row[1]) for row in conn.execute(
                "PRAGMA table_info(engagement_analytics)")
        }
        missing = sorted(POST_PROVENANCE_COLUMNS - columns)
        if missing:
            raise RuntimeError(
                "engagement database predates exact post provenance: "
                + ", ".join(missing))
        row = conn.execute(
            """SELECT operator_ref, vehicle_ref, line, journey_ref,
                      event_timestamp, delay_seconds, stop_code, stop_name,
                      post_uri, post_content, low_confidence
                 FROM engagement_analytics
                WHERE post_uri = ?
                ORDER BY id DESC LIMIT 1""",
            (post_uri,),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        raise ValueError("the requested post is not in the bot's successful-post log")
    if bool(row["low_confidence"]):
        raise ValueError("the requested post has low-confidence journey provenance")
    payload = {
        "posts": [{
            "postText": row["post_content"],
            "postUrl": post_url,
            "postUri": row["post_uri"],
            "line": row["line"],
            "eventTimestamp": row["event_timestamp"],
            "operatorRef": row["operator_ref"],
            "vehicleRef": row["vehicle_ref"],
            "journeyRef": row["journey_ref"],
            "stopCode": row["stop_code"],
            "stopName": row["stop_name"],
            "delaySeconds": row["delay_seconds"],
        }],
    }
    names = {**DEFAULT_OPERATOR_NAMES, **(operator_names or {})}
    result = build_bot_said(payload, audit_conn, names)
    result["postUri"] = post_uri
    return result


def build_pack(audit: dict, recent: dict,
               now: datetime | None = None,
               audit_conn: sqlite3.Connection | None = None,
               operator: str | None = None) -> dict:
    week = build_week(audit, operator)
    if audit_conn is not None:
        week["distribution"] = build_distribution(audit_conn, audit, week)
    return {
        "generatedAt": (now or datetime.now(timezone.utc)).isoformat(),
        "botSaid": build_bot_said(
            recent, audit_conn, _operator_names(audit)),
        "busWeek": week,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--audit-json", type=Path)
    parser.add_argument("--recent-posts-json", type=Path)
    parser.add_argument("--app-db", type=Path)
    parser.add_argument("--post-uri")
    parser.add_argument("--post-url")
    parser.add_argument("--audit-db", type=Path)
    parser.add_argument(
        "--operator",
        help="operator code for weekly cards (defaults to audit JSON selection)")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    single = bool(args.app_db or args.post_uri or args.post_url)
    if single and not all((args.app_db, args.post_uri, args.post_url)):
        parser.error("single-card mode requires --app-db, --post-uri and --post-url")
    if single and (args.audit_json or args.recent_posts_json or args.operator):
        parser.error(
            "single-card mode cannot be combined with weekly pack inputs")
    if not single and not all((args.audit_json, args.recent_posts_json)):
        parser.error(
            "weekly mode requires --audit-json and --recent-posts-json")
    if args.audit_db and not args.audit_db.is_file():
        parser.error(f"audit database not found: {args.audit_db}")
    audit_conn = sqlite3.connect(
        f"{args.audit_db.resolve().as_uri()}?mode=ro", uri=True
    ) if args.audit_db else None
    try:
        if single:
            pack = {
                "generatedAt": datetime.now(timezone.utc).isoformat(),
                "botSaid": read_bot_post(
                    args.app_db, args.post_uri, args.post_url,
                    audit_conn=audit_conn),
            }
        else:
            audit = json.loads(args.audit_json.read_text(encoding="utf-8"))
            recent = json.loads(
                args.recent_posts_json.read_text(encoding="utf-8"))
            pack = build_pack(
                audit, recent, audit_conn=audit_conn,
                operator=args.operator)
    finally:
        if audit_conn is not None:
            audit_conn.close()
    args.output.write_text(
        json.dumps(pack, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
