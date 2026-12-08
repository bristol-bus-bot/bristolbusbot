from datetime import date
import json
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

PIPELINE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PIPELINE))

import build_timetable as builder  # noqa: E402
import build_timetable_weca as weca  # noqa: E402
from build_timetable import (  # noqa: E402
    EXPECTED_FBRI,
    finalize_static_database,
    main,
    promote_atomically,
    validate,
)


def timetable(path: Path, end_date: str) -> None:
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE agency (agency_id TEXT, agency_noc TEXT);
        CREATE TABLE routes (route_id TEXT, agency_id TEXT, route_short_name TEXT);
        CREATE TABLE calendar (service_id TEXT, end_date TEXT);
        CREATE TABLE calendar_dates (service_id TEXT, date TEXT, exception_type INT);
    """)
    conn.execute("INSERT INTO agency VALUES ('A', 'FBRI')")
    conn.executemany(
        "INSERT INTO routes VALUES (?, 'A', ?)",
        [(f"R{index}", route) for index, route in enumerate(EXPECTED_FBRI)])
    conn.execute("INSERT INTO calendar VALUES ('WK', ?)", (end_date,))
    conn.commit()
    conn.close()


def test_validation_checks_integrity_routes_and_freshness(tmp_path):
    path = tmp_path / "timetable.db"
    timetable(path, "20260731")
    result = validate(path, today=date(2026, 7, 14))
    assert result["integrity"] == "ok"
    assert result["missing"] == []
    assert result["stale"] is False


def test_validation_rejects_expired_service_window(tmp_path):
    path = tmp_path / "timetable.db"
    timetable(path, "20260713")
    assert validate(path, today=date(2026, 7, 14))["stale"] is True


def test_atomic_promotion_keeps_previous_database(tmp_path):
    live = tmp_path / "timetable.db"
    staged = tmp_path / ".timetable.db.new"
    live.write_bytes(b"old")
    staged.write_bytes(b"new")
    previous = promote_atomically(staged, live)
    assert live.read_bytes() == b"new"
    assert previous.read_bytes() == b"old"
    assert not staged.exists()


def test_static_database_is_checkpointed_without_writable_sidecars(tmp_path):
    path = tmp_path / "timetable.db"
    timetable(path, "20260731")
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("INSERT INTO calendar VALUES ('EXTRA', '20260731')")
    conn.commit()
    conn.close()
    finalize_static_database(path)
    check = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    assert check.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    assert check.execute("SELECT COUNT(*) FROM calendar").fetchone()[0] == 2
    check.close()
    assert not Path(f"{path}-wal").exists()
    assert not Path(f"{path}-shm").exists()


def test_direct_entry_refuses_before_starting_a_build(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["build_timetable.py"])
    monkeypatch.setattr(
        "build_timetable.run",
        lambda *_: (_ for _ in ()).throw(AssertionError("build started")),
    )
    assert main() == 2


def configure_shadow_paths(tmp_path, monkeypatch):
    monkeypatch.setattr(builder, 'reconcile_duplicate_sources', lambda *_: {
        'trips_corrected':0,'dates_excluded':0})
    monkeypatch.setattr(builder, 'build_source_index', lambda *_: None)
    monkeypatch.setattr(builder, 'check_candidate_quality', lambda *_: {
        'passed': True, 'duplicate_active_schedules': {'worst': {}}})
    scratch = tmp_path / "scratch"
    gtfs = scratch / "busaudit_gtfs"
    first = scratch / "busaudit_first_txc"
    gtfs.mkdir(parents=True)
    first.mkdir()
    (gtfs / "shapes.txt").write_text("fixture\n", encoding="utf-8")
    (first / "first.zip").write_bytes(b"fixture")
    monkeypatch.setattr(builder, "TMP", scratch)
    monkeypatch.setattr(builder, "GTFS_DIR", gtfs)
    monkeypatch.setattr(builder, "WECA_DB", scratch / "weca.db")
    # The fixture database is a placeholder; the corrections step has its own tests.
    monkeypatch.setattr(builder, "load_source_corrections", lambda _today, **_kw: [])
    monkeypatch.setattr(
        builder, "SOURCE_STATUS", scratch / "source-status.json")
    monkeypatch.setattr(
        builder, "QUALITY_STATUS", scratch / "quality-status.json")
    monkeypatch.setattr(
        builder, "TIMETABLE_DB", tmp_path / "output" / "timetable.db")
    monkeypatch.setattr(builder, "BUSBOT_DB", tmp_path / "missing-fallback.db")
    monkeypatch.setattr(builder, "normalize_route_editions", lambda _path, successor_starts=None: {
        "route_editions": 1,
        "superseded_route_editions": 0,
        "trips_rewindowed": 0,
    })
    monkeypatch.setattr(builder, "reconcile_calendar_sources", lambda *_: {
        "trips_corrected": 0, "exclusions_corrected": 0})
    monkeypatch.setattr(builder, "collapse_same_day_copies", lambda _path: {
        "trips_given_private_calendars": 0})
    return scratch


def test_complete_primary_sources_skip_tnds_fallback(tmp_path, monkeypatch):
    scratch = configure_shadow_paths(tmp_path, monkeypatch)
    commands = []

    def fake_run(command):
        commands.append([str(part) for part in command])
        if any("build_timetable_weca.py" in str(part) for part in command):
            builder.WECA_DB.write_bytes(b"candidate")
        return True

    complete = {
        "integrity": "ok", "missing": [], "stale": False,
        "fbri_count": 121, "latest_service": "20991231",
    }
    monkeypatch.setattr(builder, "run", fake_run)
    monkeypatch.setattr(builder, "validate", lambda _path: complete)
    monkeypatch.setattr(builder, "finalize_static_database", lambda _path: None)
    monkeypatch.setattr(
        builder.subprocess, "run",
        lambda *_args, **_kwargs: SimpleNamespace(returncode=0))
    monkeypatch.setattr(
        sys, "argv", ["build_timetable.py", "--skip-deploy", "--no-download"])

    assert builder.main() == 0
    assert not any(
        "audit_fetch_tnds.py" in " ".join(command) for command in commands)
    assert not any(
        "busaudit_tnds" in " ".join(command) for command in commands)
    status = json.loads(builder.SOURCE_STATUS.read_text(encoding="utf-8"))
    assert status["tnds"] == {
        "status": "not_needed", "missing_before_fallback": []}
    assert not (scratch / "busaudit_tnds").exists()


def test_calendar_evidence_failure_refuses_build_before_publication(tmp_path, monkeypatch):
    configure_shadow_paths(tmp_path, monkeypatch)
    def fake_run(command):
        if any('build_timetable_weca.py' in str(part) for part in command):
            builder.WECA_DB.write_bytes(b'candidate')
        return True
    def fail(*_):
        raise RuntimeError('source evidence unavailable')
    monkeypatch.setattr(builder, 'run', fake_run)
    monkeypatch.setattr(builder, 'validate', lambda _: {'missing': []})
    monkeypatch.setattr(builder, 'reconcile_calendar_sources', fail)
    monkeypatch.setattr(sys, 'argv', ['build_timetable.py', '--skip-deploy', '--no-download'])
    assert builder.main() == 2
    assert not builder.TIMETABLE_DB.exists()


def test_missing_primary_route_requires_tnds_fallback(tmp_path, monkeypatch):
    configure_shadow_paths(tmp_path, monkeypatch)

    def fake_run(command):
        if any("build_timetable_weca.py" in str(part) for part in command):
            builder.WECA_DB.write_bytes(b"candidate")
        return True

    incomplete = {
        "integrity": "ok", "missing": ["42"], "stale": False,
        "fbri_count": 120, "latest_service": "20991231",
    }
    monkeypatch.setattr(builder, "run", fake_run)
    monkeypatch.setattr(builder, "validate", lambda _path: incomplete)
    monkeypatch.setattr(
        sys, "argv", ["build_timetable.py", "--skip-deploy", "--no-download"])

    assert builder.main() == 1
    assert not builder.SOURCE_STATUS.exists()


def test_duplicated_first_service_refuses_build_before_publication(tmp_path, monkeypatch):
    configure_shadow_paths(tmp_path, monkeypatch)
    def fake_run(command):
        if any('build_timetable_weca.py' in str(part) for part in command):
            builder.WECA_DB.write_bytes(b'candidate')
        return True
    monkeypatch.setattr(builder, 'run', fake_run)
    monkeypatch.setattr(builder, 'validate', lambda _: {
        'integrity': 'ok', 'missing': [], 'stale': False,
        'fbri_count': 121, 'latest_service': '20991231'})
    monkeypatch.setattr(builder, 'check_candidate_quality', lambda *_: {
        'passed': False, 'duplicate_active_schedules': {'worst': {'duplicates': 2596}}})
    monkeypatch.setattr(sys, 'argv', ['build_timetable.py', '--skip-deploy', '--no-download'])
    assert builder.main() == 2
    assert not builder.TIMETABLE_DB.exists()


def test_quality_failure_log_names_the_failing_check_before_any_size_detail():
    """#151: the size report filled the old 2,000-character log line first."""
    quality = {
        "passed": False,
        "duplicate_active_schedules": {"passed": True, "days": 180, "failing_dates": 0,
                                       "first_failing_date": None, "limit": 0.005,
                                       "worst": {"date": "2027-03-22", "rate": 0.0002}},
        "source_schedule_agreement": {"passed": False, "days": 60, "failing_dates": 12,
                                      "lower_ratio": 0.9, "upper_ratio": 1.1,
                                      "failures": [{"date": f"2026-12-{d:02d}"} for d in range(1, 13)],
                                      "sample": [{"date": "2026-11-23"}]},
        "size": {"operators": {f"OP{n}": {"trips": n} for n in range(500)}},
    }
    summary = builder.quality_failure_summary(quality)
    assert "size" not in summary
    agreement = summary["source_schedule_agreement"]
    assert agreement["passed"] is False and agreement["failing_dates"] == 12
    assert len(agreement["failures"]) == 10 and "sample" not in agreement
    assert summary["duplicate_active_schedules"]["passed"] is True
    assert len(json.dumps(summary)) < 2000


