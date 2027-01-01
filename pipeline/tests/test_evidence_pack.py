from __future__ import annotations

from datetime import date, timedelta
import json
import sqlite3
import sys
from pathlib import Path

import pytest
from pypdf import PdfReader


PIPELINE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PIPELINE))

import evidence_pack  # noqa: E402
from sample_quality import init_schema


def database(
    path: Path,
    area: str = "South Gloucestershire",
    start: date = date(2026, 2, 1),
    end: date = date(2026, 7, 31),
    latest_overall: date | None = date(2026, 8, 20),
) -> sqlite3.Connection:
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    init_schema(connection)
    connection.executescript(
        """CREATE TABLE daily_overall_summary (
               service_date TEXT, operator TEXT
           );
           CREATE TABLE daily_geo_summary (
               service_date TEXT, operator TEXT, geo_type TEXT, geo_key TEXT,
               readings_in_gate INTEGER, on_time INTEGER, on_time_pct REAL,
               mean_delay_s INTEGER, median_delay_s INTEGER
           );
           CREATE TABLE daily_geo_route_summary (
               service_date TEXT, operator TEXT, source_operator TEXT,
               geo_type TEXT, geo_key TEXT, route TEXT,
               readings_in_gate INTEGER, on_time INTEGER,
               early INTEGER, late INTEGER, on_time_pct REAL,
               mean_delay_s INTEGER, median_delay_s INTEGER
           );
           CREATE TABLE daily_route_summary (
               service_date TEXT, operator TEXT, route TEXT,
               readings_in_gate INTEGER, on_time INTEGER
           );
           CREATE TABLE expected_trips (
               service_date TEXT, operator TEXT, route TEXT, trip_id TEXT,
               direction INTEGER, route_id TEXT
           );"""
    )
    day = start
    while day <= end:
        key = day.strftime("%Y%m%d")
        if day.month <= 4:
            on_time = 8
        elif day.month == 5:
            on_time = 8
        elif day.month == 6:
            on_time = 7
        else:
            on_time = 6
        connection.execute(
            "INSERT INTO daily_overall_summary VALUES (?,?)", (key, "ALL"))
        connection.execute(
            "INSERT INTO daily_geo_summary VALUES (?,?,?,?,?,?,?,?,?)",
            (key, "ALL", "area", area, 10, on_time, on_time * 10.0,
             100, 90),
        )
        connection.execute('INSERT INTO daily_sample_support VALUES (?,?,?,?,?)',
          (key,'ALL','area',area,json.dumps(dict(readings=10,on_time=on_time,
          journeys=10,squared_weights=10,service_days=1))))
        for route, readings, route_on_time in (
                ("42", 6, min(on_time, 5)), ("43", 4, max(0, on_time - 5))):
            connection.execute(
                "INSERT INTO daily_geo_route_summary VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (key, "ALL", "FBRI", "area", area, route, readings, route_on_time,
                 0, readings - route_on_time,
                 round(100 * route_on_time / readings, 1), 100, 90),
            )
            connection.execute(
                "INSERT INTO daily_route_summary VALUES (?,?,?,?,?)",
                (key, "ALL", route, readings, route_on_time),
            )
            connection.execute('INSERT INTO daily_sample_support VALUES (?,?,?,?,?)',
              (key,'ALL','route',route,json.dumps(dict(readings=readings,on_time=route_on_time,
              journeys=readings,squared_weights=readings,service_days=1))))
            connection.execute('INSERT INTO daily_sample_support VALUES (?,?,?,?,?)',
              (key,'FBRI','area_route',json.dumps([area,route]),json.dumps(dict(readings=readings,on_time=route_on_time,
              journeys=readings,squared_weights=readings,service_days=1))))
        day += timedelta(days=1)
    if latest_overall is not None:
        connection.execute(
            "INSERT INTO daily_overall_summary VALUES (?,?)",
            (latest_overall.strftime("%Y%m%d"), "ALL"))
    connection.commit()
    return connection


