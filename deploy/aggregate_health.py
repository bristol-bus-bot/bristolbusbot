#!/usr/bin/env python3
"""Write the internal estate snapshot and notify only on incident transitions."""
from __future__ import annotations

import gzip
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import urllib.request
from collections import deque
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo


STATE = Path("/var/lib/bristolbusbot/monitoring")
LIVE_DB = Path("/var/lib/bristolbusbot/collector/live.db")
AUDIT_DB = Path("/var/lib/bristolbusbot/collector/audit.db")
BOT_DB = Path("/var/lib/bristolbusbot/bot/app_data.db")
BOT_PUBLICATIONS = Path(
    "/var/lib/bristolbusbot/bot/editorial-usage.json.publications.json.report.json")
# Four posts in a row (about 80 minutes) that the AI writer could not write.
WRITER_FAILING_POSTS = 4
WRITER_WINDOW_HOURS = 2
SOCIAL_DB = Path("/var/lib/bristolbusbot/social/social.db")
SOCIAL_CONFIG = Path("/etc/bristolbusbot/social.env")
SOCIAL_TOKEN = Path("/etc/bristolbusbot/social-slack.token")
SOCIAL_LIVE_MARKER = Path("/etc/bristolbusbot/social-live-enabled")
DATA_HEALTH_REPORT = Path(
    "/var/lib/bristolbusbot/monitoring/data-health.json")
COLLECTOR_ANOMALY_REPORT = Path(
    "/var/lib/bristolbusbot/monitoring/collector-anomaly/latest.json")
FLEET_REFRESH_MARKER = Path("/etc/bristolbusbot/fleet-refresh-enabled")
FLEET_PROMOTION_STATE = Path(
    "/var/lib/bristolbusbot/monitoring/enrichment-fleet-promotion.json")
FLEET_SHADOW_REPORT = Path(
    "/var/lib/bristolbusbot/monitoring/fleet-shadow.json")
FLEET_MAX_AGE_HOURS = 24 * 8
LOCALITY_PROMOTION_STATE = Path(
    "/var/lib/bristolbusbot/monitoring/enrichment-localities-promotion.json")
LOCALITY_SHADOW_REPORT = Path(
    "/var/lib/bristolbusbot/monitoring/locality-shadow.json")
LOCALITY_REFRESH_MARKER = Path(
    "/etc/bristolbusbot/locality-refresh-enabled")
BLURB_GENERATION_MARKER = Path(
    "/etc/bristolbusbot/blurb-generation-enabled")
BLURB_PENDING = Path("/var/lib/bristolbusbot/blurb-pending/pending.json")
BLURB_APPROVAL = Path("/var/lib/bristolbusbot/blurb-pending/approval.json")
BLURB_USAGE = Path("/var/lib/bristolbusbot/monitoring/blurb-usage.json")
BLURB_MAX_AGE_HOURS = 24 * 2  # the check runs daily
REMOTE_HOME = Path(os.environ.get("BBB_REMOTE_HOME", Path.home()))
PUBLISHED = REMOTE_HOME / "bus-audit-repo/docs/audit_data.json"
WEBHOOK = REMOTE_HOME / ".config/busbot-alerts/webhook"
# One line, https://ntfy.sh/<private topic>: the topic Tom's phone subscribes
# to. Separate from the home board's topic, so alerts don't appear on it.
# Anyone who knows a topic can read it, so the phone only ever gets the state
# ("needs your attention"); the details stay in Slack.
PHONE_TOPIC = REMOTE_HOME / ".config/busbot-alerts/ntfy"
# Reviewed, dated corrections for known BODS faults, as shipped in the current
# pipeline release (pipeline/source_corrections.json in the repository).
SOURCE_CORRECTIONS = REMOTE_HOME / "bristolbusbot/current/pipeline/source_corrections.json"
TIMETABLE_ALLOWANCES = Path("/usr/local/libexec/bristolbusbot-timetable/timetable_allowances.json")
LIVE_TIMETABLE_SUMMARY = "live-timetable-summary.json.gz"
# The live timetable and the size the Pi accepts (timetable_delivery's
# MAX_DATABASE_BYTES; a test keeps the two equal). For the size trend (#130).
LIVE_TIMETABLE = Path("/var/lib/bristolbusbot/pipeline/timetable.db")
TIMETABLE_LIMIT_BYTES = 256 * 1024 * 1024
SERVICES = ("bbb-site.service", "bbb-collector.service", "bbb-bot.service",
            "bbb-tunnel.service")
JOB_MAX_AGE_HOURS = {
    "backup": 27,
    "backup-check": 24 * 8,
    "audit-rollup": 30,
    "audit-publish": 30,
    "audit-snapshot": 30,
    "staleness": 2,
    # The human digest runs once each morning. Allow one missed-day window
    # before opening an incident.
    "digest": 30,
    "data-health": 30,
    "collector-anomaly": 30,
}
TIMETABLE_DELIVERY_STATE = Path(
    "/var/lib/bristolbusbot/timetable-shadow/state.json")
TIMETABLE_PROMOTION_MARKER = Path(
    "/etc/bristolbusbot/timetable-promotion-enabled")
TIMETABLE_PROMOTION_STATE = STATE / "timetable-promotion.json"
TIMETABLE_TOKEN_WARNING_DAYS = 30
TIMETABLE_TOKEN_URGENT_DAYS = 7
# Written by bbb-configure-timetable-delivery when a token is installed. It
# holds only the expiry date, so it is the freshest source after a renewal.
TIMETABLE_DELIVERY_ENV = Path("/etc/bristolbusbot/timetable-delivery.env")
# Reminders that need action soon but do not mean anything is broken now.
# They stay visible in health.json, Slack and the digest, but the health
# unit only reports failure for real errors.
WARNING_ISSUES = frozenset({
    "feed:positions",
    "credential:timetable-token-renewal-due",
    "timetable:provisional-holiday-due",
    "timetable:operator-missing",
    "timetable:allowance-still-needed",
})
BRISTOL_TZ = ZoneInfo("Europe/London")
TIMETABLE_RUN_URL = (
    "https://github.com/bristol-bus-bot/bristolbusbot/actions/runs/{}")
EDITORIAL_STATE = Path("/var/lib/bristolbusbot-editorial/state.json")
EDITORIAL_CONTEXT = Path(os.getenv(
    "BBB_EDITORIAL_CONTEXT", "/var/lib/bristolbusbot-editorial/editorial-context.json"))
EDITORIAL_FILE_URL = (
    "https://github.com/bristol-bus-bot/bristolbusbot/blob/main/"
    "bot/data/editorial-context.json")


def token_expiry_issue(days: float) -> str | None:
    if days <= TIMETABLE_TOKEN_URGENT_DAYS:
        return "credential:timetable-token-expiry"
    if days <= TIMETABLE_TOKEN_WARNING_DAYS:
        return "credential:timetable-token-renewal-due"
    return None


def installed_token_expiry() -> datetime | None:
    """Expiry recorded when the current timetable token was installed."""
    try:
        text = TIMETABLE_DELIVERY_ENV.read_text(encoding="utf-8")
    except OSError:
        return None
    for line in text.splitlines():
        key, separator, value = line.partition("=")
        if separator and key.strip() == "BBB_GITHUB_TOKEN_EXPIRES_UTC":
            try:
                expires = datetime.fromisoformat(
                    value.strip().strip("'\"").replace("Z", "+00:00"))
            except ValueError:
                return None
            return expires if expires.tzinfo else expires.replace(tzinfo=timezone.utc)
    return None


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def atomic_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o750)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary_path = Path(temporary)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary_path, 0o640)
        os.replace(temporary_path, path)
    finally:
        temporary_path.unlink(missing_ok=True)


def age_seconds(value: str) -> float:
    seen = datetime.fromisoformat(value)
    if seen.tzinfo is None:
        seen = seen.replace(tzinfo=timezone.utc)
    return (utcnow() - seen.astimezone(timezone.utc)).total_seconds()


def service_checks() -> tuple[dict, list[str]]:
    checks, issues = {}, []
    for unit in SERVICES:
        result = subprocess.run(
            ["systemctl", "is-active", unit], capture_output=True,
            text=True, check=False)
        active = result.stdout.strip() == "active"
        checks[unit] = "active" if active else result.stdout.strip() or "unknown"
        if not active:
            issues.append(f"service:{unit}")
    return checks, issues


def feed_gaps(rows, now: datetime) -> dict:
    """Find sustained failures and sudden losses of fresh positions separately.

    Poll counts cover the whole feed for stale records, but only the local
    area for candidates. A rise in stale records is supporting evidence, not
    proof that any particular operator stopped sending positions.
    """
    recent = deque(maxlen=6)
    baseline = None
    previous = None
    low_since = failed_since = None
    loss = None
    failed_count = 0
    failed_runs = []
    losses = []
    for timestamp, ok, local, stale in rows:
        at = datetime.fromisoformat(timestamp)
        if previous is not None and (at - previous).total_seconds() > 90:
            # A missing log interval isn't evidence of a sustained problem.
            recent.clear()
            baseline = low_since = failed_since = loss = None
        previous = at
        if not ok:
            if failed_since is None:
                failed_since, failed_count = at, 0
            failed_count += 1
            if failed_count == 7:  # about three minutes of failed polls
                failed_runs.append({"start": failed_since.isoformat()})
            if failed_count >= 7:
                failed_runs[-1].update(end=at.isoformat(), count=failed_count)
            recent.clear()
            # Preserve a confirmed loss across a download outage. A failed
            # poll can neither confirm a new loss nor show a recovery.
            if loss is None:
                baseline = low_since = None
            continue

        failed_since = None
        if baseline is None and len(recent) == recent.maxlen:
            baseline = sorted(recent)[2]  # lower median tolerates a drop in two steps
        if (baseline and baseline[0] >= 30 and local * 4 <= baseline[0]
                and stale - baseline[1] >= (baseline[0] - local) * 0.7):
            if low_since is None:
                low_since = at
            if loss is None and (at - low_since).total_seconds() >= 180:
                loss = {"start": low_since.isoformat(), "before": baseline[0]}
                losses.append(loss)
            if loss is not None:
                loss.update(end=at.isoformat(), local=local)
        else:
            if loss is not None and local * 2 >= loss["before"]:
                loss["recovered_at"] = at.isoformat()
            if low_since is not None:
                recent.clear()
            baseline = low_since = loss = None
            recent.append((local, stale))

    current = previous is not None and 0 <= (now - previous).total_seconds() <= 90
    return {"position_losses": losses, "download_failures": failed_runs,
            "log_current": current,
            "active_loss": current and loss is not None}


