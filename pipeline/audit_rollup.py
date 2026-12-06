#!/usr/bin/env python3
"""
Daily rollup and pruning for the Bristol bus audit.

Turns the raw timing-point observations and the scheduled-trips snapshot into
per-day, per-route summaries the public site serves, then prunes raw rows older
than the retention window so audit.db stays small. Reads and writes audit.db
only. Full method and rationale are in AUDIT_METHODOLOGY.md.

Run from the bristol-live-buses folder:
    python audit_rollup.py            roll up today
    python audit_rollup.py 20260601   roll up a specific YYYYMMDD
    python audit_rollup.py 20260601 --no-prune
    python audit_rollup.py 20260601 --allow-large-restatement  attended only
    python audit_rollup.py --backfill-duty-gaps
    python audit_rollup.py --backfill-geo-routes
    python audit_rollup.py --backfill-hours
    python audit_rollup.py --backfill-segments
"""

import os
import audit_writer
from snapshot_quality import denominator_reasons, withheld_routes
from sample_quality import write_day as write_sample_support
import sys
import json
import sqlite3
import statistics
from datetime import datetime, timedelta, timezone
from dateutil import tz

from audit_operators import SHOW_OPERATORS, NETWORK_LABEL, public_route
import route_split
from audit_publication import day_consistency_reasons
from on_time_rule import (ON_TIME_HIGH_S, ON_TIME_LOW_S,  # noqa: F401 - re-exported
                          FINAL_STOP_RULE_FROM, delay_band, delay_bucket,
                          final_early, is_on_time)
from audit_geo import load_geo_index, geo_for
from audit_fleet import load_fleet_index, fleet_for, fleet_number

HERE = os.path.dirname(os.path.abspath(__file__))
AUDIT_DB = os.getenv("BBB_AUDIT_DB", os.path.join(HERE, "audit.db"))
SQLITE_BUSY_TIMEOUT_MS = 60_000

TARGET_TZ = tz.gettz("Europe/London") or tz.tzlocal()

DISTANCE_GATE_M = 150
RAW_RETENTION_DAYS = 95
MIN_GEO_MATCH_PCT = 90.0
MAX_UNATTENDED_RESTATEMENT_LOSS_PCT = 25.0

# A coverage day is evidence only when the collector was present for the whole
# scheduled operating window.  Production polls every 30 seconds; the margins
# allow a bus to appear shortly before its first departure and up to an hour
# after the final trip starts.
COLLECTOR_POLL_INTERVAL_S = 30
POLL_WINDOW_BEFORE_FIRST_S = 15 * 60
POLL_WINDOW_AFTER_LAST_S = 60 * 60
MIN_SUCCESSFUL_POLL_COVERAGE_PCT = 90.0
MIN_SUCCESSFUL_POLL_RATE_PCT = 95.0
MAX_POLL_BOUNDARY_GAP_S = 5 * 60
MAX_SUCCESSFUL_POLL_GAP_S = 15 * 60
MIN_MATCH_RATE_PCT = 80.0
MIN_DUTY_DETAIL_COVERAGE_PCT = 95.0
MAX_DUTY_CONNECTION_S = 60 * 60
# Planning #146, "bus was on another journey" (an estimate, kept apart from
# "very likely didn't run"): the scheduled bus has a reading on a different
# journey at least this far inside the missing journey's run.
OTHER_JOURNEY_MARGIN_S = 10 * 60
# Another timetable copy of the same journey: same route and direction,
# starting within this of it. A bus on that copy says nothing.
DUPLICATE_COPY_S = 5 * 60
FUZZY_MATCH_WINDOW_S = 10 * 60
UNKNOWN_ROUTE = "(unknown)"
UNKNOWN_DIRECTION = -1

DELAY_BUCKETS = [
    "early_5plus",
    "early_1_5",
    "on_time",
    "late_6_10",
    "late_10_20",
    "late_20plus",
]

PEAK_BANDS = ["am_peak", "interpeak", "pm_peak", "evening"]


def connect_audit_db(path=None):
    """Wait out one short collector write instead of failing the rollup."""
    return audit_writer.connect(path or AUDIT_DB,
                                busy_timeout_s=SQLITE_BUSY_TIMEOUT_MS / 1000)


def migrate_overall_pk(cur):
    """Older databases had daily_overall_summary keyed on service_date alone,
    which cannot hold one row per operator. Rebuild it with a composite
    (service_date, operator) key, preserving existing rows."""
    row = cur.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='daily_overall_summary'"
    ).fetchone()
    if not row or not row[0] or "PRIMARY KEY (service_date, operator)" in row[0]:
        return
    cur.execute("ALTER TABLE daily_overall_summary RENAME TO daily_overall_summary_old")
    cur.execute(
        """CREATE TABLE daily_overall_summary (
               service_date        TEXT NOT NULL,
               operator            TEXT NOT NULL,
               readings_in_gate    INTEGER,
               on_time             INTEGER,
               early               INTEGER,
               late                INTEGER,
               on_time_pct         REAL,
               mean_delay_s        INTEGER,
               median_delay_s      INTEGER,
               readings_total      INTEGER,
               excluded_distance   INTEGER,
               median_gate_dist_m  INTEGER,
               expected_trips      INTEGER,
               observed_trips      INTEGER,
               coverage_pct        REAL,
               PRIMARY KEY (service_date, operator)
           )"""
    )
    cur.execute("INSERT INTO daily_overall_summary SELECT * FROM daily_overall_summary_old")
    cur.execute("DROP TABLE daily_overall_summary_old")
    print("  migrated daily_overall_summary to (service_date, operator) key.")


