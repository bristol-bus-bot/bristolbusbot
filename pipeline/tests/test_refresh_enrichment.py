import sys
from pathlib import Path


PIPELINE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PIPELINE))

import refresh_enrichment  # noqa: E402


def record(operator, code, registration):
    return {
        "operator": {"id": operator},
        "fleet_code": code,
        "reg": registration,
    }


def test_blurb_scope_preserves_operator_and_excludes_ambiguous_legacy_codes():
    fleet = [
        record("OPAA", "101", "AA11AAA"),
        record("OPBB", "101", "BB11BBB"),
        record("OPAA", "202", "AA22AAA"),
    ]
    observed = {
        ("OPAA", "OPAA-101"),
        ("OPBB", "OPBB-101"),
        ("OPAA", "AA22_AAA"),
    }

    payload = refresh_enrichment.scoped_blurb_payload(fleet, observed)

    assert payload["schema"] == 2
    assert payload["scoped_keys"] == ["OPAA:101", "OPAA:202", "OPBB:101"]
    assert payload["codes"] == ["202"]
    assert payload["unresolved_identities"] == 0


def test_blurb_scope_records_unknown_vehicles_without_guessing():
    payload = refresh_enrichment.scoped_blurb_payload(
        [record("OPAA", "101", "AA11AAA")],
        {("OPZZ", "OPZZ-999")},
    )

    assert payload["matched_identities"] == 0
    assert payload["unresolved_identities"] == 1
    assert payload["scoped_keys"] == []
    assert payload["codes"] == []


def test_legacy_description_distribution_is_retired():
    import pytest

    with pytest.raises(RuntimeError, match="pending review"):
        refresh_enrichment.distribute()


def test_main_fix_returns_nonzero_when_any_step_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(refresh_enrichment, "HERE", tmp_path)
    monkeypatch.setattr(refresh_enrichment, "FLEET", tmp_path / "missing-fleet.json")
    monkeypatch.setattr(refresh_enrichment, "SITE", tmp_path)
    monkeypatch.setattr(refresh_enrichment, "audit", lambda: {"ok": True})
    monkeypatch.delenv("BBB_TIMETABLE_DB", raising=False)
    monkeypatch.setenv("BBB_GTFS_DIR", str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["refresh_enrichment.py", "--fix"])
    monkeypatch.setattr(refresh_enrichment, "run_step", lambda label, argv: False)

    assert refresh_enrichment.main() == 1
    assert (tmp_path / "enrichment_report.json").is_file()

    (tmp_path / "shapes.txt").write_text("shape_id\n", encoding="utf-8")
    monkeypatch.setenv("BBB_TIMETABLE_DB", str(tmp_path / "tt.db"))
    calls = []

    def second_step_fails(label, argv):
        calls.append(argv[0])
        return argv[0] != "import_shapes.py"

    monkeypatch.setattr(refresh_enrichment, "run_step", second_step_fails)
    assert refresh_enrichment.main() == 1
    assert calls == ["update_fleet_data.py", "import_shapes.py"]

    monkeypatch.setattr(refresh_enrichment, "run_step", lambda label, argv: True)
    assert refresh_enrichment.main() == 0