def recent_feed_gaps() -> dict:
    """Read one bounded day of indexed counts, never individual vehicle rows."""
    now = utcnow()
    try:
        db = sqlite3.connect(AUDIT_DB.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
        try:
            rows = db.execute(
                "SELECT poll_at, ok, candidates, stale FROM poll_log "
                "WHERE poll_at >= ? AND poll_at <= ? ORDER BY poll_at DESC LIMIT 3600",
                ((now - timedelta(days=1)).isoformat(), now.isoformat())).fetchall()
        finally:
            db.close()
        if rows:
            return feed_gaps(reversed(rows), now)
    except (OSError, sqlite3.Error, TypeError, ValueError):
        pass
    return {"unavailable": True}


def feed_gap_notes(gaps: dict) -> list[str]:
    notes = []
    for key, label in (("position_losses", "Sudden drops in fresh local bus positions"),
                       ("download_failures", "Runs of failed bus feed downloads")):
        runs = gaps.get(key)
        if not runs:
            continue
        last = runs[-1]
        start = datetime.fromisoformat(last["start"]).astimezone(BRISTOL_TZ)
        end = datetime.fromisoformat(last["end"]).astimezone(BRISTOL_TZ)
        detail = (f"{last['before']} down to {last['local']}" if key == "position_losses"
                  else f"{last['count']} failed polls")
        recovery = ""
        if last.get("recovered_at"):
            when = datetime.fromisoformat(last["recovered_at"]).astimezone(BRISTOL_TZ)
            recovery = f" Fresh positions returned at {when:%H:%M} UK time."
        notes.append(f"{label} in the last 24 hours: {len(runs)}. "
                     f"Last recorded {start:%d %b %H:%M} to {end:%H:%M} ({detail}).{recovery}")
    return notes


def sqlite_value(path: Path, query: str):
    connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        row = connection.execute(query).fetchone()
        return row[0] if row else None
    finally:
        connection.close()


def boot_started_at() -> datetime | None:
    try:
        for line in Path('/proc/stat').read_text().splitlines():
            if line.startswith('btime '):
                return datetime.fromtimestamp(int(line.split()[1]), timezone.utc)
    except (OSError, ValueError, IndexError):
        pass
    return None


def _running_state(
    started_at_raw: object,
    *units: str,
    template_glob: str | None = None,
) -> tuple[bool, str | None]:
    """Report whether a job recorded as ``running`` is actually dead."""
    boot = boot_started_at()
    if started_at_raw and boot is not None:
        try:
            started_at = datetime.fromisoformat(
                str(started_at_raw).replace("Z", "+00:00"))
        except ValueError:
            started_at = None
        if started_at is not None and started_at.tzinfo is not None \
                and started_at < boot:
            return True, "interrupted_by_restart"

    saw_loaded = False
    for unit in units:
        try:
            proc = subprocess.run(
                ["systemctl", "show", unit, "-p", "LoadState", "-p", "ActiveState"],
                capture_output=True, text=True, check=False, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            return False, None
        props = dict(
            line.split("=", 1)
            for line in (getattr(proc, "stdout", "") or "").splitlines()
            if "=" in line
        )
        if props.get("LoadState") != "loaded":
            continue
        saw_loaded = True
        if props.get("ActiveState") not in {"inactive", "failed"}:
            return False, None

    if template_glob:
        prefix, star, suffix = template_glob.partition("*")
        if not star or not prefix:
            return False, None
        probe_unit = f"{prefix}auto{suffix}"
        try:
            probe = subprocess.run(
                ["systemctl", "show", probe_unit, "-p", "LoadState", "-p", "ActiveState"],
                capture_output=True, text=True, check=False, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            return False, None
        props = dict(
            line.split("=", 1)
            for line in (getattr(probe, "stdout", "") or "").splitlines()
            if "=" in line
        )
        if props.get("LoadState") == "loaded":
            saw_loaded = True
            if props.get("ActiveState") in {
                    "active", "activating", "reloading", "deactivating"}:
                return False, None
            try:
                listed = subprocess.run(
                    ["systemctl", "list-units", "--plain", "--no-legend",
                     "--state=active,activating,reloading", template_glob],
                    capture_output=True, text=True, check=False, timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                return False, None
            if getattr(listed, "returncode", 0) != 0:
                return False, None
            for line in (getattr(listed, "stdout", "") or "").splitlines():
                parts = line.split()
                if parts and parts[0].startswith(prefix) \
                        and parts[0].endswith(suffix):
                    return False, None

    if saw_loaded:
        return True, "ended_without_result"
    return False, None


def job_checks() -> tuple[dict, list[str]]:
    checks, issues = {}, []
    boot = boot_started_at()
    for name, maximum_hours in JOB_MAX_AGE_HOURS.items():
        path = STATE / "jobs" / f"{name}.json"
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            result = payload.get('last_result')
            interrupted = False
            started = payload.get('last_started_at')
            if result == 'running' and started and boot:
                started_at = datetime.fromisoformat(started.replace('Z', '+00:00'))
                interrupted = started_at.tzinfo is not None and started_at < boot
                if interrupted:
                    result = 'interrupted'
            ended_without_result = False
            if result == 'running':
                try:
                    unit = subprocess.run(
                        ['systemctl', 'show', f'bbb-{name}.service',
                         '-p', 'LoadState', '-p', 'ActiveState'],
                        capture_output=True, text=True, check=False, timeout=5)
                    props = dict(line.split('=', 1) for line in unit.stdout.splitlines()
                                 if '=' in line)
                    ended_without_result = (props.get('LoadState') == 'loaded' and
                                            props.get('ActiveState') in {'inactive', 'failed'})
                    if ended_without_result:
                        result = 'interrupted'
                except (OSError, subprocess.TimeoutExpired):
                    pass
            success = payload.get("last_success_at")
            age_h = age_seconds(success) / 3600 if success else None
            healthy = (result not in {"failure", "interrupted"} and
                       age_h is not None and age_h <= maximum_hours)
            checks[name] = {
                "result": result,
                "last_success_at": success,
                "age_hours": round(age_h, 2) if age_h is not None else None,
            }
            if result == "failure":
                checks[name].update({
                    key: payload[key] for key in (
                        "failure_code", "failure_reason", "last_failure_at",
                        "consecutive_failures") if payload.get(key) is not None})
            if interrupted:
                checks[name].update(
                    failure_code='interrupted_by_restart',
                    interrupted_at=boot.isoformat(),
                    summary='Job was interrupted by a Pi restart')
            elif ended_without_result:
                checks[name].update(
                    failure_code='interrupted_without_result',
                    summary='Job stopped without recording a result')
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            healthy = False
            checks[name] = {"result": "missing", "error": str(exc)}
        if not healthy:
            issues.append(f"job:{name}")
    return checks, issues


def timetable_delivery_check() -> tuple[dict, list[str]]:
    enabled = subprocess.run(
        ["systemctl", "is-enabled", "bbb-timetable-shadow.timer"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        check=False).returncode == 0
    if not enabled:
        return {"status": "disabled"}, []
    issues: list[str] = []
    result: dict[str, object] = {"status": "enabled"}
    job_path = STATE / "jobs" / "timetable-shadow.json"
    try:
        job = json.loads(job_path.read_text(encoding="utf-8"))
        last_result = job.get("last_result")
        last_ok = (job.get("last_skipped_at")
                   if last_result == "skipped" else job.get("last_success_at"))
        age_h = age_seconds(last_ok) / 3600 if last_ok else None
        result["job"] = {
            "result": last_result,
            "last_ok_at": last_ok,
            "last_success_at": job.get("last_success_at"),
            "last_skipped_at": job.get("last_skipped_at"),
            "age_hours": round(age_h, 2) if age_h is not None else None,
            "failure_code": job.get("failure_code"),
            "last_started_at": job.get("last_started_at"),
            "last_finished_at": job.get("last_finished_at"),
            "last_failure_at": job.get("last_failure_at"),
        }
        if last_result == "failure" or age_h is None or age_h > 30:
            issues.append("job:timetable-shadow")
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        result["job"] = {"result": "missing", "error": str(exc)}
        issues.append("job:timetable-shadow")

    try:
        state = json.loads(TIMETABLE_DELIVERY_STATE.read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            raise ValueError("delivery state is not an object")
        result["last_attempt"] = (
            state.get("last_attempt") or state.get("last_shadow_attempt"))
        result["last_success"] = state.get("last_success")
    except (OSError, json.JSONDecodeError, ValueError, TypeError) as exc:
        state = {}
        result["last_attempt"] = {"outcome": "missing", "error": str(exc)}

    try:
        # Prefer the installed record: the delivery state only learns about a
        # renewed token the next time the daily check runs.
        expires = installed_token_expiry()
        source = "installed"
        if expires is None:
            expires = datetime.fromisoformat(
                str(state["token_expires_utc"]).replace("Z", "+00:00"))
            source = "delivery_state"
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        days = (expires.astimezone(timezone.utc) - utcnow()).total_seconds() / 86400
        result["token"] = {
            "expires_utc": expires.astimezone(timezone.utc).isoformat(),
            "days_remaining": round(days, 1),
            "source": source,
        }
        issue = token_expiry_issue(days)
        if issue:
            issues.append(issue)
    except (OSError, KeyError, json.JSONDecodeError, ValueError, TypeError) as exc:
        result["token"] = {"status": "missing", "error": str(exc)}
        issues.append("credential:timetable-token-expiry")
    return result, issues


def timetable_promotion_check() -> tuple[dict, list[str]]:
    marker = TIMETABLE_PROMOTION_MARKER
    if not marker.exists() and not marker.is_symlink():
        return {"status": "disabled"}, []
    issues: list[str] = []
    result: dict[str, object] = {"status": "enabled"}
    try:
        details = marker.lstat()
        safe = (not marker.is_symlink() and marker.is_file())
        if os.name != "nt":
            safe = (safe and details.st_uid == 0
                    and (details.st_mode & 0o777) == 0o644)
        if not safe:
            raise OSError("automatic-promotion marker is unsafe")
    except OSError as exc:
        result["marker"] = {"status": "unsafe", "error": str(exc)}
        return result, ["job:timetable-promote"]

    job_path = STATE / "jobs" / "timetable-promote.json"
    try:
        job = json.loads(job_path.read_text(encoding="utf-8"))
        last_result = job.get("last_result")
        last_ok = (job.get("last_skipped_at")
                   if last_result == "skipped" else job.get("last_success_at"))
        age_h = age_seconds(last_ok) / 3600 if last_ok else None
        result["job"] = {
            "result": last_result,
            "last_ok_at": last_ok,
            "last_success_at": job.get("last_success_at"),
            "last_skipped_at": job.get("last_skipped_at"),
            "age_hours": round(age_h, 2) if age_h is not None else None,
            "failure_code": job.get("failure_code"),
            "last_started_at": job.get("last_started_at"),
            "last_finished_at": job.get("last_finished_at"),
            "last_failure_at": job.get("last_failure_at"),
        }
        if last_result == "failure":
            issues.append("job:timetable-promote")
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        result["job"] = {"result": "missing", "error": str(exc)}
        issues.append("job:timetable-promote")

    detail_path = TIMETABLE_PROMOTION_STATE
    try:
        document = json.loads(detail_path.read_text(encoding="utf-8"))
        detail = document.get("last_attempt")
        if not isinstance(detail, dict):
            detail = document
        outcome = detail.get("outcome")
        finished = detail.get("finished_at")
        age_h = age_seconds(finished) / 3600 if finished else None
        result["last_attempt"] = {
            "outcome": outcome,
            "mode": detail.get("mode"),
            "started_at": detail.get("started_at"),
            "finished_at": finished,
            "age_hours": round(age_h, 2) if age_h is not None else None,
            "run_id": detail.get("run_id"),
            "commit": detail.get("commit"),
            "database_sha256": detail.get("database_sha256"),
            "previous_sha256": detail.get("previous_sha256"),
            "duration_seconds": detail.get("duration_seconds"),
            "validation": detail.get("validation"),
            "tnds_status": detail.get("tnds_status"),
            "failure_code": detail.get("failure_code"),
            "error": detail.get("error"),
            "recovery_healthy": detail.get("recovery_healthy"),
            "context": detail.get("context"),
            "attempt_id": detail.get("attempt_id"),
        }
        accepted = document.get("last_accepted")
        if isinstance(accepted, dict):
            result["last_accepted"] = accepted
            provisional = accepted.get('provisional_coverage', [])
            result['provisional_coverage'] = provisional
            today = utcnow().astimezone(ZoneInfo('Europe/London')).date().isoformat()
            if any(item.get('review_by', '0000') <= today for item in provisional):
                issues.append('timetable:provisional-holiday-due')
            missing = accepted.get('missing_operators', [])
            missing = [item for item in missing if isinstance(item, dict)] \
                if isinstance(missing, list) else []
            result['missing_operators'] = missing
            if missing:
                issues.append('timetable:operator-missing')
        elif document.get("last_accepted_run_id"):
            result["last_accepted"] = {
                "run_id": document.get("last_accepted_run_id"),
                "accepted_at": document.get("last_accepted_at"),
                "database_sha256": document.get("database_sha256"),
                "commit": document.get("commit"),
            }
        if outcome not in {"accepted", "no_change"}:
            issues.append("job:timetable-promote")
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        result["last_attempt"] = {"outcome": "missing", "error": str(exc)}
        issues.append("job:timetable-promote")
    return result, issues


def _attempt_identity(attempt: object) -> tuple[str, str]:
    if not isinstance(attempt, dict):
        return "", ""
    return (
        str(attempt.get("run_id") or ""),
        str(attempt.get("database_sha256") or ""),
    )


def _not_older(left: object, right: object) -> bool:
    """Return whether left is at/after right without inventing missing state."""
    if not left or not right:
        return True
    try:
        left_time = datetime.fromisoformat(str(left).replace("Z", "+00:00"))
        right_time = datetime.fromisoformat(str(right).replace("Z", "+00:00"))
        if left_time.tzinfo is None:
            left_time = left_time.replace(tzinfo=timezone.utc)
        if right_time.tzinfo is None:
            right_time = right_time.replace(tzinfo=timezone.utc)
        return left_time.astimezone(timezone.utc) >= right_time.astimezone(timezone.utc)
    except ValueError:
        return True


# A live file this much newer than the last automatic acceptance was put on
# by hand (push.py --timetable). Automatic promotion records its acceptance
# after the file is in place, so it never trips this.
HAND_INSTALL_MARGIN_S = 600


def newest_accepted(accepted: object, live: Path | None = None) -> object:
    """The automatic acceptance, or the live file's install if that is newer.

    ``push.py --timetable`` replaces the live file without touching the
    automatic promotion record, so the daily message kept the older date.
    The live file's modification time is when it was uploaded."""
    live = live or LIVE_TIMETABLE
    try:
        installed = datetime.fromtimestamp(live.stat().st_mtime, timezone.utc)
    except OSError:
        return accepted
    known = accepted.get("accepted_at") if isinstance(accepted, dict) else None
    if known:
        try:
            when = datetime.fromisoformat(str(known).replace("Z", "+00:00"))
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
        except ValueError:
            when = None
        if when is not None and                 (installed - when).total_seconds() <= HAND_INSTALL_MARGIN_S:
            return accepted
    return {"accepted_at": installed.isoformat(), "source": "by_hand",
            "automatic": accepted if isinstance(accepted, dict) else None}


def timetable_automation_check() -> tuple[dict, list[str]]:
    """Correlate shadow and promotion as one causal transaction."""
    delivery, delivery_issues = timetable_delivery_check()
    promotion, promotion_issues = timetable_promotion_check()
    promotion = dict(promotion)
    if "last_accepted" in promotion or LIVE_TIMETABLE.exists():
        promotion["last_accepted"] = newest_accepted(
            promotion.get("last_accepted"))
    provisional_issues = [item for item in promotion_issues
                          if item in {'timetable:provisional-holiday-due',
                                      'timetable:operator-missing'}]
    result: dict[str, object] = {
        "status": "idle",
        "delivery": delivery,
        "promotion": promotion,
        "last_accepted": promotion.get("last_accepted"),
    }
    if delivery.get("status") == "disabled":
        result["status"] = "disabled"
        result["next_action"] = "timer disabled"
        return result, provisional_issues

    issues: list[str] = [
        issue for issue in delivery_issues
        if issue.startswith("credential:")
    ]
    issues.extend(provisional_issues)
    delivery_job = delivery.get("job")
    delivery_job = delivery_job if isinstance(delivery_job, dict) else {}
    delivery_attempt = delivery.get("last_attempt")
    delivery_attempt = delivery_attempt if isinstance(delivery_attempt, dict) else {}
    promotion_job = promotion.get("job")
    promotion_job = promotion_job if isinstance(promotion_job, dict) else {}
    promotion_attempt = promotion.get("last_attempt")
    promotion_attempt = promotion_attempt if isinstance(promotion_attempt, dict) else {}
    result["last_attempt"] = delivery_attempt

    marker = promotion.get("marker")
    if isinstance(marker, dict) and marker.get("status") == "unsafe":
        result.update({
            "status": "failed",
            "phase": "promotion",
            "last_attempt": {
                "outcome": "failure",
                "finished_at": utcnow().isoformat(),
                "failure_code": "unsafe_promotion_marker",
                "context": {"phase": "promotion"},
            },
            "promotion_expected": False,
            "summary": "automatic promotion marker is unsafe",
            "next_action": "repair or remove the promotion marker",
        })
        issues.append("job:timetable-automation")
        return result, sorted(set(issues))

    token = delivery.get("token")
    if isinstance(token, dict):
        days = token.get("days_remaining")
        issue = token_expiry_issue(days) if isinstance(days, (int, float)) else None
        if issue:
            issues.append(issue)

    # The recorded-job wrapper changes to ``running`` before the shadow
    # transaction has written its new detailed result. A health pass can land
    # in that small window; the old attempt must not be reclassified as a new
    # failure while the scheduled update is still in progress.
    if delivery_job.get("result") == "running":
        stale, reason = _running_state(
            delivery_job.get("last_started_at")
            or delivery_attempt.get("started_at"),
            "bbb-timetable-shadow-auto.service",
            template_glob="bbb-timetable-shadow@*.service",
        )
        if stale:
            failure_code = (
                "interrupted_by_restart"
                if reason == "interrupted_by_restart"
                else "shadow_interrupted"
            )
            boot = (
                boot_started_at()
                if reason == "interrupted_by_restart"
                else None
            )
            finished_at = (
                (boot.isoformat() if boot is not None else None)
                or delivery_job.get("last_started_at")
                or delivery_attempt.get("started_at")
                or delivery_job.get("last_finished_at")
                or utcnow().isoformat()
            )
            result.update({
                "status": "failed",
                "phase": "shadow",
                "failure_code": failure_code,
                "last_attempt": {
                    "outcome": "failure",
                    "run_id": delivery_attempt.get("run_id"),
                    "database_sha256": delivery_attempt.get("database_sha256"),
                    "finished_at": finished_at,
                    "failure_code": failure_code,
                    "context": {"phase": "shadow"},
                },
                "promotion_expected": False,
                "summary": (
                    "scheduled timetable check was interrupted by a restart"
                    if reason == "interrupted_by_restart"
                    else "scheduled timetable check stopped without recording a result"
                ),
                "next_action": "fresh delivery at the next due check",
            })
            issues.append("job:timetable-automation")
            return result, sorted(set(issues))
        result.update({
            "status": "pending",
            "phase": "shadow",
            "promotion_expected": False,
            "summary": "scheduled timetable check is running",
            "next_action": "wait for the bounded transaction",
        })
        return result, sorted(set(issues))

    if delivery_job.get("result") == "failure" \
            or delivery_attempt.get("outcome") == "failure":
        recorded_failure = delivery_attempt.get("outcome") == "failure" \
            and delivery_job.get("failure_code") != "lock_timeout"
        failure_attempt = delivery_attempt if recorded_failure else {
            "outcome": "failure",
            "run_id": delivery_attempt.get("run_id"),
            "database_sha256": delivery_attempt.get("database_sha256"),
            "finished_at": delivery_job.get("last_failure_at")
            or delivery_job.get("last_finished_at"),
            "failure_code": delivery_job.get("failure_code")
            or delivery_attempt.get("failure_code")
            or "shadow_wrapper_failed",
            "context": {"phase": "shadow"},
        }
        result.update({
            "status": "failed",
            "phase": "shadow",
            "last_attempt": failure_attempt,
            "promotion_expected": False,
            "summary": "promotion not attempted; existing timetable retained",
            "next_action": "fresh delivery at the next due check",
        })
        issues.append("job:timetable-automation")
        return result, sorted(set(issues))

    job_age = delivery_job.get("age_hours")
    if job_age is None or (isinstance(job_age, (int, float)) and job_age > 30):
        result.update({
            "status": "overdue",
            "phase": "shadow",
            "promotion_expected": False,
            "summary": "timetable delivery check is overdue",
            "next_action": "inspect the shadow timer",
        })
        issues.append("job:timetable-automation")
        return result, sorted(set(issues))

    if delivery_job.get("result") == "skipped":
        result.update({
            "status": "idle",
            "phase": "cooldown",
            "promotion_expected": False,
            "summary": "recent successful delivery; no new promotion required",
            "next_action": "next scheduled due check",
        })
        return result, sorted(set(issues))

    if delivery_attempt.get("outcome") != "success":
        result.update({
            "status": "idle",
            "phase": "waiting",
            "promotion_expected": False,
            "summary": "no completed timetable candidate is awaiting promotion",
            "next_action": "next scheduled due check",
        })
        return result, sorted(set(issues))

    delivery_identity = _attempt_identity(delivery_attempt)
    promotion_identity = _attempt_identity(promotion_attempt)
    promotion_failed_after_delivery = (
        promotion_job.get("result") == "failure"
        and _not_older(
            promotion_job.get("last_failure_at")
            or promotion_job.get("last_finished_at"),
            delivery_attempt.get("finished_at"),
        )
    )
    if promotion_failed_after_delivery:
        detailed_failure = (
            delivery_identity == promotion_identity
            and promotion_attempt.get("outcome") in {
                "rejected", "rolled_back", "rollback_failed"}
        )
        failure_attempt = promotion_attempt if detailed_failure else {
            "outcome": "failure",
            "run_id": delivery_attempt.get("run_id"),
            "database_sha256": delivery_attempt.get("database_sha256"),
            "finished_at": promotion_job.get("last_failure_at")
            or promotion_job.get("last_finished_at"),
            "failure_code": promotion_job.get("failure_code")
            or "promotion_wrapper_failed",
            "context": {"phase": "promotion"},
        }
        result.update({
            "status": "failed",
            "phase": "promotion",
            "promotion_expected": False,
            "last_attempt": failure_attempt,
            "summary": "the correlated promotion job failed",
            "next_action": "inspect the correlated promotion job",
        })
        issues.append("job:timetable-automation")
        return result, sorted(set(issues))
    if delivery_identity != promotion_identity:
        if delivery_attempt.get("mode") == "attended":
            result.update({
                "status": "idle",
                "phase": "attended_shadow",
                "promotion_expected": False,
                "summary": "attended shadow validated; production is unchanged",
                "next_action": "review the run/hash before explicit attended promotion",
            })
            return result, sorted(set(issues))
        finished = delivery_attempt.get("finished_at")
        age_h = age_seconds(str(finished)) / 3600 if finished else None
        if age_h is not None and age_h <= 1:
            if promotion_job.get("result") == "running" \
                    and promotion_job.get("last_started_at") \
                    and _not_older(promotion_job.get("last_started_at"), finished):
                stale, reason = _running_state(
                    promotion_job.get("last_started_at"),
                    template_glob="bbb-timetable-promote@*.service",
                )
                if stale:
                    failure_code = reason or "ended_without_result"
                    boot = (
                        boot_started_at()
                        if failure_code == "interrupted_by_restart"
                        else None
                    )
                    finished_at = (
                        (boot.isoformat() if boot is not None else None)
                        or promotion_job.get("last_started_at")
                        or utcnow().isoformat()
                    )
                    result.update({
                        "status": "failed",
                        "phase": "promotion",
                        "promotion_expected": False,
                        "failure_code": failure_code,
                        "last_attempt": {
                            "outcome": "failure",
                            "run_id": delivery_attempt.get("run_id"),
                            "database_sha256": delivery_attempt.get("database_sha256"),
                            "finished_at": finished_at,
                            "failure_code": failure_code,
                            "context": {"phase": "promotion"},
                        },
                        "summary": (
                            "correlated promotion job was interrupted by a restart"
                            if failure_code == "interrupted_by_restart"
                            else "correlated promotion job stopped without recording a result"
                        ),
                        "next_action": "inspect the correlated promotion job",
                    })
                    issues.append("job:timetable-automation")
                    return result, sorted(set(issues))
            result.update({
                "status": "pending",
                "phase": "promotion",
                "promotion_expected": True,
                "summary": "validated candidate is awaiting its correlated promotion result",
                "next_action": "promotion transaction in progress or queued",
            })
            return result, sorted(set(issues))
        result.update({
            "status": "failed",
            "phase": "promotion",
            "promotion_expected": True,
            "last_attempt": {
                "outcome": "failure",
                "run_id": delivery_attempt.get("run_id"),
                "database_sha256": delivery_attempt.get("database_sha256"),
                "finished_at": promotion_job.get("last_ok_at")
                or delivery_attempt.get("finished_at"),
                "failure_code": promotion_job.get("failure_code")
                or "promotion_record_mismatch",
                "context": {"phase": "promotion"},
            },
            "summary": "promotion result does not match the validated candidate",
            "next_action": "inspect the correlated promotion job",
        })
        issues.append("job:timetable-automation")
        return result, sorted(set(issues))

    result["last_attempt"] = promotion_attempt
    outcome = promotion_attempt.get("outcome")
    if outcome in {"accepted", "no_change"}:
        result.update({
            "status": "healthy",
            "phase": "complete",
            "promotion_expected": False,
            "summary": "latest validated candidate completed safely",
            "next_action": "next scheduled due check",
        })
    elif outcome == "running":
        stale, reason = _running_state(
            promotion_attempt.get("started_at"),
            template_glob="bbb-timetable-promote@*.service",
        )
        if not stale and promotion_job.get("result") == "running":
            stale, reason = _running_state(
                promotion_job.get("last_started_at"),
                template_glob="bbb-timetable-promote@*.service",
            )
        if stale:
            failure_code = reason or "ended_without_result"
            boot = (
                boot_started_at()
                if failure_code == "interrupted_by_restart"
                else None
            )
            finished_at = (
                (boot.isoformat() if boot is not None else None)
                or promotion_attempt.get("started_at")
                or promotion_job.get("last_started_at")
                or utcnow().isoformat()
            )
            failed_attempt = dict(promotion_attempt)
            failed_attempt.update({
                "outcome": "failure",
                "finished_at": failed_attempt.get("finished_at") or finished_at,
                "failure_code": failure_code,
                "context": {"phase": "promotion"},
            })
            result.update({
                "status": "failed",
                "phase": "promotion",
                "promotion_expected": False,
                "failure_code": failure_code,
                "last_attempt": failed_attempt,
                "summary": (
                    "correlated promotion transaction was interrupted by a restart"
                    if failure_code == "interrupted_by_restart"
                    else "correlated promotion transaction stopped without recording a result"
                ),
                "next_action": "inspect the correlated promotion job",
            })
            issues.append("job:timetable-automation")
        else:
            result.update({
                "status": "pending",
                "phase": "promotion",
                "promotion_expected": True,
                "summary": "correlated promotion transaction is running",
                "next_action": "wait for the bounded transaction",
            })
    else:
        result.update({
            "status": "failed",
            "phase": "promotion",
            "promotion_expected": False,
            "summary": "candidate promotion was refused or rolled back",
            "next_action": "review the recorded failure before another candidate",
        })
        issues.append("job:timetable-automation")
    return result, sorted(set(issues))


EDITORIAL_FETCH_FAILURES_TOLERATED = 1


def editorial_refresh_check() -> tuple[dict, list[str]]:
    enabled = subprocess.run(
        ["systemctl", "is-enabled", "bbb-editorial-refresh.timer"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        check=False).returncode == 0
    if not enabled:
        return {"status": "disabled"}, ["job:editorial-refresh"]
    result: dict[str, object] = {"status": "enabled"}
    issues: list[str] = []
    for name in ("editorial-fetch", "editorial-promote"):
        path = STATE / "jobs" / f"{name}.json"
        try:
            job = json.loads(path.read_text(encoding="utf-8"))
            last_result = job.get("last_result")
            last_ok = (job.get("last_skipped_at")
                       if last_result == "skipped"
                       else job.get("last_success_at"))
            age_h = age_seconds(last_ok) / 3600 if last_ok else None
            failures = int(job.get("consecutive_failures") or 0)
            result[name] = {
                "result": last_result,
                "last_ok_at": last_ok,
                "age_hours": round(age_h, 2) if age_h is not None else None,
                "consecutive_failures": failures,
                "failure_reason": job.get("failure_reason")
                or job.get("failure_code"),
            }
            # The fetch runs every 30 minutes and only reads GitHub, so one
            # failed run (a GitHub blip) heals itself at the next run and the
            # live information is untouched. Alert from the second failure
            # in a row, or when there has been no good run for two hours.
            allowed = EDITORIAL_FETCH_FAILURES_TOLERATED \
                if name == "editorial-fetch" else 0
            if (last_result == "failure" and failures > allowed) \
                    or age_h is None or age_h > 2:
                issues.append(f"job:{name}")
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            result[name] = {"result": "missing", "error": str(exc)}
            issues.append(f"job:{name}")
    try:
        attempt = json.loads(EDITORIAL_STATE.read_text(encoding="utf-8"))
        result["last_attempt"] = attempt
        outcome = attempt.get("outcome")
        finished = attempt.get("finished_at")
        age_h = age_seconds(finished) / 3600 if finished else None
        if outcome not in {"accepted", "no_change"} \
                or age_h is None or age_h > 2:
            issues.append("job:editorial-promote")
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        result["last_attempt"] = {"outcome": "missing", "error": str(exc)}
        issues.append("job:editorial-promote")
    return result, issues


def _fleet_job(name: str) -> dict[str, object]:
    path = STATE / "jobs" / f"{name}.json"
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            raise ValueError("job record is not an object")
        last_result = value.get("last_result")
        last_ok = (value.get("last_skipped_at")
                   if last_result == "skipped"
                   else value.get("last_success_at"))
        last_finished = value.get("last_finished_at")
        age_from = last_ok or last_finished
        age_h = age_seconds(str(age_from)) / 3600 if age_from else None
        return {
            "result": last_result,
            "last_ok_at": last_ok,
            "last_started_at": value.get("last_started_at"),
            "last_finished_at": last_finished,
            "age_hours": round(age_h, 2) if age_h is not None else None,
            "failure_code": value.get("failure_code"),
        }
    except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
        return {"result": "missing", "error": type(exc).__name__}


def _job_is_actively_running(job: dict[str, object], unit: str) -> bool:
    if job.get("result") != "running":
        return False
    started_raw = job.get("last_started_at")
    started_at: datetime | None = None
    if started_raw:
        try:
            parsed = datetime.fromisoformat(
                str(started_raw).replace("Z", "+00:00"))
        except ValueError:
            parsed = None
        if parsed is not None and parsed.tzinfo is not None:
            started_at = parsed
            boot = boot_started_at()
            if boot is not None and started_at < boot:
                return False
    try:
        proc = subprocess.run(
            ["systemctl", "show", unit, "-p", "LoadState", "-p", "ActiveState"],
            capture_output=True, text=True, check=False, timeout=5)
        props = dict(
            line.split("=", 1)
            for line in (getattr(proc, "stdout", "") or "").splitlines()
            if "=" in line
        )
    except (OSError, subprocess.TimeoutExpired):
        props = {}
    if props.get("LoadState") == "loaded":
        return props.get("ActiveState") in {
            "active", "activating", "reloading", "deactivating"}
    if started_at is not None \
            and (utcnow() - started_at.astimezone(timezone.utc)).total_seconds() > 3600:
        return False
    return True


def _active_or_dead_phase(
    jobs: dict[str, dict[str, object]],
    steps: tuple[tuple[str, str, str], ...],
) -> tuple[str | None, str | None]:
    """Classify any ``running`` step as genuinely active or dead/restarted."""
    dead_phase: str | None = None
    for phase, job_name, unit in steps:
        job = jobs.get(job_name) or {}
        if job.get("result") != "running":
            continue
        if _job_is_actively_running(job, unit):
            return "active", phase
        dead_phase = dead_phase or phase
    if dead_phase is not None:
        return "dead", dead_phase
    return None, None


def fleet_automation_check() -> tuple[dict, list[str]]:
    """Summarise the low-touch weekly fleet refresh as one health contract."""
    if not FLEET_REFRESH_MARKER.exists() \
            and not FLEET_REFRESH_MARKER.is_symlink():
        return {"status": "disabled"}, []
    if FLEET_REFRESH_MARKER.is_symlink() or not FLEET_REFRESH_MARKER.is_file():
        return {
            "status": "failed",
            "failure_code": "unsafe_enable_marker",
        }, ["job:fleet-automation"]

    timer_enabled = subprocess.run(
        ["systemctl", "is-enabled", "bbb-fleet-refresh.timer"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        check=False).returncode == 0
    timer_active = subprocess.run(
        ["systemctl", "is-active", "bbb-fleet-refresh.timer"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        check=False).returncode == 0
    result: dict[str, object] = {
        "status": "pending",
        "timer": {"enabled": timer_enabled, "active": timer_active},
    }
    if not timer_enabled or not timer_active:
        result.update({
            "status": "failed",
            "failure_code": "timer_not_running",
        })
        return result, ["job:fleet-automation"]

    jobs = {
        name: _fleet_job(name)
        for name in ("fleet-refresh", "fleet-stage", "enrichment-promote-fleet")
    }
    result["jobs"] = jobs
    steps = (
        ("refresh", "fleet-refresh", "bbb-fleet-refresh.service"),
        ("stage", "fleet-stage", "bbb-fleet-stage.service"),
        ("promotion", "enrichment-promote-fleet",
         "bbb-enrichment-promote@fleet.service"),
    )
    running_state, running_phase = _active_or_dead_phase(jobs, steps)
    if running_state == "dead":
        result.update({
            "status": "failed",
            "phase": running_phase,
            "failure_code": "refresh_or_promotion_failed",
        })
        return result, ["job:fleet-automation"]
    if any(job.get("result") == "missing" for job in jobs.values()):
        if any(job.get("result") == "failure" for job in jobs.values()):
            result.update({
                "status": "failed",
                "failure_code": "refresh_or_promotion_failed",
            })
            return result, ["job:fleet-automation"]
        if running_state == "active":
            result.update({
                "status": "pending",
                "phase": running_phase,
                "summary": f"{running_phase} is currently running",
            })
            return result, []
        result["summary"] = "enabled; waiting for the first commissioned run"
        return result, []

    try:
        promotion = json.loads(FLEET_PROMOTION_STATE.read_text(encoding="utf-8"))
        shadow = json.loads(FLEET_SHADOW_REPORT.read_text(encoding="utf-8"))
        if not isinstance(promotion, dict) or not isinstance(shadow, dict):
            raise ValueError("fleet state has the wrong shape")
        difference = shadow.get("difference")
        difference = difference if isinstance(difference, dict) else {}
        candidate = shadow.get("candidate")
        candidate = candidate if isinstance(candidate, dict) else {}
        candidate_summary = candidate.get("summary")
        candidate_summary = (candidate_summary
                             if isinstance(candidate_summary, dict) else {})
        live = shadow.get("live")
        live = live if isinstance(live, dict) else {}
        live_summary = live.get("summary")
        live_summary = live_summary if isinstance(live_summary, dict) else {}
        promoted_candidate = promotion.get("candidate")
        promoted_candidate = (promoted_candidate
                              if isinstance(promoted_candidate, dict) else {})
        result["last_attempt"] = {
            "outcome": promotion.get("outcome"),
            "finished_at": promotion.get("finished_at"),
            "error": promotion.get("error"),
            "recovery_healthy": promotion.get("recovery_healthy"),
            "candidate_sha256": candidate.get("sha256"),
            "promoted_candidate_sha256": promoted_candidate.get("sha256"),
            "live_sha256_before": live.get("sha256"),
            "candidate_records": candidate_summary.get("records"),
            "live_records_before": live_summary.get("records"),
            "added": difference.get("added"),
            "removed": difference.get("removed"),
            "changed": difference.get("changed"),
            "operator_transitions": shadow.get("operator_transitions", []),
        }
    except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
        if running_state == "active":
            result.update({
                "status": "pending",
                "phase": running_phase,
                "summary": f"{running_phase} is currently running",
            })
            return result, []
        result.update({
            "status": "failed",
            "failure_code": "missing_detail",
            "error": type(exc).__name__,
        })
        return result, ["job:fleet-automation"]

    if running_state == "active":
        result.update({
            "status": "pending",
            "phase": running_phase,
            "summary": f"{running_phase} is currently running",
        })
        return result, []

    refresh = jobs["fleet-refresh"]
    stage = jobs["fleet-stage"]
    promote = jobs["enrichment-promote-fleet"]
    attempt = result["last_attempt"]
    attempt = attempt if isinstance(attempt, dict) else {}
    outcome = attempt.get("outcome")
    digests_match = (
        isinstance(attempt.get("candidate_sha256"), str)
        and attempt.get("candidate_sha256")
        == attempt.get("promoted_candidate_sha256")
    )
    ages = [job.get("age_hours") for job in jobs.values()]
    if refresh.get("result") != "success":
        failed_phase = "refresh"
    elif stage.get("result") != "success":
        failed_phase = "stage"
    elif promote.get("result") not in {"success", "skipped"}:
        failed_phase = "promotion"
    elif not digests_match:
        failed_phase = "correlation"
    elif any(not isinstance(age, (int, float))
             or age > FLEET_MAX_AGE_HOURS for age in ages):
        failed_phase = "overdue"
    else:
        failed_phase = None
    failed = (
        failed_phase is not None
        or outcome not in {"accepted", "no_change"}
    )
    if failed:
        failed_phase = failed_phase or "promotion"
        if failed_phase in {"refresh", "stage"}:
            failed_job = jobs[f"fleet-{failed_phase}"]
            attempt.update({
                "outcome": "failure",
                "finished_at": failed_job.get("last_finished_at"),
                "error": failed_job.get("failure_code"),
            })
        result.update({
            "status": "failed",
            "phase": failed_phase,
            "failure_code": (
                "safe_rollback" if outcome == "rolled_back"
                else "refresh_or_promotion_failed"),
        })
        return result, ["job:fleet-automation"]
    result.update({
        "status": "healthy",
        "summary": "latest weekly fleet refresh completed safely",
    })
    return result, []


def locality_automation_check() -> tuple[dict, list[str]]:
    """Summarise the timetable-triggered locality refresh transaction."""
    if not LOCALITY_REFRESH_MARKER.exists() \
            and not LOCALITY_REFRESH_MARKER.is_symlink():
        return {"status": "disabled"}, []
    if LOCALITY_REFRESH_MARKER.is_symlink() \
            or not LOCALITY_REFRESH_MARKER.is_file():
        return {
            "status": "failed",
            "failure_code": "unsafe_enable_marker",
        }, ["job:locality-automation"]
    timetable_enabled = subprocess.run(
        ["systemctl", "is-enabled", "bbb-timetable-shadow.timer"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        check=False).returncode == 0
    if not timetable_enabled:
        return {"status": "disabled_with_timetable"}, []
    jobs = {
        name: _fleet_job(name)
        for name in (
            "locality-refresh", "locality-stage",
            "enrichment-promote-localities")
    }
    result: dict[str, object] = {
        "status": "pending",
        "trigger": "successful timetable promotion check",
        "jobs": jobs,
    }
    steps = (
        ("refresh", "locality-refresh", "bbb-locality-refresh.service"),
        ("stage", "locality-stage", "bbb-locality-stage.service"),
        ("promotion", "enrichment-promote-localities",
         "bbb-enrichment-promote@localities.service"),
    )
    running_state, running_phase = _active_or_dead_phase(jobs, steps)
    if running_state == "dead":
        result.update({
            "status": "failed",
            "phase": running_phase,
            "failure_code": "refresh_or_promotion_failed",
        })
        return result, ["job:locality-automation"]
    if any(job.get("result") == "missing" for job in jobs.values()):
        if any(job.get("result") == "failure" for job in jobs.values()):
            result.update({
                "status": "failed",
                "failure_code": "refresh_or_promotion_failed",
            })
            return result, ["job:locality-automation"]
        if running_state == "active":
            result.update({
                "status": "pending",
                "phase": running_phase,
                "summary": f"{running_phase} is currently running",
            })
            return result, []
        result["summary"] = "waiting for the first commissioned run"
        return result, []
    try:
        promotion = json.loads(
            LOCALITY_PROMOTION_STATE.read_text(encoding="utf-8"))
        shadow = json.loads(LOCALITY_SHADOW_REPORT.read_text(encoding="utf-8"))
        candidate = shadow.get("candidate")
        candidate = candidate if isinstance(candidate, dict) else {}
        promoted = promotion.get("candidate")
        promoted = promoted if isinstance(promoted, dict) else {}
        coverage = shadow.get("coverage")
        coverage = coverage if isinstance(coverage, dict) else {}
        result["last_attempt"] = {
            "outcome": promotion.get("outcome"),
            "finished_at": promotion.get("finished_at"),
            "candidate_sha256": candidate.get("sha256"),
            "promoted_candidate_sha256": promoted.get("sha256"),
            "records": (candidate.get("summary") or {}).get("records")
            if isinstance(candidate.get("summary"), dict) else None,
            "coverage": coverage,
            "boundary": shadow.get("boundary"),
            "error": promotion.get("error"),
            "recovery_healthy": promotion.get("recovery_healthy"),
        }
    except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
        if running_state == "active":
            result.update({
                "status": "pending",
                "phase": running_phase,
                "summary": f"{running_phase} is currently running",
            })
            return result, []
        result.update({
            "status": "failed",
            "failure_code": "missing_detail",
            "error": type(exc).__name__,
        })
        return result, ["job:locality-automation"]
    if running_state == "active":
        result.update({
            "status": "pending",
            "phase": running_phase,
            "summary": f"{running_phase} is currently running",
        })
        return result, []
    refresh = jobs["locality-refresh"]
    stage = jobs["locality-stage"]
    promote = jobs["enrichment-promote-localities"]
    attempt = result["last_attempt"]
    attempt = attempt if isinstance(attempt, dict) else {}
    # Locality refreshes are event-driven after an accepted timetable, not a
    # daily job. Their calendar age is therefore not an incident. What matters
    # is that the latest good locality transaction is at least as new as the
    # timetable acceptance that could have changed the stop estate.
    try:
        timetable_state = json.loads(
            TIMETABLE_PROMOTION_STATE.read_text(encoding="utf-8"))
        accepted = timetable_state.get("last_accepted")
        if isinstance(accepted, dict):
            timetable_accepted_at = accepted.get("accepted_at")
        else:
            timetable_accepted_at = timetable_state.get("last_accepted_at")
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        timetable_accepted_at = None
    result["latest_timetable_accepted_at"] = timetable_accepted_at
    result["current_for_latest_timetable"] = _not_older(
        attempt.get("finished_at"), timetable_accepted_at)
    failed = (
        refresh.get("result") != "success"
        or stage.get("result") != "success"
        or promote.get("result") not in {"success", "skipped"}
        or attempt.get("outcome") not in {"accepted", "no_change"}
        or not isinstance(attempt.get("candidate_sha256"), str)
        or attempt.get("candidate_sha256")
        != attempt.get("promoted_candidate_sha256")
        or not result["current_for_latest_timetable"]
        or (attempt.get("coverage") or {}).get("missing") != 0
        or (attempt.get("coverage") or {}).get("extra") != 0
    )
    if failed:
        result.update({
            "status": "failed",
            "failure_code": "refresh_or_promotion_failed",
        })
        return result, ["job:locality-automation"]
    result.update({
        "status": "healthy",
        "summary": "latest timetable-triggered locality refresh completed safely",
    })
    return result, []


def blurb_generation_check() -> tuple[dict, list[str]]:
    """Summarise safe weekly generation and the attended review queue."""
    if not BLURB_GENERATION_MARKER.exists() \
            and not BLURB_GENERATION_MARKER.is_symlink():
        return {"status": "disabled"}, []
    if BLURB_GENERATION_MARKER.is_symlink() \
            or not BLURB_GENERATION_MARKER.is_file():
        return {
            "status": "failed", "failure_code": "unsafe_enable_marker",
        }, ["job:blurb-generation"]
    timer_enabled = subprocess.run(
        ["systemctl", "is-enabled", "bbb-blurb-generate.timer"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        check=False).returncode == 0
    timer_active = subprocess.run(
        ["systemctl", "is-active", "bbb-blurb-generate.timer"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        check=False).returncode == 0
    result: dict[str, object] = {
        "status": "pending",
        "timer": {"enabled": timer_enabled, "active": timer_active},
    }
    if not timer_enabled or not timer_active:
        result.update({"status": "failed",
                       "failure_code": "timer_not_running"})
        return result, ["job:blurb-generation"]

    job = _fleet_job("blurb-generate")
    result["job"] = job
    try:
        if BLURB_PENDING.is_symlink():
            raise ValueError("pending path is a symlink")
        if BLURB_PENDING.is_file():
            pending = json.loads(BLURB_PENDING.read_text(encoding="utf-8"))
            additions = pending.get("additions")
            if pending.get("status") != "pending_review" \
                    or not isinstance(additions, dict):
                raise ValueError("pending batch has the wrong shape")
            keys = set()
            lines = 0
            for values in additions.values():
                if not isinstance(values, dict):
                    raise ValueError("pending additions have the wrong shape")
                keys.update(map(str, values))
                lines += len(values)
            result["pending_review"] = {
                "batch_id": pending.get("batch_id"),
                "buses": len(keys),
                "lines": lines,
                "created_at": pending.get("created_at"),
            }
    except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
        result.update({"status": "failed",
                       "failure_code": "unsafe_pending_batch",
                       "error": type(exc).__name__})
        return result, ["job:blurb-generation"]

    usage = {"requests": 0, "input_tokens": 0, "output_tokens": 0}
    try:
        ledger = json.loads(BLURB_USAGE.read_text(encoding="utf-8"))
        if ledger.get("schema") != 1 or not isinstance(
                ledger.get("events"), list):
            raise ValueError("usage ledger has the wrong shape")
        month = utcnow().strftime("%Y-%m")
        for event in ledger["events"]:
            if not isinstance(event, dict) or event.get("month") != month:
                continue
            usage["requests"] += 1
            usage["input_tokens"] += int(
                event.get("actual_input_tokens")
                or event.get("reserved_input_tokens") or 0)
            usage["output_tokens"] += int(
                event.get("actual_output_tokens")
                or event.get("reserved_output_tokens") or 0)
    except FileNotFoundError:
        pass
    except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
        result.update({"status": "failed",
                       "failure_code": "unsafe_usage_ledger",
                       "error": type(exc).__name__})
        return result, ["job:blurb-generation"]
    result["month_usage"] = usage

    if job.get("result") == "failure":
        result.update({"status": "failed",
                       "failure_code": job.get("failure_code")
                       or "generation_failed"})
        return result, ["job:blurb-generation"]
    if job.get("result") == "running":
        stale, reason = _running_state(
            job.get("last_started_at"), "bbb-blurb-generate.service")
        if stale:
            result.update({
                "status": "failed",
                "failure_code": reason,
                "summary": (
                    "bus-description check was interrupted by a restart"
                    if reason == "interrupted_by_restart"
                    else "bus-description check stopped without recording a result"
                ),
            })
            return result, ["job:blurb-generation"]
        result.update({
            "status": "pending",
            "summary": "bus-description check is running",
        })
        return result, []
    age = job.get("age_hours")
    if job.get("result") in {"success", "skipped"} and (
            not isinstance(age, (int, float)) or age > BLURB_MAX_AGE_HOURS):
        result.update({"status": "failed", "failure_code": "overdue"})
        return result, ["job:blurb-generation"]
    if "pending_review" in result and BLURB_APPROVAL.is_file() \
            and not BLURB_APPROVAL.is_symlink():
        approved_at = None
        try:
            approval = json.loads(BLURB_APPROVAL.read_text(encoding="utf-8"))
            if approval.get("batch_id") == result["pending_review"]["batch_id"]:
                approved_at = approval.get("approved_at")
        except (OSError, json.JSONDecodeError, AttributeError):
            pass
        if approved_at:
            # Approved by its checks; the promotion timer publishes it within
            # the day. Still waiting two days later means publishing is stuck.
            try:
                waiting_hours = age_seconds(str(approved_at)) / 3600
            except ValueError:
                waiting_hours = 0
            if waiting_hours > 48:
                result.update({"status": "failed", "failure_code": "publish_overdue"})
                return result, ["job:blurb-generation"]
            result["status"] = "publishing"
            result["summary"] = "approved descriptions are waiting for the nightly publish"
            return result, []
    if "pending_review" in result:
        result["status"] = "pending_review"
        result["summary"] = "generated text is waiting for human approval"
    elif job.get("result") in {"success", "skipped"}:
        result["status"] = "healthy"
        result["summary"] = "daily check completed with no pending batch"
    else:
        result["summary"] = "enabled; waiting for the first attended run"
    return result, []


def social_curation_check() -> tuple[dict, list[str]]:
    enabled = subprocess.run(
        ["systemctl", "is-enabled", "bbb-social-curation.timer"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        check=False).returncode == 0
    configured = SOCIAL_CONFIG.is_file() and SOCIAL_TOKEN.is_file()
    result: dict[str, object] = {
        "status": "enabled" if enabled else (
            "configured_disabled" if configured else "not_configured"),
        "mode": "live" if SOCIAL_LIVE_MARKER.is_file() else "shadow",
    }
    issues: list[str] = []
    if enabled and not configured:
        issues.append("credential:social-curation")
    if enabled:
        path = STATE / "jobs/social-curation.json"
        try:
            job = json.loads(path.read_text(encoding="utf-8"))
            success = job.get("last_success_at")
            age_h = age_seconds(success) / 3600 if success else None
            result["job"] = {
                "result": job.get("last_result"),
                "last_success_at": success,
                "age_hours": round(age_h, 2) if age_h is not None else None,
            }
            if (job.get("last_result") == "failure"
                    or age_h is None or age_h > 1):
                issues.append("job:social-curation")
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            result["job"] = {"result": "missing", "error": str(exc)}
            issues.append("job:social-curation")
    try:
        connection = sqlite3.connect(
            SOCIAL_DB.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            rows = connection.execute(
                "SELECT status, COUNT(*) FROM deliveries GROUP BY status"
            ).fetchall()
            last_delivery = connection.execute(
                "SELECT MAX(updated_at) FROM deliveries WHERE status='delivered'"
            ).fetchone()[0]
        finally:
            connection.close()
        result["deliveries"] = {
            "by_status": {str(status): int(count) for status, count in rows},
            "last_delivered_at": last_delivery,
        }
    except (OSError, sqlite3.Error):
        result["deliveries"] = {"by_status": {}, "last_delivered_at": None}
    return result, issues


def data_health_check() -> tuple[dict, list[str]]:
    """Expose the report-only data audit without opening incidents for findings."""
    try:
        report = json.loads(DATA_HEALTH_REPORT.read_text(encoding="utf-8"))
        if not isinstance(report, dict) or report.get("schema_version") != 1:
            raise ValueError("unsupported data-health report")
        generated_at = report.get("generated_at")
        age_h = age_seconds(str(generated_at)) / 3600 if generated_at else None
        result = dict(report)
        result["age_hours"] = round(age_h, 2) if age_h is not None else None
        if age_h is None or age_h > JOB_MAX_AGE_HOURS["data-health"]:
            result["status"] = "stale"
        # Completeness findings stay report-only. A missing/failed/stale job is
        # still caught by job_checks through its recorded wrapper state.
        return result, []
    except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
        return {"status": "unavailable", "error": type(exc).__name__}, []


def collector_anomaly_check() -> tuple[dict, list[str]]:
    """Expose bounded measurement flags without treating findings as failures."""
    try:
        report = json.loads(
            COLLECTOR_ANOMALY_REPORT.read_text(encoding="utf-8"))
        # Version 2 (August 2026) added poll metrics; the fields read here
        # are the same in both.
        if not isinstance(report, dict) or report.get("schema_version") not in (1, 2):
            raise ValueError("unsupported collector-anomaly report")
        generated_at = report.get("generated_at")
        age_h = age_seconds(str(generated_at)) / 3600 if generated_at else None
        result = dict(report)
        result["age_hours"] = round(age_h, 2) if age_h is not None else None
        if age_h is None or age_h > JOB_MAX_AGE_HOURS["collector-anomaly"]:
            result["status"] = "stale"
        # These are investigation flags, not proof of bad published data. The
        # recorded job freshness/failure remains the operational health gate.
        return result, []
    except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
        return {"status": "unavailable", "error": type(exc).__name__}, []


def writer_check() -> tuple[dict, list[str]]:
    """Every recent post a plain fallback because the AI writer failed, e.g.
    the provider refusing calls. The bot keeps posting, so nothing else
    notices."""
    try:
        report = json.loads(BOT_PUBLICATIONS.read_text(encoding="utf-8"))
        recent = report.get("recent")
        if not isinstance(recent, list):
            raise ValueError("no recent publications")
        window = [item for item in recent if isinstance(item, dict)
                  and age_seconds(str(item.get("publishedAt"))) <= WRITER_WINDOW_HOURS * 3600]
    except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
        return {"status": "unavailable", "error": type(exc).__name__}, []
    failed = [item for item in window if item.get("fallback") is True
              and item.get("fallbackReason") == "writer_rejected_or_failed"]
    failing = len(window) >= WRITER_FAILING_POSTS and len(failed) == len(window)
    result = {"status": "failing" if failing else "ok",
              "recent_posts": len(window), "writer_fallbacks": len(failed)}
    return result, (["bot:writer-failing"] if failing else [])


def http_ok(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=10) as response:
            return response.status == 200
    except OSError:
        return False


def notify(text: str, *, phone: str | None = None) -> bool:
    """Retry only failed destinations. Never log private payloads or URLs."""
    slack_ok = _notify_slack(text)
    phone_ok = phone is None or notify_phone(urgent=phone == "urgent")
    if not slack_ok:
        slack_ok = _notify_slack(text)
    if not phone_ok:
        phone_ok = notify_phone(urgent=phone == "urgent")
    if not slack_ok or not phone_ok:
        print(json.dumps({"slack_sent": slack_ok, "phone_sent": phone_ok if phone else None}))
    # The timetable also retries on the next check when neither succeeded.
    return slack_ok or (phone is not None and phone_ok)


def _notify_slack(text: str) -> bool:
    try:
        url = WEBHOOK.read_text(encoding="utf-8").splitlines()[0].strip()
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.hostname != "hooks.slack.com":
            return False
        request = urllib.request.Request(
            url, data=json.dumps({"text": text}).encode(),
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=15) as response:
            response.read()
            return 200 <= int(response.status) < 300
    except (OSError, ValueError, IndexError):
        return False


def timetable_phone(phase: str, attempt: dict, days: int) -> str | None:
    """Base urgency on the incident even when the Slack wording changes."""
    if attempt.get("outcome") == "rollback_failed" or days >= TIMETABLE_ESCALATE_DAYS:
        return "urgent"
    code = attempt.get("failure_code")
    if code == "candidate_duplicate_journeys":
        return "urgent"
    if phase == "shadow" or code in {
            "candidate_service_inflation", "candidate_operator_collapse",
            "candidate_service_collapse", "candidate_future_coverage_cliff"}:
        return None
    return "urgent"


def notify_phone(*, urgent: bool) -> bool:
    """Push one alert to the ntfy topic Tom's phone subscribes to."""
    try:
        url = PHONE_TOPIC.read_text(encoding="utf-8").splitlines()[0].strip()
        parts = urlsplit(url)
        topic = parts.path.strip("/")
        if (parts.scheme != "https" or parts.hostname != "ntfy.sh"
                or not re.fullmatch(r"[A-Za-z0-9_-]{12,64}", topic)):
            return False
        title = ("Bus bot needs your attention" if urgent
                 else "Bus bot: back to normal")
        request = urllib.request.Request(
            "https://ntfy.sh/", data=json.dumps({
                "topic": topic, "title": title, "message": "Details are in Slack.",
                "priority": 4 if urgent else 2,
                "tags": ["rotating_light" if urgent else "white_check_mark"],
            }).encode(), headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=15) as response:
            response.read()
            return 200 <= int(response.status) < 300
    except (OSError, ValueError, IndexError):
        return False


def _display_time(value: object) -> str:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(BRISTOL_TZ).strftime("%d %B %Y at %H:%M %Z")
    except ValueError:
        return str(value or "unknown time")


def _run_line(run_id: object) -> str:
    value = str(run_id or "")
    if value.isdigit():
        return f"GitHub build: <{TIMETABLE_RUN_URL.format(value)}|run {value}>"
    return "GitHub build: unavailable"


def _service_date(value: object) -> str:
    try:
        parsed = datetime.strptime(str(value), "%Y%m%d")
        return f"{parsed.day} {parsed.strftime('%B %Y')}"
    except ValueError:
        return str(value or "unknown")


def timetable_success_message(attempt: dict[str, object]) -> str:
    validation = attempt.get("validation")
    counts = validation if isinstance(validation, dict) else {}

    def count(name: str) -> str:
        try:
            return f"{int(counts[name]):,}"
        except (KeyError, TypeError, ValueError):
            return "?"

    if attempt.get("tnds_status") == "fallback_used":
        source = "TNDS fallback used"
    elif attempt.get("tnds_status") == "not_needed":
        source = "BODS and First sources complete; TNDS not needed"
    else:
        source = "source decision unavailable"
    digest = str(attempt.get("database_sha256") or "")[:12] or "unknown"
    duration = attempt.get("duration_seconds")
    duration_text = (f"{float(duration):.0f}s"
                     if isinstance(duration, (int, float)) else "unknown")
    return "\n".join((
        ":white_check_mark: *Timetable updated automatically*",
        f"Installed: {_display_time(attempt.get('finished_at'))}",
        f"Coverage: through {_service_date(counts.get('latest_service'))}",
        "Contents: "
        f"{count('routes')} routes · {count('trips')} trips · "
        f"{count('stops')} stops · {count('stop_times')} stop times · "
        f"{count('route_shapes')} route shapes",
        f"Stop-search lookup: {count('stop_routes')} stop/route pairs",
        "Edition safety: "
        f"{count('superseded_route_editions')} overlapping route editions "
        "given separate effective windows",
        f"Sources: {source}",
        "Safety: stop search, collector, site, bot and public health passed; "
        "previous timetable retained for rollback",
        f"Database: {digest} · promotion {duration_text}",
        _run_line(attempt.get("run_id")),
    ))


def last_good_check(job: dict) -> str:
    """Newest successful or nothing-due check; either means it was not stuck."""
    values = [str(job.get(key) or "") for key in (
        "last_success_at", "last_skipped_at", "last_ok_at")]
    values = [value for value in values if value]
    try:
        return max(values, key=lambda value: datetime.fromisoformat(
            value.replace("Z", "+00:00")).astimezone(timezone.utc)) if values else ""
    except ValueError:
        return ""


TIMETABLE_REMINDER_HOURS = 24
TIMETABLE_ESCALATE_DAYS = 2  # a second consecutive daily failure


def _failing_line(failing_days: int) -> str:
    """How long the timetable has been stuck, and what that means for Tom."""
    if failing_days >= TIMETABLE_ESCALATE_DAYS:
        return (f"*Timetable updates have been failing for {failing_days} days.* "
                "Automatic retries are not fixing it, so the live timetable is "
                "getting older. *You need to do:* Ask Claude to investigate the "
                "timetable check, pasting this message.")
    return ""


def timetable_failure_message(kind: str,
                              attempt: dict[str, object],
                              failing_days: int = 0) -> str:
    message = _timetable_failure_message(kind, attempt)
    escalation = _failing_line(failing_days)
    if not escalation:
        return message
    # The persistent-failure instruction replaces any "nothing to do" line.
    lines = [line for line in message.split("\n")
             if not line.startswith("*You need to do:*")]
    return "\n".join((*lines, escalation))


def _short_day_sentence(context: dict[str, object]) -> str:
    """Name the short day, how short it is and who loses most, in plain words."""
    try:
        when = datetime.strptime(str(context.get("date")), "%Y-%m-%d")
        day = f"{when:%A} {when.day} {when:%B %Y}"
    except ValueError:
        return ("One day in the proposed timetable contained noticeably less "
                "service than the current version, so the safety check stopped it.")
    current, candidate = context.get("current"), context.get("candidate")
    if isinstance(current, int) and isinstance(candidate, int) and current > 0:
        share = f"{round(100 * candidate / current)}%"
        if context.get("metric") == "trips":
            amount = (f"{candidate:,} journeys instead of {current:,} "
                      f"({share} of the current timetable)")
        else:
            amount = f"only {share} of the current timetable's service"
    else:
        amount = "noticeably less service than the current timetable"
    sentence = f"{day} in the proposed timetable has {amount}, so the safety check stopped it."
    losses = []
    for item in (context.get("operators") or [])[:5]:
        if not isinstance(item, dict):
            continue
        try:
            before, after = int(item["current"]), int(item["candidate"])
        except (KeyError, TypeError, ValueError):
            continue
        losses.append(f"{item.get('operator', '?')} {before:,} to {after:,}")
    if losses:
        sentence += " Biggest drops: " + ", ".join(losses) + "."
    return sentence


def _timetable_failure_message(kind: str,
                               attempt: dict[str, object]) -> str:
    code = str(attempt.get("failure_code") or "unknown_failure")
    context = attempt.get("context")
    context = context if isinstance(context, dict) else {}
    operator = str(context.get("operator") or "one operator")
    day = str(context.get("date") or "")
    if code == "candidate_duplicate_journeys":
        return "\n".join((
            ":warning: *A new timetable was rejected: duplicated journeys*",
            f"What happened: The new download lists some {operator} journeys "
            f"more than once on the same day ({context.get('candidate', '?')} "
            f"extra copies on {day or 'one day'}, {context.get('days', '?')} days "
            "affected). The builder should have removed these, so the source "
            "data has changed shape.",
            "What the bot did: Kept the current working timetable. The map, "
            "website and bot are still running.",
            "*You need to do:* Ask Claude to look at the duplicate check for "
            f"{operator}.",
        ))
    if code == "candidate_service_inflation":
        return "\n".join((
            ":warning: *A new timetable was rejected: too much extra service*",
            f"What happened: {operator} has over 25% more journeys than the "
            f"current timetable on several days ({context.get('candidate', '?')} "
            f"against {context.get('current', '?')} on {day or 'one day'}). "
            "That is usually duplicated data rather than real new service.",
            "What the bot did: Kept the current working timetable. The map, "
            "website and bot are still running.",
            "What happens next: The Pi tries again at the next daily check, but "
            "the same source data will usually fail the same way.",
            "*You need to do:* Nothing today. If this repeats tomorrow, ask Claude "
            "to investigate.",
        ))
    if code == "candidate_operator_collapse":
        return "\n".join((
            ":warning: *A new timetable was rejected safely*",
            "What happened: The new download contained only about half the "
            "usual services for one operator, so it did not look trustworthy.",
            "What the bot did: Kept the current working timetable. The map, "
            "website and bot are still running.",
            "What happens next: The Pi will try a fresh download automatically "
            "at the next scheduled check.",
            "*You need to do:* Nothing now.",
        ))
    if code == "candidate_service_collapse":
        return "\n".join((
            ":warning: *A new timetable was rejected safely*",
            "What happened: " + _short_day_sentence(context),
            "What the bot did: Kept the current working timetable. The map, "
            "website and bot are still running.",
            "What happens next: The Pi will try a fresh download automatically "
            "at the next scheduled check. Unless that day really is a holiday "
            "or strike, the source data is probably wrong, and the same data "
            "will fail the same way until it is fixed or the day has passed.",
            "*You need to do:* Nothing now. If this repeats, ask Claude to "
            "check the source data for that day.",
        ))
    if code == "candidate_future_coverage_cliff":
        return "\n".join((
            ":warning: *A new timetable was rejected safely*",
            "What happened: The proposed timetable runs out of usable future "
            "service too soon, so the safety check stopped it.",
            "What the bot did: Kept the current working timetable. The map, "
            "website and bot are still running.",
            "What happens next: The Pi will try a fresh download automatically "
            "at the next scheduled check.",
            "*You need to do:* Nothing now.",
        ))
    safe_parts = []
    for key in (
            "phase", "metric", "date", "operator", "current",
            "candidate", "minimum", "policy_version"):
        value = context.get(key)
        if isinstance(value, (str, int, float)) and value != "":
            safe_parts.append(f"{key}={value}")
    reason = ", ".join(safe_parts) or "See the allowlisted job record"
    outcome = str(attempt.get("outcome") or "failure")
    if kind == "shadow":
        safety = (
            "The candidate never reached production; the existing timetable "
            "remains live. The Pi will try a fresh delivery at its next due check.")
        title = ":warning: *A new timetable could not be checked*"
    elif outcome == "rolled_back" and attempt.get("recovery_healthy") is True:
        safety = (
            "The previous timetable was restored and all consumer health "
            "checks passed. This rejected candidate is blocked from replay.")
        title = ":rotating_light: *Timetable promotion failed and rolled back*"
    elif outcome == "rollback_failed":
        safety = (
            "Automatic recovery could not prove every service healthy; "
            "manual attention is required urgently.")
        title = ":rotating_light: *URGENT: timetable rollback not healthy*"
    else:
        safety = (
            "The candidate was rejected before acceptance; the existing "
            "timetable remains the production version.")
        title = ":rotating_light: *Timetable promotion rejected*"
    return "\n".join((
        title,
        f"When: {_display_time(attempt.get('finished_at'))}",
        f"What happened: {reason[:300]}",
        f"What the bot did: {safety}",
        "*You need to do:* Nothing unless this message says recovery failed.",
    ))


def missing_operator_message(missing: list[dict[str, object]]) -> str:
    names = []
    for item in missing[:10]:
        routes = ", ".join(str(route) for route in (item.get("routes") or [])[:6])
        names.append(f"{item.get('operator', '?')} (routes {routes or 'unknown'}; "
                     f"{item.get('current', '?')} journeys in the previous timetable)")
    return "\n".join((
        ":large_yellow_circle: *Missing timetable services*",
        "The latest accepted timetable has no journeys for " + ", ".join(names) + ".",
        operator_impact(missing),
    ))


def operator_registry() -> dict:
    if Path(__file__).name == "bbb-aggregate-health":
        from audit_operators import BY_CODE
    else:
        from pipeline.audit_operators import BY_CODE
    return BY_CODE


def operator_impact(missing: list[dict]) -> str:
    registry = operator_registry()
    entries = [registry.get(item.get("operator")) for item in missing]
    names = ", ".join(entry.name if entry else str(item.get("operator") or "Unknown")
                      for entry, item in zip(entries, missing))
    if entries and all(entry and not entry.publish for entry in entries):
        return (f"Departures may be incomplete for {names}. "
                "These services are outside the public performance report.")
    return (f"Check timetable coverage for {names or 'the missing operator'}. "
            "Departures and the public performance report may be incomplete.")


def editorial_success_message(attempt: dict[str, object]) -> str:
    content = attempt.get("content")
    counts = content if isinstance(content, dict) else {}
    return "\n".join((
        ":white_check_mark: *Approved bot information updated*",
        f"Installed: {_display_time(attempt.get('finished_at'))}",
        "Contents: "
        f"{counts.get('facts', '?')} sourced facts · "
        f"{counts.get('occasions', '?')} calendar items · "
        f"{counts.get('news', '?')} active or expiring news items",
        "Safety: schema, source allowlist and expiry rules passed; "
        "the bot restarted with the exact approved file.",
        f"GitHub approval source: <{EDITORIAL_FILE_URL}|editorial context on main>",
    ))


EDITORIAL_FETCH_REASONS = {
    "github_rate_limited": (
        "GitHub refused the download because too many unsigned requests "
        "came from the Pi's internet address this hour"),
    "github_unreachable": "GitHub could not be reached after three tries",
    "github_http_error": "GitHub answered with an error",
    "validation_failed": (
        "the approved file on GitHub failed the Pi's safety checks"),
    "lock_timeout": "another bot information job was still running",
}


def _editorial_job_line(label: str, job: object) -> str:
    job = job if isinstance(job, dict) else {}
    result = job.get("result")
    good = _display_time(job.get("last_ok_at")) if job.get("last_ok_at") \
        else "never"
    if result == "failure":
        failures = job.get("consecutive_failures") or 1
        reason = EDITORIAL_FETCH_REASONS.get(
            str(job.get("failure_reason")), "see the job's journal")
        return (f"{label}: failed {failures} time(s) in a row ({reason}); "
                f"last good run {good}")
    if result in {"success", "skipped"}:
        return f"{label}: working; last good run {good}"
    return f"{label}: {result or 'no record'}; last good run {good}"


def editorial_failure_message(refresh: dict[str, object]) -> str:
    attempt = refresh.get("last_attempt")
    attempt = attempt if isinstance(attempt, dict) else {}
    return "\n".join((
        ":rotating_light: *Bot information refresh failed*",
        f"When checked: {_display_time(utcnow().isoformat())}",
        _editorial_job_line("Download from GitHub", refresh.get("editorial-fetch")),
        _editorial_job_line("Install on the bot", refresh.get("editorial-promote")),
        f"Last install outcome: {attempt.get('outcome', 'unknown')}",
        f"Reason: {str(attempt.get('error') or 'See the lines above')[:300]}",
        "Safety: the previously approved information remains live; "
        "an unvalidated or unhealthy update was not accepted.",
    ))


def fleet_failure_message(refresh: dict[str, object]) -> str:
    attempt = refresh.get("last_attempt")
    attempt = attempt if isinstance(attempt, dict) else {}
    outcome = str(attempt.get("outcome") or "not completed")
    if outcome == "rolled_back" and attempt.get("recovery_healthy") is True:
        safety = "The previous fleet data was restored and is healthy."
    elif outcome == "rollback_failed":
        safety = (
            "Automatic rollback was not proven healthy; please check this now.")
    else:
        safety = (
            "The candidate was not accepted, so the existing fleet data remains live.")
    return "\n".join((
        ":rotating_light: *Fleet information refresh needs attention*",
        f"When checked: {_display_time(utcnow().isoformat())}",
        f"Result: {outcome}",
        f"Reason: {refresh.get('failure_code', 'see the recorded job')}",
        f"Safety: {safety}",
        "You do not need to check routine successful runs; they appear in "
        "the estate digest.",
    ))


def plain_issue_area(issue: str) -> str:
    """Translate internal health keys for Slack; details stay in health.json."""
    exact = {
        "service:bbb-collector.service": "live bus collection",
        "service:bbb-site.service": "the website",
        "service:bbb-bot.service": "the Bluesky bot",
        "service:bbb-tunnel.service": "the public website connection",
        "endpoint:site": "the website",
        "endpoint:bot": "the bot",
        "publish:audit-data": "the public performance report",
        "feed:stale": "fresh live bus information",
        "feed:siri-vm": "fresh live bus information",
        "feed:positions": "fresh local bus positions",
        "disk:low": "Pi storage space",
        "disk:root": "Pi storage space",
        "disk:backup-unmounted": "the backup drive mount",
        "metrics:resource-samples": "Pi resource monitoring",
        "bot:writer-failing": "the AI post writer (recent posts are all plain fallbacks)",
        "timetable:provisional-holiday-due": "holiday timetables still incomplete at the review deadline",
        "timetable:operator-missing": "an operator missing from the live timetable",
        "credential:timetable-token-renewal-due": "the GitHub timetable token (renew within 30 days)",
        "credential:timetable-token-expiry": "the GitHub timetable token (expiring within a week, or missing)",
        "credential:social-curation": "the Instagram-card Slack credential",
        "timetable:allowance-still-needed": "a temporary timetable allowance that is still needed",
    }
    if issue in exact:
        return exact[issue]
    if issue.startswith("job:"):
        job = issue.removeprefix("job:").replace("-", " ")
        replacements = {
            "data health": "the nightly data check",
            "collector anomaly": "the overnight odd-reading check",
            "audit publish": "the public performance report",
            "audit rollup": "the nightly performance totals",
            "backup": "the backup",
            "digest": "the daily Slack update",
            "blurb generate": "the bus-description check",
            "social curation": "the Instagram-card Slack workflow",
        }
        return replacements.get(job, f"the automatic {job} check")
    return "an automatic safety check"


def health_status(issues: list[str]) -> str:
    if any(issue not in WARNING_ISSUES for issue in issues):
        return "error"
    return "warning" if issues else "ok"


def _dated_entries(path: Path) -> list[dict]:
    try:
        entries = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    return [entry for entry in entries if isinstance(entry, dict)] \
        if isinstance(entries, list) else []


def _entry_date(entry: dict, field: str) -> date | None:
    try:
        return date.fromisoformat(str(entry.get(field)))
    except ValueError:
        return None


def editorial_reviews(today: date | None = None, path: Path | None = None) -> dict:
    today = today or utcnow().astimezone(BRISTOL_TZ).date()
    try:
        document = json.loads((path or EDITORIAL_CONTEXT).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(document, dict):
        return {}
    overdue = []
    facts = document.get("facts")
    for entry in facts if isinstance(facts, list) else []:
        if isinstance(entry, dict):
            due = _entry_date(entry, "review_due")
            if due is not None and due < today:
                overdue.append(due)
    return {"count": len(overdue), "oldest_due": min(overdue).isoformat() if overdue else None}


def expired_source_corrections(today: date | None = None,
                               path: Path | None = None) -> list[dict]:
    """Entries past their expiry date. The build skips them by itself, so
    these are tidy-up notes for the daily summary, never alerts."""
    today = today or datetime.now(BRISTOL_TZ).date()
    expired = []
    for entry in _dated_entries(path or SOURCE_CORRECTIONS):
        expires = _entry_date(entry, "expires")
        if expires is not None and today > expires:
            expired.append(entry)
    return expired


def expired_coverage_allowances(today: date | None = None,
                                path: Path | None = None) -> list[dict]:
    """Forward-coverage allowances past their hard end. They stop applying by
    themselves; if the fault is still there the Pi's check rejects the next
    timetable and that failure alerts in the usual way."""
    return expired_source_corrections(today, path or TIMETABLE_ALLOWANCES)


def live_latest_edition_starts(path: Path | None = None) -> dict[str, date] | None:
    """Latest calendar start per operator in the live timetable's summary.
    None when the summary can't be read."""
    path = path or STATE / LIVE_TIMETABLE_SUMMARY
    try:
        with gzip.open(path, "rb") as source:
            tables = json.loads(source.read(256 * 1024 * 1024).decode("utf-8"))
        starts_by_service: dict[str, date] = {}
        for row in tables["calendars"]:
            starts_by_service[str(row[0])] = datetime.strptime(str(row[8]), "%Y%m%d").date()
        latest: dict[str, date] = {}
        for row in tables["volumes"]:
            start = starts_by_service.get(str(row[0]))
            operator = str(row[1])
            if start is not None and start > latest.get(operator, date.min):
                latest[operator] = start
        return latest
    except (OSError, EOFError, ValueError, KeyError, IndexError, TypeError):
        return None


def allowances_still_needed(today: date | None = None, path: Path | None = None,
                            latest_starts: dict[str, date] | None = None) -> list[dict]:
    """Allowances past their ``alert_if_still_needed_on`` date, before their
    hard end, whose operator still hasn't published the later edition that
    would end them. Each is worth one alert: left alone it lapses and the
    next timetable is rejected."""
    today = today or datetime.now(BRISTOL_TZ).date()
    due = []
    for entry in _dated_entries(path or TIMETABLE_ALLOWANCES):
        alert_on = _entry_date(entry, "alert_if_still_needed_on")
        expires = _entry_date(entry, "expires")
        after = _entry_date(entry, "lapses_when_edition_after")
        if alert_on is None or expires is None or not alert_on <= today <= expires:
            continue
        if after is not None and entry.get("operator"):
            if latest_starts is None:
                latest_starts = live_latest_edition_starts()
            if latest_starts is None:
                continue  # can't tell; say nothing rather than guess
            latest = latest_starts.get(str(entry["operator"]))
            if latest is not None and latest > after:
                continue
        due.append(entry)
    return due


def allowance_still_needed_message(entries: list[dict]) -> str:
    details = "; ".join(
        f"{entry.get('operator', '?')} from {entry.get('from_date', '?')} "
        f"({entry.get('reference', 'no reference')}), ends {entry.get('expires', '?')}"
        for entry in entries)
    return "\n".join((
        ":rotating_light: *A temporary timetable allowance is still needed*",
        f"What happened: the allowance for {details} was expected to be unnecessary "
        "by now, but the operator has not published the later edition that ends it. "
        "When it ends, the Pi will reject new timetables if the fault is still "
        "in the data. The current timetable stays live.",
        "*You need to do:* Chase the fault with BODS or the operator, or tell Claude "
        "whether to extend the allowance.",
    ))


def unpublished_target_note(today: date | None = None,
                            path: Path | None = None) -> list[str]:
    """Once a week, while the public report has no current WECA target
    because the next year's hasn't been published (planning #138)."""
    today = today or datetime.now(BRISTOL_TZ).date()
    if today.weekday() != 0:
        return []
    try:
        if path is None:
            summary_path = PUBLISHED.with_name("audit_summary.json")
            path = summary_path if summary_path.exists() else PUBLISHED
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(data, dict)             or data.get("current_target_status") != "not_yet_published":
        return []
    return [
        f"The public report shows no punctuality target for "
        f"{data.get('current_target_financial_year', 'this year')}: WECA hasn't "
        f"published it yet (the last was {data.get('last_published_target_pct', '?')}% "
        f"for {data.get('last_published_target_financial_year', '?')}). "
        "When it is published, add it to pipeline/audit_targets.py."
    ]


def timetable_notes(expired_corrections: list[dict],
                    expired_allowances: list[dict]) -> list[str]:
    """Daily-summary lines for entries that have lapsed by themselves."""
    notes = [
        f"The timetable correction for {entry.get('date', '?')} "
        f"({entry.get('reference', 'no reference')}) lapsed on {entry.get('expires', '?')} "
        "and is no longer used. It can go in a later tidy-up; nothing needs doing."
        for entry in expired_corrections
    ]
    notes.extend(
        f"The timetable allowance for {entry.get('operator', 'an operator')} from "
        f"{entry.get('from_date', '?')} ({entry.get('reference', 'no reference')}) "
        f"ended on {entry.get('expires', '?')} and is no longer used. It can go in a "
        "later tidy-up; nothing needs doing."
        for entry in expired_allowances
    )
    return notes


# One plain sentence per known failure kind (#141). Codes come from
# bbb-run-recorded-job (lock_timeout, command_failed), from a job's own
# reason file (for example the backup's), or from this check (interrupted).
FAILURE_REASONS = {
    "lock_timeout": "It could not start because another heavy job held the disk lock.",
    "git_bundle_timed_out": "It ran out of time bundling the published audit site's history.",
    "git_bundle_failed": "It could not bundle the published audit site's history.",
    "database_copy_timed_out": "It ran out of time copying the databases.",
    "database_copy_failed": "It could not copy one of the databases.",
    "storage_timed_out": "It ran out of time saving to the backup store.",
    "storage_failed": "It could not save to the backup store (the backup disk or the online copy).",
    "backup_disk_missing": "The backup disk was not mounted.",
    "disk_full": "The disk is full.",
    "interrupted_by_restart": "It was interrupted by a Pi restart.",
    "interrupted_without_result": "It stopped without recording a result.",
}
STILL_SAFE = {
    "backup": "The last good backup is from {date}.",
}


def _day(value: object) -> str | None:
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return f"{moment.day} {moment.strftime('%b')}"


def job_failure_sentence(name: str, check: dict) -> str | None:
    """'The backup has failed 2 times in a row, most recently on 17 Nov. It ran
    out of time ... The last good backup is from 15 Nov.' None if not failing."""
    result = check.get("result")
    if result not in {"failure", "interrupted", "missing"}:
        return None
    area = plain_issue_area(f"job:{name}")
    subject = area[:1].upper() + area[1:]
    if result == "missing":
        return f"{subject} has no record of ever running."
    times = int(check.get("consecutive_failures") or 1)
    when = _day(check.get("last_failure_at") or check.get("interrupted_at"))
    opening = (f"{subject} has failed {times} times in a row" if times > 1
               else f"{subject} failed")
    opening += f", most recently on {when}." if when and times > 1 else (
        f" on {when}." if when else ".")
    code = check.get("failure_reason") or check.get("failure_code")
    reason = FAILURE_REASONS.get(str(code)) or (
        f"It failed for a reason not seen before; the details are in the {name} job's log.")
    last_good = _day(check.get("last_success_at"))
    safe = (STILL_SAFE.get(name, "It last worked on {date}.").format(date=last_good)
            if last_good else "It has no recorded success yet.")
    return " ".join((opening, reason, safe))


# Delivery failures that happen before any service check (#141).
TIMETABLE_DELIVERY_REASONS = {
    "artifact_too_large": "The new timetable file was larger than the Pi accepts, "
                          "so it was not downloaded.",
    "download_timeout": "Downloading the new timetable took too long.",
    "expired_token": "The GitHub key the Pi uses to fetch timetables has expired.",
    "missing_token": "The Pi has no GitHub key to fetch timetables with.",
}


def timetable_size(path: Path | None = None) -> dict | None:
    """The live timetable's size against the limit: a single stat, no read."""
    try:
        size = (path or LIVE_TIMETABLE).stat().st_size
    except OSError:
        return None
    return {"bytes": size, "limit_bytes": TIMETABLE_LIMIT_BYTES}


DAILY_EXPORT_STATUS = STATE / "daily-export.json"


def daily_export(path: Path | None = None) -> dict | None:
    """The nightly export's own status file (#152): parts, days, reasons."""
    try:
        value = json.loads((path or DAILY_EXPORT_STATUS).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def timetable_problem_sentence(automation: dict) -> str | None:
    """What happened to a rejected timetable, in the alert's own words."""
    if automation.get("status") != "failed":
        return None
    attempt = automation.get("last_attempt")
    attempt = attempt if isinstance(attempt, dict) else {}
    plain = TIMETABLE_DELIVERY_REASONS.get(str(attempt.get("failure_code")))
    if plain:
        return plain
    message = _timetable_failure_message(
        str(automation.get("phase") or "shadow"), attempt)
    for line in message.split("\n"):
        if line.startswith("What happened: "):
            return line.removeprefix("What happened: ")
    return "It failed a safety check that has no plain description yet."


def job_failure_sentences(jobs: dict) -> list[str]:
    sentences = []
    for name in sorted(jobs):
        check = jobs[name] if isinstance(jobs[name], dict) else {}
        sentence = job_failure_sentence(name, check)
        if sentence:
            sentences.append(sentence)
    return sentences


def general_incident_message(issues: list[str], jobs: dict | None = None) -> str:
    areas = sorted({plain_issue_area(issue) for issue in issues})
    failing = {issue.removeprefix("job:") for issue in issues if issue.startswith("job:")}
    reasons = job_failure_sentences(
        {name: check for name, check in (jobs or {}).items() if name in failing})
    return "\n".join((
        ":rotating_light: *Bristol Bus Bot needs attention*",
        "Problem area: " + ", ".join(areas) + ".",
        *reasons,
        "The previous safe data is kept wherever possible.",
    ))


def general_recovery_message(issues: list[str]) -> str:
    areas = sorted({plain_issue_area(issue) for issue in issues})
    return "\n".join((
        ":white_check_mark: *Bristol Bus Bot recovered*",
        "Working normally again: " + ", ".join(areas) + ".",
    ))


def timing_counts(buses: list, now: datetime) -> dict:
    """Use the same depot, waiting and timing decisions that readers see."""
    registry = operator_registry()
    counts = {}
    seen = set()
    for bus in buses:
        if not isinstance(bus, dict):
            continue
        code = bus.get("operatorRef")
        vehicle = bus.get("vehicleRef")
        if (not isinstance(code, str) or code not in registry or not registry[code].publish
                or not isinstance(vehicle, str) or not vehicle or (code, vehicle) in seen
                or bus.get("atDepot") or bus.get("waitingAtOrigin") or bus.get("waitingAtStop")
                or bus.get("eventType") in ("depot", "waiting") or not bus.get("line")):
            continue
        try:
            recorded = datetime.fromisoformat(bus["recordedAt"])
            if not -30 <= (now - recorded).total_seconds() <= 90:
                continue
        except (KeyError, ValueError, TypeError):
            continue
        if bus.get("originAimedDep"):
            try:
                if datetime.fromisoformat(bus["originAimedDep"]) > now:
                    continue
            except (ValueError, TypeError):
                pass  # A missing or unusable departure can itself prevent matching.
        seen.add((code, vehicle))
        row = counts.setdefault(code, {"total": 0, "matched": 0, "timed": 0})
        row["total"] += 1
        if bus.get("hasSchedule"):
            row["matched"] += 1
            if type(bus.get("delayMinutes")) in (int, float):
                row["timed"] += 1
    return counts


def check_operator_timings(counts: dict, now: datetime) -> None:
    """Two independent samples to open. Keep an alert through quiet periods."""
    path = STATE / "operator-timings.json"
    try:
        previous = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        previous = {}
    current = {}
    stamp = int(now.timestamp())
    registry = operator_registry()
    for code, operator in registry.items():
        old = previous.get(code, {}) if isinstance(previous, dict) else {}
        if not isinstance(old, dict):
            old = {}
        active = old.get("active") is True
        row = counts.get(code)
        if not row or row["total"] < 10:
            if active:
                current[code] = {"active": True}
            continue
        total, timed = row["total"], row["timed"]
        if timed * 10 > total:
            # A few matches returning is not yet a convincing recovery.
            if active and (timed * 2 < total or not notify(
                    f":white_check_mark: {operator.name} timings returned. "
                    f"{timed} of {total} fresh buses now have timings.")):
                current[code] = {"active": True}
            continue
        last = old.get("sample")
        since = old.get("since")
        if not (type(last) is int and type(since) is int and since <= last
                and 0 <= stamp - last <= 390):
            since = stamp
        if not active and stamp - since >= 240:
            minutes = round((stamp - since) / 60)
            active = notify(
                f":warning: {operator.name} has lost most live timings. "
                f"{timed} of {total} fresh buses have timings, "
                f"{row['matched']} match the timetable. "
                f"Seen across {minutes} minutes. Check today's timetable for "
                f"{operator.name} and the collector's matches. "
                "Map delays and punctuality readings may be incomplete.")
        current[code] = {"since": since, "sample": stamp, "active": active}
    if current or previous:
        atomic_json(path, current)


def timing_watch() -> int:
    """Read one local snapshot. Never save bus details or infer recovery from a failed read."""
    try:
        with urllib.request.urlopen("http://127.0.0.1:5002/api/buses", timeout=5) as response:
            buses = json.loads(response.read(4 * 1024 * 1024))["buses"]
        if not isinstance(buses, list):
            raise ValueError("invalid bus list")
    except (OSError, ValueError, TypeError, KeyError):
        check_operator_timings({}, utcnow())
        print("Local bus snapshot unavailable. Skipping timing check.")
        return 1
    now = utcnow()
    check_operator_timings(timing_counts(buses, now), now)
    return 0


def main() -> int:
    issues: list[str] = []
    services, found = service_checks()
    issues.extend(found)
    jobs, found = job_checks()
    issues.extend(found)
    timetable_automation, found = timetable_automation_check()
    issues.extend(found)
    timetable_delivery = timetable_automation.get("delivery")
    timetable_delivery = timetable_delivery if isinstance(
        timetable_delivery, dict) else {}
    timetable_promotion = timetable_automation.get("promotion")
    timetable_promotion = timetable_promotion if isinstance(
        timetable_promotion, dict) else {}
    fleet_automation, found = fleet_automation_check()
    issues.extend(found)
    locality_automation, found = locality_automation_check()
    issues.extend(found)
    blurb_generation, found = blurb_generation_check()
    issues.extend(found)
    editorial_refresh, found = editorial_refresh_check()
    issues.extend(found)
    expired_notes = timetable_notes(expired_source_corrections(), expired_coverage_allowances())
    notes = list(expired_notes)
    notes.extend(unpublished_target_note())
    still_needed = allowances_still_needed()
    if still_needed:
        issues.append("timetable:allowance-still-needed")
    social_deliveries, found = social_curation_check()
    issues.extend(found)
    data_health, found = data_health_check()
    issues.extend(found)
    collector_anomaly, found = collector_anomaly_check()
    issues.extend(found)
    writer, found = writer_check()
    issues.extend(found)

    try:
        feed_at = sqlite_value(
            LIVE_DB,
            "SELECT last_success_at FROM poller_status WHERE name='siri_vm'")
        feed_age = age_seconds(feed_at) if feed_at else None
    except (OSError, sqlite3.Error, ValueError):
        feed_at, feed_age = None, None
    gaps = recent_feed_gaps()
    notes.extend(feed_gap_notes(gaps))
    if gaps.get("active_loss"):
        issues.append("feed:positions")
    if feed_age is None or feed_age > 180:
        issues.append("feed:siri-vm")

    try:
        audit_day = sqlite_value(AUDIT_DB, "SELECT MAX(service_date) FROM daily_overall_summary")
    except (OSError, sqlite3.Error):
        audit_day = None
    try:
        publish_age_h = (utcnow().timestamp() - PUBLISHED.stat().st_mtime) / 3600
    except OSError:
        publish_age_h = None
    if publish_age_h is None or publish_age_h > 48:
        issues.append("publish:audit-data")

    site_ok = http_ok("http://127.0.0.1:5002/healthz")
    bot_ok = http_ok("http://127.0.0.1:3010/api/health")
    if not site_ok:
        issues.append("endpoint:site")
    if not bot_ok:
        issues.append("endpoint:bot")

    root_disk = shutil.disk_usage("/")
    root_free_pct = root_disk.free / root_disk.total * 100
    if root_free_pct < 15:
        issues.append("disk:root")
    backup_mounted = subprocess.run(
        ["findmnt", "-rn", "--mountpoint", "/mnt/bbb-backup"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
    if not backup_mounted:
        issues.append("disk:backup-unmounted")

    try:
        last_post = sqlite_value(
            BOT_DB,
            "SELECT MAX(timestamp) FROM engagement_analytics WHERE post_uri IS NOT NULL")
    except (OSError, sqlite3.Error):
        last_post = None

    resource_file = STATE / "resource-samples.csv"
    resource_age = ((utcnow().timestamp() - resource_file.stat().st_mtime) / 60
                    if resource_file.exists() else None)
    if resource_age is None or resource_age > 15:
        issues.append("metrics:resource-samples")

    unique_issues = sorted(set(issues))
    snapshot = {
        "generated_at": utcnow().isoformat(),
        "status": health_status(unique_issues),
        "issues": unique_issues,
        "services": services,
        "jobs": jobs,
        "timetable_delivery": timetable_delivery,
        "timetable_promotion": timetable_promotion,
        "timetable_automation": timetable_automation,
        "fleet_automation": fleet_automation,
        "locality_automation": locality_automation,
        "blurb_generation": blurb_generation,
        "editorial_refresh": editorial_refresh,
        "editorial_reviews": editorial_reviews(),
        "feed": {"last_success_at": feed_at, "gaps": gaps,
                 "age_seconds": round(feed_age, 1) if feed_age is not None else None},
        "audit": {"latest_rollup_service_date": audit_day,
                  "published_file_age_hours": round(publish_age_h, 2)
                  if publish_age_h is not None else None},
        "endpoints": {"site": site_ok, "bot": bot_ok},
        "disk": {"root_free_percent": round(root_free_pct, 1),
                 "backup_mounted": backup_mounted},
        "posting": {"last_success_at": last_post,
                    "silence_is_not_an_incident": True},
        "social_deliveries": social_deliveries,
        "data_health": data_health,
        "collector_anomaly": collector_anomaly,
        "writer": writer,
        "resource_samples_age_minutes": round(resource_age, 1)
        if resource_age is not None else None,
        "expiry_notes": expired_notes,
        "operator_impact": (operator_impact(timetable_promotion.get("missing_operators") or [])
                            if "timetable:operator-missing" in unique_issues else ""),
        "notes": notes,
        # Plain words for the daily message, so it never prints job names or
        # codes, and says the same thing as the immediate alert (#141).
        "timetable_size": timetable_size(),
        "daily_export": daily_export(),
        "failures": job_failure_sentences(
            {name: check for name, check in jobs.items() if name != "timetable-automation"}),
        "timetable_problem": timetable_problem_sentence(timetable_automation),
        "issue_areas": {issue: plain_issue_area(issue) for issue in unique_issues},
    }
    atomic_json(STATE / "health.json", snapshot)

    incident_path = STATE / "incidents.json"
    try:
        previous = json.loads(incident_path.read_text(encoding="utf-8"))
        previous_issues = set(previous.get("active", []))
    except (OSError, json.JSONDecodeError):
        previous = {}
        previous_issues = set()
    current = set(unique_issues)
    opened = sorted(current - previous_issues)
    resolved = sorted(previous_issues - current)
    notified_run = str(previous.get("last_timetable_success_run_id", ""))
    automation_attempt = timetable_automation.get("last_attempt")
    if not isinstance(automation_attempt, dict):
        automation_attempt = {}
    accepted_run = str(automation_attempt.get("run_id") or "")
    if automation_attempt.get("outcome") == "accepted" \
            and accepted_run.isdigit() and accepted_run != notified_run:
        # Routine success belongs in the one daily human summary. Keep the
        # fingerprint here so a later health pass does not rediscover it.
        notified_run = accepted_run

    editorial_attempt = editorial_refresh.get("last_attempt")
    if not isinstance(editorial_attempt, dict):
        editorial_attempt = {}
    notified_editorial_blob = str(
        previous.get("last_editorial_success_blob_sha", ""))
    accepted_editorial_blob = str(editorial_attempt.get("blob_sha") or "")
    if editorial_attempt.get("outcome") == "accepted" \
            and accepted_editorial_blob \
            and accepted_editorial_blob != notified_editorial_blob:
        # As above, a successful refresh is daily-summary material. Failures
        # still alert immediately below.
        notified_editorial_blob = accepted_editorial_blob

    remaining_opened = list(opened)
    notified_failures = previous.get("notified_timetable_failure_fingerprints")
    if not isinstance(notified_failures, list):
        notified_failures = []
    notified_failures = [str(value) for value in notified_failures][-99:]
    pending_timetable_failure = str(
        previous.get("pending_timetable_failure_fingerprint") or "")
    reminded_at = str(previous.get("timetable_failure_reminded_at") or "")
    failing_since = str(previous.get("timetable_failing_since") or "")
    if timetable_automation.get("status") == "failed":
        phase = str(timetable_automation.get("phase") or "shadow")
        fingerprint = "|".join((
            phase,
            str(automation_attempt.get("run_id") or ""),
            str(automation_attempt.get("finished_at") or ""),
            str(automation_attempt.get("failure_code") or "unknown_failure"),
            str(automation_attempt.get("database_sha256") or ""),
        ))
        incident_opened = "job:timetable-automation" in opened
        urgent_recovery_failure = (
            automation_attempt.get("outcome") == "rollback_failed")
        now = utcnow()
        # The incident closes and reopens around every scheduled run, so the
        # streak start is kept until a check genuinely succeeds. Without that,
        # a run of daily "nothing to do" messages never escalates.
        if not failing_since:
            # Start the streak at the last good check when one is recorded,
            # so a failure already in progress is counted from there.
            delivery = timetable_automation.get("delivery")
            delivery = delivery if isinstance(delivery, dict) else {}
            job = delivery.get("job")
            job = job if isinstance(job, dict) else {}
            failing_since = last_good_check(job) \
                or str(automation_attempt.get("finished_at") or "") \
                or now.isoformat()
        try:
            failing_days = max(0, int(age_seconds(failing_since) // 86400))
        except ValueError:
            failing_since, failing_days = now.isoformat(), 0
        reminder_due = bool(reminded_at) and \
            age_seconds(reminded_at) >= TIMETABLE_REMINDER_HOURS * 3600
        should_notify = (
            incident_opened or bool(pending_timetable_failure)
            or urgent_recovery_failure)
        message = timetable_failure_message(
            phase, automation_attempt, failing_days)
        phone = timetable_phone(phase, automation_attempt, failing_days)
        if should_notify and fingerprint not in notified_failures:
            if notify(message, phone=phone):
                notified_failures.append(fingerprint)
                pending_timetable_failure = ""
                reminded_at = now.isoformat()
            else:
                # Retry a failed Slack send, but do not re-alert for every new
                # safe candidate while the same incident remains open.
                pending_timetable_failure = fingerprint
        elif reminder_due or not reminded_at:
            if notify(message, phone=phone):
                reminded_at = now.isoformat()
            if fingerprint in notified_failures:
                pending_timetable_failure = ""
        elif fingerprint in notified_failures:
            pending_timetable_failure = ""
        if "job:timetable-automation" in remaining_opened:
            remaining_opened.remove("job:timetable-automation")
    elif timetable_automation.get("status") in {"healthy", "idle", "disabled"}:
        pending_timetable_failure = ""
        reminded_at = ""
        failing_since = ""
    else:
        pending_timetable_failure = ""
    if "timetable:operator-missing" in remaining_opened:
        promotion = timetable_automation.get("promotion")
        promotion = promotion if isinstance(promotion, dict) else {}
        notify(missing_operator_message(
            list(promotion.get("missing_operators") or [])), phone="urgent")
        remaining_opened.remove("timetable:operator-missing")
    editorial_issues = {
        "job:editorial-refresh",
        "job:editorial-fetch",
        "job:editorial-promote",
    }.intersection(remaining_opened)
    if editorial_issues:
        notify(editorial_failure_message(editorial_refresh), phone="urgent")
        remaining_opened = [
            issue for issue in remaining_opened
            if issue not in editorial_issues
        ]
    if "job:fleet-automation" in remaining_opened:
        notify(fleet_failure_message(fleet_automation), phone="urgent")
        remaining_opened.remove("job:fleet-automation")
    if "timetable:allowance-still-needed" in remaining_opened:
        notify(allowance_still_needed_message(still_needed), phone="urgent")
        remaining_opened.remove("timetable:allowance-still-needed")
    if "feed:positions" in remaining_opened:
        loss = gaps["position_losses"][-1]
        notify(":warning: Fresh local bus positions dropped from "
               f"{loss['before']} to {loss['local']} as more reports became too old. "
               "The map, bot and audit may be missing buses. This does not show cancellations.")
        remaining_opened.remove("feed:positions")
    if remaining_opened:
        notify(general_incident_message(remaining_opened, jobs), phone="urgent")

    timetable_resolved = "job:timetable-automation" in resolved
    recovery_pending = bool(
        previous.get("timetable_recovery_pending") or timetable_resolved)
    if recovery_pending and timetable_automation.get("status") in {
            "healthy", "idle"}:
        recovery_pending = not notify(
            ":white_check_mark: *Timetable update recovered*\n"
            "The latest automatic check completed safely. The map, website "
            "and bot are using healthy timetable data again.",
            phone=None if unique_issues else "recovery")
    # The position warning and scheduled-job recoveries stay in the digest. Keep
    # immediate recovery messages for user-visible services and endpoints.
    daily_only_recoveries = {
        "job:digest", "job:locality-automation", "job:audit-publish",
        "job:audit-rollup", "job:audit-snapshot", "job:data-health",
        "job:collector-anomaly", "feed:positions", "timetable:operator-missing",
    }
    remaining_resolved = [
        issue for issue in resolved
        if issue != "job:timetable-automation"
        and issue not in daily_only_recoveries
    ]
    if remaining_resolved:
        notify(general_recovery_message(remaining_resolved),
               phone=None if unique_issues else "recovery")
    atomic_json(incident_path, {
        "updated_at": utcnow().isoformat(),
        "active": unique_issues,
        "last_timetable_success_run_id": notified_run,
        "notified_timetable_failure_fingerprints": notified_failures,
        "pending_timetable_failure_fingerprint": pending_timetable_failure,
        "timetable_recovery_pending": recovery_pending,
        "timetable_failure_reminded_at": reminded_at,
        "timetable_failing_since": failing_since,
        "last_editorial_success_blob_sha": notified_editorial_blob,
    })
    print(json.dumps({"status": snapshot["status"], "issues": unique_issues}))
    # Warnings are reported but do not mark the systemd unit as failed.
    return 1 if health_status(unique_issues) == "error" else 0


if __name__ == "__main__":
    raise SystemExit(timing_watch() if sys.argv[1:] == ["--timings-only"] else main())
