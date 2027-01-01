import json
from datetime import date
import sqlite3
import sys
from pathlib import Path

import pytest


PIPELINE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PIPELINE))

import audit_vehicle_identity as identity_audit  # noqa: E402


def record(operator, code, registration, *, withdrawn=False, model="Model"):
    return {
        "operator": {"id": operator},
        "fleet_code": code,
        "reg": registration,
        "withdrawn": withdrawn,
        "vehicle_type": {"name": model},
        "livery": {"name": f"{operator} livery", "left": "#123456"},
    }


def databases(tmp_path):
    live = tmp_path / "live.db"
    connection = sqlite3.connect(live)
    connection.execute(
        "CREATE TABLE vehicles (operator_ref TEXT, vehicle_ref TEXT)")
    connection.executemany(
        "INSERT INTO vehicles VALUES (?, ?)",
        [("OPAA", "OPAA-101"), ("OPBB", "OPBB-101"),
         ("OPAA", "AA11_AAA"), ("OPCC", "OPCC-999")],
    )
    connection.commit()
    connection.close()

    audit = tmp_path / "audit.db"
    connection = sqlite3.connect(audit)
    connection.execute(
        "CREATE TABLE timepoint_observations "
        "(service_date TEXT, operator TEXT, vehicle_ref TEXT)")
    connection.executemany(
        "INSERT INTO timepoint_observations VALUES (strftime('%Y%m%d', 'now'), ?, ?)",
        [("OPAA", "OPAA-101"), ("OPBB", "OPBB-101")],
    )
    connection.commit()
    connection.close()
    return live, audit


def test_audit_proves_last_record_wins_cross_operator_failure(tmp_path):
    fleet = [
        record("OPAA", "101", "AA11AAA", model="Correct A"),
        record("OPBB", "101", "BB11BBB", model="Correct B"),
    ]
    live, audit = databases(tmp_path)
    observed = identity_audit.observed_identities(live, audit)
    report = identity_audit.build_report(
        fleet, observed,
        {"bus-descriptions.json": {"101"}},
    )

    assert report["status"] == "issues_found"
    assert report["fleet"]["shared_active_fleet_code_groups"] == 1
    assert report["observed"]["wrong_legacy_fleet_matches"] == 1
    assert report["observed"]["ambiguous_description_identities"] == 2
    assert {
        (item["operator"], item["legacy_operator"])
        for item in report["examples"]["wrong_legacy_fleet_matches"]
    } == {("OPAA", "OPBB")}


def test_registration_match_is_operator_scoped_and_precedes_code():
    fleet = [
        record("OPAA", "101", "AA11AAA"),
        record("OPBB", "101", "BB11BBB"),
    ]
    index = identity_audit.indexes(fleet)

    assert identity_audit.safe_match(index, "OPAA", "AA11_AAA") is fleet[0]
    assert identity_audit.safe_match(index, "OPBB", "BB11-BBB") is fleet[1]
    assert identity_audit.safe_match(index, "OPAA", "BB11-BBB") is None


def test_operator_prefixed_registration_is_matched_from_its_suffix():
    fleet = [record("EUTX", "", "YW68PDO")]
    index = identity_audit.indexes(fleet)

    assert identity_audit.safe_match(
        index, "EUTX", "EUTX-YW68_PDO") is fleet[0]
    assert identity_audit.safe_match(
        index, "OPAA", "OPAA-YW68_PDO") is None


def test_unambiguous_bare_code_fallback_remains_compatible():
    fleet = [record("OPAA", "202", "AA22AAA")]
    index = identity_audit.indexes(fleet)

    assert identity_audit.safe_match(index, "", "UNKNOWN-202") is fleet[0]
    assert identity_audit.safe_match(index, "OTHER", "OTHER-202") is None


def test_same_operator_reused_code_fails_closed_unless_registration_identifies_it():
    fleet = [
        record("OPAA", "303", "AA30AAA"),
        record("OPAA", "303", "AA30BBB"),
    ]
    index = identity_audit.indexes(fleet)

    assert identity_audit.safe_match(index, "OPAA", "OPAA-303") is None
    assert identity_audit.safe_match(index, "OPAA", "AA30AAA") is fleet[0]
    assert identity_audit.safe_match(index, "OPAA", "AA30BBB") is fleet[1]


def test_registration_lookup_is_scoped_when_source_repeats_a_registration():
    fleet = [
        record("OPAA", "401", "ZZ40ZZZ"),
        record("OPBB", "402", "ZZ40ZZZ"),
    ]
    index = identity_audit.indexes(fleet)

    assert identity_audit.safe_match(index, "OPAA", "ZZ40ZZZ") is fleet[0]
    assert identity_audit.safe_match(index, "OPBB", "ZZ40ZZZ") is fleet[1]


