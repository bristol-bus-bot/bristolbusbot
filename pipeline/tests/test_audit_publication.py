from __future__ import annotations

import sqlite3
import json
import sys
from pathlib import Path


PIPELINE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PIPELINE))

import audit_publication  # noqa: E402
from sample_quality import init_schema


def test_retained_raw_mismatch_is_listed_and_neither_source_is_rewritten():
    c=database()
    add_row(c,'20260816','ALL',(10,10,8,0,2,0))
    add_row(c,'20260816','FBRI',(10,10,8,0,2,0))
    init_schema(c)
    c.execute('INSERT INTO daily_sample_support VALUES (?,?,?,?,?)',
              ('20260816','ALL','overall','',json.dumps(dict(readings=11,on_time=9))))
    assert audit_publication.publication_exclusions(c,['20260816'])=={
      '20260816':['retained_sample_support_differs_from_rollup']}
    assert c.execute("SELECT readings_in_gate FROM daily_overall_summary WHERE operator='ALL'").fetchone()[0]==10


def test_expired_evidence_without_preserved_support_is_explicitly_excluded():
    c = database()
    add_row(c, '20260602', 'ALL', (10, 10, 8, 0, 2, 0))
    add_row(c, '20260602', 'FBRI', (10, 10, 8, 0, 2, 0))
    init_schema(c)
    assert audit_publication.publication_exclusions(c, ['20260602']) == {
        '20260602': ['retained_sample_support_unavailable']}
    assert c.execute('SELECT count(*) FROM daily_overall_summary').fetchone()[0] == 2


def database() -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    connection.executescript(
        """CREATE TABLE daily_overall_summary (
               service_date TEXT, operator TEXT,
               readings_in_gate INTEGER, readings_total INTEGER,
               on_time INTEGER, early INTEGER, late INTEGER,
               excluded_distance INTEGER
           );"""
    )
    return connection


def add_row(connection, day, operator, values):
    connection.execute(
        "INSERT INTO daily_overall_summary VALUES (?,?,?,?,?,?,?,?)",
        (day, operator, *values),
    )


def test_consistent_pooled_and_operator_totals_are_publishable():
    connection = database()
    add_row(connection, "20260820", "FBRI", (80, 100, 60, 10, 10, 20))
    add_row(connection, "20260820", "SCGL", (8, 10, 6, 1, 1, 2))
    add_row(connection, "20260820", "ALL", (88, 110, 66, 11, 11, 22))

    assert audit_publication.day_consistency_reasons(
        connection, "20260820") == []


def test_pooled_total_contradiction_fails_closed():
    connection = database()
    add_row(connection, "20260820", "FBRI", (80, 100, 60, 10, 10, 20))
    add_row(connection, "20260820", "ALL", (79, 99, 60, 10, 9, 20))

    reasons = audit_publication.day_consistency_reasons(
        connection, "20260820")

    assert "pooled_readings_in_gate_does_not_equal_operator_sum" in reasons
    assert "pooled_readings_total_does_not_equal_operator_sum" in reasons
    assert "pooled_late_does_not_equal_operator_sum" in reasons


def test_known_cutover_day_is_excluded_even_when_totals_look_consistent():
    connection = database()
    add_row(connection, "20260701", "FBRI", (80, 100, 60, 10, 10, 20))
    add_row(connection, "20260701", "ALL", (80, 100, 60, 10, 10, 20))

    exclusions = audit_publication.publication_exclusions(
        connection, ["20260701"])

    assert exclusions == {
        "20260701": ["partial_raw_history_after_collector_cutover"]}


def test_legacy_pooled_only_day_is_not_invented_as_a_contradiction():
    connection = database()
    add_row(connection, "20260820", "ALL", (80, 100, 60, 10, 10, 20))

    assert audit_publication.day_consistency_reasons(
        connection, "20260820") == []


def test_pooled_only_day_still_reports_band_sum_contradictions():
    connection = database()
    connection.execute(
        "CREATE TABLE daily_delay_histogram "
        "(service_date TEXT, operator TEXT, route TEXT, bucket TEXT, n INTEGER)")
    add_row(connection, "20260820", "ALL", (80, 100, 60, 10, 10, 20))
    connection.execute(
        "INSERT INTO daily_delay_histogram VALUES ('20260820', 'ALL', NULL, 'on_time', 60)")
    connection.execute(
        "INSERT INTO daily_delay_histogram VALUES ('20260820', 'ALL', NULL, 'late_6_10', 20)")

    assert audit_publication.day_consistency_reasons(
        connection, "20260820") == []

    connection.execute(
        "UPDATE daily_delay_histogram SET n = 21 "
        "WHERE service_date = '20260820' AND operator = 'ALL' AND bucket = 'late_6_10'")
    assert audit_publication.day_consistency_reasons(
        connection, "20260820") == ["delay_bands_do_not_add_up_to_readings"]

    connection.execute(
        "UPDATE daily_delay_histogram SET n = 59 "
        "WHERE service_date = '20260820' AND operator = 'ALL' AND bucket = 'on_time'")
    assert audit_publication.day_consistency_reasons(
        connection, "20260820") == ["on_time_band_does_not_equal_on_time"]
    assert audit_publication.publication_exclusions(
        connection, ["20260820"]) == {"20260820": ["on_time_band_does_not_equal_on_time"]}