def args(**overrides):
    values = {
        "area": "South Gloucestershire",
        "ward": None,
        "route": None,
        "operator": "ALL",
    }
    values.update(overrides)
    return type("Args", (), values)


def report(connection: sqlite3.Connection, scope=None) -> dict:
    scope = scope or evidence_pack.Scope("area", ("South Gloucestershire",))
    return evidence_pack.build_report(
        connection,
        scope,
        "ALL",
        date(2026, 9, 18),
        3,
        None,
        200,
        None,
        evidence_pack.PUBLIC_BASE_URL,
    )


def test_default_period_uses_last_three_complete_months(tmp_path):
    connection = database(tmp_path / "audit.db")

    payload = report(connection)

    assert payload["period"] == {"start": "2026-05-01", "end": "2026-07-31"}
    assert payload["previous_period"] == {
        "start": "2026-02-01", "end": "2026-04-30"}
    assert [row["month_key"] for row in payload["monthly"]] == [
        "2026-05", "2026-06", "2026-07"]
    assert payload["headline"]["readings"] == 910
    assert payload["headline"]["on_time_pct"] == 70.1
    assert payload["previous"]["on_time_pct"] == 80.0
    assert payload["change_from_previous_pct_points"] is None
    assert "audit method changed" in payload["change_unavailable_reason"]
    assert payload["comparability_breaks"] == [{
        "date": "2026-07-13",
        "reason": (
            "the early-July collector transition has incomplete deployment chronology"),
    }]
    assert payload["excluded_service_days"] == [{
        "service_date": "2026-07-01",
        "reasons": ["partial_raw_history_after_collector_cutover"],
    }]
    assert "2026-07-01" in payload["limitations"][1]
    assert payload["target"]["current_target_pct"] == 87
    assert payload["frequency"]["available"] is False
    assert "calendar" in payload["frequency"]["reason"]
    assert len(payload["questions"]) == 3
    assert "70.1%" in payload["questions"][0]
    assert "910" in payload["questions"][0]
    assert "lost-mileage" in payload["questions"][2]


def test_area_routes_are_ordered_and_small_samples_are_explicit(tmp_path):
    connection = database(tmp_path / "audit.db")

    payload = report(connection)

    rows = payload["routes"]["rows"]
    assert [row["route"] for row in rows] == ["42", "43"]
    assert rows[1]["readings"] == 364
    assert all(row["thin_sample"] is False for row in rows)
    assert payload["routes"]["complete_period"] is True
    assert rows[1]["display"] == "43 (First Bristol)"
    assert not any(row["rankable"] for row in rows)
    assert "no sufficiently supported" in payload["questions"][1]
    assert "Coverage unknown" in evidence_pack.render_html(payload)