def init_summary_tables(conn):
    cur = conn.cursor()
    cur.execute("PRAGMA journal_mode=WAL;")
    raw_tables = {row[0] for row in cur.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    if "timepoint_observations" in raw_tables:
        raw_columns = {row[1] for row in cur.execute(
            "PRAGMA table_info(timepoint_observations)")}
        if "is_origin" not in raw_columns:
            cur.execute(
                "ALTER TABLE timepoint_observations ADD COLUMN "
                "is_origin INTEGER NOT NULL DEFAULT 0")
        if "match_tier" not in raw_columns:
            cur.execute(
                "ALTER TABLE timepoint_observations ADD COLUMN match_tier TEXT")
    if "expected_trips" in raw_tables:
        expected_columns = {row[1] for row in cur.execute(
            "PRAGMA table_info(expected_trips)")}
        if "direction" not in expected_columns:
            cur.execute("ALTER TABLE expected_trips ADD COLUMN direction INTEGER")
    cur.execute(
        """CREATE TABLE IF NOT EXISTS daily_route_summary (
               service_date        TEXT NOT NULL,
               operator            TEXT NOT NULL,
               route               TEXT,
               readings_in_gate    INTEGER,
               on_time             INTEGER,
               early               INTEGER,
               late                INTEGER,
               on_time_pct         REAL,
               mean_delay_s        INTEGER,
               median_delay_s      INTEGER,
               readings_total      INTEGER,
               excluded_distance   INTEGER,
               median_gate_dist_m  INTEGER,
               expected_trips      INTEGER,
               observed_trips      INTEGER,
               coverage_pct        REAL,
               PRIMARY KEY (service_date, operator, route)
           )"""
    )
    cur.execute(
        """CREATE TABLE IF NOT EXISTS daily_overall_summary (
               service_date        TEXT NOT NULL,
               operator            TEXT NOT NULL,
               readings_in_gate    INTEGER,
               on_time             INTEGER,
               early               INTEGER,
               late                INTEGER,
               on_time_pct         REAL,
               mean_delay_s        INTEGER,
               median_delay_s      INTEGER,
               readings_total      INTEGER,
               excluded_distance   INTEGER,
               median_gate_dist_m  INTEGER,
               expected_trips      INTEGER,
               observed_trips      INTEGER,
               coverage_pct        REAL,
               PRIMARY KEY (service_date, operator)
           )"""
    )
    migrate_overall_pk(cur)
    cur.execute(
        """CREATE TABLE IF NOT EXISTS daily_delay_histogram (
               service_date  TEXT NOT NULL,
               operator      TEXT NOT NULL,
               route         TEXT,
               bucket        TEXT NOT NULL,
               n             INTEGER NOT NULL
           )"""
    )
    cur.execute(
        "CREATE INDEX IF NOT EXISTS ix_hist_date ON daily_delay_histogram(service_date, operator)"
    )
    # Readings at the last timing point of a trip, and how many of them count
    # as on time only because early arrival there is not a failure. The page
    # uses these for the stricter figure beside the headline.
    cur.execute(
        """CREATE TABLE IF NOT EXISTS daily_final_stop_summary (
               service_date        TEXT NOT NULL,
               operator            TEXT NOT NULL,
               route               TEXT,
               final_readings      INTEGER NOT NULL,
               final_early_on_time INTEGER NOT NULL
           )"""
    )
    cur.execute(
        "CREATE INDEX IF NOT EXISTS ix_final_stop_date "
        "ON daily_final_stop_summary(service_date, operator)"
    )
    cur.execute(
        """CREATE TABLE IF NOT EXISTS daily_peak_summary (
               service_date      TEXT NOT NULL,
               operator          TEXT NOT NULL,
               route             TEXT,
               peak_band         TEXT NOT NULL,
               readings_in_gate  INTEGER,
               on_time           INTEGER,
               early             INTEGER,
               late              INTEGER,
               on_time_pct       REAL,
               mean_delay_s      INTEGER,
               median_delay_s    INTEGER
           )"""
    )
    cur.execute(
        "CREATE INDEX IF NOT EXISTS ix_peak_date ON daily_peak_summary(service_date, operator)"
    )
    # Punctuality by the local clock hour of the scheduled timing-point time.
    # route NULL is the label's whole network, as in daily_peak_summary.
    cur.execute(
        """CREATE TABLE IF NOT EXISTS daily_hour_summary (
               service_date      TEXT NOT NULL,
               operator          TEXT NOT NULL,
               route             TEXT,
               hour              INTEGER NOT NULL,
               readings_in_gate  INTEGER NOT NULL,
               on_time           INTEGER NOT NULL,
               early             INTEGER NOT NULL,
               late              INTEGER NOT NULL
           )"""
    )
    cur.execute(
        "CREATE INDEX IF NOT EXISTS ix_hour_date ON daily_hour_summary(service_date, operator)"
    )
    cur.execute(
        """CREATE TABLE IF NOT EXISTS daily_geo_summary (
               service_date      TEXT NOT NULL,
               operator          TEXT NOT NULL,
               geo_type          TEXT NOT NULL,
               geo_key           TEXT NOT NULL,
               readings_in_gate  INTEGER,
               on_time           INTEGER,
               on_time_pct       REAL,
               mean_delay_s      INTEGER,
               median_delay_s    INTEGER,
               PRIMARY KEY (service_date, operator, geo_type, geo_key)
           )"""
    )
    cur.execute(
        """CREATE TABLE IF NOT EXISTS daily_geo_route_summary (
               service_date      TEXT NOT NULL,
               operator          TEXT NOT NULL,
               source_operator   TEXT NOT NULL,
               geo_type          TEXT NOT NULL,
               geo_key           TEXT NOT NULL,
               route             TEXT NOT NULL,
               readings_in_gate  INTEGER,
               on_time           INTEGER,
               early             INTEGER,
               late              INTEGER,
               on_time_pct       REAL,
               mean_delay_s      INTEGER,
               median_delay_s    INTEGER,
               PRIMARY KEY (
                   service_date, operator, source_operator,
                   geo_type, geo_key, route
               )
           )"""
    )
    cur.execute(
        """CREATE TABLE IF NOT EXISTS daily_fleet_summary (
               service_date      TEXT NOT NULL,
               operator          TEXT NOT NULL,
               model             TEXT NOT NULL,
               electric          INTEGER,
               fuel              TEXT,
               vehicles          INTEGER,
               readings_in_gate  INTEGER,
               on_time           INTEGER,
               on_time_pct       REAL,
               mean_delay_s      INTEGER,
               median_delay_s    INTEGER,
               routes_json       TEXT,
               PRIMARY KEY (service_date, operator, model)
           )"""
    )
    cur.execute(
        """CREATE TABLE IF NOT EXISTS daily_route_class (
               service_date  TEXT NOT NULL,
               operator      TEXT NOT NULL,
               route         TEXT NOT NULL,
               frequent      INTEGER,
               peak_hourly   INTEGER,
               PRIMARY KEY (service_date, operator, route)
           )"""
    )
    cur.execute(
        """CREATE TABLE IF NOT EXISTS daily_trip_coverage_days (
               service_date                 TEXT PRIMARY KEY,
               is_valid                     INTEGER NOT NULL,
               invalid_reasons_json         TEXT NOT NULL,
               poll_window_start            TEXT,
               poll_window_end              TEXT,
               expected_polls               INTEGER NOT NULL,
               recorded_polls               INTEGER NOT NULL,
               successful_polls             INTEGER NOT NULL,
               successful_poll_rate_pct     REAL,
               successful_poll_coverage_pct REAL,
               max_successful_poll_gap_s     INTEGER,
               candidate_readings           INTEGER NOT NULL,
               matched_readings             INTEGER NOT NULL,
               match_rate_pct               REAL,
               scheduled_trips              INTEGER NOT NULL,
               observed_trips               INTEGER NOT NULL,
               unobserved_trips             INTEGER NOT NULL,
               exact_observed_trips         INTEGER NOT NULL,
               fuzzy_observed_trips         INTEGER NOT NULL,
               unknown_tier_observed_trips  INTEGER NOT NULL,
               invalid_departure_times      INTEGER NOT NULL
           )"""
    )
    cur.execute(
        """CREATE TABLE IF NOT EXISTS daily_trip_coverage (
               service_date                TEXT NOT NULL,
               operator                    TEXT NOT NULL,
               route                       TEXT NOT NULL,
               direction                   INTEGER NOT NULL,
               time_band                   TEXT NOT NULL,
               scheduled_trips             INTEGER NOT NULL,
               observed_trips              INTEGER NOT NULL,
               unobserved_trips            INTEGER NOT NULL,
               exact_observed_trips        INTEGER NOT NULL,
               fuzzy_observed_trips        INTEGER NOT NULL,
               unknown_tier_observed_trips INTEGER NOT NULL,
               PRIMARY KEY (
                   service_date, operator, route, direction, time_band
               ),
               FOREIGN KEY (service_date)
                   REFERENCES daily_trip_coverage_days(service_date)
           )"""
    )
    # Routes left out of a day's coverage because their scheduled-trip count
    # is in doubt. Their trips are in neither the day nor the route totals.
    cur.execute(
        """CREATE TABLE IF NOT EXISTS daily_trip_coverage_withheld (
               service_date     TEXT NOT NULL,
               operator         TEXT NOT NULL,
               route            TEXT NOT NULL,
               scheduled_trips  INTEGER NOT NULL,
               observed_trips   INTEGER NOT NULL,
               reasons_json     TEXT NOT NULL,
               PRIMARY KEY (service_date, operator, route)
           )"""
    )
    cur.execute(
        """CREATE VIEW IF NOT EXISTS valid_daily_trip_coverage AS
               SELECT coverage.*
               FROM daily_trip_coverage coverage
               JOIN daily_trip_coverage_days day
                 ON day.service_date = coverage.service_date
               WHERE day.is_valid = 1"""
    )
    cur.execute(
        """CREATE TABLE IF NOT EXISTS daily_duty_gap_days (
               service_date             TEXT NOT NULL,
               operator                 TEXT NOT NULL,
               is_valid                 INTEGER NOT NULL,
               invalid_reasons_json     TEXT NOT NULL,
               scheduled_trips          INTEGER NOT NULL,
               duty_detail_trips        INTEGER NOT NULL,
               duty_detail_pct          REAL,
               scheduled_blocks         INTEGER NOT NULL,
               usable_blocks            INTEGER NOT NULL,
               missing_middle_trips     INTEGER NOT NULL,
               same_vehicle_gaps        INTEGER NOT NULL,
               short_connection_gaps    INTEGER NOT NULL,
               ambiguous_match_gaps     INTEGER NOT NULL,
               strict_candidate_gaps    INTEGER NOT NULL,
               PRIMARY KEY (service_date, operator)
           )"""
    )
    cur.execute(
        """CREATE TABLE IF NOT EXISTS daily_duty_gap_candidates (
               service_date             TEXT NOT NULL,
               operator                 TEXT NOT NULL,
               block_id                 TEXT NOT NULL,
               trip_id                  TEXT NOT NULL,
               route                    TEXT NOT NULL,
               direction                INTEGER NOT NULL,
               first_departure          TEXT NOT NULL,
               last_departure           TEXT NOT NULL,
               vehicle_ref              TEXT NOT NULL,
               previous_trip_id         TEXT NOT NULL,
               previous_route           TEXT NOT NULL,
               previous_departure       TEXT NOT NULL,
               previous_siri_ref        TEXT NOT NULL,
               next_trip_id             TEXT NOT NULL,
               next_route               TEXT NOT NULL,
               next_departure           TEXT NOT NULL,
               next_siri_ref            TEXT NOT NULL,
               connection_before_s      INTEGER NOT NULL,
               connection_after_s       INTEGER NOT NULL,
               previous_match_window    INTEGER NOT NULL,
               next_match_window        INTEGER NOT NULL,
               PRIMARY KEY (service_date, operator, trip_id)
           )"""
    )
    cur.execute(
        """CREATE TABLE IF NOT EXISTS daily_other_journey_gaps (
               service_date             TEXT NOT NULL,
               operator                 TEXT NOT NULL,
               block_id                 TEXT NOT NULL,
               trip_id                  TEXT NOT NULL,
               route                    TEXT NOT NULL,
               direction                INTEGER NOT NULL,
               first_departure          TEXT NOT NULL,
               last_departure           TEXT NOT NULL,
               vehicle_ref              TEXT NOT NULL,
               other_trip_id            TEXT NOT NULL,
               other_route              TEXT NOT NULL,
               other_recorded_at        TEXT NOT NULL,
               PRIMARY KEY (service_date, operator, trip_id)
           )"""
    )
    cur.execute(
        """CREATE VIEW IF NOT EXISTS valid_daily_other_journey_gaps AS
               SELECT gap.*
               FROM daily_other_journey_gaps gap
               JOIN daily_duty_gap_days day
                 ON day.service_date = gap.service_date
                AND day.operator = gap.operator
               WHERE day.is_valid = 1"""
    )
    cur.execute(
        """CREATE VIEW IF NOT EXISTS valid_daily_duty_gap_days AS
               SELECT * FROM daily_duty_gap_days WHERE is_valid = 1"""
    )
    cur.execute(
        """CREATE VIEW IF NOT EXISTS valid_daily_duty_gap_candidates AS
               SELECT candidate.*
               FROM daily_duty_gap_candidates candidate
               JOIN daily_duty_gap_days day
                 ON day.service_date = candidate.service_date
                AND day.operator = candidate.operator
               WHERE day.is_valid = 1"""
    )
    conn.commit()


def peak_band_for(scheduled_local):
    try:
        hour = int(scheduled_local[11:13])
    except (TypeError, ValueError, IndexError):
        return "evening"
    if 7 <= hour <= 9:
        return "am_peak"
    if 10 <= hour <= 15:
        return "interpeak"
    if 16 <= hour <= 18:
        return "pm_peak"
    return "evening"


def local_hour(scheduled_local):
    """Wall-clock hour of a stored scheduled time, or None if unreadable.

    The collector stores an aware local datetime ("2026-10-25 01:30:00+01:00"),
    so the text already carries the hour as shown on the timetable and bus stop.
    On the autumn change day both 01:xx hours read 1; in spring there is no 1.
    """
    try:
        hour = int(scheduled_local[11:13])
    except (TypeError, ValueError, IndexError):
        return None
    return hour if 0 <= hour <= 23 else None


def rollup_hours(conn, date_str, operators, label, *, commit=True):
    """Replace one day's hourly punctuality for one public label."""
    op_ph = ",".join("?" for _ in operators)
    pooled = len(operators) > 1
    counts = {}
    split = route_split.for_connection(conn)
    stop_sql = route_split.column_or_null(conn, "timepoint_observations", "stop_code")
    final_sql = route_split.column_or_null(conn, "timepoint_observations", "is_final")
    for (operator, route, delay_s, dist_m, scheduled_local,
         trip_id, stop_code, is_final) in conn.execute(
            f"""SELECT operator, route, observed_delay_s, gps_distance_m, scheduled_local,
                      trip_id, {stop_sql}, {final_sql}
               FROM timepoint_observations
               WHERE service_date = ? AND operator IN ({op_ph})
                 AND COALESCE(is_origin, 0) = 0""",
            (date_str, *operators)):
        if dist_m is None or dist_m > DISTANCE_GATE_M or delay_s is None:
            continue
        hour = local_hour(scheduled_local)
        if hour is None:
            continue
        band = delay_band(delay_s, is_final)
        label_route = public_route(
            operator, split.route(operator, route, trip_id, stop_code), pooled)
        # Readings without a route count towards the network row only.
        keys = [(None, hour)] + ([(label_route, hour)] if label_route is not None else [])
        for key in keys:
            cell = counts.setdefault(key, {"on_time": 0, "early": 0, "late": 0})
            cell[band] += 1
    conn.execute(
        "DELETE FROM daily_hour_summary WHERE service_date = ? AND operator = ?",
        (date_str, label),
    )
    conn.executemany(
        "INSERT INTO daily_hour_summary VALUES (?,?,?,?,?,?,?,?)",
        [
            (date_str, label, route, hour,
             cell["on_time"] + cell["early"] + cell["late"],
             cell["on_time"], cell["early"], cell["late"])
            for (route, hour), cell in sorted(
                counts.items(), key=lambda item: (item[0][0] is None, item[0][0] or "", item[0][1]))
        ],
    )
    if commit:
        conn.commit()
    return len(counts)


def open_timetable():
    """Read-only timetable connection for timetable-fit stretches, or None."""
    path = os.getenv("BBB_TIMETABLE_DB", "/var/lib/bristolbusbot/pipeline/timetable.db")
    if not os.path.exists(path):
        return None
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def rollup_segments_day(conn, timetable, date_str):
    import audit_segments
    previous = conn.row_factory
    conn.row_factory = sqlite3.Row
    try:
        return audit_segments.rollup_day(conn, timetable, date_str)
    finally:
        conn.row_factory = previous


def hour_backfill_dates(conn):
    """Rolled-up days whose raw readings are still retained."""
    return [
        row[0] for row in conn.execute(
            """SELECT DISTINCT summary.service_date
                 FROM daily_overall_summary summary
                WHERE EXISTS (
                      SELECT 1 FROM timepoint_observations raw
                       WHERE raw.service_date = summary.service_date)
                ORDER BY summary.service_date""")
    ]


def new_accumulator():
    return {
        "delays": [],
        "gate_dists": [],
        "on_time": 0,
        "early": 0,
        "late": 0,
        "readings_total": 0,
        "excluded_distance": 0,
        "final_readings": 0,
        "final_early": 0,
        "hist": {bucket: 0 for bucket in DELAY_BUCKETS},
        "peak": {
            band: {"delays": [], "on_time": 0, "early": 0, "late": 0}
            for band in PEAK_BANDS
        },
    }


def fold_into(target, source):
    target["delays"].extend(source["delays"])
    target["gate_dists"].extend(source["gate_dists"])
    target["on_time"] += source["on_time"]
    target["early"] += source["early"]
    target["late"] += source["late"]
    target["readings_total"] += source["readings_total"]
    target["excluded_distance"] += source["excluded_distance"]
    target["final_readings"] += source["final_readings"]
    target["final_early"] += source["final_early"]
    for bucket in DELAY_BUCKETS:
        target["hist"][bucket] += source["hist"][bucket]
    for band in PEAK_BANDS:
        source_band = source["peak"][band]
        target_band = target["peak"][band]
        target_band["delays"].extend(source_band["delays"])
        target_band["on_time"] += source_band["on_time"]
        target_band["early"] += source_band["early"]
        target_band["late"] += source_band["late"]


def punctuality_stats(accumulator):
    delays = accumulator["delays"]
    in_gate = len(delays)
    return {
        "in_gate": in_gate,
        "on_time_pct": round(100.0 * accumulator["on_time"] / in_gate, 1) if in_gate else None,
        "mean_delay": int(round(statistics.mean(delays))) if delays else None,
        "median_delay": int(round(statistics.median(delays))) if delays else None,
        "median_dist": int(round(statistics.median(accumulator["gate_dists"]))) if accumulator["gate_dists"] else None,
    }


def peak_band_row(band_stats):
    delays = band_stats["delays"]
    in_gate = len(delays)
    return (
        in_gate,
        band_stats["on_time"],
        band_stats["early"],
        band_stats["late"],
        round(100.0 * band_stats["on_time"] / in_gate, 1) if in_gate else None,
        int(round(statistics.mean(delays))) if delays else None,
        int(round(statistics.median(delays))) if delays else None,
    )


def gtfs_time_seconds(value):
    """Parse an extended GTFS time such as 29:42:00 without wrapping it."""
    if not value:
        return None
    try:
        hour, minute, second = (int(part) for part in value.split(":")[:3])
    except (TypeError, ValueError):
        return None
    if hour < 0 or not 0 <= minute < 60 or not 0 <= second < 60:
        return None
    return hour * 3600 + minute * 60 + second


def trip_time_band_for(first_departure):
    seconds = gtfs_time_seconds(first_departure)
    if seconds is None:
        return "unknown"
    hour = (seconds // 3600) % 24
    if 7 <= hour <= 9:
        return "am_peak"
    if 10 <= hour <= 15:
        return "interpeak"
    if 16 <= hour <= 18:
        return "pm_peak"
    return "evening"


def load_trip_coverage_rows(conn, date_str, operators):
    """Return the scheduled trips and whether the existing audit saw them.

    This is the one trip-coverage definition used by both the public route
    summary and the new private, more detailed rollup.  An observation that is
    not in the day's scheduled snapshot cannot inflate coverage.
    """
    op_ph = ",".join("?" for _ in operators)
    rows = conn.execute(
        f"""WITH observed AS (
                SELECT trip_id,
                       MAX(CASE WHEN match_tier = 'exact' THEN 1 ELSE 0 END)
                           AS had_exact,
                       MAX(CASE WHEN match_tier = 'fuzzy' THEN 1 ELSE 0 END)
                           AS had_fuzzy
                FROM timepoint_observations
                WHERE service_date = ? AND operator IN ({op_ph})
                GROUP BY trip_id
            )
            SELECT expected.operator, expected.route, expected.trip_id,
                   COALESCE(expected.direction, ?), expected.first_departure,
                   CASE WHEN observed.trip_id IS NULL THEN 0 ELSE 1 END,
                   COALESCE(observed.had_exact, 0),
                   COALESCE(observed.had_fuzzy, 0)
            FROM expected_trips expected
            LEFT JOIN observed ON observed.trip_id = expected.trip_id
            WHERE expected.service_date = ?
              AND expected.operator IN ({op_ph})""",
        (date_str, *operators, UNKNOWN_DIRECTION, date_str, *operators),
    ).fetchall()
    split = route_split.for_connection(conn)
    return [
        {
            "operator": operator,
            "route": route or UNKNOWN_ROUTE,
            # The public label: "4 Bath" where First's 4 also runs elsewhere.
            "label_route": split.route(operator, route, trip_id) or UNKNOWN_ROUTE,
            "trip_id": trip_id,
            "direction": direction,
            "first_departure": first_departure,
            "observed": bool(observed),
            "match_tier": (
                "exact" if had_exact else "fuzzy" if had_fuzzy
                else "unknown" if observed else None
            ),
        }
        for (operator, route, trip_id, direction, first_departure,
             observed, had_exact, had_fuzzy) in rows
    ]


def withheld_key(row):
    """The (operator, route) key snapshot_quality uses for a coverage row."""
    return (row["operator"], "" if row["route"] == UNKNOWN_ROUTE else row["route"])


def route_trip_counts(conn, date_str, operators):
    """Scheduled and observed trips per route label, without withheld routes.

    Returns (expected, observed, withheld_labels). A withheld route's trips are
    left out of both counts and its label is returned so its coverage prints
    as withheld rather than as a gap."""
    pooled = len(operators) > 1
    withheld = withheld_routes(conn, date_str)
    expected = {}
    observed = {}
    withheld_labels = set()
    for row in load_trip_coverage_rows(conn, date_str, operators):
        route = None if row["label_route"] == UNKNOWN_ROUTE else row["label_route"]
        label = public_route(row["operator"], route, pooled)
        if withheld_key(row) in withheld:
            withheld_labels.add(label)
            continue
        expected[label] = expected.get(label, 0) + 1
        if row["observed"]:
            observed[label] = observed.get(label, 0) + 1
    return expected, observed, withheld_labels


def scheduled_poll_window(date_str, rows):
    departure_seconds = [
        gtfs_time_seconds(row["first_departure"]) for row in rows
    ]
    valid_seconds = [value for value in departure_seconds if value is not None]
    invalid_count = len(departure_seconds) - len(valid_seconds)
    if not valid_seconds:
        return None, None, invalid_count
    midnight = datetime.strptime(date_str, "%Y%m%d").replace(tzinfo=TARGET_TZ)
    start = midnight + timedelta(
        seconds=min(valid_seconds) - POLL_WINDOW_BEFORE_FIRST_S)
    end = midnight + timedelta(
        seconds=max(valid_seconds) + POLL_WINDOW_AFTER_LAST_S)
    return start.astimezone(timezone.utc), end.astimezone(timezone.utc), invalid_count


def collector_quality(conn, window_start, window_end):
    empty = {
        "poll_window_start": None,
        "poll_window_end": None,
        "expected_polls": 0,
        "recorded_polls": 0,
        "successful_polls": 0,
        "successful_poll_rate_pct": None,
        "successful_poll_coverage_pct": None,
        "max_successful_poll_gap_s": None,
        "candidate_readings": 0,
        "matched_readings": 0,
        "match_rate_pct": None,
        "reasons": [],
    }
    if window_start is None or window_end is None:
        return empty

    poll_rows = conn.execute(
        """SELECT poll_at, ok, candidates, matched
           FROM poll_log
           WHERE poll_at >= ? AND poll_at < ?
           ORDER BY poll_at""",
        (window_start.isoformat(), window_end.isoformat()),
    ).fetchall()
    expected_polls = max(
        1, round((window_end - window_start).total_seconds()
                 / COLLECTOR_POLL_INTERVAL_S))
    successful_times = []
    for poll_at, ok, _candidates, _matched in poll_rows:
        if ok:
            try:
                parsed = datetime.fromisoformat(poll_at.replace("Z", "+00:00"))
            except (AttributeError, ValueError):
                continue
            successful_times.append(parsed.astimezone(timezone.utc))

    recorded = len(poll_rows)
    successful = sum(bool(row[1]) for row in poll_rows)
    success_rate = (
        round(100.0 * successful / recorded, 2) if recorded else None)
    completeness = round(
        min(100.0, 100.0 * successful / expected_polls), 2)
    candidates = sum(int(row[2] or 0) for row in poll_rows)
    matched = sum(int(row[3] or 0) for row in poll_rows)
    match_rate = (
        round(100.0 * matched / candidates, 2) if candidates else None)

    reasons = []
    max_gap = None
    if successful_times:
        boundary_start = (successful_times[0] - window_start).total_seconds()
        boundary_end = (window_end - successful_times[-1]).total_seconds()
        internal_gaps = [
            (right - left).total_seconds()
            for left, right in zip(successful_times, successful_times[1:])
        ]
        max_gap = round(max([boundary_start, boundary_end, *internal_gaps]))
        if boundary_start > MAX_POLL_BOUNDARY_GAP_S:
            reasons.append("collector_started_after_schedule_window")
        if boundary_end > MAX_POLL_BOUNDARY_GAP_S:
            reasons.append("collector_stopped_before_schedule_window_closed")
        if internal_gaps and max(internal_gaps) > MAX_SUCCESSFUL_POLL_GAP_S:
            reasons.append("successful_poll_gap_over_15_minutes")
    else:
        reasons.append("no_successful_polls")

    if completeness < MIN_SUCCESSFUL_POLL_COVERAGE_PCT:
        reasons.append("successful_poll_coverage_below_90pct")
    if success_rate is None or success_rate < MIN_SUCCESSFUL_POLL_RATE_PCT:
        reasons.append("successful_poll_rate_below_95pct")
    if not candidates:
        reasons.append("no_in_area_match_candidates")
    elif match_rate < MIN_MATCH_RATE_PCT:
        reasons.append("matching_rate_below_80pct")

    return {
        "poll_window_start": window_start.isoformat(),
        "poll_window_end": window_end.isoformat(),
        "expected_polls": expected_polls,
        "recorded_polls": recorded,
        "successful_polls": successful,
        "successful_poll_rate_pct": success_rate,
        "successful_poll_coverage_pct": completeness,
        "max_successful_poll_gap_s": max_gap,
        "candidate_readings": candidates,
        "matched_readings": matched,
        "match_rate_pct": match_rate,
        "reasons": reasons,
    }


def rollup_trip_coverage(conn, date_str, operators=SHOW_OPERATORS):
    rows = load_trip_coverage_rows(conn, date_str, operators)
    window_start, window_end, invalid_times = scheduled_poll_window(
        date_str, rows)
    quality = collector_quality(conn, window_start, window_end)
    reasons = list(quality.pop("reasons"))
    reasons.extend(denominator_reasons(conn, date_str))
    if not rows:
        reasons.append("no_scheduled_trips")
    if invalid_times:
        reasons.append("invalid_departure_times")
    if rows and window_start is None:
        reasons.append("no_valid_departure_times")
    reasons = sorted(set(reasons))

    # Routes whose denominator is in doubt (identical twin schedules) are
    # counted separately; every other route keeps its coverage.
    withheld = withheld_routes(conn, date_str)
    withheld_counts = {}
    counted = []
    for row in rows:
        key = withheld_key(row)
        if key in withheld:
            entry = withheld_counts.setdefault(key, {"scheduled": 0, "observed": 0})
            entry["scheduled"] += 1
            entry["observed"] += int(row["observed"])
        else:
            counted.append(row)

    groups = {}
    totals = {
        "scheduled": len(counted), "observed": 0, "exact": 0,
        "fuzzy": 0, "unknown": 0,
    }
    for row in counted:
        band = trip_time_band_for(row["first_departure"])
        for label in (row["operator"], NETWORK_LABEL):
            route = public_route(row["operator"], row["label_route"], label == NETWORK_LABEL)
            key = (label, route, row["direction"], band)
            group = groups.setdefault(key, {
                "scheduled": 0, "observed": 0, "exact": 0,
                "fuzzy": 0, "unknown": 0,
            })
            group["scheduled"] += 1
            if row["observed"]:
                group["observed"] += 1
                group[row["match_tier"]] += 1
        if row["observed"]:
            totals["observed"] += 1
            totals[row["match_tier"]] += 1

    day_values = (
        date_str, int(not reasons), json.dumps(reasons, separators=(",", ":")),
        quality["poll_window_start"], quality["poll_window_end"],
        quality["expected_polls"], quality["recorded_polls"],
        quality["successful_polls"], quality["successful_poll_rate_pct"],
        quality["successful_poll_coverage_pct"],
        quality["max_successful_poll_gap_s"], quality["candidate_readings"],
        quality["matched_readings"], quality["match_rate_pct"],
        totals["scheduled"], totals["observed"],
        totals["scheduled"] - totals["observed"], totals["exact"],
        totals["fuzzy"], totals["unknown"], invalid_times,
    )

    with conn:
        conn.execute(
            "DELETE FROM daily_trip_coverage WHERE service_date = ?",
            (date_str,),
        )
        conn.execute(
            "DELETE FROM daily_trip_coverage_withheld WHERE service_date = ?",
            (date_str,),
        )
        for (operator, route), counts in sorted(withheld_counts.items()):
            conn.execute(
                "INSERT INTO daily_trip_coverage_withheld VALUES (?,?,?,?,?,?)",
                (date_str, operator, route, counts["scheduled"],
                 counts["observed"],
                 json.dumps(withheld[(operator, route)], separators=(",", ":"))),
            )
        conn.execute(
            """INSERT OR REPLACE INTO daily_trip_coverage_days VALUES
                   (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            day_values,
        )
        for (operator, route, direction, band), group in sorted(groups.items()):
            conn.execute(
                """INSERT INTO daily_trip_coverage VALUES
                       (?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    date_str, operator, route, direction, band,
                    group["scheduled"], group["observed"],
                    group["scheduled"] - group["observed"], group["exact"],
                    group["fuzzy"], group["unknown"],
                ),
            )
    return {
        "valid": not reasons,
        "invalid_reasons": reasons,
        **quality,
        **totals,
        "unobserved": totals["scheduled"] - totals["observed"],
        "groups": len(groups),
        "withheld_routes": [
            {"operator": operator, "route": route, **counts,
             "reasons": withheld[(operator, route)]}
            for (operator, route), counts in sorted(withheld_counts.items())
        ],
        "withheld_trips": sum(c["scheduled"] for c in withheld_counts.values()),
    }


def trip_coverage_backfill_dates(conn):
    cutoff = (
        datetime.now(TARGET_TZ) - timedelta(days=RAW_RETENTION_DAYS)
    ).strftime("%Y%m%d")
    latest_complete = (
        datetime.now(TARGET_TZ) - timedelta(days=1)
    ).strftime("%Y%m%d")
    return [
        row[0] for row in conn.execute(
            """SELECT DISTINCT service_date FROM expected_trips
               WHERE service_date BETWEEN ? AND ? ORDER BY service_date""",
            (cutoff, latest_complete),
        )
    ]


def print_trip_coverage_report(result):
    status = "valid" if result["valid"] else (
        "INVALID: " + ", ".join(result["invalid_reasons"]))
    print(
        f"  private trip coverage: {result['observed']} of "
        f"{result['scheduled']} scheduled trips observed; "
        f"{result['unobserved']} not observed; {status}."
    )
    print(
        f"    collector: {result['successful_polls']}/"
        f"{result['recorded_polls']} successful polls; "
        f"{result['successful_poll_coverage_pct']}% of expected poll slots; "
        f"match rate {result['match_rate_pct']}%."
    )
    for item in result.get("withheld_routes", []):
        print(
            f"    coverage withheld for {item['operator']} route "
            f"{item['route'] or '(unknown)'}: {item['scheduled']} scheduled trips "
            f"({', '.join(item['reasons'])})."
        )


def gtfs_hhmm_ref(value):
    """Return the wrapped HHMM reference First uses for a GTFS start time."""
    seconds = gtfs_time_seconds(value)
    if seconds is None:
        return None
    hour = (seconds // 3600) % 24
    minute = (seconds % 3600) // 60
    return f"{hour:02d}{minute:02d}"


def load_duty_gap_inputs(conn, date_str, operators):
    """Load bounded schedule and observation facts for private gap checks.

    Older snapshots deliberately produce blank duty details instead of having
    their block or end times reconstructed from a newer timetable edition.
    """
    expected_columns = {
        row[1] for row in conn.execute("PRAGMA table_info(expected_trips)")}
    block_sql = "block_id" if "block_id" in expected_columns else "NULL"
    end_sql = (
        "last_departure" if "last_departure" in expected_columns else "NULL")
    op_ph = ",".join("?" for _ in operators)
    split = route_split.for_connection(conn)
    scheduled = [
        {
            "operator": operator,
            "route": split.route(operator, route, trip_id) or UNKNOWN_ROUTE,
            "trip_id": trip_id,
            "direction": direction,
            "first_departure": first_departure,
            "last_departure": last_departure,
            "block_id": block_id,
            "start_s": gtfs_time_seconds(first_departure),
            "end_s": gtfs_time_seconds(last_departure),
        }
        for (operator, route, trip_id, direction, first_departure,
             last_departure, block_id) in conn.execute(
            f"""SELECT operator, route, trip_id,
                       COALESCE(direction, ?), first_departure,
                       {end_sql}, {block_sql}
                  FROM expected_trips
                 WHERE service_date = ? AND operator IN ({op_ph})""",
            (UNKNOWN_DIRECTION, date_str, *operators),
        )
    ]

    observation_columns = {
        row[1]
        for row in conn.execute("PRAGMA table_info(timepoint_observations)")}
    confidence_columns = {
        "vehicle_ref", "siri_journey_ref", "match_tier"}
    confidence_available = confidence_columns <= observation_columns
    observations = {}
    if confidence_available:
        for row in conn.execute(
                f"""SELECT operator, trip_id,
                            COUNT(DISTINCT NULLIF(vehicle_ref, '')),
                            MIN(NULLIF(vehicle_ref, '')),
                            COUNT(DISTINCT NULLIF(siri_journey_ref, '')),
                            MIN(NULLIF(siri_journey_ref, '')),
                            COUNT(DISTINCT CASE
                                WHEN match_tier IN ('exact', 'fuzzy')
                                THEN match_tier END),
                            MIN(CASE WHEN match_tier IN ('exact', 'fuzzy')
                                THEN match_tier END),
                            MAX(CASE WHEN match_tier IS NULL
                                          OR match_tier NOT IN ('exact', 'fuzzy')
                                     THEN 1 ELSE 0 END)
                       FROM timepoint_observations
                      WHERE service_date = ? AND operator IN ({op_ph})
                      GROUP BY operator, trip_id""",
                (date_str, *operators)):
            (operator, trip_id, vehicle_count, vehicle_ref, ref_count,
             siri_ref, tier_count, match_tier, had_unknown_tier) = row
            observations[(operator, trip_id)] = {
                "vehicle_count": vehicle_count,
                "vehicle_ref": vehicle_ref,
                "ref_count": ref_count,
                "siri_ref": siri_ref,
                "tier_count": tier_count,
                "match_tier": match_tier,
                "had_unknown_tier": bool(had_unknown_tier),
            }
    return scheduled, observations, confidence_available


def clear_surrounding_match(trip, observation):
    """Conservatively prove that one observed trip is suitable evidence."""
    if not observation:
        return False
    if observation["vehicle_count"] != 1 or not observation["vehicle_ref"]:
        return False
    if observation["ref_count"] != 1 or not observation["siri_ref"]:
        return False
    if (observation["tier_count"] != 1
            or observation["had_unknown_tier"]):
        return False
    if observation["match_tier"] == "exact":
        return True
    return (
        observation["match_tier"] == "fuzzy"
        and observation["siri_ref"] == gtfs_hhmm_ref(
            trip["first_departure"])
    )


def clock_change_day(date_str):
    """True on a day the UK clocks change; its times are an hour out."""
    day = datetime.strptime(date_str, "%Y%m%d")
    start = day.replace(tzinfo=TARGET_TZ).utcoffset()
    end = (day + timedelta(hours=23, minutes=59)).replace(
        tzinfo=TARGET_TZ).utcoffset()
    return start != end


def load_vehicle_readings(conn, date_str, operators):
    """Every timing-point reading's time, by operator and bus.

    Older snapshots without recorded_at give nothing, so nothing moves."""
    columns = {
        row[1] for row in conn.execute("PRAGMA table_info(timepoint_observations)")}
    if not {"vehicle_ref", "recorded_at"} <= columns:
        return {}
    op_ph = ",".join("?" for _ in operators)
    readings = {}
    for operator, vehicle, trip_id, recorded in conn.execute(
            f"""SELECT operator, vehicle_ref, trip_id, recorded_at
                  FROM timepoint_observations
                 WHERE service_date = ? AND operator IN ({op_ph})
                   AND NULLIF(vehicle_ref, '') IS NOT NULL
                   AND recorded_at IS NOT NULL""",
            (date_str, *operators)):
        try:
            when = datetime.fromisoformat(str(recorded).replace("Z", "+00:00"))
        except ValueError:
            continue
        if when.tzinfo is None:
            continue
        readings.setdefault((operator, vehicle), []).append((trip_id, when))
    return readings


def on_other_journey(missing, before, after, observations, operator,
                     readings, trips_by_id, midnight, match_window):
    """Planning #146: was the bus scheduled for ``missing`` busy elsewhere?

    The bus is the one seen, with an unambiguous match, on the journey before
    or after in the block. Seen on different buses either side, a swap is the
    likeliest story, so nothing is claimed. The bus must have a reading on
    another journey (not the one before, and not another timetable copy of
    this one) at least OTHER_JOURNEY_MARGIN_S inside this journey's run.
    Returns (vehicle, other trip, other route, reading time) or None."""
    vehicles = set()
    for neighbour in (before, after):
        if neighbour is None:
            continue
        observation = observations.get((operator, neighbour["trip_id"]))
        if (observation and match_window(neighbour) == 1
                and clear_surrounding_match(neighbour, observation)):
            vehicles.add(observation["vehicle_ref"])
    if len(vehicles) != 1:
        return None
    vehicle = vehicles.pop()
    if missing["end_s"] - missing["start_s"] < 2 * OTHER_JOURNEY_MARGIN_S:
        return None
    start = midnight + timedelta(
        seconds=missing["start_s"] + OTHER_JOURNEY_MARGIN_S)
    end = midnight + timedelta(
        seconds=missing["end_s"] - OTHER_JOURNEY_MARGIN_S)
    for trip_id, when in sorted(
            readings.get((operator, vehicle), []), key=lambda item: item[1]):
        if not start <= when <= end:
            continue
        if trip_id == missing["trip_id"] or (
                before is not None and trip_id == before["trip_id"]):
            continue
        other = trips_by_id.get(trip_id)
        if (other is not None and other["route"] == missing["route"]
                and other["direction"] == missing["direction"]
                and other["start_s"] is not None
                and abs(other["start_s"] - missing["start_s"]) <= DUPLICATE_COPY_S):
            continue
        return vehicle, trip_id, (other or {}).get("route") or "", when
    return None


def rollup_duty_gaps(conn, date_str, operators=SHOW_OPERATORS):
    """Preserve strict candidate duty gaps privately.

    A candidate is not a cancellation.  It is one absent scheduled journey
    between two unambiguous observed journeys on the same vehicle and a clear,
    short, non-overlapping timetable duty.  Invalid days retain diagnostics
    but never retain candidate receipts or enter the valid-only view.
    """
    scheduled, observations, confidence_available = load_duty_gap_inputs(
        conn, date_str, operators)
    coverage_row = conn.execute(
        """SELECT is_valid FROM daily_trip_coverage_days
             WHERE service_date = ?""",
        (date_str,),
    ).fetchone()
    coverage_valid = bool(coverage_row and coverage_row[0])

    vehicle_readings = load_vehicle_readings(conn, date_str, operators)
    midnight = datetime.strptime(date_str, "%Y%m%d").replace(
        tzinfo=TARGET_TZ).astimezone(timezone.utc)

    by_operator = {operator: [] for operator in operators}
    for trip in scheduled:
        by_operator.setdefault(trip["operator"], []).append(trip)

    results = {}
    with conn:
        for operator in operators:
            trips = by_operator.get(operator, [])
            starts_by_service = {}
            for trip in trips:
                if trip["start_s"] is not None:
                    key = (trip["route"], trip["direction"])
                    starts_by_service.setdefault(key, []).append(
                        trip["start_s"])

            scheduled_blocks = {
                trip["block_id"] for trip in trips if trip["block_id"]}
            detailed = [
                trip for trip in trips
                if trip["block_id"] and trip["start_s"] is not None
                and trip["end_s"] is not None
                and trip["end_s"] >= trip["start_s"]
                and trip["route"] != UNKNOWN_ROUTE
                and trip["direction"] != UNKNOWN_DIRECTION
            ]
            detail_pct = (
                round(100.0 * len(detailed) / len(trips), 2)
                if trips else None
            )
            blocks = {}
            for trip in trips:
                if trip["block_id"]:
                    blocks.setdefault(trip["block_id"], []).append(trip)

            usable = []
            for block_id, block_trips in blocks.items():
                if any(
                        trip["start_s"] is None or trip["end_s"] is None
                        or trip["end_s"] < trip["start_s"]
                        or trip["route"] == UNKNOWN_ROUTE
                        or trip["direction"] == UNKNOWN_DIRECTION
                        for trip in block_trips):
                    continue
                ordered = sorted(
                    block_trips,
                    key=lambda trip: (trip["start_s"], trip["trip_id"]),
                )
                if any(
                        left["end_s"] > right["start_s"]
                        for left, right in zip(ordered, ordered[1:])):
                    continue
                usable.append((block_id, ordered))

            reasons = []
            if coverage_row is None:
                reasons.append("trip_coverage_health_missing")
            elif not coverage_valid:
                reasons.append("trip_coverage_day_invalid")
            if not trips:
                reasons.append("no_scheduled_trips")
            if detail_pct is None or detail_pct < MIN_DUTY_DETAIL_COVERAGE_PCT:
                reasons.append("duty_detail_coverage_below_95pct")
            if scheduled_blocks and len(usable) < len(scheduled_blocks):
                reasons.append("unusable_timetable_blocks")
            if not scheduled_blocks:
                reasons.append("no_timetable_blocks")
            if not confidence_available:
                reasons.append("observation_confidence_fields_missing")
            reasons = sorted(set(reasons))

            missing_middle = 0
            same_vehicle = 0
            short_connections = 0
            ambiguous = 0
            candidates = []

            def match_window(trip):
                starts = starts_by_service.get(
                    (trip["route"], trip["direction"]), [])
                return sum(
                    abs(start - trip["start_s"]) <= FUZZY_MATCH_WINDOW_S
                    for start in starts
                )

            for block_id, block_trips in usable:
                for index in range(1, len(block_trips) - 1):
                    previous = block_trips[index - 1]
                    missing = block_trips[index]
                    following = block_trips[index + 1]
                    missing_observation = observations.get(
                        (operator, missing["trip_id"]))
                    if missing_observation:
                        continue
                    missing_middle += 1

                    previous_observation = observations.get(
                        (operator, previous["trip_id"]))
                    following_observation = observations.get(
                        (operator, following["trip_id"]))
                    if not previous_observation or not following_observation:
                        continue
                    previous_vehicle = (
                        previous_observation["vehicle_ref"]
                        if previous_observation["vehicle_count"] == 1
                        else None
                    )
                    following_vehicle = (
                        following_observation["vehicle_ref"]
                        if following_observation["vehicle_count"] == 1
                        else None
                    )
                    if (not previous_vehicle
                            or previous_vehicle != following_vehicle):
                        continue
                    same_vehicle += 1

                    before_s = missing["start_s"] - previous["end_s"]
                    after_s = following["start_s"] - missing["end_s"]
                    if not (
                            0 <= before_s <= MAX_DUTY_CONNECTION_S
                            and 0 <= after_s <= MAX_DUTY_CONNECTION_S):
                        continue
                    short_connections += 1

                    previous_window = match_window(previous)
                    following_window = match_window(following)
                    if not (
                            previous_window == 1 and following_window == 1
                            and clear_surrounding_match(
                                previous, previous_observation)
                            and clear_surrounding_match(
                                following, following_observation)):
                        ambiguous += 1
                        continue
                    candidates.append((
                        date_str, operator, str(block_id)[:256],
                        str(missing["trip_id"])[:256],
                        str(missing["route"])[:256], missing["direction"],
                        missing["first_departure"], missing["last_departure"],
                        str(previous_vehicle)[:256],
                        str(previous["trip_id"])[:256],
                        str(previous["route"])[:256],
                        previous["first_departure"],
                        str(previous_observation["siri_ref"])[:256],
                        str(following["trip_id"])[:256],
                        str(following["route"])[:256],
                        following["first_departure"],
                        str(following_observation["siri_ref"])[:256],
                        before_s, after_s, previous_window, following_window,
                    ))

            is_valid = not reasons
            retained_candidates = candidates if is_valid else []

            other_journey = []
            if is_valid and not clock_change_day(date_str):
                strict = {row[3] for row in candidates}
                trips_by_id = {trip["trip_id"]: trip for trip in trips}
                for block_id, block_trips in usable:
                    for index, missing in enumerate(block_trips):
                        if missing["trip_id"] in strict or observations.get(
                                (operator, missing["trip_id"])):
                            continue
                        found = on_other_journey(
                            missing,
                            block_trips[index - 1] if index else None,
                            block_trips[index + 1]
                            if index + 1 < len(block_trips) else None,
                            observations, operator, vehicle_readings,
                            trips_by_id, midnight, match_window)
                        if found:
                            vehicle, other_trip, other_route, when = found
                            other_journey.append((
                                date_str, operator, str(block_id)[:256],
                                str(missing["trip_id"])[:256],
                                str(missing["route"])[:256],
                                missing["direction"], missing["first_departure"],
                                missing["last_departure"], str(vehicle)[:256],
                                str(other_trip)[:256], str(other_route)[:256],
                                when.isoformat()))
            conn.execute(
                """DELETE FROM daily_duty_gap_candidates
                     WHERE service_date = ? AND operator = ?""",
                (date_str, operator),
            )
            conn.execute(
                """INSERT OR REPLACE INTO daily_duty_gap_days (
                       service_date, operator, is_valid, invalid_reasons_json,
                       scheduled_trips, duty_detail_trips, duty_detail_pct,
                       scheduled_blocks, usable_blocks, missing_middle_trips,
                       same_vehicle_gaps, short_connection_gaps,
                       ambiguous_match_gaps, strict_candidate_gaps)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    date_str, operator, int(is_valid),
                    json.dumps(reasons, separators=(",", ":")), len(trips),
                    len(detailed), detail_pct, len(scheduled_blocks),
                    len(usable), missing_middle, same_vehicle,
                    short_connections, ambiguous, len(retained_candidates),
                ),
            )
            conn.executemany(
                """INSERT INTO daily_duty_gap_candidates VALUES
                       (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                retained_candidates,
            )
            conn.execute(
                """DELETE FROM daily_other_journey_gaps
                     WHERE service_date = ? AND operator = ?""",
                (date_str, operator),
            )
            conn.executemany(
                """INSERT INTO daily_other_journey_gaps VALUES
                       (?,?,?,?,?,?,?,?,?,?,?,?)""",
                other_journey,
            )
            results[operator] = {
                "valid": is_valid,
                "invalid_reasons": reasons,
                "scheduled": len(trips),
                "detail": len(detailed),
                "detail_pct": detail_pct,
                "blocks": len(scheduled_blocks),
                "usable_blocks": len(usable),
                "missing_middle": missing_middle,
                "same_vehicle": same_vehicle,
                "short_connections": short_connections,
                "ambiguous": ambiguous,
                "candidates": len(retained_candidates),
                "other_journey": len(other_journey),
            }
    return results


def duty_gap_backfill_dates(conn):
    columns = {
        row[1] for row in conn.execute("PRAGMA table_info(expected_trips)")}
    if "last_departure" not in columns or "block_id" not in columns:
        return []
    cutoff = (
        datetime.now(TARGET_TZ) - timedelta(days=RAW_RETENTION_DAYS)
    ).strftime("%Y%m%d")
    latest_complete = (
        datetime.now(TARGET_TZ) - timedelta(days=1)
    ).strftime("%Y%m%d")
    return [
        row[0] for row in conn.execute(
            """SELECT DISTINCT expected.service_date
                 FROM expected_trips expected
                WHERE expected.service_date BETWEEN ? AND ?
                  AND NULLIF(expected.block_id, '') IS NOT NULL
                  AND expected.last_departure IS NOT NULL
                  AND EXISTS (
                      SELECT 1 FROM timepoint_observations observed
                       WHERE observed.service_date = expected.service_date)
                ORDER BY expected.service_date""",
            (cutoff, latest_complete),
        )
    ]


def print_duty_gap_report(results):
    valid = [operator for operator, row in results.items() if row["valid"]]
    candidates = sum(row["candidates"] for row in results.values())
    print(
        f"  private candidate duty gaps: {candidates} retained across "
        f"{len(valid)} valid operators [not cancellations]."
    )
    for operator, row in results.items():
        if row["valid"] and row["candidates"]:
            print(
                f"    {operator}: {row['candidates']} strict from "
                f"{row['same_vehicle']} same-vehicle gaps; "
                f"{row['ambiguous']} ambiguous short gaps rejected."
            )
        elif not row["valid"]:
            print(
                f"    {operator}: invalid ({', '.join(row['invalid_reasons'])})."
            )


def rollup(
        conn, date_str, operators, label, coverage_valid=True, *,
        commit=True, allow_large_restatement=False):
    cur = conn.cursor()
    op_ph = ",".join("?" for _ in operators)

    pooled = len(operators) > 1
    stop_sql = route_split.column_or_null(conn, "timepoint_observations", "stop_code")
    final_sql = route_split.column_or_null(conn, "timepoint_observations", "is_final")
    cur.execute(
        f"""SELECT operator, route, observed_delay_s, gps_distance_m, scheduled_local,
                  trip_id, {stop_sql}, {final_sql}
           FROM timepoint_observations
           WHERE service_date = ? AND operator IN ({op_ph})
             AND COALESCE(is_origin, 0) = 0""",
        (date_str, *operators),
    )
    observations = cur.fetchall()
    split = route_split.for_connection(conn)

    if not observations:
        existing = cur.execute(
            "SELECT 1 FROM daily_overall_summary WHERE service_date = ? AND operator = ?",
            (date_str, label),
        ).fetchone()
        return {"skipped": True, "had_summary": bool(existing)}

    existing = cur.execute(
        """SELECT readings_total FROM daily_overall_summary
             WHERE service_date = ? AND operator = ?""",
        (date_str, label),
    ).fetchone()
    if existing and existing[0]:
        old_total = int(existing[0])
        new_total = len(observations)
        loss_pct = round(100.0 * (old_total - new_total) / old_total, 1)
        if (loss_pct > MAX_UNATTENDED_RESTATEMENT_LOSS_PCT
                and not allow_large_restatement):
            raise RuntimeError(
                f"refusing to replace {date_str} {label}: retained raw "
                f"evidence would reduce readings_total from {old_total} to "
                f"{new_total} ({loss_pct}% loss; unattended maximum is "
                f"{MAX_UNATTENDED_RESTATEMENT_LOSS_PCT}%). Preserve or "
                "exclude the day, or use the explicit attended override "
                "only after the loss is explained."
            )

    per_route = {}
    for (operator, route, delay_s, dist_m, scheduled_local,
         trip_id, stop_code, is_final) in observations:
        stats = per_route.setdefault(
            public_route(operator, split.route(operator, route, trip_id, stop_code), pooled),
            new_accumulator())
        stats["readings_total"] += 1
        if dist_m is None or dist_m > DISTANCE_GATE_M:
            stats["excluded_distance"] += 1
            continue
        stats["delays"].append(delay_s)
        stats["gate_dists"].append(dist_m)
        band = delay_band(delay_s, is_final)
        stats[band] += 1
        stats["hist"][delay_bucket(delay_s, is_final)] += 1
        if is_final:
            stats["final_readings"] += 1
            stats["final_early"] += final_early(delay_s, is_final)
        band_stats = stats["peak"][peak_band_for(scheduled_local)]
        band_stats["delays"].append(delay_s)
        band_stats[band] += 1

    expected_by_route, observed_by_route, withheld_labels = route_trip_counts(
        conn, date_str, operators)

    all_routes = set(per_route) | set(expected_by_route) | set(observed_by_route)
    network_totals = new_accumulator()

    cur.execute(
        "DELETE FROM daily_route_summary WHERE service_date = ? AND operator = ?",
        (date_str, label),
    )
    cur.execute(
        "DELETE FROM daily_delay_histogram WHERE service_date = ? AND operator = ?",
        (date_str, label),
    )
    cur.execute(
        "DELETE FROM daily_peak_summary WHERE service_date = ? AND operator = ?",
        (date_str, label),
    )
    cur.execute(
        "DELETE FROM daily_final_stop_summary WHERE service_date = ? AND operator = ?",
        (date_str, label),
    )

    def write_final_stop(route, accumulator):
        if accumulator["final_readings"]:
            cur.execute(
                "INSERT INTO daily_final_stop_summary VALUES (?,?,?,?,?)",
                (date_str, label, route, accumulator["final_readings"],
                 accumulator["final_early"]),
            )

    def write_histogram(route, accumulator):
        for bucket in DELAY_BUCKETS:
            count = accumulator["hist"][bucket]
            if count:
                cur.execute(
                    "INSERT INTO daily_delay_histogram VALUES (?,?,?,?,?)",
                    (date_str, label, route, bucket, count),
                )

    def write_peak(route, accumulator):
        for band in PEAK_BANDS:
            band_stats = accumulator["peak"][band]
            if not band_stats["delays"]:
                continue
            cur.execute(
                "INSERT INTO daily_peak_summary VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (date_str, label, route, band) + peak_band_row(band_stats),
            )

    for route in sorted(all_routes, key=lambda value: (value is None, value)):
        stats = per_route.get(route, new_accumulator())
        summary = punctuality_stats(stats)
        expected_count = expected_by_route.get(route, 0)
        observed_count = observed_by_route.get(route, 0)
        route_valid = coverage_valid and route not in withheld_labels
        coverage = (
            round(100.0 * observed_count / expected_count, 1)
            if route_valid and expected_count else None)
        expected = expected_count if route_valid else None
        observed = observed_count if route_valid else None

        cur.execute(
            "INSERT INTO daily_route_summary VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                date_str, label, route,
                summary["in_gate"], stats["on_time"], stats["early"], stats["late"], summary["on_time_pct"],
                summary["mean_delay"], summary["median_delay"],
                stats["readings_total"], stats["excluded_distance"], summary["median_dist"],
                expected, observed, coverage,
            ),
        )
        if route is not None:
            write_histogram(route, stats)
            write_peak(route, stats)
            write_final_stop(route, stats)
        fold_into(network_totals, stats)

    overall = punctuality_stats(network_totals)
    expected_count_total = sum(expected_by_route.values())
    observed_count_total = sum(observed_by_route.values())
    coverage_total = (
        round(100.0 * observed_count_total / expected_count_total, 1)
        if coverage_valid and expected_count_total else None)
    expected_total = expected_count_total if coverage_valid else None
    observed_total = observed_count_total if coverage_valid else None

    cur.execute(
        "INSERT OR REPLACE INTO daily_overall_summary VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            date_str, label,
            overall["in_gate"], network_totals["on_time"], network_totals["early"], network_totals["late"], overall["on_time_pct"],
            overall["mean_delay"], overall["median_delay"],
            network_totals["readings_total"], network_totals["excluded_distance"], overall["median_dist"],
            expected_total, observed_total, coverage_total,
        ),
    )
    write_histogram(None, network_totals)
    write_peak(None, network_totals)
    write_final_stop(None, network_totals)
    if commit:
        conn.commit()

    return {
        "in_gate": overall["in_gate"],
        "on_time_pct": overall["on_time_pct"],
        "mean_delay": overall["mean_delay"],
        "readings_total": network_totals["readings_total"],
        "excluded_distance": network_totals["excluded_distance"],
        "median_dist": overall["median_dist"],
        "expected": expected_total,
        "observed": observed_total,
        "coverage_pct": coverage_total,
        "coverage_valid": coverage_valid,
        "hist": network_totals["hist"],
        "final_readings": network_totals["final_readings"],
        "final_early_on_time": network_totals["final_early"],
        "peak": {band: len(network_totals["peak"][band]["delays"]) for band in PEAK_BANDS},
    }


def prune_old_raw(conn, before_date_str):
    cur = conn.cursor()
    cur.execute(
        "SELECT COUNT(*) FROM timepoint_observations WHERE service_date < ?",
        (before_date_str,),
    )
    count = cur.fetchone()[0]
    # poll_at is always UTC ISO text ("2026-11-08T07:00:22.123456+00:00"), so a
    # plain comparison with the date selects the same rows as comparing its
    # first ten characters, and can use the primary-key index (#113). The
    # cutoff is a London date while poll_at is UTC, so during BST an extra hour
    # of poll records is kept at the edge; that is harmless and unchanged.
    iso_cutoff = f"{before_date_str[:4]}-{before_date_str[4:6]}-{before_date_str[6:8]}"
    poll_count = cur.execute(
        "SELECT COUNT(*) FROM poll_log WHERE poll_at < ?", (iso_cutoff,),
    ).fetchone()[0]
    if count or poll_count:
        cur.execute(
            "DELETE FROM timepoint_observations WHERE service_date < ?",
            (before_date_str,),
        )
        cur.execute("DELETE FROM poll_log WHERE poll_at < ?", (iso_cutoff,))
        conn.commit()
    return count


def resolve_date(args):
    if not args:
        return datetime.now(TARGET_TZ).strftime("%Y%m%d")
    date_str = args[0].strip()
    datetime.strptime(date_str, "%Y%m%d")
    return date_str


def print_report(result):
    if result.get("skipped"):
        if result["had_summary"]:
            print("  no observations for this date; existing summary left untouched (not overwritten).")
        else:
            print("  no observations for this date; nothing to roll up.")
        return
    if result["readings_total"] == 0:
        print("  no timing-point observations for this date (collector not running, or wrong date).")
    else:
        on_time = f"{result['on_time_pct']}%" if result["on_time_pct"] is not None else "n/a"
        mean = f"{result['mean_delay']}s" if result["mean_delay"] is not None else "n/a"
        print(f"  punctuality: {on_time} on-time  (mean {mean})")
        print(
            f"    readings: {result['in_gate']} counted / {result['readings_total']} total "
            f"({result['excluded_distance']} excluded >{DISTANCE_GATE_M}m; "
            f"median kept distance {result['median_dist']}m)"
        )
        print("    distribution: " + ", ".join(f"{bucket}={result['hist'][bucket]}" for bucket in DELAY_BUCKETS))
        print("    by slot (readings): " + ", ".join(f"{band}={result['peak'][band]}" for band in PEAK_BANDS))
    if not result.get("coverage_valid", True):
        print(
            "  coverage: withheld because the collector evidence for this "
            "service day is incomplete."
        )
        return
    coverage = f"{result['coverage_pct']}%" if result["coverage_pct"] is not None else "n/a"
    print(
        f"  coverage: {result['observed']} of {result['expected']} scheduled trips observed "
        f"({coverage})  [proxy, not proven cancellations]"
    )


def _geo_route_buckets(conn, date_str, operators, geo_index):
    """Build route-aware geography buckets from retained, in-gate readings."""
    cur = conn.cursor()
    op_ph = ",".join("?" for _ in operators)
    cur.execute(
        f"""SELECT operator, stop_code, route, observed_delay_s, trip_id,
                   {route_split.column_or_null(conn, "timepoint_observations", "is_final")}
            FROM timepoint_observations
            WHERE service_date = ? AND operator IN ({op_ph})
              AND COALESCE(is_origin, 0) = 0
              AND gps_distance_m IS NOT NULL AND gps_distance_m <= ?""",
        (date_str, *operators, DISTANCE_GATE_M),
    )
    geography = {}
    routes = {}
    split = route_split.for_connection(conn, geo_index)
    for source_operator, stop_code, route, delay_s, trip_id, is_final in cur.fetchall():
        route = split.route(source_operator, route, trip_id, stop_code)
        place = geo_for(geo_index, stop_code)
        if not place:
            continue
        for geo_type, geo_key in (
                ("area", place["area"]), ("ward", place["ward"])):
            acc = geography.setdefault(
                (geo_type, geo_key), {"delays": [], "on_time": 0})
            acc["delays"].append(delay_s)
            if is_on_time(delay_s, is_final):
                acc["on_time"] += 1
            if route:
                route_acc = routes.setdefault(
                    (source_operator, geo_type, geo_key, route),
                    {"delays": [], "on_time": 0, "early": 0, "late": 0},
                )
                route_acc["delays"].append(delay_s)
                band = delay_band(delay_s, is_final)
                route_acc[band] += 1
    return geography, routes


def _write_geo_routes(conn, date_str, label, buckets):
    cur = conn.cursor()
    cur.execute(
        "DELETE FROM daily_geo_route_summary "
        "WHERE service_date = ? AND operator = ?",
        (date_str, label),
    )
    for (source_operator, geo_type, geo_key, route), acc in buckets.items():
        delays = acc["delays"]
        count = len(delays)
        cur.execute(
            """INSERT INTO daily_geo_route_summary
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                date_str, label, source_operator, geo_type, geo_key, route, count,
                acc["on_time"], acc["early"], acc["late"],
                round(100.0 * acc["on_time"] / count, 1) if count else None,
                int(round(statistics.mean(delays))) if delays else None,
                int(round(statistics.median(delays))) if delays else None,
            ),
        )


def rollup_geo_routes(conn, date_str, operators, label, geo_index):
    """Backfillable route-by-area/ward evidence; public figures are untouched."""
    _, route_buckets = _geo_route_buckets(
        conn, date_str, operators, geo_index)
    _write_geo_routes(conn, date_str, label, route_buckets)
    conn.commit()
    return len(route_buckets)


def rollup_geo(conn, date_str, operators, label, geo_index, *, commit=True):
    """Aggregate in-gate readings by WECA area and ward, for the given operator
    set, into daily_geo_summary. Additive; does not touch the route rollup."""
    cur = conn.cursor()
    buckets, route_buckets = _geo_route_buckets(
        conn, date_str, operators, geo_index)

    cur.execute(
        "DELETE FROM daily_geo_summary WHERE service_date = ? AND operator = ?",
        (date_str, label),
    )
    for (geo_type, geo_key), acc in buckets.items():
        delays = acc["delays"]
        n = len(delays)
        cur.execute(
            "INSERT INTO daily_geo_summary VALUES (?,?,?,?,?,?,?,?,?)",
            (date_str, label, geo_type, geo_key, n, acc["on_time"],
             round(100.0 * acc["on_time"] / n, 1) if n else None,
             int(round(statistics.mean(delays))) if delays else None,
             int(round(statistics.median(delays))) if delays else None),
        )
    _write_geo_routes(conn, date_str, label, route_buckets)
    if commit:
        conn.commit()
    return len(buckets)


def geography_match_stats(conn, date_str, operators, geo_index):
    """Measure lookup coverage before any summary rows are changed."""
    cur = conn.cursor()
    op_ph = ",".join("?" for _ in operators)
    cur.execute(
        f"""SELECT stop_code FROM timepoint_observations
            WHERE service_date = ? AND operator IN ({op_ph})
              AND COALESCE(is_origin, 0) = 0
              AND gps_distance_m IS NOT NULL AND gps_distance_m <= ?""",
        (date_str, *operators, DISTANCE_GATE_M),
    )
    eligible = matched = 0
    for (stop_code,) in cur.fetchall():
        eligible += 1
        if geo_for(geo_index, stop_code):
            matched += 1
    pct = round(100.0 * matched / eligible, 1) if eligible else None
    return {"eligible": eligible, "matched": matched, "pct": pct}


def rollup_fleet(conn, date_str, operators, label, fleet_index, *, commit=True):
    """Aggregate in-gate readings by vehicle model (with electric flag and the
    service numbers each model runs), for the given operator set, into
    daily_fleet_summary. Additive."""
    cur = conn.cursor()
    op_ph = ",".join("?" for _ in operators)
    cur.execute(
        f"""SELECT operator, route, vehicle_ref, observed_delay_s,
                   {route_split.column_or_null(conn, "timepoint_observations", "trip_id")},
                   {route_split.column_or_null(conn, "timepoint_observations", "stop_code")},
                   {route_split.column_or_null(conn, "timepoint_observations", "is_final")}
            FROM timepoint_observations
            WHERE service_date = ? AND operator IN ({op_ph})
              AND COALESCE(is_origin, 0) = 0
              AND gps_distance_m IS NOT NULL AND gps_distance_m <= ?""",
        (date_str, *operators, DISTANCE_GATE_M),
    )
    models = {}
    split = route_split.for_connection(conn)
    for op, route, vehicle_ref, delay_s, trip_id, stop_code, is_final in cur.fetchall():
        route = split.route(op, route, trip_id, stop_code)
        f = fleet_for(fleet_index, op, vehicle_ref)
        if not f:
            continue
        m = models.setdefault(f["model"], {
            "electric": f["electric"], "fuel": f["fuel"],
            "delays": [], "on_time": 0, "vehicles": set(), "routes": {},
        })
        m["delays"].append(delay_s)
        if is_on_time(delay_s, is_final):
            m["on_time"] += 1
        fn = fleet_number(vehicle_ref)
        if fn:
            m["vehicles"].add(fn)
        if route:
            route_label = public_route(op, route, len(operators) > 1)
            m["routes"][route_label] = m["routes"].get(route_label, 0) + 1

    cur.execute(
        "DELETE FROM daily_fleet_summary WHERE service_date = ? AND operator = ?",
        (date_str, label),
    )
    for model, m in models.items():
        delays = m["delays"]
        n = len(delays)
        top_routes = sorted(m["routes"].items(), key=lambda kv: -kv[1])[:8]
        cur.execute(
            """INSERT INTO daily_fleet_summary
                   (service_date, operator, model, electric, fuel, vehicles,
                    readings_in_gate, on_time, on_time_pct, mean_delay_s,
                    median_delay_s, routes_json)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (date_str, label, model, 1 if m["electric"] else 0, m["fuel"],
             len(m["vehicles"]), n, m["on_time"],
             round(100.0 * m["on_time"] / n, 1) if n else None,
             int(round(statistics.mean(delays))) if delays else None,
             int(round(statistics.median(delays))) if delays else None,
             json.dumps(top_routes)),
        )
    if commit:
        conn.commit()
    return len(models)


def rollup_frequency(conn, date_str, operators, label, *, commit=True):
    """Classify each route frequent vs non-frequent from the scheduled trips.
    This is a schedule proxy: 6+ departures in the busiest daytime hour,
    separately by registered route, operator and direction. Mixed classifications
    stay unknown; this is not official excess waiting time measurement."""
    cur = conn.cursor()
    op_ph = ",".join("?" for _ in operators)
    cur.execute(
        f"""SELECT route, first_departure, operator, route_id, direction,
                   {route_split.column_or_null(conn, "expected_trips", "trip_id")}
            FROM expected_trips
            WHERE service_date = ? AND operator IN ({op_ph})""",
        (date_str, *operators),
    )
    hourly = {}
    labels = {}
    unknown_routes = set()
    split = route_split.for_connection(conn)
    for route, first_departure, operator, route_id, direction, trip_id in cur.fetchall():
        if not route_id or direction is None:
            unknown_routes.add((operator, route))
        if not first_departure:
            continue
        try:
            hour = int(first_departure[:2]) % 24
        except (ValueError, TypeError):
            continue
        if 6 <= hour <= 19:
            hours = hourly.setdefault((route,operator,route_id,direction), {})
            labels.setdefault((route,operator,route_id,direction),
                              split.route(operator, route, trip_id))
            hours[hour] = hours.get(hour, 0) + 1

    cur.execute(
        "DELETE FROM daily_route_class WHERE service_date = ? AND operator = ?",
        (date_str, label),
    )
    frequent_count = 0
    pooled = len(operators) > 1
    # Twin schedules double a route's departures, so a withheld route cannot
    # be classed as frequent or not.
    withheld = withheld_routes(conn, date_str)
    by_route = {}
    doubtful = set()
    for key, hours in hourly.items():
        route, operator = key[0], key[1]
        route_label = public_route(operator, labels[key], pooled)
        by_route.setdefault(route_label,[]).append(max(hours.values()))
        if (operator, route) in unknown_routes or (operator, route or "") in withheld:
            doubtful.add(route_label)
    for route, peaks in by_route.items():
        classifications = {peak>=6 for peak in peaks}
        frequent = (int(next(iter(classifications)))
                    if len(classifications)==1 and route not in doubtful else None)
        peak = max(peaks)
        frequent_count += int(frequent == 1)
        cur.execute(
            "INSERT INTO daily_route_class VALUES (?,?,?,?,?)",
            (date_str, label, route, frequent, peak),
        )
    if commit:
        conn.commit()
    return frequent_count


def _has_table(conn, name):
    return bool(conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (name,),
    ).fetchone())


def _is_expected_no_service_day(conn, date_str):
    if not _has_table(conn, "expected_trips"):
        return False
    op_ph = ",".join("?" for _ in SHOW_OPERATORS)
    scheduled = conn.execute(
        f"""SELECT COUNT(*) FROM expected_trips
            WHERE service_date = ? AND operator IN ({op_ph})""",
        (date_str, *SHOW_OPERATORS),
    ).fetchone()[0]
    if scheduled:
        return False

    if _has_table(conn, "expected_snapshot_quality"):
        cols = {
            row[1]
            for row in conn.execute(
                "PRAGMA table_info(expected_snapshot_quality)"
            )
        }
        count_col = (
            "trip_count" if "trip_count" in cols
            else "expected_trips" if "expected_trips" in cols
            else None
        )
        if count_col is not None:
            row = conn.execute(
                f"SELECT {count_col} FROM expected_snapshot_quality "
                "WHERE service_date = ?",
                (date_str,),
            ).fetchone()
            if row is not None:
                return row[0] == 0

    return date_str.endswith("1225")


def rollup_public_day(
        conn, date_str, coverage_valid, geo_index, fleet_index, *,
        allow_large_restatement=False):
    """Replace every public product for one day as one checked transaction."""
    reports = {}
    try:
        conn.execute("BEGIN IMMEDIATE")
        for operator in SHOW_OPERATORS:
            reports[operator] = rollup(
                conn, date_str, [operator], operator,
                coverage_valid=coverage_valid, commit=False,
                allow_large_restatement=allow_large_restatement,
            )
        reports[NETWORK_LABEL] = rollup(
            conn, date_str, SHOW_OPERATORS, NETWORK_LABEL,
            coverage_valid=coverage_valid, commit=False,
            allow_large_restatement=allow_large_restatement,
        )
        if reports[NETWORK_LABEL].get("skipped"):
            if (not any(report.get("had_summary") for report in reports.values())
                    and _is_expected_no_service_day(conn, date_str)):
                conn.rollback()
                return {
                    "skipped_no_service": True,
                    "reports": reports,
                    "geo_groups": 0,
                    "fleet_models": 0,
                    "frequent_routes": 0,
                }
            raise RuntimeError(
                f"refusing public rollup for {date_str}: no retained, "
                "non-origin raw observations exist; existing public "
                "products were left unchanged"
            )

        for operator in SHOW_OPERATORS:
            rollup_geo(
                conn, date_str, [operator], operator, geo_index, commit=False)
        geo_groups = rollup_geo(
            conn, date_str, SHOW_OPERATORS, NETWORK_LABEL, geo_index,
            commit=False)

        for operator in SHOW_OPERATORS:
            rollup_fleet(
                conn, date_str, [operator], operator, fleet_index,
                commit=False)
        fleet_models = rollup_fleet(
            conn, date_str, SHOW_OPERATORS, NETWORK_LABEL, fleet_index,
            commit=False)

        for operator in SHOW_OPERATORS:
            rollup_hours(conn, date_str, [operator], operator, commit=False)
        rollup_hours(conn, date_str, SHOW_OPERATORS, NETWORK_LABEL, commit=False)

        for operator in SHOW_OPERATORS:
            rollup_frequency(
                conn, date_str, [operator], operator, commit=False)
        frequent_routes = rollup_frequency(
            conn, date_str, SHOW_OPERATORS, NETWORK_LABEL, commit=False)

        write_sample_support(conn, date_str, geo_index, fleet_index)
        contradictions = day_consistency_reasons(conn, date_str)
        if contradictions:
            raise RuntimeError(
                f"refusing partial public rollup for {date_str}: "
                + ", ".join(contradictions)
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {
        "reports": reports,
        "geo_groups": geo_groups,
        "fleet_models": fleet_models,
        "frequent_routes": frequent_routes,
    }


def final_stop_restatement_dates(conn, since=FINAL_STOP_RULE_FROM):
    """Published days from ``since`` that still have retained raw readings."""
    return [row[0] for row in conn.execute(
        """SELECT s.service_date FROM daily_overall_summary s
            WHERE s.operator = ? AND s.service_date >= ?
              AND EXISTS (SELECT 1 FROM timepoint_observations o
                           WHERE o.service_date = s.service_date)
            ORDER BY s.service_date""", (NETWORK_LABEL, since))]


def restate_final_stop(conn, dates, geo_index, fleet_index, report=print):
    """Re-run the public products for retained days under the final-stop rule
    (planning #131). Coverage validity is kept from the day's existing row, so
    only the punctuality classification changes. Returns before/after counts."""
    results = []
    for date_str in dates:
        before = conn.execute(
            """SELECT readings_in_gate, on_time, expected_trips
                 FROM daily_overall_summary WHERE service_date = ? AND operator = ?""",
            (date_str, NETWORK_LABEL)).fetchone()
        coverage_valid = before is not None and before[2] is not None
        rollup_public_day(conn, date_str, coverage_valid, geo_index, fleet_index)
        after = conn.execute(
            """SELECT o.readings_in_gate, o.on_time, COALESCE(f.final_early_on_time, 0)
                 FROM daily_overall_summary o
                 LEFT JOIN daily_final_stop_summary f
                   ON f.service_date = o.service_date AND f.operator = o.operator
                  AND f.route IS NULL
                WHERE o.service_date = ? AND o.operator = ?""",
            (date_str, NETWORK_LABEL)).fetchone()
        row = {"service_date": date_str,
               "readings_before": before[0] if before else None,
               "on_time_before": before[1] if before else None,
               "readings_after": after[0], "on_time_after": after[1],
               "final_early_on_time": after[2]}
        results.append(row)
        report(f"[{date_str}] on time {row['on_time_before']} -> {row['on_time_after']} "
               f"of {row['readings_after']} (+{row['final_early_on_time']} early at the last stop)")
    return results


def phase(name):
    """Timestamp each phase in the job's log, so the real 07:00 run shows
    where its time goes (#112)."""
    print(f"[{datetime.now(timezone.utc):%H:%M:%S}] phase: {name}", flush=True)


def main():
    if not os.path.exists(AUDIT_DB):
        print(f"ERROR: audit.db not found at {AUDIT_DB} (run the collector first).")
        return 1

    raw_args = sys.argv[1:]
    no_prune = "--no-prune" in raw_args
    backfill_trip_coverage = "--backfill-trip-coverage" in raw_args
    backfill_duty_gaps = "--backfill-duty-gaps" in raw_args
    backfill_geo_routes = "--backfill-geo-routes" in raw_args
    backfill_hours = "--backfill-hours" in raw_args
    backfill_segments = "--backfill-segments" in raw_args
    restate_final = "--restate-final-stop" in raw_args
    allow_large_restatement = "--allow-large-restatement" in raw_args
    positional = [arg for arg in raw_args if not arg.startswith("--")]

    backfill_modes = sum((
        backfill_trip_coverage, backfill_duty_gaps, backfill_geo_routes,
        backfill_hours, backfill_segments, restate_final))
    if backfill_modes > 1:
        print("ERROR: choose one backfill mode at a time.")
        return 2
    if backfill_modes and positional:
        print("ERROR: backfill modes do not accept a date.")
        return 2
    if backfill_modes and allow_large_restatement:
        print("ERROR: the large-restatement override is only for one dated rollup.")
        return 2

    conn = connect_audit_db()
    init_summary_tables(conn)
    if backfill_trip_coverage:
        dates = trip_coverage_backfill_dates(conn)
        print(f"Backfilling private trip coverage for {len(dates)} retained days...")
        for date_str in dates:
            print(f"[{date_str}]")
            print_trip_coverage_report(
                rollup_trip_coverage(conn, date_str, SHOW_OPERATORS))
        conn.close()
        return 0
    if backfill_duty_gaps:
        dates = duty_gap_backfill_dates(conn)
        print(
            f"Backfilling private candidate duty gaps for "
            f"{len(dates)} retained days..."
        )
        for date_str in dates:
            print(f"[{date_str}]")
            print_duty_gap_report(
                rollup_duty_gaps(conn, date_str, SHOW_OPERATORS))
        conn.close()
        return 0
    if backfill_geo_routes:
        geo_index = load_geo_index()
        dates = [
            row[0] for row in conn.execute(
                """SELECT DISTINCT service_date
                     FROM timepoint_observations
                    ORDER BY service_date""")
        ]
        print(
            f"Backfilling private route-by-geography evidence for "
            f"{len(dates)} retained days...")
        for date_str in dates:
            print(f"[{date_str}]")
            for op in SHOW_OPERATORS:
                rollup_geo_routes(conn, date_str, [op], op, geo_index)
            groups = rollup_geo_routes(
                conn, date_str, SHOW_OPERATORS, NETWORK_LABEL, geo_index)
            print(f"  {groups} route/place groups")
        conn.close()
        return 0

    if backfill_hours:
        dates = hour_backfill_dates(conn)
        print(f"Backfilling hourly punctuality for {len(dates)} retained days...")
        for date_str in dates:
            for op in SHOW_OPERATORS:
                rollup_hours(conn, date_str, [op], op, commit=False)
            cells = rollup_hours(
                conn, date_str, SHOW_OPERATORS, NETWORK_LABEL, commit=False)
            conn.commit()
            print(f"[{date_str}] {cells} route/hour cells")
        conn.close()
        return 0

    if restate_final:
        dates = final_stop_restatement_dates(conn)
        print(f"Restating {len(dates)} retained days under the final-stop rule...")
        results = restate_final_stop(
            conn, dates, load_geo_index(), load_fleet_index())
        before = sum(r["on_time_before"] or 0 for r in results)
        after = sum(r["on_time_after"] for r in results)
        readings = sum(r["readings_after"] for r in results)
        if readings:
            print(f"All restated days: {100.0 * before / readings:.1f}% -> "
                  f"{100.0 * after / readings:.1f}% on time over {readings} readings.")
        conn.close()
        return 0

    if backfill_segments:
        timetable = open_timetable()
        if timetable is None:
            print("ERROR: timetable database not found (set BBB_TIMETABLE_DB).")
            conn.close()
            return 2
        dates = hour_backfill_dates(conn)
        print(f"Backfilling timetable-fit stretches for {len(dates)} retained days...")
        for date_str in dates:
            print(f"[{date_str}] {rollup_segments_day(conn, timetable, date_str)} stretch groups")
        conn.close()
        return 0

    try:
        date_str = resolve_date(positional)
    except ValueError:
        conn.close()
        print(f"ERROR: date must be YYYYMMDD, got '{positional[0]}'")
        return 2

    phase("trip coverage")
    coverage_quality = rollup_trip_coverage(
        conn, date_str, SHOW_OPERATORS)
    print_trip_coverage_report(coverage_quality)
    phase("duty gaps")
    duty_gap_result = rollup_duty_gaps(conn, date_str, SHOW_OPERATORS)
    print_duty_gap_report(duty_gap_result)
    geo_index = load_geo_index()
    fleet_index = load_fleet_index()
    phase("geography check")
    geo_match = geography_match_stats(
        conn, date_str, SHOW_OPERATORS, geo_index
    )
    if (geo_match["eligible"]
            and geo_match["pct"] < MIN_GEO_MATCH_PCT):
        raise RuntimeError(
            "audit geography matched only "
            f"{geo_match['matched']}/{geo_match['eligible']} readings "
            f"({geo_match['pct']}%; minimum {MIN_GEO_MATCH_PCT}%)"
        )

    phase("published products")
    print(f"Rolling up WECA operators for {date_str}...")
    public_result = rollup_public_day(
        conn, date_str, coverage_quality["valid"], geo_index, fleet_index,
        allow_large_restatement=allow_large_restatement,
    )
    if public_result.get("skipped_no_service"):
        print(f"Rolling up WECA operators for {date_str}: skipped, no scheduled service.")
    else:
        for op in SHOW_OPERATORS:
            print(f"[{op}]")
            print_report(public_result["reports"][op])
        print(f"[{NETWORK_LABEL}] whole network")
        print_report(public_result["reports"][NETWORK_LABEL])

        n = public_result["geo_groups"]
        match_text = (
            f"{geo_match['matched']}/{geo_match['eligible']} readings matched"
            if geo_match["eligible"] else "no eligible readings"
        )
        print(f"  geography: {n} area/ward groups rolled up; {match_text}.")

        n = public_result["fleet_models"]
        print(f"  fleet: {n} models rolled up.")

        n = public_result["frequent_routes"]
        print(f"  frequency: {n} frequent routes classified.")

        # Timetable fit is an analysis product: a failure here is reported but
        # never undoes or blocks the published daily figures above.
        phase("timetable fit")
        timetable = open_timetable()
        if timetable is None:
            print("  timetable fit: skipped, timetable database not found.")
        else:
            try:
                n = rollup_segments_day(conn, timetable, date_str)
                print(f"  timetable fit: {n} stretch groups.")
            except Exception as exc:  # noqa: BLE001 - reported, not fatal
                conn.rollback()
                print(f"  timetable fit: FAILED ({exc}); published figures unaffected.")

    phase("prune")
    if not no_prune:
        cutoff = (datetime.now(TARGET_TZ) - timedelta(days=RAW_RETENTION_DAYS)).strftime("%Y%m%d")
        pruned = prune_old_raw(conn, cutoff)
        if pruned:
            print(f"  pruned {pruned} raw observations older than {cutoff} (rollups kept).")

    phase("done")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
