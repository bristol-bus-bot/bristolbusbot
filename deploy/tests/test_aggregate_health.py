import os
import json
import sqlite3
import stat
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

from deploy import aggregate_health


def test_editorial_reviews_count_overdue_facts_only(tmp_path):
    path = tmp_path / "editorial-context.json"
    today = date(2026, 11, 20)
    assert aggregate_health.editorial_reviews(today, path) == {}
    path.write_text(json.dumps({
        "facts": [{"review_due": "2026-10-15"}, {"review_due": "2026-11-20"},
                  {"review_due": "invalid"}, {}],
        "occasions": [{"review_due": "2026-11-10"}],
        "news": [{"review_due": "2026-01-01"}],
    }), encoding="utf-8")
    assert aggregate_health.editorial_reviews(today, path) == {
        "count": 1, "oldest_due": "2026-10-15",
    }
    assert aggregate_health.editorial_reviews(date(2026, 10, 15), path) == {
        "count": 0, "oldest_due": None,
    }


def test_previous_boot_running_job_is_interrupted_even_with_recent_success(tmp_path, monkeypatch):
    boot = datetime.now(timezone.utc)
    (tmp_path / 'jobs').mkdir()
    path = tmp_path / 'jobs/backup.json'
    payload = {'last_result': 'running',
               'last_started_at': (boot - timedelta(minutes=10)).isoformat(),
               'last_success_at': (boot - timedelta(hours=1)).isoformat()}
    path.write_text(json.dumps(payload))
    monkeypatch.setattr(aggregate_health, 'STATE', tmp_path)
    monkeypatch.setattr(aggregate_health, 'JOB_MAX_AGE_HOURS', {'backup': 30})
    monkeypatch.setattr(aggregate_health, 'boot_started_at', lambda: boot)
    monkeypatch.setattr(aggregate_health.subprocess, 'run', lambda *a, **k:
                        SimpleNamespace(stdout='LoadState=loaded\nActiveState=activating\n'))
    checks, issues = aggregate_health.job_checks()
    assert checks['backup']['result'] == 'interrupted'
    assert checks['backup']['failure_code'] == 'interrupted_by_restart'
    assert issues == ['job:backup']
    # The observer must not race with or overwrite the job wrapper's file.
    assert json.loads(path.read_text()) == payload
    payload['last_started_at'] = (boot + timedelta(seconds=1)).isoformat()
    path.write_text(json.dumps(payload))
    assert aggregate_health.job_checks()[0]['backup']['result'] == 'running'
    monkeypatch.setattr(aggregate_health.subprocess, 'run', lambda *a, **k:
                        SimpleNamespace(stdout='LoadState=loaded\nActiveState=failed\n'))
    checks, issues = aggregate_health.job_checks()
    assert checks['backup']['failure_code'] == 'interrupted_without_result'
    assert issues == ['job:backup']


def test_data_health_findings_remain_report_only(tmp_path, monkeypatch):
    report = tmp_path / "data-health.json"
    report.write_text(json.dumps({
        "schema_version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "mode": "report_only",
        "status": "warning",
        "summary": {"missing_livery": 2},
        "findings": [{"code": "observed_vehicle_missing_livery"}],
    }), encoding="utf-8")
    monkeypatch.setattr(aggregate_health, "DATA_HEALTH_REPORT", report)

    result, issues = aggregate_health.data_health_check()

    assert result["status"] == "warning"
    assert result["mode"] == "report_only"
    assert issues == []


def test_collector_anomaly_findings_reach_aggregate_without_opening_incident(
        tmp_path, monkeypatch):
    report = tmp_path / "collector-anomaly.json"
    report.write_text(json.dumps({
        "schema_version": 2,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "mode": "read_only_report",
        "status": "attention",
        "coverage": {"observations": 65799},
        "detectors": {"extreme_delays": {"count": 1099}},
    }), encoding="utf-8")
    monkeypatch.setattr(
        aggregate_health, "COLLECTOR_ANOMALY_REPORT", report)

    result, issues = aggregate_health.collector_anomaly_check()

    assert result["status"] == "attention"
    assert result["coverage"]["observations"] == 65799
    assert issues == []