def test_gtfs_csv_loader_excludes_unknown_and_injected_columns(tmp_path):
    import pytest

    conn = sqlite3.connect(":memory:")
    weca.create_tables(conn)

    routes_csv = tmp_path / "routes.txt"
    routes_csv.write_text(
        'route_id,agency_id,route_short_name,unknown_extra,"route_id, route_short_name) --"\n'
        "R1,A,1,ignored,injected\n",
        encoding="utf-8",
    )
    loaded = weca.load_csv_filtered(conn, "routes", routes_csv)
    assert loaded == 1
    assert conn.execute(
        "SELECT route_id, agency_id, route_short_name FROM routes"
    ).fetchall() == [("R1", "A", "1")]

    bad_only = tmp_path / "bad_routes.txt"
    bad_only.write_text(
        '"route_id) VALUES (\'x\'); --"\nR2\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="no recognised columns"):
        weca.load_csv_filtered(conn, "routes", bad_only)

    with pytest.raises(ValueError, match="unexpected GTFS table"):
        weca.load_csv_filtered(conn, "routes; DROP TABLE routes; --", routes_csv)
    conn.close()


def test_stop_times_loader_ignores_extra_comma_none_key_and_injected_columns(tmp_path):
    import pytest

    conn = sqlite3.connect(":memory:")
    weca.create_tables(conn)

    stop_times_csv = tmp_path / "stop_times.txt"
    stop_times_csv.write_text(
        'trip_id,stop_id,stop_sequence,unknown_col,"bad) --"\n'
        "T1,S1,1,extra,inj,trailing_value_without_header\n",
        encoding="utf-8",
    )
    loaded, stops = weca.load_stop_times_filtered(conn, stop_times_csv, {"T1"})
    assert loaded == 1
    assert stops == {"S1"}
    assert conn.execute(
        "SELECT trip_id, stop_id, stop_sequence FROM stop_times"
    ).fetchall() == [("T1", "S1", 1)]

    bad_stop_times = tmp_path / "bad_stop_times.txt"
    bad_stop_times.write_text('"x) VALUES (1); --"\n1\n', encoding="utf-8")
    with pytest.raises(ValueError, match="no recognised columns"):
        weca.load_stop_times_filtered(conn, bad_stop_times, {"T1"})

    with pytest.raises(ValueError, match="unexpected filter column"):
        weca.load_csv_filtered(conn, "stop_times", stop_times_csv, {"T1"}, "bad) --")
    conn.close()
