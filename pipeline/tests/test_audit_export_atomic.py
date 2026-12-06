from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path

import pytest

PIPELINE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PIPELINE))

import audit_export  # noqa: E402
import audit_segments  # noqa: E402
from test_audit_export_coverage import DAY, database  # noqa: E402


def _persist_db(tmp_path: Path, *, with_hourly: bool = False) -> Path:
    source = database(valid=True)
    safe_overall = source.execute(
        "SELECT * FROM daily_overall_summary WHERE service_date=?",
        (DAY,),
    ).fetchone()
    source.execute(
        "INSERT INTO daily_overall_summary VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (DAY, "ALL", *tuple(safe_overall)[2:]),
    )
    if with_hourly:
        source.execute(
            """CREATE TABLE daily_hour_summary (
                   service_date TEXT, operator TEXT, route TEXT, hour INTEGER,
                   on_time INTEGER, early INTEGER, late INTEGER,
                   readings_in_gate INTEGER
               )"""
        )
        source.execute(
            "INSERT INTO daily_hour_summary VALUES (?,?,?,?,?,?,?,?)",
            (DAY, "FBRI", "75", 8, 25, 2, 5, 32),
        )
        source.commit()
    db_path = tmp_path / "audit.db"
    persisted = sqlite3.connect(db_path)
    source.backup(persisted)
    persisted.close()
    source.close()
    return db_path


def _seed_outputs(site_dir: Path) -> dict[str, Path]:
    paths = {
        "audit_data": site_dir / "audit_data.json",
        "audit_summary": site_dir / "audit_summary.json",
        "hourly": site_dir / "hourly" / "FBRI.json",
        "segments": site_dir / "segments" / "FBRI.json",
    }
    for key, target in paths.items():
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps({"seed": key}), encoding="utf-8")
    return paths


def test_main_writes_all_json_outputs_atomically_via_sibling_replace(
    tmp_path, monkeypatch
):
    db_path = _persist_db(tmp_path, with_hourly=True)
    site_dir = tmp_path / "audit-site"
    paths = _seed_outputs(site_dir)

    monkeypatch.setattr(audit_export, "AUDIT_DB", str(db_path))
    monkeypatch.setattr(audit_export, "OUT_DIR", str(site_dir))
    monkeypatch.setattr(audit_export, "OUT_FILE", str(paths["audit_data"]))
    monkeypatch.setattr(
        audit_segments,
        "build",
        lambda *_args, **_kwargs: {
            "FBRI": {"routes": {"75": []}, "worst": [], "recovery_counts": {}}
        },
    )

    replacements: list[tuple[Path, Path]] = []
    real_replace = os.replace

    def tracking_replace(src, dst):
        replacements.append((Path(src), Path(dst)))
        return real_replace(src, dst)

    monkeypatch.setattr(audit_export.os, "replace", tracking_replace)

    assert audit_export.main() == 0

    replaced_targets = {dst for _src, dst in replacements}
    assert replaced_targets == set(paths.values())
    for src, dst in replacements:
        assert src.parent == dst.parent
        assert not src.exists()

    for key, target in paths.items():
        loaded = json.loads(target.read_text(encoding="utf-8"))
        assert loaded.get("seed") != key

    remaining_files = sorted(
        p.relative_to(site_dir).as_posix()
        for p in site_dir.rglob("*")
        if p.is_file()
    )
    assert remaining_files == [
        "audit_data.json",
        "audit_summary.json",
        "hourly/FBRI.json",
        "segments/FBRI.json",
    ]


@pytest.mark.parametrize(
    "target_key",
    ["segments", "hourly", "audit_data", "audit_summary"],
)
def test_mid_dump_failure_preserves_existing_file_and_cleans_temp_files(
    tmp_path, monkeypatch, target_key
):
    db_path = _persist_db(tmp_path, with_hourly=True)
    site_dir = tmp_path / "audit-site"
    paths = _seed_outputs(site_dir)

    monkeypatch.setattr(audit_export, "AUDIT_DB", str(db_path))
    monkeypatch.setattr(audit_export, "OUT_DIR", str(site_dir))
    monkeypatch.setattr(audit_export, "OUT_FILE", str(paths["audit_data"]))
    monkeypatch.setattr(
        audit_segments,
        "build",
        lambda *_args, **_kwargs: {
            "FBRI": {"routes": {"75": []}, "worst": [], "recovery_counts": {}}
        },
    )

    real_dump = json.dump

    def failing_dump(obj, fp, *args, **kwargs):
        matches = (
            (target_key == "segments" and isinstance(obj, dict) and "min_journeys" in obj)
            or (target_key == "hourly" and isinstance(obj, dict) and "routes" in obj and "min_readings" in obj)
            or (target_key == "audit_data" and isinstance(obj, dict) and "days" in obj)
            or (target_key == "audit_summary" and isinstance(obj, dict) and "days_index" in obj)
        )
        if matches:
            fp.write('{"partial":')
            fp.flush()
            raise RuntimeError("simulated dump failure")
        return real_dump(obj, fp, *args, **kwargs)

    monkeypatch.setattr(audit_export.json, "dump", failing_dump)

    with pytest.raises(RuntimeError, match="simulated dump failure"):
        audit_export.main()

    assert json.loads(paths[target_key].read_text(encoding="utf-8")) == {
        "seed": target_key
    }
    remaining_files = sorted(
        p.relative_to(site_dir).as_posix()
        for p in site_dir.rglob("*")
        if p.is_file()
    )
    assert remaining_files == [
        "audit_data.json",
        "audit_summary.json",
        "hourly/FBRI.json",
        "segments/FBRI.json",
    ]
