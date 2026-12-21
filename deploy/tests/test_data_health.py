from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from deploy import data_health


def test_default_timetable_path_matches_the_durable_production_layout():
    assert data_health.DEFAULT_TIMETABLE_DB == Path(
        "/var/lib/bristolbusbot/pipeline/timetable.db")


def test_standalone_installed_script_finds_the_enrichment_contract(tmp_path):
    libexec = tmp_path / "libexec"
    enrichment = libexec / "bristolbusbot-enrichment"
    enrichment.mkdir(parents=True)
    script = libexec / "bbb-data-health"
    shutil.copy2(Path(data_health.__file__), script)
    shutil.copy2(
        Path(data_health.__file__).with_name("enrichment_contracts.py"),
        enrichment / "enrichment_contracts.py",
    )

    result = subprocess.run(
        [sys.executable, str(script), "--help"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr


def write_json(path: Path, payload: object) -> None:
    path.write_text(json.dumps(payload), encoding="utf-8")


def databases(tmp_path: Path, *, vehicle_ref: str = "FBRI-100") -> tuple[Path, Path, Path]:
    live = tmp_path / "live.db"
    with sqlite3.connect(live) as connection:
        connection.execute(
            "CREATE TABLE vehicles (operator_ref TEXT, vehicle_ref TEXT, updated_at TEXT)")
        connection.execute(
            "INSERT INTO vehicles VALUES (?,?,?)",
            ("FBRI", vehicle_ref, datetime.now(timezone.utc).isoformat()))

    audit = tmp_path / "audit.db"
    with sqlite3.connect(audit) as connection:
        connection.execute(
            "CREATE TABLE timepoint_observations "
            "(operator TEXT, vehicle_ref TEXT, service_date TEXT, recorded_at TEXT)")

    timetable = tmp_path / "timetable.db"
    with sqlite3.connect(timetable) as connection:
        connection.execute(
            "CREATE TABLE stops (stop_code TEXT, stop_lat REAL, stop_lon REAL)")
        connection.execute(
            "INSERT INTO stops VALUES ('0100BRA10000', 51.45, -2.60)")
    return live, audit, timetable


def vehicle(code: int, *, livery: bool = True, operator: str = "FBRI") -> dict:
    return {
        "fleet_code": str(code),
        "reg": f"WX26{code:03d}",
        "operator": {"id": operator},
        "vehicle_type": {"name": "Test Bus"},
        "livery": ({"left": "linear-gradient(red,blue)",
                    "right": "linear-gradient(blue,red)"} if livery else None),
        "withdrawn": False,
    }


def paths(tmp_path: Path, fleet: list[dict]) -> dict:
    live, audit, timetable = databases(tmp_path)
    fleet_path = tmp_path / "fbribuses.json"
    localities = tmp_path / "stop_localities.json"
    write_json(fleet_path, fleet)
    write_json(localities, {"0100BRA10000": {"locality": "Bristol"}})
    descriptions = {}
    for name in ("in_service", "waiting", "depot"):
        path = tmp_path / f"{name}.json"
        write_json(path, {str(item["fleet_code"]): "A bus." for item in fleet})
        descriptions[name] = path
    return {
        "output": tmp_path / "data-health.json",
        "live_db": live,
        "audit_db": audit,
        "timetable_db": timetable,
        "fleet_path": fleet_path,
        "localities_path": localities,
        "description_paths": descriptions,
        "model_context_path": tmp_path / "model-context.json",
    }


def test_clean_report_is_read_only_and_model_context_is_deferred(tmp_path):
    inputs = paths(tmp_path, [vehicle(100)])

    report = data_health.build_report(**inputs)

    assert report["status"] == "clean"
    assert report["mode"] == "report_only"
    assert report["summary"]["observed_identities"] == 1
    assert report["summary"]["matched_fleet_identities"] == 1
    assert report["summary"]["current_observed_identities"] == 1
    assert report["summary"]["current_missing_fleet"] == 0
    assert report["findings"] == []
    assert report["model_context"]["status"] == "not_configured"
    assert not inputs["output"].exists()


def test_missing_enrichment_is_bounded_and_warns(tmp_path):
    inputs = paths(tmp_path, [vehicle(100, livery=False)])
    write_json(inputs["description_paths"]["waiting"], {})
    write_json(inputs["localities_path"], {})

    report = data_health.build_report(**inputs)

    codes = {finding["code"] for finding in report["findings"]}
    assert report["status"] == "warning"
    assert "observed_vehicle_missing_livery" in codes
    assert "observed_vehicle_missing_waiting_blurb" in codes
    assert "timetable_stop_missing_locality" in codes
    assert report["summary"]["missing_livery_by_reason"] == {
        "not_supplied": 1}
    assert report["summary"]["current_missing_livery"] == 1
    assert all(len(finding.get("examples", [])) <= 12
               for finding in report["findings"])


def test_previous_operator_count_collapse_is_detected(tmp_path):
    fleet = [vehicle(code) for code in range(100, 120)]
    inputs = paths(tmp_path, fleet)
    write_json(inputs["output"], {
        "schema_version": data_health.SCHEMA_VERSION,
        "fleet": {"active_by_operator": {"FBRI": 100}},
    })

    report = data_health.build_report(**inputs)

    collapse = report["fleet"]["operator_collapses"][0]
    assert collapse == {
        "operator": "FBRI", "previous": 100, "current": 20, "ratio": 0.2}
    assert "operator_count_collapse" in {
        finding["code"] for finding in report["findings"]}


def test_weekly_missing_details_deduplicate_buses_across_gaps_and_sources(tmp_path):
    inputs = paths(tmp_path, [vehicle(code, livery=False) for code in (100, 101, 102)])
    for path in inputs["description_paths"].values():
        write_json(path, {})
    now = datetime.now(timezone.utc)
    with sqlite3.connect(inputs["audit_db"]) as connection:
        for reference, days_ago in (("100", 1), ("FBRI-101", 6), ("FBRI-102", 8),
                                    ("FBRI-999", 2)):
            recorded = now - timedelta(days=days_ago)
            connection.execute("INSERT INTO timepoint_observations VALUES (?,?,?,?)",
                               ("FBRI", reference, recorded.strftime("%Y%m%d"),
                                recorded.isoformat()))

    report = data_health.build_report(**inputs)

    assert report["weekly_missing_details"] == {
        "distinct_buses": 3, "missing_fleet": 1, "missing_livery": 2,
        "missing_descriptions": 2,
    }
    assert report["summary"]["missing_livery"] == 4  # still counts observed identities


def test_explicit_vitr_to_kemt_transition_is_not_a_false_collapse(tmp_path):
    fleet = [
        *(vehicle(code, operator="KEMT") for code in range(100, 114)),
        *(vehicle(code) for code in range(200, 220)),
    ]
    inputs = paths(tmp_path, fleet)
    write_json(inputs["output"], {
        "schema_version": data_health.SCHEMA_VERSION,
        "fleet": {"active_by_operator": {
            "FBRI": 20, "KEMT": 3, "VITR": 11,
        }},
    })

    report = data_health.build_report(**inputs)

    assert report["fleet"]["operator_collapses"] == []
    assert report["fleet"]["operator_transitions"] == [{
        "legacy": "VITR",
        "replacement": "KEMT",
        "status": "explicit-transition-baseline",
        "previous_legacy": 11,
        "previous_replacement": 3,
        "current_replacement": 14,
    }]


def test_explicit_operator_transition_still_detects_replacement_collapse(
        tmp_path):
    fleet = [
        *(vehicle(code, operator="KEMT") for code in range(100, 103)),
        *(vehicle(code) for code in range(200, 220)),
    ]
    inputs = paths(tmp_path, fleet)
    write_json(inputs["output"], {
        "schema_version": data_health.SCHEMA_VERSION,
        "fleet": {"active_by_operator": {
            "FBRI": 20, "KEMT": 3, "VITR": 11,
        }},
    })

    report = data_health.build_report(**inputs)

    assert report["fleet"]["operator_collapses"] == [{
        "operator": "KEMT", "previous": 14, "current": 3, "ratio": 0.214,
    }]


def test_operator_scope_prevents_cross_operator_fleet_match(tmp_path):
    inputs = paths(tmp_path, [vehicle(100)])
    with sqlite3.connect(inputs["live_db"]) as connection:
        connection.execute("UPDATE vehicles SET operator_ref='ABUS'")

    report = data_health.build_report(**inputs)

    assert report["summary"]["missing_fleet"] == 1
    assert report["summary"]["missing_fleet_by_reason"] == {
        "operator_not_in_fleet_source": 1}
    assert report["enrichment"]["missing_fleet_examples"] == ["ABUS:FBRI-100"]


def test_missing_fleet_cases_are_explained_by_recency_and_source(tmp_path):
    inputs = paths(tmp_path, [
        vehicle(100),
        vehicle(300, operator="KEMT"),
    ])
    now = datetime.now(timezone.utc)
    with sqlite3.connect(inputs["live_db"]) as connection:
        connection.execute(
            "INSERT INTO vehicles VALUES (?,?,?)",
            ("FBRI", "FBRI-101", now.isoformat()))
    with sqlite3.connect(inputs["audit_db"]) as connection:
        connection.executemany(
            "INSERT INTO timepoint_observations VALUES (?,?,?,?)", [
                (operator, reference, now.strftime("%Y%m%d"), now.isoformat())
                for operator, reference in (("FBRI", "FBRI-999"), ("VITR", "VITR-300"),
                                            ("SCSO", "SCSO-1"))
            ])

    report = data_health.build_report(**inputs)

    assert report["summary"]["missing_fleet"] == 4
    assert report["summary"]["current_missing_fleet"] == 1
    assert report["summary"]["missing_fleet_by_reason"] == {
        "active_source_gap": 1,
        "historical_source_gap": 1,
        "known_operator_transition": 1,
        "operator_not_in_fleet_source": 1,
    }
    assert report["enrichment"]["missing_fleet_by_operator"] == {
        "FBRI": 2, "SCSO": 1, "VITR": 1}


def test_livery_gap_reason_preserves_blank_incomplete_and_white_source_values():
    assert data_health.livery_gap_reason({"livery": None}) == "not_supplied"
    assert data_health.livery_gap_reason({
        "livery": {"left": "#123456", "right": ""}}) == "incomplete"
    assert data_health.livery_gap_reason({
        "livery": {"left": "white", "right": "#123456"}}) == "white"
    assert data_health.livery_gap_reason({
        "livery": {"left": "#123456", "right": "#654321"}}) is None


def test_prefixed_registration_matches_within_observed_operator():
    record = vehicle(100, operator="EUTX")
    record["fleet_code"] = ""
    record["reg"] = "YW68 PDO"
    index = data_health.build_fleet_index([record])

    assert data_health.match_vehicle(index, "EUTX", "EUTX-YW68_PDO") is record
    assert data_health.match_vehicle(index, "ABUS", "ABUS-YW68_PDO") is None


def test_shared_code_requires_operator_scoped_description(tmp_path):
    inputs = paths(tmp_path, [vehicle(100), vehicle(100, operator="ABUS")])

    report = data_health.build_report(**inputs)

    assert report["summary"]["missing_blurbs"] == {
        "in_service": 1, "waiting": 1, "depot": 1}


def test_out_of_area_timetable_stops_do_not_need_weca_locality_data(tmp_path):
    inputs = paths(tmp_path, [vehicle(100)])
    with sqlite3.connect(inputs["timetable_db"]) as connection:
        connection.execute(
            "INSERT INTO stops VALUES ('outside-weca', 52.50, -1.90)")

    report = data_health.build_report(**inputs)

    assert report["status"] == "clean"
    assert report["stops"]["timetable"] == 1
    assert report["stops"]["missing"] == 0


def test_load_observed_uses_yyyymmdd_service_date_cutoff(tmp_path):
    live, audit, _ = databases(tmp_path)
    with sqlite3.connect(live) as connection:
        connection.execute("DELETE FROM vehicles")
    today = datetime.now(timezone.utc).date()
    recent = (today - timedelta(days=2)).strftime("%Y%m%d")
    boundary = (today - timedelta(days=14)).strftime("%Y%m%d")
    just_outside = (today - timedelta(days=15)).strftime("%Y%m%d")
    stale = (today - timedelta(days=40)).strftime("%Y%m%d")
    with sqlite3.connect(audit) as connection:
        connection.executemany(
            "INSERT INTO timepoint_observations VALUES (?,?,?,?)", [
                ("FBRI", "FBRI-RECENT", recent, "2026-01-01T10:00:00+00:00"),
                ("FBRI", "FBRI-BOUNDARY", boundary, "2026-01-01T10:00:00+00:00"),
                ("FBRI", "FBRI-JUST-OUTSIDE", just_outside, "2026-01-01T10:00:00+00:00"),
                ("FBRI", "FBRI-STALE", stale, "2026-01-01T10:00:00+00:00"),
            ])

    observed = data_health.load_observed(live, audit, days=14)

    assert observed == {("FBRI", "FBRI-RECENT"), ("FBRI", "FBRI-BOUNDARY")}


def test_weekly_report_separates_white_and_lists_only_missing_variants(tmp_path):
    bus = vehicle(100)
    bus["livery"] = {"left": "#fff", "right": "white"}
    inputs = paths(tmp_path, [bus])
    write_json(inputs["description_paths"]["waiting"], {})
    report = data_health.build_report(**inputs)
    assert report["summary"]["current_missing_livery"] == 0
    assert report["weekly_missing_details"]["missing_livery"] == 0
    assert report["weekly_white_liveries"] == 1
    assert report["weekly_description_gaps"] == {
        "total": 1, "items": {"FBRI:100": {
            "model": "Test Bus", "unique_code": True, "variants": ["waiting"]}}}


def test_pc_comparison_flags_conflicts_and_shared_codes(tmp_path):
    from scripts.compare_descriptions import FILES, compare

    for folder in ("site", "pipeline"):
        (tmp_path / folder).mkdir()
        for name in FILES.values():
            write_json(tmp_path / folder / f"{name}-descriptions.json", {"100": folder})
    item = {"unique_code": True, "model": "Bus", "variants": ["depot"]}
    report = {"weekly_description_gaps": {"total": 3, "items": {
        "AB:100": item, "CD:100": {**item, "unique_code": False}}}}
    result = compare(report, tmp_path)
    assert result["omitted"] == 1
    assert [r["status"] for r in result["rows"]] == [
        "conflicting text", "check vehicle identity"]