def test_old_audit_rows_are_outside_the_observation_window(tmp_path):
    live, audit = databases(tmp_path)
    connection = sqlite3.connect(audit)
    connection.execute(
        "INSERT INTO timepoint_observations VALUES ('2020-01-01', 'OLD', 'OLD-1')")
    connection.commit()
    connection.close()

    observed = identity_audit.observed_identities(live, audit, observed_days=7)

    assert ("OLD", "OLD-1") not in observed


def test_audit_dates_are_exact_and_live_records_are_independent(tmp_path, capsys):
    live, audit = databases(tmp_path)
    with sqlite3.connect(audit) as db:
        db.execute("DELETE FROM timepoint_observations")
        db.executemany("INSERT INTO timepoint_observations VALUES (?, ?, ?)", [
            ("20240101", "OPAA", "stale"),
            ("20240227", "OPAA", "OPAA-101"),
            ("20240227", "OPAA", "before"),
            ("20240228", "OPAA", "123"),
            ("20240229", "OPBB", "123"),
            ("20240229", "OPBB", "123"),
            ("20240230", "OPAA", "invalid"),
            ("20240301", "OPAA", "last"),
            ("20240301", "OPAA", "  "),
            ("20240302", "OPAA", "future"),
        ])
    end = date(2024, 3, 1)
    observed = identity_audit.observed_identities(live, audit, 3, as_of=end)
    assert observed == {("OPAA", "OPAA-101"), ("OPBB", "OPBB-101"),
                        ("OPAA", "AA11_AAA"), ("OPCC", "OPCC-999"),
                        ("OPAA", "123"), ("OPBB", "123"), ("OPAA", "last")}
    fleet = tmp_path / "fleet.json"
    fleet.write_text(json.dumps([record("OPAA", "123", "AA11AAA")]), encoding="utf-8")
    assert identity_audit.main(["--live-db", str(live), "--audit-db", str(audit),
                                "--fleet", str(fleet), "--descriptions", str(tmp_path / "none"),
                                "--observed-days", "3", "--as-of", end.isoformat()]) == 0
    assert json.loads(capsys.readouterr().out)["observed"]["identities"] == len(observed)


def test_default_window_covers_56_dates_over_new_year(tmp_path):
    live, audit = databases(tmp_path)
    with sqlite3.connect(live) as db:
        db.execute("DELETE FROM vehicles")
    with sqlite3.connect(audit) as db:
        db.execute("DELETE FROM timepoint_observations")
        db.executemany("INSERT INTO timepoint_observations VALUES (?, 'OP', ?)",
                       [(day, day) for day in ("20261106", "20261107", "20261231",
                                              "20270101", "20270102")])
    assert identity_audit.observed_identities(live, audit, as_of=date(2027, 1, 1)) == {
        ("OP", "20261107"), ("OP", "20261231"), ("OP", "20270101")}


def test_loaders_fail_closed_without_printing_description_text(tmp_path):
    fleet_path = tmp_path / "fleet.json"
    fleet_path.write_text("[]", encoding="utf-8")
    with pytest.raises(RuntimeError, match="empty or invalid"):
        identity_audit.load_fleet(fleet_path)

    descriptions = tmp_path / "descriptions.json"
    descriptions.write_text(json.dumps(["not", "an", "object"]),
                            encoding="utf-8")
    with pytest.raises(RuntimeError, match="not an object"):
        identity_audit.load_description_keys([descriptions])


def test_default_descriptions_follow_the_active_site_sibling():
    assert [path.name for path in identity_audit.DEFAULT_DESCRIPTIONS] == [
        "bus-descriptions.json",
        "waiting-descriptions.json",
        "depot-descriptions.json",
    ]
    assert all(path.parent.name == "site"
               for path in identity_audit.DEFAULT_DESCRIPTIONS)


SHARED = json.loads(
    (PIPELINE.parent / "shared" / "fixtures" / "vehicle_identity.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("case", SHARED["cases"], ids=lambda c: c["why"])
def test_shared_vehicle_identity(case):
    """The same examples the bot, the site and the live map run."""
    found = identity_audit.safe_match(
        identity_audit.indexes(SHARED["fleet"]), case["operator"], case["vehicle_ref"])
    expected = case["expected"]
    assert found == (None if expected is None else SHARED["fleet"][expected])