@pytest.mark.parametrize("kind", ["area", "ward", "routes"])
@pytest.mark.parametrize("readings,minimum", [(199, 200), (200, 200), (201, 200), (201, 250)])
def test_route_floor_survives_qualification(tmp_path, kind, readings, minimum):
    start, end = date(2026, 5, 1), date(2026, 5, 2)
    db = database(tmp_path / "audit.db", start=start, end=end)
    geo = "South Gloucestershire"
    if kind == "routes":
        db.execute("UPDATE daily_route_summary SET operator='FBRI'")
        db.execute("UPDATE daily_sample_support SET operator='FBRI' WHERE scope='route'")
        scope, operator, key = evidence_pack.Scope(kind, ("43",)), "FBRI", "43"
    else:
        db.execute("UPDATE daily_geo_summary SET geo_type=?", (kind,))
        db.execute("UPDATE daily_geo_route_summary SET geo_type=?", (kind,))
        db.execute("UPDATE daily_sample_support SET scope=replace(scope,'area',?)", (kind,))
        scope, operator, key = evidence_pack.Scope(kind, (geo,)), "ALL", json.dumps([geo, "43"])
    for day, count in [("20260501", 100), ("20260502", readings - 100)]:
        for table in ("daily_geo_route_summary", "daily_route_summary"):
            db.execute(f"UPDATE {table} SET readings_in_gate=?,on_time=50 "
                       "WHERE service_date=? AND route='43'", (count, day))
        support = dict(readings=count, on_time=50, journeys=count, squared_weights=count)
        db.execute("UPDATE daily_sample_support SET support_json=? "
                   "WHERE operator='FBRI' AND scope_key=? AND service_date=?",
                   (json.dumps(support), key, day))
    result = evidence_pack.route_summaries(db, scope, operator, start, end, minimum)
    row = next(item for item in result["rows"] if item["route"] == "43")
    assert row["readings"] == readings
    assert row["below_minimum"] == row["thin_sample"] == (readings < minimum)
    assert row["qualification"]["reasons"] == ["coverage_unverified"]
    assert not row["rankable"]
    assert evidence_pack._route_confidence(row) == (
        "Below minimum" if readings < minimum else "Coverage unknown")


def test_only_verified_full_period_results_can_be_ranked(tmp_path):
    from sample_rules import qualification
    payload = report(database(tmp_path / "audit.db"))
    row = payload["routes"]["rows"][0]
    support = dict(readings=300, journeys=300, on_time=150, squared_weights=300, service_days=2)
    for changes, expected in [
        ({"service_days": 1}, "One day only"),
        ({"journeys": 10, "squared_weights": 9000}, "Wide range"),
        ({"inconsistent_journeys": 1, "ambiguous_readings": 1}, "Uncertain order"),
        ({}, "Usable sample"),
    ]:
        row["qualification"] = qualification({**support, **changes}, coverage_verified=True)
        evidence_pack._assess_route(row, True)
        assert evidence_pack._route_confidence(row) == expected
        assert row["rankable"] == (expected == "Usable sample")
    assert "First Bristol route 42" in evidence_pack.suggested_questions(payload)[1]
    evidence_pack._assess_route(row, False)
    assert not row["rankable"]
    row["below_minimum"] = True
    evidence_pack._assess_route(row, True)
    assert not row["rankable"]
    assert "no sufficiently supported" in evidence_pack.suggested_questions(payload)[1]


def test_historic_support_missing_and_custom_floor_are_visible(tmp_path):
    db = database(tmp_path / "audit.db")
    db.execute("DELETE FROM daily_sample_support WHERE scope='area_route' AND scope_key LIKE '%43%'")
    payload = evidence_pack.build_report(
        db, evidence_pack.Scope("area", ("South Gloucestershire",)), "ALL",
        date(2026, 9, 18), 3, None, 600, None, evidence_pack.PUBLIC_BASE_URL)
    output = evidence_pack.write_pack(payload, tmp_path / "packs")
    rows = json.loads((output / "data.json").read_text(encoding="utf-8"))["routes"]["rows"]
    assert rows[1]["on_time_pct"] is None
    assert rows[1]["qualification"]["reasons"] == ["sample_support_unavailable"]
    assert all(not row["rankable"] for row in rows)
    for text in ((output / "index.html").read_text(encoding="utf-8"),
                 PdfReader(output / "briefing.pdf").pages[0].extract_text()):
        assert "Below minimum" in text and "Unavailable" in text
        assert "600 readings" in text


def test_partly_covered_route_is_not_used_as_a_full_period_result(tmp_path):
    connection = database(tmp_path / "audit.db")
    connection.execute(
        "DELETE FROM daily_geo_route_summary "
        "WHERE route='43' AND service_date < '20260601'")
    connection.commit()

    payload = report(connection)
    route = next(row for row in payload["routes"]["rows"] if row["route"] == "43")
    rendered = evidence_pack.render_html(payload)

    assert route["partial_period"] is True
    assert "Partial period" in rendered
    assert "First Bristol route 43" not in payload["questions"][1]