def test_fleet_automation_health_collapses_three_safe_steps_into_one_result(
        tmp_path, monkeypatch):
    state = tmp_path / "monitoring"
    jobs = state / "jobs"
    jobs.mkdir(parents=True)
    marker = tmp_path / "fleet-refresh-enabled"
    marker.write_text("enabled=now\n", encoding="utf-8")
    now = datetime.now(timezone.utc).isoformat()
    for name, result in (
        ("fleet-refresh", "success"),
        ("fleet-stage", "success"),
        ("enrichment-promote-fleet", "success"),
    ):
        (jobs / f"{name}.json").write_text(json.dumps({
            "last_result": result,
            "last_success_at": now,
            "last_finished_at": now,
        }), encoding="utf-8")
    promotion = state / "enrichment-fleet-promotion.json"
    promotion.write_text(json.dumps({
        "outcome": "accepted", "finished_at": now,
        "candidate": {"sha256": "b" * 64},
    }), encoding="utf-8")
    shadow = state / "fleet-shadow.json"
    shadow.write_text(json.dumps({
        "candidate": {"sha256": "b" * 64, "summary": {"records": 2746}},
        "live": {"sha256": "a" * 64, "summary": {"records": 2605}},
        "difference": {"added": 199, "removed": 58, "changed": 557},
        "operator_transitions": [{"legacy": "VITR", "replacement": "KEMT"}],
    }), encoding="utf-8")
    monkeypatch.setattr(aggregate_health, "STATE", state)
    monkeypatch.setattr(aggregate_health, "FLEET_REFRESH_MARKER", marker)
    monkeypatch.setattr(aggregate_health, "FLEET_PROMOTION_STATE", promotion)
    monkeypatch.setattr(aggregate_health, "FLEET_SHADOW_REPORT", shadow)
    monkeypatch.setattr(
        aggregate_health.subprocess, "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0))

    result, issues = aggregate_health.fleet_automation_check()

    assert issues == []
    assert result["status"] == "healthy"
    assert result["last_attempt"]["candidate_records"] == 2746
    assert result["last_attempt"]["added"] == 199


def test_fleet_automation_failure_says_existing_data_is_safe(
        tmp_path, monkeypatch):
    refresh = {
        "status": "failed",
        "failure_code": "refresh_or_promotion_failed",
        "last_attempt": {"outcome": "failed_before_replace"},
    }

    message = aggregate_health.fleet_failure_message(refresh)

    assert "needs attention" in message
    assert "existing fleet data remains live" in message
    assert "do not need to check routine successful runs" in message


def test_fleet_refresh_failure_is_not_hidden_by_missing_downstream_jobs(
        tmp_path, monkeypatch):
    state = tmp_path / "monitoring"
    jobs = state / "jobs"
    jobs.mkdir(parents=True)
    marker = tmp_path / "fleet-refresh-enabled"
    marker.write_text("enabled=now\n", encoding="utf-8")
    now = datetime.now(timezone.utc).isoformat()
    (jobs / "fleet-refresh.json").write_text(json.dumps({
        "last_result": "failure",
        "last_finished_at": now,
        "failure_code": "command_failed",
    }), encoding="utf-8")
    monkeypatch.setattr(aggregate_health, "STATE", state)
    monkeypatch.setattr(aggregate_health, "FLEET_REFRESH_MARKER", marker)
    monkeypatch.setattr(
        aggregate_health.subprocess, "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0))

    result, issues = aggregate_health.fleet_automation_check()

    assert result["status"] == "failed"
    assert issues == ["job:fleet-automation"]


def test_locality_automation_correlates_exact_candidate_and_coverage(
        tmp_path, monkeypatch):
    state = tmp_path / "monitoring"
    jobs = state / "jobs"
    jobs.mkdir(parents=True)
    now = datetime.now(timezone.utc).isoformat()
    for name, result in (
        ("locality-refresh", "success"),
        ("locality-stage", "success"),
        ("enrichment-promote-localities", "success"),
    ):
        (jobs / f"{name}.json").write_text(json.dumps({
            "last_result": result,
            "last_success_at": now,
            "last_finished_at": now,
        }), encoding="utf-8")
    promotion = state / "enrichment-localities-promotion.json"
    promotion.write_text(json.dumps({
        "outcome": "accepted",
        "finished_at": now,
        "candidate": {"sha256": "a" * 64},
    }), encoding="utf-8")
    shadow = state / "locality-shadow.json"
    shadow.write_text(json.dumps({
        "candidate": {
            "sha256": "a" * 64,
            "summary": {"records": 4815},
        },
        "coverage": {"missing": 0, "extra": 0},
        "boundary": {"edition": "December 2025"},
    }), encoding="utf-8")
    monkeypatch.setattr(aggregate_health, "STATE", state)
    monkeypatch.setattr(
        aggregate_health, "LOCALITY_PROMOTION_STATE", promotion)
    monkeypatch.setattr(aggregate_health, "LOCALITY_SHADOW_REPORT", shadow)
    marker = tmp_path / "locality-refresh-enabled"
    marker.write_text("enabled=now\n", encoding="utf-8")
    monkeypatch.setattr(aggregate_health, "LOCALITY_REFRESH_MARKER", marker)
    monkeypatch.setattr(
        aggregate_health.subprocess, "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0))

    result, issues = aggregate_health.locality_automation_check()

    assert result["status"] == "healthy"
    assert result["last_attempt"]["records"] == 4815
    assert issues == []


def test_locality_age_is_event_driven_but_must_follow_latest_timetable(
        tmp_path, monkeypatch):
    state = tmp_path / "monitoring"
    jobs = state / "jobs"
    jobs.mkdir(parents=True)
    locality_finished = "2026-08-12T04:02:26+00:00"
    for name, result in (
        ("locality-refresh", "success"),
        ("locality-stage", "success"),
        ("enrichment-promote-localities", "skipped"),
    ):
        (jobs / f"{name}.json").write_text(json.dumps({
            "last_result": result,
            "last_success_at": locality_finished,
            "last_skipped_at": locality_finished,
            "last_finished_at": locality_finished,
        }), encoding="utf-8")
    promotion = state / "enrichment-localities-promotion.json"
    promotion.write_text(json.dumps({
        "outcome": "no_change", "finished_at": locality_finished,
        "candidate": {"sha256": "a" * 64},
    }), encoding="utf-8")
    shadow = state / "locality-shadow.json"
    shadow.write_text(json.dumps({
        "candidate": {"sha256": "a" * 64, "summary": {"records": 4815}},
        "coverage": {"missing": 0, "extra": 0},
    }), encoding="utf-8")
    timetable = state / "timetable-promotion.json"
    timetable.write_text(json.dumps({
        "last_accepted": {"accepted_at": "2026-08-06T04:12:00+00:00"},
    }), encoding="utf-8")
    marker = tmp_path / "locality-refresh-enabled"
    marker.write_text("enabled=now\n", encoding="utf-8")
    monkeypatch.setattr(aggregate_health, "STATE", state)
    monkeypatch.setattr(aggregate_health, "LOCALITY_PROMOTION_STATE", promotion)
    monkeypatch.setattr(aggregate_health, "LOCALITY_SHADOW_REPORT", shadow)
    monkeypatch.setattr(aggregate_health, "TIMETABLE_PROMOTION_STATE", timetable)
    monkeypatch.setattr(aggregate_health, "LOCALITY_REFRESH_MARKER", marker)
    monkeypatch.setattr(
        aggregate_health.subprocess, "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0))

    result, issues = aggregate_health.locality_automation_check()
    assert result["status"] == "healthy"
    assert result["current_for_latest_timetable"] is True
    assert issues == []

    timetable.write_text(json.dumps({
        "last_accepted": {"accepted_at": "2026-08-13T04:12:00+00:00"},
    }), encoding="utf-8")
    result, issues = aggregate_health.locality_automation_check()
    assert result["status"] == "failed"
    assert result["current_for_latest_timetable"] is False
    assert issues == ["job:locality-automation"]


def test_in_progress_fleet_automation_stays_pending_and_dead_running_job_fails(
        tmp_path, monkeypatch):
    state = tmp_path / "monitoring"
    jobs = state / "jobs"
    jobs.mkdir(parents=True)
    marker = tmp_path / "fleet-refresh-enabled"
    marker.write_text("enabled=now\n", encoding="utf-8")
    now = datetime.now(timezone.utc)
    boot = now - timedelta(hours=2)
    old_ok = (now - timedelta(days=2)).isoformat()
    pre_boot = (boot - timedelta(minutes=5)).isoformat()
    post_boot = (now - timedelta(minutes=2)).isoformat()

    promotion = state / "enrichment-fleet-promotion.json"
    promotion.write_text(json.dumps({
        "outcome": "accepted", "finished_at": old_ok,
        "candidate": {"sha256": "a" * 64},
    }), encoding="utf-8")
    shadow = state / "fleet-shadow.json"
    shadow.write_text(json.dumps({
        "candidate": {"sha256": "b" * 64, "summary": {"records": 2746}},
        "live": {"sha256": "a" * 64, "summary": {"records": 2605}},
        "difference": {"added": 1, "removed": 0, "changed": 0},
    }), encoding="utf-8")

    monkeypatch.setattr(aggregate_health, "STATE", state)
    monkeypatch.setattr(aggregate_health, "FLEET_REFRESH_MARKER", marker)
    monkeypatch.setattr(aggregate_health, "FLEET_PROMOTION_STATE", promotion)
    monkeypatch.setattr(aggregate_health, "FLEET_SHADOW_REPORT", shadow)
    monkeypatch.setattr(aggregate_health, "boot_started_at", lambda: boot)

    unit_states = {
        "bbb-fleet-refresh.service": "LoadState=loaded\nActiveState=activating\n",
        "bbb-fleet-stage.service": "LoadState=loaded\nActiveState=activating\n",
        "bbb-enrichment-promote@fleet.service": "LoadState=loaded\nActiveState=activating\n",
    }

    def fake_run(cmd, *args, **kwargs):
        if cmd[:2] == ["systemctl", "show"]:
            return SimpleNamespace(
                returncode=0, stdout=unit_states.get(cmd[2], "LoadState=not-found\n"))
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(aggregate_health.subprocess, "run", fake_run)

    # First-ever run with fleet-refresh running and downstream jobs missing.
    (jobs / "fleet-refresh.json").write_text(json.dumps({
        "last_result": "running", "last_started_at": post_boot,
    }), encoding="utf-8")
    result, issues = aggregate_health.fleet_automation_check()
    assert result["status"] == "pending"
    assert result["phase"] == "refresh"
    assert "running" in result["summary"]
    assert issues == []

    # Active fleet-stage running with mismatched candidate hash stays pending.
    (jobs / "fleet-refresh.json").write_text(json.dumps({
        "last_result": "success", "last_success_at": post_boot,
        "last_finished_at": post_boot,
    }), encoding="utf-8")
    (jobs / "fleet-stage.json").write_text(json.dumps({
        "last_result": "running", "last_started_at": post_boot,
        "last_success_at": old_ok,
    }), encoding="utf-8")
    (jobs / "enrichment-promote-fleet.json").write_text(json.dumps({
        "last_result": "success", "last_success_at": old_ok,
        "last_finished_at": old_ok,
    }), encoding="utf-8")
    result, issues = aggregate_health.fleet_automation_check()
    assert result["status"] == "pending"
    assert result["phase"] == "stage"
    assert issues == []

    # Active enrichment-promote-fleet running stays pending.
    (jobs / "fleet-stage.json").write_text(json.dumps({
        "last_result": "success", "last_success_at": post_boot,
        "last_finished_at": post_boot,
    }), encoding="utf-8")
    (jobs / "enrichment-promote-fleet.json").write_text(json.dumps({
        "last_result": "running", "last_started_at": post_boot,
        "last_success_at": old_ok,
    }), encoding="utf-8")
    result, issues = aggregate_health.fleet_automation_check()
    assert result["status"] == "pending"
    assert result["phase"] == "promotion"
    assert issues == []

    # Dead systemd unit while recorded as running must fail.
    unit_states["bbb-enrichment-promote@fleet.service"] = (
        "LoadState=loaded\nActiveState=inactive\n")
    result, issues = aggregate_health.fleet_automation_check()
    assert result["status"] == "failed"
    assert issues == ["job:fleet-automation"]

    # Pre-boot running job must still fail even if systemd reports activating.
    unit_states["bbb-enrichment-promote@fleet.service"] = (
        "LoadState=loaded\nActiveState=activating\n")
    (jobs / "enrichment-promote-fleet.json").write_text(json.dumps({
        "last_result": "running", "last_started_at": pre_boot,
        "last_success_at": old_ok,
    }), encoding="utf-8")
    result, issues = aggregate_health.fleet_automation_check()
    assert result["status"] == "failed"
    assert issues == ["job:fleet-automation"]


def test_in_progress_locality_automation_stays_pending_and_dead_running_job_fails(
        tmp_path, monkeypatch):
    state = tmp_path / "monitoring"
    jobs = state / "jobs"
    jobs.mkdir(parents=True)
    marker = tmp_path / "locality-refresh-enabled"
    marker.write_text("enabled=now\n", encoding="utf-8")
    now = datetime.now(timezone.utc)
    boot = now - timedelta(hours=2)
    old_ok = (now - timedelta(days=2)).isoformat()
    pre_boot = (boot - timedelta(minutes=5)).isoformat()
    post_boot = (now - timedelta(minutes=2)).isoformat()

    promotion = state / "enrichment-localities-promotion.json"
    promotion.write_text(json.dumps({
        "outcome": "accepted", "finished_at": old_ok,
        "candidate": {"sha256": "a" * 64},
    }), encoding="utf-8")
    shadow = state / "locality-shadow.json"
    shadow.write_text(json.dumps({
        "candidate": {"sha256": "b" * 64, "summary": {"records": 4815}},
        "coverage": {"missing": 0, "extra": 0},
    }), encoding="utf-8")
    timetable = state / "timetable-promotion.json"
    timetable.write_text(json.dumps({
        "last_accepted": {"accepted_at": (now - timedelta(minutes=3)).isoformat()},
    }), encoding="utf-8")

    monkeypatch.setattr(aggregate_health, "STATE", state)
    monkeypatch.setattr(aggregate_health, "LOCALITY_REFRESH_MARKER", marker)
    monkeypatch.setattr(aggregate_health, "LOCALITY_PROMOTION_STATE", promotion)
    monkeypatch.setattr(aggregate_health, "LOCALITY_SHADOW_REPORT", shadow)
    monkeypatch.setattr(aggregate_health, "TIMETABLE_PROMOTION_STATE", timetable)
    monkeypatch.setattr(aggregate_health, "boot_started_at", lambda: boot)

    unit_states = {
        "bbb-locality-refresh.service": "LoadState=loaded\nActiveState=activating\n",
        "bbb-locality-stage.service": "LoadState=loaded\nActiveState=activating\n",
        "bbb-enrichment-promote@localities.service": (
            "LoadState=loaded\nActiveState=activating\n"),
    }

    def fake_run(cmd, *args, **kwargs):
        if cmd[:2] == ["systemctl", "show"]:
            return SimpleNamespace(
                returncode=0, stdout=unit_states.get(cmd[2], "LoadState=not-found\n"))
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(aggregate_health.subprocess, "run", fake_run)

    # First run with locality-refresh running and downstream jobs missing.
    (jobs / "locality-refresh.json").write_text(json.dumps({
        "last_result": "running", "last_started_at": post_boot,
    }), encoding="utf-8")
    result, issues = aggregate_health.locality_automation_check()
    assert result["status"] == "pending"
    assert result["phase"] == "refresh"
    assert "running" in result["summary"]
    assert issues == []

    # Active locality-stage running stays pending despite newer timetable and hash diff.
    (jobs / "locality-refresh.json").write_text(json.dumps({
        "last_result": "success", "last_success_at": post_boot,
        "last_finished_at": post_boot,
    }), encoding="utf-8")
    (jobs / "locality-stage.json").write_text(json.dumps({
        "last_result": "running", "last_started_at": post_boot,
        "last_success_at": old_ok,
    }), encoding="utf-8")
    (jobs / "enrichment-promote-localities.json").write_text(json.dumps({
        "last_result": "success", "last_success_at": old_ok,
        "last_finished_at": old_ok,
    }), encoding="utf-8")
    result, issues = aggregate_health.locality_automation_check()
    assert result["status"] == "pending"
    assert result["phase"] == "stage"
    assert issues == []

    # Active enrichment-promote-localities running stays pending.
    (jobs / "locality-stage.json").write_text(json.dumps({
        "last_result": "success", "last_success_at": post_boot,
        "last_finished_at": post_boot,
    }), encoding="utf-8")
    (jobs / "enrichment-promote-localities.json").write_text(json.dumps({
        "last_result": "running", "last_started_at": post_boot,
        "last_success_at": old_ok,
    }), encoding="utf-8")
    result, issues = aggregate_health.locality_automation_check()
    assert result["status"] == "pending"
    assert result["phase"] == "promotion"
    assert issues == []

    # Dead systemd unit while recorded as running must fail.
    unit_states["bbb-enrichment-promote@localities.service"] = (
        "LoadState=loaded\nActiveState=failed\n")
    result, issues = aggregate_health.locality_automation_check()
    assert result["status"] == "failed"
    assert issues == ["job:locality-automation"]

    # Pre-boot running job must fail even without systemd loaded state.
    unit_states["bbb-enrichment-promote@localities.service"] = "LoadState=not-found\n"
    (jobs / "enrichment-promote-localities.json").write_text(json.dumps({
        "last_result": "running", "last_started_at": pre_boot,
        "last_success_at": old_ok,
    }), encoding="utf-8")
    result, issues = aggregate_health.locality_automation_check()
    assert result["status"] == "failed"
    assert issues == ["job:locality-automation"]


def test_job_is_actively_running_fallback_age_and_missing_detail(
        tmp_path, monkeypatch):
    now = datetime.now(timezone.utc)
    boot = now - timedelta(hours=3)
    monkeypatch.setattr(aggregate_health, "boot_started_at", lambda: boot)
    monkeypatch.setattr(aggregate_health, "utcnow", lambda: now)

    # Without a loaded systemd unit, recent starts stay active and >1h starts fail.
    monkeypatch.setattr(
        aggregate_health.subprocess, "run",
        lambda *a, **k: SimpleNamespace(
            returncode=0, stdout="LoadState=not-found\nActiveState=inactive\n"))
    assert aggregate_health._job_is_actively_running(
        {"result": "running", "last_started_at": (now - timedelta(minutes=10)).isoformat()},
        "bbb-fleet-refresh.service") is True
    assert aggregate_health._job_is_actively_running(
        {"result": "running", "last_started_at": (now - timedelta(hours=2)).isoformat()},
        "bbb-fleet-refresh.service") is False
    assert aggregate_health._job_is_actively_running(
        {"result": "running"}, "bbb-fleet-refresh.service") is True

    # OSError from systemctl uses the same recent-start fallback.
    def raises(*a, **k):
        raise FileNotFoundError("no systemctl")

    monkeypatch.setattr(aggregate_health.subprocess, "run", raises)
    assert aggregate_health._job_is_actively_running(
        {"result": "running", "last_started_at": (now - timedelta(minutes=10)).isoformat()},
        "bbb-fleet-refresh.service") is True
    assert aggregate_health._job_is_actively_running(
        {"result": "running", "last_started_at": (now - timedelta(hours=2)).isoformat()},
        "bbb-fleet-refresh.service") is False


def test_social_curation_health_reads_enabled_job_and_ledger(
        tmp_path, monkeypatch):
    state = tmp_path / "monitoring"
    jobs = state / "jobs"
    jobs.mkdir(parents=True)
    now = datetime.now(timezone.utc).isoformat()
    (jobs / "social-curation.json").write_text(json.dumps({
        "last_result": "success",
        "last_success_at": now,
    }), encoding="utf-8")
    database = tmp_path / "social.db"
    connection = sqlite3.connect(database)
    connection.execute(
        "CREATE TABLE deliveries (status TEXT, updated_at TEXT)")
    connection.executemany(
        "INSERT INTO deliveries VALUES (?, ?)",
        (("delivered", now), ("rendered", now)),
    )
    connection.commit()
    connection.close()
    config = tmp_path / "social.env"
    token = tmp_path / "social-slack.token"
    marker = tmp_path / "social-live-enabled"
    for path in (config, token, marker):
        path.write_text("present\n", encoding="utf-8")

    monkeypatch.setattr(aggregate_health, "STATE", state)
    monkeypatch.setattr(aggregate_health, "SOCIAL_DB", database)
    monkeypatch.setattr(aggregate_health, "SOCIAL_CONFIG", config)
    monkeypatch.setattr(aggregate_health, "SOCIAL_TOKEN", token)
    monkeypatch.setattr(aggregate_health, "SOCIAL_LIVE_MARKER", marker)
    monkeypatch.setattr(
        aggregate_health.subprocess, "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0))

    result, issues = aggregate_health.social_curation_check()

    assert issues == []
    assert result["status"] == "enabled"
    assert result["mode"] == "live"
    assert result["deliveries"]["by_status"] == {
        "delivered": 1, "rendered": 1}


def test_incident_notifies_once_and_recovery_notifies_once(tmp_path, monkeypatch):
    state = tmp_path / "monitoring"
    state.mkdir()
    (state / "resource-samples.csv").write_text("sample\n", encoding="utf-8")
    published = tmp_path / "audit_data.json"
    published.write_text("{}\n", encoding="utf-8")
    messages = []
    unhealthy = {"value": True}

    monkeypatch.setattr(aggregate_health, "STATE", state)
    monkeypatch.setattr(aggregate_health, "PUBLISHED", published)
    monkeypatch.setattr(
        aggregate_health, "service_checks",
        lambda: ({"bbb-site.service": "failed"}, ["service:bbb-site.service"])
        if unhealthy["value"] else ({"bbb-site.service": "active"}, []))
    monkeypatch.setattr(aggregate_health, "job_checks", lambda: ({}, []))
    monkeypatch.setattr(
        aggregate_health, "timetable_delivery_check", lambda: ({"status": "disabled"}, []))
    monkeypatch.setattr(
        aggregate_health, "timetable_promotion_check", lambda: ({"status": "disabled"}, []))
    monkeypatch.setattr(
        aggregate_health, "editorial_refresh_check", lambda: ({"status": "disabled"}, []))
    monkeypatch.setattr(
        aggregate_health, "social_curation_check",
        lambda: ({"status": "not_configured", "mode": "shadow"}, []))
    monkeypatch.setattr(aggregate_health, "http_ok", lambda _url: True)
    def notify(message, **kwargs):
        messages.append(message)
        return True

    monkeypatch.setattr(aggregate_health, "notify", notify)
    monkeypatch.setattr(
        aggregate_health.subprocess, "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0))
    monkeypatch.setattr(
        aggregate_health.shutil, "disk_usage",
        lambda _path: SimpleNamespace(total=100, used=10, free=90))

    now = datetime.now(timezone.utc).isoformat()

    def sqlite_value(_path, query):
        if "poller_status" in query:
            return now
        if "service_date" in query:
            return "20260716"
        return now

    monkeypatch.setattr(aggregate_health, "sqlite_value", sqlite_value)

    assert aggregate_health.main() == 1
    assert len(messages) == 1
    assert "needs attention" in messages[0]
    assert "the website" in messages[0]
    assert aggregate_health.main() == 1
    assert len(messages) == 1

    unhealthy["value"] = False
    assert aggregate_health.main() == 0
    assert len(messages) == 2
    assert "recovered" in messages[1]
    assert aggregate_health.main() == 0
    assert len(messages) == 2


    # A loss of usable positions is a warning, even while downloads succeed.
    # Alert once and leave the evidence in the digest after service resumes.
    samples = [(1, 48, 331)] * 6 + [(1, 4, 375)] * 8
    def gaps():
        end = datetime.fromisoformat(now)
        rows = [((end - timedelta(seconds=30 * (len(samples) - i))).isoformat(), *row)
                for i, row in enumerate(samples)]
        return aggregate_health.feed_gaps(rows, end)

    monkeypatch.setattr(aggregate_health, "recent_feed_gaps", gaps)
    assert aggregate_health.main() == 0
    assert aggregate_health.main() == 0
    assert len(messages) == 3
    assert "from 48 to 4" in messages[-1]
    assert not asks_for_action(messages[-1])
    samples.append((1, 47, 332))
    assert aggregate_health.main() == 0
    snapshot = json.loads((state / "health.json").read_text(encoding="utf-8"))
    assert "feed:positions" not in snapshot["issues"]
    assert any("48 down to 4" in line for line in snapshot["notes"])
    assert len(messages) == 3


def test_timetable_delivery_health_accepts_recent_skip_and_warns_on_token(tmp_path, monkeypatch):
    monitoring = tmp_path / "monitoring"
    jobs = monitoring / "jobs"
    jobs.mkdir(parents=True)
    now = datetime.now(timezone.utc)
    (jobs / "timetable-shadow.json").write_text(json.dumps({
        "last_result": "skipped",
        "last_skipped_at": now.isoformat(),
    }), encoding="utf-8")
    delivery_state = tmp_path / "delivery-state.json"
    delivery_state.write_text(json.dumps({
        "token_expires_utc": (now + timedelta(days=10)).isoformat(),
        "last_shadow_attempt": {"outcome": "success"},
    }), encoding="utf-8")
    monkeypatch.setattr(aggregate_health, "STATE", monitoring)
    monkeypatch.setattr(aggregate_health, "TIMETABLE_DELIVERY_STATE", delivery_state)
    monkeypatch.setattr(aggregate_health, "TIMETABLE_DELIVERY_ENV", tmp_path / "absent.env")
    monkeypatch.setattr(
        aggregate_health.subprocess, "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0))

    check, issues = aggregate_health.timetable_delivery_check()
    assert check["job"]["result"] == "skipped"
    assert "job:timetable-shadow" not in issues
    assert "credential:timetable-token-renewal-due" in issues
    assert "credential:timetable-token-expiry" not in issues
    assert check["token"]["source"] == "delivery_state"
    assert aggregate_health.health_status(issues) == "warning"


def _delivery_fixture(tmp_path, monkeypatch, state_days):
    monitoring = tmp_path / "monitoring"
    jobs = monitoring / "jobs"
    jobs.mkdir(parents=True)
    now = datetime.now(timezone.utc)
    (jobs / "timetable-shadow.json").write_text(json.dumps({
        "last_result": "skipped",
        "last_skipped_at": now.isoformat(),
    }), encoding="utf-8")
    delivery_state = tmp_path / "delivery-state.json"
    delivery_state.write_text(json.dumps({
        "token_expires_utc": (now + timedelta(days=state_days)).isoformat(),
        "last_shadow_attempt": {"outcome": "success"},
    }), encoding="utf-8")
    monkeypatch.setattr(aggregate_health, "STATE", monitoring)
    monkeypatch.setattr(aggregate_health, "TIMETABLE_DELIVERY_STATE", delivery_state)
    monkeypatch.setattr(
        aggregate_health.subprocess, "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0))
    return now


def test_renewed_token_clears_warning_before_the_next_daily_check(tmp_path, monkeypatch):
    now = _delivery_fixture(tmp_path, monkeypatch, state_days=10)
    installed = tmp_path / "timetable-delivery.env"
    renewed = (now + timedelta(days=180)).date().isoformat()
    installed.write_text(f"BBB_GITHUB_TOKEN_EXPIRES_UTC={renewed}T00:00:00Z\n",
                         encoding="utf-8")
    monkeypatch.setattr(aggregate_health, "TIMETABLE_DELIVERY_ENV", installed)

    check, issues = aggregate_health.timetable_delivery_check()
    assert check["token"]["source"] == "installed"
    assert check["token"]["days_remaining"] > 170
    assert not [issue for issue in issues if issue.startswith("credential:")]


def test_token_close_to_expiry_or_missing_is_an_error(tmp_path, monkeypatch):
    _delivery_fixture(tmp_path, monkeypatch, state_days=3)
    monkeypatch.setattr(aggregate_health, "TIMETABLE_DELIVERY_ENV", tmp_path / "absent.env")
    _, issues = aggregate_health.timetable_delivery_check()
    assert "credential:timetable-token-expiry" in issues
    assert aggregate_health.health_status(issues) == "error"

    broken = tmp_path / "broken.env"
    broken.write_text("BBB_GITHUB_TOKEN_EXPIRES_UTC=not-a-date\n", encoding="utf-8")
    monkeypatch.setattr(aggregate_health, "TIMETABLE_DELIVERY_ENV", broken)
    _, issues = aggregate_health.timetable_delivery_check()
    assert "credential:timetable-token-expiry" in issues


def test_only_warnings_do_not_fail_the_health_unit():
    status = aggregate_health.health_status
    assert status([]) == "ok"
    assert status(["credential:timetable-token-renewal-due"]) == "warning"
    assert status(["timetable:provisional-holiday-due",
                   "credential:timetable-token-renewal-due"]) == "warning"
    assert status(["credential:timetable-token-renewal-due", "endpoint:site"]) == "error"
    assert "renew" in aggregate_health.plain_issue_area(
        "credential:timetable-token-renewal-due")


def test_timetable_promotion_health_keeps_rejection_visible(tmp_path, monkeypatch):
    monitoring = tmp_path / "monitoring"
    jobs = monitoring / "jobs"
    jobs.mkdir(parents=True)
    marker = SimpleNamespace(
        exists=lambda: True,
        is_symlink=lambda: False,
        is_file=lambda: True,
        lstat=lambda: SimpleNamespace(st_uid=0, st_mode=stat.S_IFREG | 0o644),
    )
    now = datetime.now(timezone.utc)
    (jobs / "timetable-promote.json").write_text(json.dumps({
        "last_result": "success",
        "last_success_at": now.isoformat(),
    }), encoding="utf-8")
    detail = monitoring / "timetable-promotion.json"
    detail.write_text(json.dumps({
        "outcome": "accepted",
        "finished_at": now.isoformat(),
        "run_id": "123",
    }), encoding="utf-8")
    monkeypatch.setattr(aggregate_health, "STATE", monitoring)
    monkeypatch.setattr(aggregate_health, "TIMETABLE_PROMOTION_MARKER", marker)
    monkeypatch.setattr(aggregate_health, "TIMETABLE_PROMOTION_STATE", detail)

    check, issues = aggregate_health.timetable_promotion_check()
    assert check["last_attempt"]["outcome"] == "accepted"
    assert issues == []

    detail.write_text(json.dumps({
        "outcome": "rolled_back",
        "finished_at": now.isoformat(),
        "failure_code": "consumer_unhealthy",
    }), encoding="utf-8")
    check, issues = aggregate_health.timetable_promotion_check()
    assert check["last_attempt"]["outcome"] == "rolled_back"
    assert issues == ["job:timetable-promote"]


def test_timetable_messages_explain_success_and_safe_rollback():
    success = aggregate_health.timetable_success_message({
        "outcome": "accepted",
        "finished_at": "2026-07-29T04:12:00+00:00",
        "run_id": "29913612013",
        "database_sha256": "a" * 64,
        "duration_seconds": 126.7,
        "tnds_status": "not_needed",
        "validation": {
            "latest_service": "20270530",
            "routes": 251,
            "trips": 54466,
            "stops": 6437,
            "stop_times": 1964503,
            "route_shapes": 413,
            "stop_routes": 12000,
            "superseded_route_editions": 146,
        },
    })
    assert "54,466 trips" in success
    assert "1,964,503 stop times" in success
    assert "stop search" in success
    assert "146 overlapping route editions" in success
    assert "run 29913612013" in success

    failure = aggregate_health.timetable_failure_message("promotion", {
        "outcome": "rolled_back",
        "finished_at": "2026-07-29T04:12:00+00:00",
        "run_id": "29913612013",
        "failure_code": "consumer_unhealthy",
        "error": "site rejected the promoted timetable",
        "recovery_healthy": True,
    })
    assert "rolled back" in failure
    assert "previous timetable was restored" in failure
    assert "blocked from replay" in failure
    assert "site rejected" not in failure

    collapse = aggregate_health.timetable_failure_message("shadow", {
        "outcome": "failure",
        "failure_code": "candidate_operator_collapse",
        "context": {
            "operator": "SSWL", "current": 17051, "candidate": 8564,
        },
    })
    assert "rejected safely" in collapse
    assert "about half the usual services" in collapse
    assert "still running" in collapse
    assert "Nothing now" in collapse
    assert "SSWL" not in collapse
    assert "candidate_operator_collapse" not in collapse

    daily_collapse = aggregate_health.timetable_failure_message("shadow", {
        "outcome": "failure",
        "failure_code": "candidate_service_collapse",
        "context": {
            "date": "2026-09-07", "current": 270526,
            "candidate": 225456,
        },
    })
    assert "rejected safely" in daily_collapse
    assert "Monday 7 September 2026" in daily_collapse
    assert "83% of the current timetable" in daily_collapse
    assert "still running" in daily_collapse
    assert "Nothing now" in daily_collapse
    assert "candidate_service_collapse" not in daily_collapse
    assert "270526" not in daily_collapse

    named = aggregate_health.timetable_failure_message("shadow", {
        "outcome": "failure",
        "failure_code": "candidate_service_collapse",
        "context": {
            "kind": "near_term_day", "metric": "trips", "date": "2026-12-01",
            "current": 7304, "candidate": 5942, "minimum": 6209,
            "operators": [
                {"operator": "FBRI", "current": 6044, "candidate": 5405},
                {"operator": "SSWL", "current": 351, "candidate": 0},
            ],
        },
    })
    assert "Tuesday 1 December 2026" in named
    assert "5,942 journeys instead of 7,304 (81% of the current timetable)" in named
    assert "Biggest drops: FBRI 6,044 to 5,405, SSWL 351 to 0." in named
    assert "source data is probably wrong" in named

    unreadable = aggregate_health.timetable_failure_message("shadow", {
        "outcome": "failure",
        "failure_code": "candidate_service_collapse",
        "context": {"date": "not a date", "operators": "junk"},
    })
    assert "One day in the proposed timetable" in unreadable


def test_general_health_alerts_translate_internal_issue_keys():
    incident = aggregate_health.general_incident_message([
        "job:collector-anomaly", "service:bbb-site.service",
    ])
    recovery = aggregate_health.general_recovery_message([
        "job:collector-anomaly",
    ])

    assert "overnight odd-reading check" in incident
    assert "the website" in incident
    assert "job:" not in incident
    assert "recovered" in recovery
    assert "job:" not in recovery


def test_every_emitted_issue_key_maps_to_a_specific_plain_area():
    emitted_keys = (
        *(f"service:{unit}" for unit in aggregate_health.SERVICES),
        *(f"job:{name}" for name in aggregate_health.JOB_MAX_AGE_HOURS),
        "job:timetable-automation",
        "job:editorial-refresh",
        "job:editorial-fetch",
        "job:editorial-promote",
        "job:fleet-automation",
        "job:locality-automation",
        "job:blurb-generation",
        "job:social-curation",
        "credential:timetable-token-renewal-due",
        "credential:timetable-token-expiry",
        "credential:social-curation",
        "timetable:provisional-holiday-due",
        "timetable:operator-missing",
        "timetable:allowance-still-needed",
        "bot:writer-failing",
        "feed:siri-vm",
        "publish:audit-data",
        "endpoint:site",
        "endpoint:bot",
        "disk:root",
        "disk:backup-unmounted",
        "metrics:resource-samples",
    )
    for key in emitted_keys:
        area = aggregate_health.plain_issue_area(key)
        assert area != "an automatic safety check", key
        assert ":" not in area, key

    assert aggregate_health.plain_issue_area("feed:siri-vm") == "fresh live bus information"
    assert aggregate_health.plain_issue_area("disk:root") == "Pi storage space"
    assert aggregate_health.plain_issue_area("disk:backup-unmounted") == "the backup drive mount"
    assert aggregate_health.plain_issue_area("metrics:resource-samples") == "Pi resource monitoring"
    assert aggregate_health.plain_issue_area("credential:social-curation") == (
        "the Instagram-card Slack credential")


def test_timetable_recovery_notifies_plainly_only_once(tmp_path, monkeypatch):
    state = tmp_path / "monitoring"
    state.mkdir()
    (state / "resource-samples.csv").write_text("sample\n", encoding="utf-8")
    published = tmp_path / "audit_data.json"
    published.write_text("{}\n", encoding="utf-8")
    (state / "incidents.json").write_text(json.dumps({
        "active": ["job:timetable-automation"],
        "timetable_recovery_pending": True,
    }), encoding="utf-8")
    messages = []
    now = datetime.now(timezone.utc).isoformat()
    attempt = {
        "outcome": "accepted",
        "finished_at": now,
        "run_id": "123",
        "validation": {},
    }

    monkeypatch.setattr(aggregate_health, "STATE", state)
    monkeypatch.setattr(aggregate_health, "PUBLISHED", published)
    monkeypatch.setattr(
        aggregate_health, "service_checks", lambda: ({}, []))
    monkeypatch.setattr(aggregate_health, "job_checks", lambda: ({}, []))
    monkeypatch.setattr(
        aggregate_health, "timetable_delivery_check",
        lambda: ({"status": "enabled", "last_attempt": {}}, []))
    monkeypatch.setattr(
        aggregate_health, "timetable_promotion_check",
        lambda: ({"status": "enabled", "last_attempt": attempt}, []))
    monkeypatch.setattr(
        aggregate_health, "editorial_refresh_check",
        lambda: ({"status": "disabled"}, []))
    monkeypatch.setattr(
        aggregate_health, "social_curation_check",
        lambda: ({"status": "not_configured", "mode": "shadow"}, []))
    monkeypatch.setattr(aggregate_health, "http_ok", lambda _url: True)

    def notify(message, **kwargs):
        messages.append(message)
        return True

    monkeypatch.setattr(aggregate_health, "notify", notify)
    monkeypatch.setattr(
        aggregate_health, "timetable_automation_check",
        lambda: ({
            "status": "healthy",
            "phase": "complete",
            "delivery": {"status": "enabled"},
            "promotion": {"status": "enabled"},
            "last_attempt": attempt,
            "last_accepted": {
                "run_id": "123",
                "accepted_at": now,
            },
        }, []))
    monkeypatch.setattr(
        aggregate_health.subprocess, "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0))
    monkeypatch.setattr(
        aggregate_health.shutil, "disk_usage",
        lambda _path: SimpleNamespace(total=100, used=10, free=90))

    def sqlite_value(_path, query):
        if "poller_status" in query:
            return now
        if "service_date" in query:
            return "20260716"
        return now

    monkeypatch.setattr(aggregate_health, "sqlite_value", sqlite_value)

    assert aggregate_health.main() == 0
    assert len(messages) == 1
    assert "Timetable update recovered" in messages[0]
    assert "run_id" not in messages[0]
    incident = json.loads(
        (state / "incidents.json").read_text(encoding="utf-8"))
    assert incident["timetable_recovery_pending"] is False
    assert aggregate_health.main() == 0
    assert len(messages) == 1


def test_failed_shadow_never_inherits_old_promotion_success(monkeypatch):
    shadow = {
        "status": "enabled",
        "job": {"result": "failure", "failure_code": "lock_timeout",
                "age_hours": 0.1,
                "last_failure_at": "2026-07-29T05:00:00+00:00"},
        "last_attempt": {
            "outcome": "success",
            "run_id": "29944744744",
            "database_sha256": "a" * 64,
        },
    }
    old_promotion = {
        "status": "enabled",
        "job": {"result": "success", "age_hours": 400},
        "last_attempt": {
            "outcome": "accepted",
            "run_id": "29944744744",
            "database_sha256": "a" * 64,
        },
        "last_accepted": {"run_id": "29944744744"},
    }
    monkeypatch.setattr(
        aggregate_health, "timetable_delivery_check", lambda: (shadow, []))
    monkeypatch.setattr(
        aggregate_health, "timetable_promotion_check",
        lambda: (old_promotion, []))

    check, issues = aggregate_health.timetable_automation_check()

    assert check["status"] == "failed"
    assert check["phase"] == "shadow"
    assert check["promotion_expected"] is False
    assert check["last_attempt"]["run_id"] == "29944744744"
    assert check["last_attempt"]["failure_code"] == "lock_timeout"
    assert check["last_attempt"]["outcome"] == "failure"
    assert "promotion not attempted" in check["summary"]
    assert issues == ["job:timetable-automation"]


def test_running_shadow_is_pending_not_a_repeat_of_the_old_attempt(monkeypatch):
    shadow = {
        "status": "enabled",
        "job": {"result": "running", "age_hours": 168},
        "last_attempt": {
            "outcome": "failure",
            "run_id": "old-run",
            "failure_code": "candidate_operator_collapse",
        },
        "token": {"days_remaining": 90},
    }
    promotion = {
        "status": "enabled",
        "last_attempt": {"outcome": "accepted", "run_id": "older-run"},
    }
    monkeypatch.setattr(
        aggregate_health, "timetable_delivery_check", lambda: (shadow, []))
    monkeypatch.setattr(
        aggregate_health, "timetable_promotion_check", lambda: (promotion, []))

    check, issues = aggregate_health.timetable_automation_check()

    assert check["status"] == "pending"
    assert check["phase"] == "shadow"
    assert "running" in check["summary"]
    assert issues == []


def test_mismatched_wrapper_and_detail_report_the_new_failure(monkeypatch):
    shadow = {
        "status": "enabled",
        "job": {"result": "success", "age_hours": 2},
        "last_attempt": {
            "outcome": "success",
            "run_id": "30421182234",
            "database_sha256": "b" * 64,
            "finished_at": "2026-07-29T05:00:00+00:00",
        },
    }
    promotion = {
        "status": "enabled",
        "job": {"result": "failure", "failure_code": "lock_timeout",
                "last_ok_at": "2026-07-29T05:01:00+00:00",
                "last_failure_at": "2026-07-29T05:01:00+00:00"},
        "last_attempt": {
            "outcome": "accepted",
            "run_id": "29944744744",
            "database_sha256": "a" * 64,
        },
    }
    monkeypatch.setattr(aggregate_health, "age_seconds", lambda _value: 7200)
    monkeypatch.setattr(
        aggregate_health, "timetable_delivery_check", lambda: (shadow, []))
    monkeypatch.setattr(
        aggregate_health, "timetable_promotion_check", lambda: (promotion, []))

    check, issues = aggregate_health.timetable_automation_check()

    assert check["status"] == "failed"
    assert check["last_attempt"]["run_id"] == "30421182234"
    assert check["last_attempt"]["failure_code"] == "lock_timeout"
    assert check["last_attempt"]["outcome"] == "failure"
    assert issues == ["job:timetable-automation"]


def test_unsafe_promotion_marker_is_visible_even_during_delivery_cooldown(
        monkeypatch):
    monkeypatch.setattr(
        aggregate_health, "timetable_delivery_check",
        lambda: ({
            "status": "enabled",
            "job": {"result": "skipped", "age_hours": 0.1},
        }, []))
    monkeypatch.setattr(
        aggregate_health, "timetable_promotion_check",
        lambda: ({
            "status": "enabled",
            "marker": {"status": "unsafe"},
        }, ["job:timetable-promote"]))

    check, issues = aggregate_health.timetable_automation_check()

    assert check["status"] == "failed"
    assert check["last_attempt"]["failure_code"] == "unsafe_promotion_marker"
    assert issues == ["job:timetable-automation"]


def test_attended_shadow_is_diagnostic_and_does_not_expect_promotion(monkeypatch):
    shadow = {
        "status": "enabled",
        "job": {"result": "success", "age_hours": 0.1},
        "last_attempt": {
            "outcome": "success",
            "mode": "attended",
            "run_id": "30421182234",
            "database_sha256": "b" * 64,
            "finished_at": "2026-07-29T05:00:00+00:00",
        },
    }
    stale_promotion = {
        "status": "enabled",
        "job": {
            "result": "failure",
            "failure_code": "command_failed",
            "last_failure_at": "2026-07-28T05:00:00+00:00",
        },
        "last_attempt": {
            "outcome": "rolled_back",
            "run_id": "29944744744",
            "database_sha256": "a" * 64,
        },
    }
    monkeypatch.setattr(
        aggregate_health, "timetable_delivery_check", lambda: (shadow, []))
    monkeypatch.setattr(
        aggregate_health, "timetable_promotion_check",
        lambda: (stale_promotion, ["job:timetable-promote"]))

    check, issues = aggregate_health.timetable_automation_check()

    assert check["status"] == "idle"
    assert check["phase"] == "attended_shadow"
    assert check["promotion_expected"] is False
    assert "production is unchanged" in check["summary"]
    assert issues == []


def test_blurb_generation_reports_pending_review_without_an_incident(
        tmp_path, monkeypatch):
    marker = tmp_path / "enabled"
    marker.write_text("enabled=now\n", encoding="utf-8")
    pending = tmp_path / "pending.json"
    pending.write_text(json.dumps({
        "status": "pending_review",
        "batch_id": "20260811T120000Z-abcdef12",
        "created_at": "2026-08-11T12:00:00+00:00",
        "additions": {
            "in_service": {"OPAA:101": "one"},
            "waiting": {"OPAA:101": "two"},
            "depot": {"OPAA:101": "three"},
        },
    }), encoding="utf-8")
    usage = tmp_path / "usage.json"
    month = datetime.now(timezone.utc).strftime("%Y-%m")
    usage.write_text(json.dumps({
        "schema": 1,
        "events": [{
            "month": month,
            "actual_input_tokens": 100,
            "actual_output_tokens": 20,
        }],
    }), encoding="utf-8")
    monkeypatch.setattr(aggregate_health, "BLURB_GENERATION_MARKER", marker)
    monkeypatch.setattr(aggregate_health, "BLURB_PENDING", pending)
    monkeypatch.setattr(aggregate_health, "BLURB_USAGE", usage)
    monkeypatch.setattr(
        aggregate_health, "_fleet_job",
        lambda name: {"result": "success", "age_hours": 1, "name": name})
    monkeypatch.setattr(
        aggregate_health.subprocess, "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0))

    status, issues = aggregate_health.blurb_generation_check()

    assert status["status"] == "pending_review"
    assert status["pending_review"] == {
        "batch_id": "20260811T120000Z-abcdef12",
        "buses": 1,
        "lines": 3,
        "created_at": "2026-08-11T12:00:00+00:00",
    }
    assert status["month_usage"] == {
        "requests": 1, "input_tokens": 100, "output_tokens": 20}
    assert issues == []


def test_a_batch_approved_by_its_checks_is_publishing_not_waiting_for_tom(
        tmp_path, monkeypatch):
    marker = tmp_path / "enabled"
    marker.write_text("enabled=now\n", encoding="utf-8")
    pending = tmp_path / "pending.json"
    pending.write_text(json.dumps({
        "status": "pending_review", "batch_id": "20261102T021500Z-abcdef12",
        "created_at": "2026-11-02T02:15:00+00:00",
        "additions": {"in_service": {"OPAA:101": "one"}, "waiting": {}, "depot": {}},
    }), encoding="utf-8")
    approval = tmp_path / "approval.json"
    monkeypatch.setattr(aggregate_health, "BLURB_GENERATION_MARKER", marker)
    monkeypatch.setattr(aggregate_health, "BLURB_PENDING", pending)
    monkeypatch.setattr(aggregate_health, "BLURB_APPROVAL", approval)
    monkeypatch.setattr(aggregate_health, "BLURB_USAGE", tmp_path / "usage.json")
    monkeypatch.setattr(aggregate_health, "_fleet_job",
                        lambda name: {"result": "success", "age_hours": 1, "name": name})
    monkeypatch.setattr(aggregate_health.subprocess, "run",
                        lambda *args, **kwargs: SimpleNamespace(returncode=0))

    approval.write_text(json.dumps({"batch_id": "20261102T021500Z-abcdef12",
                                    "approved_at": datetime.now(timezone.utc).isoformat()}))
    status, issues = aggregate_health.blurb_generation_check()
    assert status["status"] == "publishing" and issues == []

    # Still unpublished two days after approval: publishing is stuck.
    old = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()
    approval.write_text(json.dumps({"batch_id": "20261102T021500Z-abcdef12", "approved_at": old}))
    status, issues = aggregate_health.blurb_generation_check()
    assert status["failure_code"] == "publish_overdue"
    assert issues == ["job:blurb-generation"]


def test_timetable_notification_state_advances_only_after_successful_send(
        tmp_path, monkeypatch):
    state = tmp_path / "monitoring"
    state.mkdir()
    (state / "resource-samples.csv").write_text("sample\n", encoding="utf-8")
    published = tmp_path / "audit_data.json"
    published.write_text("{}\n", encoding="utf-8")
    now = datetime.now(timezone.utc).isoformat()
    attempt = {
        "outcome": "failure",
        "finished_at": now,
        "run_id": "30421182234",
        "database_sha256": "b" * 64,
        "failure_code": "lock_timeout",
        "context": {"phase": "promotion"},
    }
    automation = {
        "status": "failed",
        "phase": "promotion",
        "delivery": {"status": "enabled"},
        "promotion": {"status": "enabled"},
        "last_attempt": attempt,
    }
    sends = iter((False, True))
    messages = []

    monkeypatch.setattr(aggregate_health, "STATE", state)
    monkeypatch.setattr(aggregate_health, "PUBLISHED", published)
    monkeypatch.setattr(aggregate_health, "service_checks", lambda: ({}, []))
    monkeypatch.setattr(aggregate_health, "job_checks", lambda: ({}, []))
    monkeypatch.setattr(
        aggregate_health, "timetable_automation_check", lambda: (automation, [
            "job:timetable-automation"]))
    monkeypatch.setattr(
        aggregate_health, "editorial_refresh_check",
        lambda: ({"status": "disabled"}, []))
    monkeypatch.setattr(
        aggregate_health, "social_curation_check",
        lambda: ({"status": "not_configured", "mode": "shadow"}, []))
    monkeypatch.setattr(aggregate_health, "http_ok", lambda _url: True)

    def notify(message, **kwargs):
        messages.append(message)
        return next(sends)

    monkeypatch.setattr(aggregate_health, "notify", notify)
    monkeypatch.setattr(
        aggregate_health.subprocess, "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0))
    monkeypatch.setattr(
        aggregate_health.shutil, "disk_usage",
        lambda _path: SimpleNamespace(total=100, used=10, free=90))
    monkeypatch.setattr(
        aggregate_health, "sqlite_value",
        lambda _path, query: (now if "poller_status" in query else "20260716"))

    assert aggregate_health.main() == 1
    first = json.loads((state / "incidents.json").read_text(encoding="utf-8"))
    assert first["notified_timetable_failure_fingerprints"] == []
    assert first["pending_timetable_failure_fingerprint"]
    assert aggregate_health.main() == 1
    second = json.loads((state / "incidents.json").read_text(encoding="utf-8"))
    assert len(second["notified_timetable_failure_fingerprints"]) == 1
    assert second["pending_timetable_failure_fingerprint"] == ""
    assert aggregate_health.main() == 1
    assert len(messages) == 2

    # A fresh safe candidate can fail while the same incident remains open.
    # That belongs in the daily summary, not another immediate alarm.
    attempt["run_id"] = "31925628102"
    attempt["finished_at"] = datetime.now(timezone.utc).isoformat()
    attempt["failure_code"] = "candidate_service_collapse"
    assert aggregate_health.main() == 1
    assert len(messages) == 2
def test_provisional_holiday_deadline_surfaces_without_a_new_build(tmp_path, monkeypatch):
    jobs = tmp_path/'jobs'
    jobs.mkdir()
    marker = SimpleNamespace(
        exists=lambda: True, is_symlink=lambda: False, is_file=lambda: True,
        lstat=lambda: SimpleNamespace(st_uid=0, st_mode=stat.S_IFREG | 0o644))
    state = tmp_path/'timetable-promotion.json'
    state.write_text(json.dumps({'last_attempt':{'outcome':'accepted'},
        'last_accepted':{'provisional_coverage':[{'date':'2026-12-24','review_by':'2026-12-10'}]}}))
    (jobs/'timetable-promote.json').write_text(json.dumps({'last_result':'success'}))
    monkeypatch.setattr(aggregate_health,'STATE',tmp_path)
    monkeypatch.setattr(aggregate_health,'TIMETABLE_PROMOTION_STATE',state)
    monkeypatch.setattr(aggregate_health,'TIMETABLE_PROMOTION_MARKER',marker)
    monkeypatch.setattr(aggregate_health,'utcnow',lambda: datetime(2026,12,9,tzinfo=timezone.utc))
    result, issues = aggregate_health.timetable_promotion_check()
    assert result['provisional_coverage'][0]['date'] == '2026-12-24'
    assert 'timetable:provisional-holiday-due' not in issues
    monkeypatch.setattr(aggregate_health,'utcnow',lambda: datetime(2026,12,10,tzinfo=timezone.utc))
    assert 'timetable:provisional-holiday-due' in aggregate_health.timetable_promotion_check()[1]
    monkeypatch.setattr(aggregate_health,'timetable_delivery_check',lambda: ({'status':'disabled'},[]))
    assert 'timetable:provisional-holiday-due' in aggregate_health.timetable_automation_check()[1]
    assert aggregate_health.plain_issue_area('timetable:provisional-holiday-due') == (
        'holiday timetables still incomplete at the review deadline')
    monkeypatch.setattr(aggregate_health, 'utcnow', lambda: datetime(2026, 12, 11, tzinfo=timezone.utc))
    assert 'timetable:provisional-holiday-due' in aggregate_health.timetable_promotion_check()[1]


def _timetable_health_harness(tmp_path, monkeypatch, automation, incidents,
                              issues=("job:timetable-automation",)):
    """Run aggregate_health.main() with only the timetable state varying."""
    state = tmp_path / "monitoring"
    state.mkdir(exist_ok=True)
    (state / "resource-samples.csv").write_text("sample\n", encoding="utf-8")
    published = tmp_path / "audit_data.json"
    published.write_text("{}\n", encoding="utf-8")
    (state / "incidents.json").write_text(json.dumps(incidents), encoding="utf-8")
    now = datetime.now(timezone.utc).isoformat()
    messages = []
    monkeypatch.setattr(aggregate_health, "STATE", state)
    monkeypatch.setattr(aggregate_health, "PUBLISHED", published)
    monkeypatch.setattr(aggregate_health, "service_checks", lambda: ({}, []))
    monkeypatch.setattr(aggregate_health, "job_checks", lambda: ({}, []))
    monkeypatch.setattr(aggregate_health, "timetable_automation_check",
                        lambda: (automation, list(issues)))
    monkeypatch.setattr(aggregate_health, "editorial_refresh_check",
                        lambda: ({"status": "disabled"}, []))
    monkeypatch.setattr(aggregate_health, "social_curation_check",
                        lambda: ({"status": "not_configured", "mode": "shadow"}, []))
    monkeypatch.setattr(aggregate_health, "http_ok", lambda _url: True)
    monkeypatch.setattr(aggregate_health, "notify",
                        lambda message, **kwargs: messages.append(message) or True)
    monkeypatch.setattr(aggregate_health.subprocess, "run",
                        lambda *args, **kwargs: SimpleNamespace(returncode=0))
    monkeypatch.setattr(aggregate_health.shutil, "disk_usage",
                        lambda _path: SimpleNamespace(total=100, used=10, free=90))
    monkeypatch.setattr(aggregate_health, "sqlite_value",
                        lambda _path, query: now if "poller_status" in query else "20260716")
    return state, messages


def _days_ago(days, hours=0):
    return (datetime.now(timezone.utc) - timedelta(days=days, hours=hours)).isoformat()


def _inflation_failure(finished_at):
    attempt = {"outcome": "failure", "finished_at": finished_at, "run_id": "39720227318",
               "failure_code": "candidate_service_inflation",
               "context": {"operator": "FLIX", "date": "2026-10-26",
                           "current": 584, "candidate": 732}}
    return {"status": "failed", "phase": "shadow",
            "delivery": {"status": "enabled", "job": {"last_ok_at": _days_ago(19)}},
            "promotion": {"status": "enabled"}, "last_attempt": attempt}


def test_stuck_timetable_reminds_daily_and_stops_saying_nothing_to_do(
        tmp_path, monkeypatch):
    """October 2026: one 'You need to do: Nothing' a day for 19 days."""
    automation = _inflation_failure(_days_ago(0, 2))
    fingerprint = "|".join(("shadow", "39720227318", automation["last_attempt"]["finished_at"],
                            "candidate_service_inflation", ""))
    state, messages = _timetable_health_harness(tmp_path, monkeypatch, automation, {
        "active": ["job:timetable-automation"],
        "notified_timetable_failure_fingerprints": [fingerprint],
        "timetable_failure_reminded_at": _days_ago(1, 1),
    })

    aggregate_health.main()

    assert len(messages) == 1
    assert "failing for 19 days" in messages[0]
    assert "Ask Claude to investigate" in messages[0]
    assert "FLIX" in messages[0]
    assert "Nothing" not in messages[0]
    aggregate_health.main()
    assert len(messages) == 1  # at most one reminder a day


def test_failure_streak_survives_the_incident_reopening_around_each_run(
        tmp_path, monkeypatch):
    automation = _inflation_failure(_days_ago(0))
    state, messages = _timetable_health_harness(tmp_path, monkeypatch, automation, {
        "active": [],  # cleared while the morning check was running
        "timetable_failing_since": _days_ago(5),
        "timetable_failure_reminded_at": _days_ago(0, 20),
    })

    aggregate_health.main()

    assert len(messages) == 1
    assert "failing for 5 days" in messages[0]
    incidents = json.loads((state / "incidents.json").read_text(encoding="utf-8"))
    assert incidents["timetable_failing_since"].startswith(_days_ago(5)[:10])


def test_first_failure_day_keeps_the_calm_message(tmp_path, monkeypatch):
    automation = _inflation_failure(_days_ago(0))
    automation["delivery"]["job"]["last_ok_at"] = _days_ago(0, 20)
    state, messages = _timetable_health_harness(
        tmp_path, monkeypatch, automation, {"active": []})

    aggregate_health.main()

    assert len(messages) == 1
    assert "If this repeats tomorrow, ask Claude" in messages[0]
    assert "failing for" not in messages[0]


def test_success_ends_the_failure_streak(tmp_path, monkeypatch):
    automation = {"status": "healthy", "phase": "complete",
                  "delivery": {"status": "enabled"}, "promotion": {"status": "enabled"},
                  "last_attempt": {"outcome": "accepted", "run_id": "1",
                                   "finished_at": _days_ago(0)},
                  "last_accepted": {"run_id": "1", "accepted_at": _days_ago(0)}}
    state, _ = _timetable_health_harness(tmp_path, monkeypatch, automation, {
        "active": [], "timetable_failing_since": _days_ago(9),
        "timetable_failure_reminded_at": _days_ago(0, 3)}, issues=())

    aggregate_health.main()

    incidents = json.loads((state / "incidents.json").read_text(encoding="utf-8"))
    assert incidents["timetable_failing_since"] == ""
    assert incidents["timetable_failure_reminded_at"] == ""


def test_missing_operator_is_named_in_its_own_alert(tmp_path, monkeypatch):
    automation = {"status": "healthy", "phase": "complete",
                  "delivery": {"status": "enabled"},
                  "promotion": {"status": "enabled", "missing_operators": [
                      {"code": "operator_missing", "operator": "SDVN", "current": 1064,
                       "candidate": 0, "metric": "trips", "routes": ["FAL"]}]},
                  "last_attempt": {"outcome": "accepted", "finished_at": _days_ago(0)},
                  "last_accepted": {"accepted_at": _days_ago(0)}}
    _, messages = _timetable_health_harness(
        tmp_path, monkeypatch, automation, {"active": []},
        issues=("timetable:operator-missing",))

    assert aggregate_health.main() == 0  # a warning, not a failed health unit

    assert len(messages) == 1
    assert "SDVN (routes FAL; 1064 journeys" in messages[0]
    assert "public performance report" in messages[0]


def test_missing_operator_in_accepted_release_raises_a_warning(tmp_path, monkeypatch):
    jobs = tmp_path/'jobs'
    jobs.mkdir()
    marker = SimpleNamespace(
        exists=lambda: True, is_symlink=lambda: False, is_file=lambda: True,
        lstat=lambda: SimpleNamespace(st_uid=0, st_mode=stat.S_IFREG | 0o644))
    state = tmp_path/'timetable-promotion.json'
    missing = [{'code': 'operator_missing', 'operator': 'SDVN', 'routes': ['FAL']}]
    state.write_text(json.dumps({'last_attempt': {'outcome': 'accepted'},
                                 'last_accepted': {'missing_operators': missing}}))
    (jobs/'timetable-promote.json').write_text(json.dumps({'last_result': 'success'}))
    monkeypatch.setattr(aggregate_health, 'STATE', tmp_path)
    monkeypatch.setattr(aggregate_health, 'TIMETABLE_PROMOTION_STATE', state)
    monkeypatch.setattr(aggregate_health, 'TIMETABLE_PROMOTION_MARKER', marker)
    result, issues = aggregate_health.timetable_promotion_check()
    assert result['missing_operators'] == missing
    assert 'timetable:operator-missing' in issues
    monkeypatch.setattr(aggregate_health, 'timetable_delivery_check', lambda: ({'status': 'disabled'}, []))
    assert 'timetable:operator-missing' in aggregate_health.timetable_automation_check()[1]
    assert aggregate_health.health_status(['timetable:operator-missing']) == 'warning'


def test_streak_starts_after_the_latest_routine_skip_not_the_last_full_success(
        tmp_path, monkeypatch):
    """Refreshes run six days apart; skips in between mean the check worked."""
    automation = _inflation_failure(_days_ago(0))
    automation["delivery"]["job"] = {"last_ok_at": _days_ago(6),
                                     "last_success_at": _days_ago(6),
                                     "last_skipped_at": _days_ago(0, 20)}
    _, messages = _timetable_health_harness(
        tmp_path, monkeypatch, automation, {"active": []})
    aggregate_health.main()
    assert "failing for" not in messages[0]



def asks_for_action(text: str) -> bool:
    """Something is broken, or the message asks Tom to act. "Rejected safely,
    nothing to do" alerts stay in Slack and the digest and don't buzz."""
    import re
    if ":rotating_light:" in text:
        return True
    action = re.search(r"\*You need to do:\*\s*(.*)", text)
    return bool(action) and not action.group(1).lower().startswith("nothing")


def test_timetable_routing_uses_the_outcome_and_duration():
    route = aggregate_health.timetable_phone
    safe = {"failure_code": "candidate_operator_collapse"}
    assert route("promotion", safe, 0) is None
    assert route("promotion", safe, aggregate_health.TIMETABLE_ESCALATE_DAYS) == "urgent"
    assert route("shadow", {"failure_code": "candidate_duplicate_journeys"}, 0) == "urgent"
    assert route("promotion", {**safe, "outcome": "rollback_failed"}, 0) == "urgent"


def test_phone_alerts_never_carry_the_details():
    """Anyone who knows the topic can read it, so only the state is sent."""
    sent = []

    class Response:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return b""

    import pytest
    monkeypatch = pytest.MonkeyPatch()
    try:
        monkeypatch.setattr(aggregate_health.urllib.request, "urlopen",
                            lambda request, timeout: sent.append(json.loads(request.data)) or Response())
        monkeypatch.setattr(aggregate_health.PHONE_TOPIC.__class__, "read_text",
                            lambda self, encoding=None: "https://ntfy.sh/busbot-alerts-abcdefghijkl\n")  # scan-secrets: allow (dummy)
        aggregate_health.notify_phone(urgent=True)
        aggregate_health.notify_phone(urgent=False)
        assert sent[1]["title"] == "Bus bot: back to normal"
        assert sent[1]["message"] == "Details are in Slack."
    finally:
        monkeypatch.undo()
    assert sent[0]["title"] == "Bus bot needs your attention"
    assert sent[0]["message"] == "Details are in Slack."
    assert "github" not in json.dumps(sent).lower()


FAKE_HOOK = "https://hooks.slack.com/" + "services/T/B/x"  # scan-secrets: allow (dummy)


def test_notify_sends_urgent_alerts_to_slack_and_the_phone(tmp_path, monkeypatch):
    webhook = tmp_path / "webhook"
    webhook.write_text(FAKE_HOOK + "\n")
    topic = tmp_path / "ntfy"
    topic.write_text("https://ntfy.sh/busbot-alerts-abcdefghijkl\n")  # scan-secrets: allow (dummy)
    monkeypatch.setattr(aggregate_health, "WEBHOOK", webhook)
    monkeypatch.setattr(aggregate_health, "PHONE_TOPIC", topic)
    sent = []

    class Response:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return b""

    def urlopen(request, timeout):
        sent.append((request.full_url, json.loads(request.data)))
        return Response()

    monkeypatch.setattr(aggregate_health.urllib.request, "urlopen", urlopen)
    assert aggregate_health.notify(":rotating_light: *Bristol Bus Bot needs attention*\nProblem area: the site.", phone="urgent")
    assert [url for url, _ in sent] == [FAKE_HOOK, "https://ntfy.sh/"]
    push = sent[1][1]
    assert push["topic"] == "busbot-alerts-abcdefghijkl" and push["priority"] == 4
    assert push["title"] == "Bus bot needs your attention"

    sent.clear()
    aggregate_health.notify(":warning: *Rejected safely*\n*You need to do:* Nothing now.")
    assert [url for url, _ in sent] == [FAKE_HOOK]

    sent.clear()
    aggregate_health.notify(":white_check_mark: *Timetable update recovered*\nAll good.", phone="recovery")
    assert sent[1][1]["priority"] == 2

    # A topic that isn't on ntfy.sh is never used.
    topic.write_text("https://example.com/busbot-alerts-abcdefghijkl\n")
    sent.clear()
    aggregate_health.notify(":rotating_light: *Bristol Bus Bot needs attention*", phone="urgent")
    assert [url for url, _ in sent] == [FAKE_HOOK]


def test_writer_check_alerts_only_on_a_run_of_writer_fallbacks(tmp_path, monkeypatch):
    report = tmp_path / "report.json"
    monkeypatch.setattr(aggregate_health, "BOT_PUBLICATIONS", report)
    now = datetime.now(timezone.utc)

    def write(items):
        report.write_text(json.dumps({"recent": [
            {"publishedAt": (now - timedelta(minutes=minutes)).isoformat(), **fields}
            for minutes, fields in items]}), encoding="utf-8")

    down = {"fallback": True, "fallbackReason": "writer_rejected_or_failed"}
    write([(80, down), (60, down), (40, down), (20, down)])
    result, issues = aggregate_health.writer_check()
    assert issues == ["bot:writer-failing"] and result["writer_fallbacks"] == 4
    assert "AI post writer" in aggregate_health.plain_issue_area("bot:writer-failing")

    # One good post, or another kind of fallback, means the writer works.
    write([(80, down), (60, down), (40, down), (20, {"fallback": False})])
    assert aggregate_health.writer_check()[1] == []
    write([(80, down), (60, down), (40, down),
           (20, {"fallback": True, "fallbackReason": "observation_no_longer_publishable"})])
    assert aggregate_health.writer_check()[1] == []
    # Too few recent posts (bot quiet or just restarted) is not enough evidence.
    write([(300, down), (200, down), (40, down), (20, down)])
    assert aggregate_health.writer_check()[1] == []
    report.unlink()
    assert aggregate_health.writer_check() == (
        {"status": "unavailable", "error": "FileNotFoundError"}, [])


def test_a_lapsed_source_correction_is_a_note_not_an_alert(tmp_path):
    """The 1 Dec 2026 correction (#128) lapses by itself; #138 says no task for Tom."""
    import json as _json
    from datetime import date as _date
    path = tmp_path / "source_corrections.json"
    path.write_text(_json.dumps([{
        "date": "2026-12-01", "reference": "BODS BSD-1342; planning #128",
        "expires": "2026-12-02"}]), encoding="utf-8")

    assert aggregate_health.expired_source_corrections(_date(2026, 12, 2), path) == []
    expired = aggregate_health.expired_source_corrections(_date(2026, 12, 3), path)
    assert [entry["date"] for entry in expired] == ["2026-12-01"]

    [note] = aggregate_health.timetable_notes(expired, [])
    assert "2026-12-01" in note and "BSD-1342" in note and "lapsed on 2026-12-02" in note
    assert "nothing needs doing" in note
    assert not asks_for_action(note)


def test_a_missing_or_unreadable_corrections_file_raises_nothing(tmp_path):
    from datetime import date as _date
    assert aggregate_health.expired_source_corrections(_date(2027, 1, 1), tmp_path / "absent.json") == []
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert aggregate_health.expired_source_corrections(_date(2027, 1, 1), bad) == []


def test_an_ended_coverage_allowance_is_a_note_not_an_alert(tmp_path):
    import json as _json
    from datetime import date as _date
    path = tmp_path / "timetable_allowances.json"
    path.write_text(_json.dumps([{"kind": "forward_coverage", "from_date": "2026-12-27",
                                  "operator": "FBRI", "reference": "planning #129",
                                  "expires": "2027-01-10"}]), encoding="utf-8")
    assert aggregate_health.expired_coverage_allowances(_date(2027, 1, 10), path) == []
    expired = aggregate_health.expired_coverage_allowances(_date(2027, 1, 11), path)
    [note] = aggregate_health.timetable_notes([], expired)
    assert "FBRI" in note and "2026-12-27" in note and "ended on 2027-01-10" in note
    assert not asks_for_action(note)


def _write_live_summary(path, calendar_starts):
    import gzip as _gzip
    import json as _json
    calendars = [[f"s{index}", 1, 1, 1, 1, 1, 0, 0, start, "20270331"]
                 for index, (_operator, start) in enumerate(calendar_starts)]
    volumes = [[f"s{index}", operator, "1", 0, 10, 100, 0, None]
               for index, (operator, _start) in enumerate(calendar_starts)]
    with _gzip.open(path, "wb") as output:
        output.write(_json.dumps({"calendars": calendars, "volumes": volumes}).encode("utf-8"))


def test_the_still_needed_alert_fires_only_while_first_has_no_later_edition(tmp_path):
    """One phone alert from 18 Dec if First still hasn't published past 27 Dec."""
    import json as _json
    from datetime import date as _date
    allowances = tmp_path / "timetable_allowances.json"
    allowances.write_text(_json.dumps([{
        "kind": "forward_coverage", "from_date": "2026-12-27", "operator": "FBRI",
        "lapses_when_edition_after": "2026-12-27", "alert_if_still_needed_on": "2026-12-18",
        "reference": "planning #129", "expires": "2027-01-10"}]), encoding="utf-8")
    summary = tmp_path / "live-timetable-summary.json.gz"
    _write_live_summary(summary, [("FBRI", "20261220"), ("FBRI", "20261227"),
                                  ("ABUS", "20270104")])
    latest = aggregate_health.live_latest_edition_starts(summary)
    assert latest == {"FBRI": _date(2026, 12, 27), "ABUS": _date(2027, 1, 4)}

    def due(today, starts=latest):
        return aggregate_health.allowances_still_needed(today, allowances, starts)

    assert due(_date(2026, 12, 17)) == []                     # not yet
    [entry] = due(_date(2026, 12, 18))                         # still needed
    assert due(_date(2027, 1, 10)) == [entry]
    assert due(_date(2027, 1, 11)) == []                      # ended: the check takes over
    assert due(_date(2026, 12, 20), {**latest, "FBRI": _date(2027, 1, 3)}) == []

    message = aggregate_health.allowance_still_needed_message([entry])
    assert "FBRI" in message and "planning #129" in message and "2027-01-10" in message
    assert asks_for_action(message)
    assert "timetable:allowance-still-needed" in aggregate_health.WARNING_ISSUES
    assert aggregate_health.plain_issue_area("timetable:allowance-still-needed") \
        .startswith("a temporary timetable allowance")


def test_the_still_needed_alert_stays_quiet_when_the_live_summary_is_unreadable(tmp_path, monkeypatch):
    import json as _json
    from datetime import date as _date
    allowances = tmp_path / "timetable_allowances.json"
    allowances.write_text(_json.dumps([{
        "kind": "forward_coverage", "from_date": "2026-12-27", "operator": "FBRI",
        "lapses_when_edition_after": "2026-12-27", "alert_if_still_needed_on": "2026-12-18",
        "expires": "2027-01-10"}]), encoding="utf-8")
    monkeypatch.setattr(aggregate_health, "STATE", tmp_path)
    assert aggregate_health.live_latest_edition_starts() is None
    assert aggregate_health.allowances_still_needed(_date(2026, 12, 20), allowances) == []


def test_the_committed_allowance_has_a_still_needed_date_before_it_ends():
    import json as _json
    from datetime import date as _date
    from pathlib import Path as _Path
    entries = _json.loads((_Path(__file__).resolve().parents[1]
                           / "timetable_allowances.json").read_text(encoding="utf-8"))
    for entry in entries:
        assert _date.fromisoformat(entry["alert_if_still_needed_on"]) \
            < _date.fromisoformat(entry["expires"])


def test_a_missing_punctuality_target_is_a_weekly_note(tmp_path):
    import json as _json
    from datetime import date as _date
    published = tmp_path / "audit_data.json"
    published.write_text(_json.dumps({
        "current_target_status": "not_yet_published", "current_target_pct": None,
        "current_target_financial_year": "2027-28", "last_published_target_pct": 87,
        "last_published_target_financial_year": "2026-27"}), encoding="utf-8")
    [note] = aggregate_health.unpublished_target_note(_date(2027, 4, 5), published)  # Monday
    assert "2027-28" in note and "87%" in note and "2026-27" in note
    assert not asks_for_action(note)
    assert aggregate_health.unpublished_target_note(_date(2027, 4, 6), published) == []
    published.write_text(_json.dumps({"current_target_status": "published",
                                      "current_target_pct": 87}), encoding="utf-8")
    assert aggregate_health.unpublished_target_note(_date(2027, 4, 5), published) == []
    assert aggregate_health.unpublished_target_note(_date(2027, 4, 5), tmp_path / "absent") == []


def test_unpublished_target_note_prefers_audit_summary_over_full_audit_data(
    tmp_path, monkeypatch
):
    from pathlib import Path

    summary = tmp_path / "audit_summary.json"
    summary.write_text(json.dumps({
        "current_target_status": "not_yet_published",
        "current_target_pct": None,
        "current_target_financial_year": "2027-28",
        "last_published_target_pct": 87,
        "last_published_target_financial_year": "2026-27",
    }), encoding="utf-8")
    published = tmp_path / "audit_data.json"
    published.write_text("{not valid json", encoding="utf-8")
    monkeypatch.setattr(aggregate_health, "PUBLISHED", published)

    reads = []
    original_read_text = Path.read_text

    def tracking_read_text(self, *args, **kwargs):
        reads.append(self)
        return original_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", tracking_read_text)

    [note] = aggregate_health.unpublished_target_note(date(2027, 4, 5))
    assert "2027-28" in note and "87%" in note and "2026-27" in note
    assert reads == [summary]

    # Legacy fallback: when only audit_data.json exists, read it.
    reads.clear()
    summary.unlink()
    published.write_text(json.dumps({
        "current_target_status": "not_yet_published",
        "current_target_pct": None,
        "current_target_financial_year": "2027-28",
        "last_published_target_pct": 87,
        "last_published_target_financial_year": "2026-27",
    }), encoding="utf-8")
    [fallback_note] = aggregate_health.unpublished_target_note(date(2027, 4, 5))
    assert fallback_note == note
    assert reads == [published]


def test_failed_jobs_get_one_plain_sentence_with_reason_and_last_good_run():
    """#141: name the job, the reason and what is still safe; no codes or paths."""
    backup = {"result": "failure", "failure_code": "command_failed",
              "failure_reason": "git_bundle_timed_out", "consecutive_failures": 2,
              "last_failure_at": "2026-11-17T02:29:36+00:00",
              "last_success_at": "2026-11-15T02:36:59+00:00"}
    assert aggregate_health.job_failure_sentence("backup", backup) == (
        "The backup has failed 2 times in a row, most recently on 17 Nov. It ran out "
        "of time bundling the published audit site's history. The last good backup "
        "is from 15 Nov.")
    unknown = {"result": "failure", "failure_code": "command_failed",
               "last_failure_at": "2026-11-17T07:10:00+00:00",
               "last_success_at": "2026-11-16T07:09:00+00:00"}
    sentence = aggregate_health.job_failure_sentence("audit-rollup", unknown)
    assert sentence.startswith("The nightly performance totals failed on 17 Nov.")
    assert "a reason not seen before" in sentence and "It last worked on 16 Nov." in sentence
    assert aggregate_health.job_failure_sentence("backup", {"result": "success"}) is None


def test_the_immediate_alert_gives_the_reason_not_a_pointer_to_the_pi():
    message = aggregate_health.general_incident_message(["job:backup"], {"backup": {
        "result": "failure", "failure_code": "lock_timeout",
        "last_failure_at": "2026-11-17T02:29:36+00:00",
        "last_success_at": "2026-11-15T02:36:59+00:00"}})
    assert "Technical details are recorded on the Pi" not in message
    assert "It could not start because another heavy job held the disk lock." in message
    assert "The last good backup is from 15 Nov." in message
    assert "timetable" not in message.lower()


def test_a_refused_timetable_download_is_named_plainly():
    sentence = aggregate_health.timetable_problem_sentence(
        {"status": "failed", "last_attempt": {"failure_code": "artifact_too_large"}})
    assert sentence == ("The new timetable file was larger than the Pi accepts, "
                        "so it was not downloaded.")
    assert aggregate_health.timetable_problem_sentence({"status": "healthy"}) is None


def test_the_health_check_reads_the_timetable_size_against_the_same_limit(tmp_path):
    """#130: one stat of the live file; the limit matches the delivery's."""
    import timetable_delivery
    assert aggregate_health.TIMETABLE_LIMIT_BYTES == timetable_delivery.MAX_DATABASE_BYTES
    path = tmp_path / "timetable.db"
    path.write_bytes(b"x" * 1000)
    assert aggregate_health.timetable_size(path) == {
        "bytes": 1000, "limit_bytes": aggregate_health.TIMETABLE_LIMIT_BYTES}
    assert aggregate_health.timetable_size(tmp_path / "absent.db") is None


def _live_file(tmp_path, when):
    live = tmp_path / "timetable.db"
    live.write_bytes(b"x")
    stamp = datetime.fromisoformat(when).timestamp()
    os.utime(live, (stamp, stamp))
    return live


def test_timetable_put_on_by_hand_is_newer_than_the_automatic_one(tmp_path):
    # 24 Nov 2026: push.py --timetable put the shared-layout file on at
    # 01:19; the last automatic acceptance was 20 Nov.
    live = _live_file(tmp_path, "2026-11-24T01:19:10+00:00")
    automatic = {"run_id": "1", "accepted_at": "2026-11-20T05:17:00+00:00"}
    result = aggregate_health.newest_accepted(automatic, live)
    assert result["source"] == "by_hand"
    assert result["accepted_at"].startswith("2026-11-24T01:19:10")
    assert result["automatic"] == automatic


def test_automatic_acceptance_is_kept_when_it_is_the_newest(tmp_path):
    # Automatic promotion writes its record a few seconds after the file.
    live = _live_file(tmp_path, "2026-11-20T05:17:17+00:00")
    automatic = {"run_id": "1", "accepted_at": "2026-11-20T05:17:40+00:00"}
    assert aggregate_health.newest_accepted(automatic, live) is automatic


def test_no_live_file_leaves_the_record_alone(tmp_path):
    automatic = {"accepted_at": "2026-11-20T05:17:40+00:00"}
    assert aggregate_health.newest_accepted(
        automatic, tmp_path / "missing.db") is automatic


def test_dead_or_restarted_running_shadow_fails_while_active_stays_pending(
        tmp_path, monkeypatch):
    monitoring = tmp_path / "monitoring"
    jobs = monitoring / "jobs"
    jobs.mkdir(parents=True)
    boot = datetime.now(timezone.utc)
    delivery_state = tmp_path / "delivery-state.json"
    monkeypatch.setattr(aggregate_health, "STATE", monitoring)
    monkeypatch.setattr(aggregate_health, "TIMETABLE_DELIVERY_STATE", delivery_state)
    monkeypatch.setattr(aggregate_health, "TIMETABLE_DELIVERY_ENV", tmp_path / "absent.env")
    monkeypatch.setattr(aggregate_health, "boot_started_at", lambda: boot)
    monkeypatch.setattr(
        aggregate_health, "timetable_promotion_check",
        lambda: ({"status": "disabled"}, []))

    unit_state = {"show": "LoadState=loaded\nActiveState=activating\n", "listed": ""}

    def fake_run(cmd, *args, **kwargs):
        if cmd[:2] == ["systemctl", "is-enabled"]:
            return SimpleNamespace(returncode=0, stdout="enabled\n")
        if cmd[:2] == ["systemctl", "show"]:
            return SimpleNamespace(returncode=0, stdout=unit_state["show"])
        if cmd[:2] == ["systemctl", "list-units"]:
            return SimpleNamespace(returncode=0, stdout=unit_state["listed"])
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(aggregate_health.subprocess, "run", fake_run)

    pre_boot = (boot - timedelta(minutes=5)).isoformat()
    (jobs / "timetable-shadow.json").write_text(json.dumps({
        "last_result": "running",
        "last_started_at": pre_boot,
        "last_success_at": (boot - timedelta(days=1)).isoformat(),
    }), encoding="utf-8")
    delivery_state.write_text(json.dumps({
        "token_expires_utc": (boot + timedelta(days=90)).isoformat(),
        "last_shadow_attempt": {
            "outcome": "running", "run_id": "301", "started_at": pre_boot,
        },
    }), encoding="utf-8")

    check, issues = aggregate_health.timetable_automation_check()
    assert check["status"] == "failed"
    assert check["phase"] == "shadow"
    assert check["last_attempt"]["outcome"] == "failure"
    assert check["last_attempt"]["failure_code"] == "interrupted_by_restart"
    assert "job:timetable-automation" in issues

    post_boot = (boot + timedelta(minutes=1)).isoformat()
    (jobs / "timetable-shadow.json").write_text(json.dumps({
        "last_result": "running",
        "last_started_at": post_boot,
        "last_success_at": (boot - timedelta(days=1)).isoformat(),
    }), encoding="utf-8")
    delivery_state.write_text(json.dumps({
        "token_expires_utc": (boot + timedelta(days=90)).isoformat(),
        "last_shadow_attempt": {
            "outcome": "running", "run_id": "302", "started_at": post_boot,
        },
    }), encoding="utf-8")
    unit_state["show"] = "LoadState=loaded\nActiveState=inactive\n"
    unit_state["listed"] = ""

    check, issues = aggregate_health.timetable_automation_check()
    assert check["status"] == "failed"
    assert check["phase"] == "shadow"
    assert check["last_attempt"]["outcome"] == "failure"
    assert check["last_attempt"]["failure_code"] == "shadow_interrupted"
    assert "job:timetable-automation" in issues

    # An active attended shadow keeps automation pending even when -auto is inactive.
    unit_state["listed"] = "bbb-timetable-shadow@302.service loaded active running attended\n"
    check, issues = aggregate_health.timetable_automation_check()
    assert check["status"] == "pending"
    assert check["phase"] == "shadow"
    assert issues == []

    # An active scheduled shadow stays pending.
    unit_state["show"] = "LoadState=loaded\nActiveState=activating\n"
    unit_state["listed"] = ""
    check, issues = aggregate_health.timetable_automation_check()
    assert check["status"] == "pending"
    assert check["phase"] == "shadow"
    assert issues == []


def test_dead_or_restarted_running_promotion_fails_while_active_stays_pending(
        tmp_path, monkeypatch):
    monitoring = tmp_path / "monitoring"
    jobs = monitoring / "jobs"
    jobs.mkdir(parents=True)
    boot = datetime.now(timezone.utc)
    marker = SimpleNamespace(
        exists=lambda: True,
        is_symlink=lambda: False,
        is_file=lambda: True,
        lstat=lambda: SimpleNamespace(st_uid=0, st_mode=stat.S_IFREG | 0o644),
    )
    promo_state = monitoring / "timetable-promotion.json"
    monkeypatch.setattr(aggregate_health, "STATE", monitoring)
    monkeypatch.setattr(aggregate_health, "TIMETABLE_PROMOTION_MARKER", marker)
    monkeypatch.setattr(aggregate_health, "TIMETABLE_PROMOTION_STATE", promo_state)
    monkeypatch.setattr(aggregate_health, "LIVE_TIMETABLE", tmp_path / "absent.db")
    monkeypatch.setattr(aggregate_health, "boot_started_at", lambda: boot)

    delivery = {"status": "enabled", "job": {"result": "success", "age_hours": 0.1},
                "last_attempt": {
                    "outcome": "success",
                    "mode": "auto",
                    "run_id": "300",
                    "database_sha256": "b" * 64,
                    "finished_at": (boot - timedelta(minutes=10)).isoformat(),
                },
                "token": {"days_remaining": 90}}
    monkeypatch.setattr(
        aggregate_health, "timetable_delivery_check", lambda: (delivery, []))

    unit_state = {"show": "LoadState=loaded\nActiveState=inactive\n",
                  "listed": "bbb-timetable-promote@auto.service loaded active running auto\n"}

    def fake_run(cmd, *args, **kwargs):
        if cmd[:2] == ["systemctl", "show"]:
            return SimpleNamespace(returncode=0, stdout=unit_state["show"])
        if cmd[:2] == ["systemctl", "list-units"]:
            return SimpleNamespace(returncode=0, stdout=unit_state["listed"])
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(aggregate_health.subprocess, "run", fake_run)

    pre_boot = (boot - timedelta(minutes=9)).isoformat()
    (jobs / "timetable-promote.json").write_text(json.dumps({
        "last_result": "running",
        "last_started_at": pre_boot,
    }), encoding="utf-8")
    promo_state.write_text(json.dumps({
        "last_attempt": {
            "outcome": "running",
            "mode": "auto",
            "started_at": pre_boot,
            "run_id": "300",
            "database_sha256": "b" * 64,
        },
    }), encoding="utf-8")

    check, issues = aggregate_health.timetable_automation_check()
    assert check["status"] == "failed"
    assert check["phase"] == "promotion"
    assert check["promotion_expected"] is False
    assert check["last_attempt"]["outcome"] == "failure"
    assert check["last_attempt"]["failure_code"] == "interrupted_by_restart"
    assert "job:timetable-automation" in issues

    # Missing attempt started_at still falls back to promotion_job last_started_at.
    promo_state.write_text(json.dumps({
        "last_attempt": {
            "outcome": "running",
            "mode": "auto",
            "run_id": "300",
            "database_sha256": "b" * 64,
        },
    }), encoding="utf-8")
    check, issues = aggregate_health.timetable_automation_check()
    assert check["status"] == "failed"
    assert check["last_attempt"]["failure_code"] == "interrupted_by_restart"
    assert "job:timetable-automation" in issues

    post_boot = (boot + timedelta(minutes=1)).isoformat()
    delivery["last_attempt"]["finished_at"] = (boot + timedelta(seconds=30)).isoformat()
    (jobs / "timetable-promote.json").write_text(json.dumps({
        "last_result": "running",
        "last_started_at": post_boot,
    }), encoding="utf-8")
    promo_state.write_text(json.dumps({
        "last_attempt": {
            "outcome": "running",
            "mode": "auto",
            "started_at": post_boot,
            "run_id": "300",
            "database_sha256": "b" * 64,
        },
    }), encoding="utf-8")
    unit_state["listed"] = ""

    check, issues = aggregate_health.timetable_automation_check()
    assert check["status"] == "failed"
    assert check["phase"] == "promotion"
    assert check["promotion_expected"] is False
    assert check["last_attempt"]["outcome"] == "failure"
    assert check["last_attempt"]["failure_code"] == "ended_without_result"
    assert "job:timetable-automation" in issues

    # Early crash before timetable-promotion.json updated for the new run.
    promo_state.write_text(json.dumps({
        "last_attempt": {
            "outcome": "accepted",
            "mode": "auto",
            "finished_at": (boot - timedelta(days=1)).isoformat(),
            "run_id": "299",
            "database_sha256": "a" * 64,
        },
    }), encoding="utf-8")
    check, issues = aggregate_health.timetable_automation_check()
    assert check["status"] == "failed"
    assert check["phase"] == "promotion"
    assert check["last_attempt"]["failure_code"] == "ended_without_result"
    assert "job:timetable-automation" in issues

    # Active promotion instance stays pending without incidents.
    promo_state.write_text(json.dumps({
        "last_attempt": {
            "outcome": "running",
            "mode": "auto",
            "started_at": post_boot,
            "run_id": "300",
            "database_sha256": "b" * 64,
        },
    }), encoding="utf-8")
    unit_state["listed"] = "bbb-timetable-promote@auto.service loaded active running auto\n"
    check, issues = aggregate_health.timetable_automation_check()
    assert check["status"] == "pending"
    assert check["phase"] == "promotion"
    assert check["promotion_expected"] is True
    assert issues == []


def test_dead_or_restarted_running_blurb_job_fails_while_active_stays_pending(
        tmp_path, monkeypatch):
    monitoring = tmp_path / "monitoring"
    jobs = monitoring / "jobs"
    jobs.mkdir(parents=True)
    marker = tmp_path / "blurb-enabled"
    marker.write_text("enabled=now\n", encoding="utf-8")
    boot = datetime.now(timezone.utc)

    monkeypatch.setattr(aggregate_health, "STATE", monitoring)
    monkeypatch.setattr(aggregate_health, "BLURB_GENERATION_MARKER", marker)
    monkeypatch.setattr(aggregate_health, "BLURB_PENDING", tmp_path / "pending.json")
    monkeypatch.setattr(aggregate_health, "BLURB_APPROVAL", tmp_path / "approval.json")
    monkeypatch.setattr(aggregate_health, "BLURB_USAGE", tmp_path / "usage.json")
    monkeypatch.setattr(aggregate_health, "boot_started_at", lambda: boot)

    unit_state = {"show": "LoadState=loaded\nActiveState=activating\n"}

    def fake_run(cmd, *args, **kwargs):
        if cmd[:2] == ["systemctl", "show"]:
            return SimpleNamespace(returncode=0, stdout=unit_state["show"])
        return SimpleNamespace(returncode=0, stdout="active\n")

    monkeypatch.setattr(aggregate_health.subprocess, "run", fake_run)

    (jobs / "blurb-generate.json").write_text(json.dumps({
        "last_result": "running",
        "last_started_at": (boot - timedelta(minutes=5)).isoformat(),
    }), encoding="utf-8")
    status, issues = aggregate_health.blurb_generation_check()
    assert status["status"] == "failed"
    assert status["failure_code"] == "interrupted_by_restart"
    assert issues == ["job:blurb-generation"]

    (jobs / "blurb-generate.json").write_text(json.dumps({
        "last_result": "running",
        "last_started_at": (boot + timedelta(minutes=1)).isoformat(),
    }), encoding="utf-8")
    unit_state["show"] = "LoadState=loaded\nActiveState=failed\n"
    status, issues = aggregate_health.blurb_generation_check()
    assert status["status"] == "failed"
    assert status["failure_code"] == "ended_without_result"
    assert issues == ["job:blurb-generation"]

    unit_state["show"] = "LoadState=loaded\nActiveState=activating\n"
    status, issues = aggregate_health.blurb_generation_check()
    assert status["status"] == "pending"
    assert "running" in status["summary"]
    assert issues == []


def test_running_state_fails_safe_and_checks_expose_start_timestamps(
        tmp_path, monkeypatch):
    boot = datetime.now(timezone.utc)
    monkeypatch.setattr(aggregate_health, "boot_started_at", lambda: boot)

    # Uninstalled unit (CI environment) stays non-failing even with invalid/naive time.
    monkeypatch.setattr(
        aggregate_health.subprocess, "run",
        lambda *a, **k: SimpleNamespace(
            returncode=0, stdout="LoadState=not-found\nActiveState=inactive\n"))
    assert aggregate_health._running_state(
        "not-a-timestamp", "bbb-blurb-generate.service") == (False, None)
    assert aggregate_health._running_state(
        "2026-01-01T00:00:00", template_glob="bbb-timetable-promote@*.service") == (False, None)

    # Failing list-units does not declare a template unit dead.
    def list_fails(cmd, *a, **k):
        if cmd[:2] == ["systemctl", "show"]:
            return SimpleNamespace(returncode=0, stdout="LoadState=loaded\nActiveState=inactive\n")
        return SimpleNamespace(returncode=1, stdout="")

    monkeypatch.setattr(aggregate_health.subprocess, "run", list_fails)
    assert aggregate_health._running_state(
        (boot + timedelta(seconds=1)).isoformat(),
        template_glob="bbb-timetable-promote@*.service") == (False, None)

    # OSError from systemctl fails safe.
    def raises(*a, **k):
        raise FileNotFoundError("no systemctl")

    monkeypatch.setattr(aggregate_health.subprocess, "run", raises)
    assert aggregate_health._running_state(
        (boot + timedelta(seconds=1)).isoformat(),
        "bbb-blurb-generate.service") == (False, None)

    # Start timestamps are preserved by _fleet_job, delivery, and promotion checks.
    monitoring = tmp_path / "monitoring"
    jobs = monitoring / "jobs"
    jobs.mkdir(parents=True)
    started = boot.isoformat()
    (jobs / "blurb-generate.json").write_text(
        json.dumps({"last_result": "running", "last_started_at": started}),
        encoding="utf-8")
    (jobs / "timetable-shadow.json").write_text(
        json.dumps({"last_result": "running", "last_started_at": started}),
        encoding="utf-8")
    (jobs / "timetable-promote.json").write_text(
        json.dumps({"last_result": "running", "last_started_at": started}),
        encoding="utf-8")
    delivery_state = tmp_path / "delivery.json"
    delivery_state.write_text(
        json.dumps({"token_expires_utc": (boot + timedelta(days=90)).isoformat()}),
        encoding="utf-8")
    promo_state = tmp_path / "promo.json"
    promo_state.write_text(
        json.dumps({"last_attempt": {"outcome": "running", "started_at": started}}),
        encoding="utf-8")
    marker = SimpleNamespace(
        exists=lambda: True, is_symlink=lambda: False, is_file=lambda: True,
        lstat=lambda: SimpleNamespace(st_uid=0, st_mode=stat.S_IFREG | 0o644))
    monkeypatch.setattr(aggregate_health, "STATE", monitoring)
    monkeypatch.setattr(aggregate_health, "TIMETABLE_DELIVERY_STATE", delivery_state)
    monkeypatch.setattr(aggregate_health, "TIMETABLE_DELIVERY_ENV", tmp_path / "absent.env")
    monkeypatch.setattr(aggregate_health, "TIMETABLE_PROMOTION_MARKER", marker)
    monkeypatch.setattr(aggregate_health, "TIMETABLE_PROMOTION_STATE", promo_state)
    monkeypatch.setattr(
        aggregate_health.subprocess, "run",
        lambda *a, **k: SimpleNamespace(returncode=0, stdout=""))

    assert aggregate_health._fleet_job("blurb-generate")["last_started_at"] == started
    assert aggregate_health.timetable_delivery_check()[0]["job"]["last_started_at"] == started
    promo, _ = aggregate_health.timetable_promotion_check()
    assert promo["job"]["last_started_at"] == started
    assert promo["last_attempt"]["started_at"] == started




def _editorial_state(tmp_path, monkeypatch, fetch: dict) -> None:
    state = tmp_path / "monitoring"
    jobs = state / "jobs"
    jobs.mkdir(parents=True)
    now = datetime.now(timezone.utc)
    recent = (now - timedelta(minutes=30)).isoformat()
    (jobs / "editorial-fetch.json").write_text(json.dumps({
        "last_success_at": recent, **fetch}), encoding="utf-8")
    (jobs / "editorial-promote.json").write_text(json.dumps({
        "last_result": "skipped", "last_skipped_at": recent}), encoding="utf-8")
    attempt = tmp_path / "editorial-state.json"
    attempt.write_text(json.dumps({
        "outcome": "no_change", "finished_at": recent}), encoding="utf-8")
    monkeypatch.setattr(aggregate_health, "STATE", state)
    monkeypatch.setattr(aggregate_health, "EDITORIAL_STATE", attempt)
    monkeypatch.setattr(
        aggregate_health.subprocess, "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0))


def test_one_failed_editorial_fetch_does_not_alert(tmp_path, monkeypatch):
    _editorial_state(tmp_path, monkeypatch, {
        "last_result": "failure", "consecutive_failures": 1,
        "failure_code": "command_failed",
        "failure_reason": "github_rate_limited"})

    result, issues = aggregate_health.editorial_refresh_check()

    assert issues == []
    assert result["editorial-fetch"]["failure_reason"] == "github_rate_limited"


def test_two_failed_editorial_fetches_in_a_row_alert_in_plain_english(
        tmp_path, monkeypatch):
    _editorial_state(tmp_path, monkeypatch, {
        "last_result": "failure", "consecutive_failures": 2,
        "failure_code": "command_failed",
        "failure_reason": "github_rate_limited"})

    result, issues = aggregate_health.editorial_refresh_check()
    message = aggregate_health.editorial_failure_message(result)

    assert issues == ["job:editorial-fetch"]
    assert "failed 2 time(s) in a row" in message
    assert "too many unsigned requests" in message
    assert "{'result'" not in message


def test_editorial_fetch_with_no_good_run_for_hours_still_alerts(
        tmp_path, monkeypatch):
    stale = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()
    _editorial_state(tmp_path, monkeypatch, {
        "last_result": "failure", "consecutive_failures": 1,
        "last_success_at": stale})

    _, issues = aggregate_health.editorial_refresh_check()

    assert issues == ["job:editorial-fetch"]

def test_retry_only_the_destination_that_failed(monkeypatch, capsys):
    slack, phone = [], []
    monkeypatch.setattr(aggregate_health, "_notify_slack", lambda text: slack.append(text) or True)
    monkeypatch.setattr(aggregate_health, "notify_phone",
                        lambda urgent: phone.append(urgent) or False)
    assert aggregate_health.notify("private details", phone="urgent")
    assert slack == ["private details"]
    assert phone == [True, True]
    assert json.loads(capsys.readouterr().out) == {"slack_sent": True, "phone_sent": False}
    monkeypatch.setattr(aggregate_health, "_notify_slack", lambda text: slack.append(text) or False)
    monkeypatch.setattr(aggregate_health, "notify_phone", lambda urgent: phone.append(urgent) or True)
    assert aggregate_health.notify("different wording", phone="recovery")
    assert slack[1:] == ["different wording"] * 2
    assert phone[2:] == [False]


def test_ferry_warning_uses_the_registry_without_claiming_a_bus_audit_gap():
    text = aggregate_health.missing_operator_message([{"operator": "BFBC"}, {"operator": "NSEV"}])
    assert "Bristol Ferry Boat Company" in text and "Number Seven Boat Trips" in text
    assert "outside the public performance report" in text
    assert "publisher stopped" not in text
    mixed = aggregate_health.operator_impact([{"operator": "BFBC"}, {"operator": "FBRI"}])
    assert "may be incomplete" in mixed and "First Bristol" in mixed