def test_target_change_during_period_is_labelled_not_flattened(tmp_path):
    connection = database(tmp_path / "audit.db")

    payload = evidence_pack.build_report(
        connection,
        evidence_pack.Scope("area", ("South Gloucestershire",)),
        "ALL",
        date(2026, 5, 20),
        3,
        None,
        200,
        None,
        evidence_pack.PUBLIC_BASE_URL,
    )
    rendered = evidence_pack.render_html(payload)

    assert payload["period"] == {"start": "2026-02-01", "end": "2026-04-30"}
    assert payload["target"]["period_target_consistent"] is False
    assert payload["target"]["period_start_target_pct"] == 85
    assert payload["target"]["current_target_pct"] == 87
    assert "target changed during this period" in rendered
    assert "How does WECA assess performance across that change?" in payload[
        "questions"][0]


def test_html_escapes_scope_and_pdf_is_readable(tmp_path):
    area = '<script>alert("x")</script>'
    connection = database(tmp_path / "audit.db", area=area)
    payload = report(connection, evidence_pack.Scope("area", (area,)))

    output = evidence_pack.write_pack(payload, tmp_path / "packs")

    html_text = (output / "index.html").read_text(encoding="utf-8")
    assert '<script>alert("x")</script>' not in html_text
    assert "&lt;script&gt;" in html_text
    assert json.loads((output / "data.json").read_text(encoding="utf-8"))[
        "headline"]["readings"] == 910
    pdf = output / "briefing.pdf"
    assert pdf.read_bytes().startswith(b"%PDF")
    reader = PdfReader(pdf)
    assert len(reader.pages) == 1
    extracted = "\n".join(page.extract_text() or "" for page in reader.pages)
    assert "INDEPENDENT LOCAL BUS EVIDENCE" in extracted
    assert "Three questions to take into the meeting" in extracted
    assert "not cancellations" in extracted
    assert "Methodology" in extracted


def test_pdf_stays_on_one_page_with_full_route_table(tmp_path):
    connection = database(tmp_path / "audit.db")
    payload = report(connection)
    template = payload["routes"]["rows"][0]
    payload["routes"]["rows"] = [
        {**template, "route": str(index), "display": f"{index} (First Bristol)"}
        for index in range(1, 9)
    ]

    output = evidence_pack.write_pack(payload, tmp_path / "packs")

    assert len(PdfReader(output / "briefing.pdf").pages) == 1


def test_dated_pack_is_immutable_without_explicit_replace(tmp_path):
    connection = database(tmp_path / "audit.db")
    payload = report(connection)
    output_root = tmp_path / "packs"
    evidence_pack.write_pack(payload, output_root)

    try:
        evidence_pack.write_pack(payload, output_root)
    except FileExistsError as exc:
        assert "immutable" in str(exc)
    else:
        raise AssertionError("an existing dated pack should not be overwritten")


def test_scope_names_are_resolved_case_insensitively(tmp_path):
    connection = database(tmp_path / "audit.db")

    area = evidence_pack.resolve_scope(
        connection, args(area="south gloucestershire"))
    routes = evidence_pack.resolve_scope(
        connection, args(area=None, route=["42", "43", "42"]))

    assert area == evidence_pack.Scope("area", ("South Gloucestershire",))
    assert routes == evidence_pack.Scope("routes", ("42", "43"))


def test_incomplete_current_month_is_not_presented_as_complete():
    period = evidence_pack.complete_period(
        date(2026, 8, 20), date(2026, 9, 18), 3)
    assert period[:2] == (date(2026, 5, 1), date(2026, 7, 31))

    complete = evidence_pack.complete_period(
        date(2026, 8, 31), date(2026, 9, 18), 3)
    assert complete[:2] == (date(2026, 6, 1), date(2026, 8, 31))


def test_partly_covered_headline_period_is_rejected(tmp_path):
    connection = database(tmp_path / "audit.db")
    connection.execute(
        "DELETE FROM daily_geo_summary "
        "WHERE service_date BETWEEN '20260501' AND '20260531'")
    connection.commit()

    with pytest.raises(evidence_pack.PackUnavailable, match=(
            "choose a shorter complete window rather than publishing a partial headline")):
        report(connection)


def test_pack_still_renders_before_route_geography_history_exists(tmp_path):
    connection = database(tmp_path / "audit.db")
    connection.execute("DROP TABLE daily_geo_route_summary")
    connection.commit()

    payload = report(connection)
    rendered = evidence_pack.render_html(payload)

    assert payload["routes"]["available"] is False
    assert payload["routes"]["minimum_readings"] == 200
    assert "Route evidence is incomplete" in rendered
    assert "No route-level result is available" in rendered


def test_measurement_breaks_include_final_stop_and_november_rule_changes():
    assert evidence_pack.measurement_breaks_between(
        date(2026, 8, 17), date(2026, 8, 21)) == []
    assert evidence_pack.measurement_breaks_between(
        date(2026, 8, 17), date(2026, 8, 22)) == [{
            "date": "2026-08-22",
            "reason": (
                "early arrivals at the final stop are treated as on time, "
                "preventing like-for-like comparison across earlier days"),
        }]
    assert evidence_pack.measurement_breaks_between(
        date(2026, 8, 22), date(2026, 11, 24)) == []
    assert evidence_pack.measurement_breaks_between(
        date(2026, 8, 22), date(2026, 11, 25)) == [{
            "date": "2026-11-25",
            "reason": (
                "timetabled waits, set-down-only stops and single-trip "
                "matching rules changed; this is not a like-for-like "
                "performance comparison"),
        }]
    assert evidence_pack.measurement_breaks_between(
        date(2026, 11, 25), date(2027, 2, 28)) == []


def test_build_report_withholds_delta_across_final_stop_and_november_breaks(tmp_path):
    connection = database(
        tmp_path / "audit.db",
        start=date(2026, 8, 1),
        end=date(2027, 1, 31),
        latest_overall=None,
    )
    scope = evidence_pack.Scope("area", ("South Gloucestershire",))

    across_august = evidence_pack.build_report(
        connection, scope, "ALL", date(2026, 10, 1), 1, None, 200, None,
        evidence_pack.PUBLIC_BASE_URL,
    )
    assert across_august["change_from_previous_pct_points"] is None
    assert [item["date"] for item in across_august["comparability_breaks"]] == [
        "2026-08-16", "2026-08-22",
    ]
    assert "22 August 2026" in evidence_pack.render_html(across_august)

    across_november = evidence_pack.build_report(
        connection, scope, "ALL", date(2027, 1, 1), 1, None, 200, None,
        evidence_pack.PUBLIC_BASE_URL,
    )
    assert across_november["period"] == {
        "start": "2026-12-01", "end": "2026-12-31"}
    assert across_november["previous_period"] == {
        "start": "2026-11-01", "end": "2026-11-30"}
    assert across_november["change_from_previous_pct_points"] is None
    assert "audit method changed" in across_november["change_unavailable_reason"]
    assert across_november["comparability_breaks"] == [{
        "date": "2026-11-25",
        "reason": (
            "timetabled waits, set-down-only stops and single-trip matching "
            "rules changed; this is not a like-for-like performance comparison"),
    }]
    assert "25 November 2026" in evidence_pack.render_html(across_november)

    after_november = evidence_pack.build_report(
        connection, scope, "ALL", date(2027, 2, 1), 1, None, 200, None,
        evidence_pack.PUBLIC_BASE_URL,
    )
    assert after_november["comparability_breaks"] == []
    assert after_november["change_from_previous_pct_points"] == 20.0
    assert after_november["change_unavailable_reason"] is None
