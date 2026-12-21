#!/usr/bin/env python3
"""One plain-English daily Slack update for the person running the bot.

Detailed metrics remain in the private health and job records. Slack answers
four human questions instead: is everything working, what changed, what is
still on the agreed plan, and does Tom need to do anything. Routine successes
are folded into this message; failures still alert immediately.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import urllib.request
from datetime import date, datetime, timezone, timedelta
from pathlib import Path
from contextlib import closing
from zoneinfo import ZoneInfo

HOME = Path.home()
LIVE_DB = Path(os.getenv(
    "BBB_LIVE_DB", "/var/lib/bristolbusbot/collector/live.db"))
WEBHOOK_CONF = HOME / ".config" / "busbot-alerts" / "webhook"
# Tom's phone (ntfy). Slack is the full update; the phone gets one line.
PHONE_CONF = HOME / ".config" / "busbot-alerts" / "ntfy"
BOT_DB = Path(os.getenv(
    "BBB_BOT_DB", "/var/lib/bristolbusbot/bot/app_data.db"))
SITE_URL = "http://127.0.0.1:5002/healthz"
AGGREGATE_HEALTH = Path(os.getenv(
    "BBB_AGGREGATE_HEALTH",
    "/var/lib/bristolbusbot/monitoring/health.json"))
DAILY_STATE = Path(os.getenv(
    "BBB_DAILY_DIGEST_STATE",
    "/var/lib/bristolbusbot/monitoring/daily-digest-state.json"))
CURRENT_RELEASES = Path(os.getenv(
    "BBB_CURRENT_RELEASES", str(HOME / "bristolbusbot" / "current")))
DESCRIPTION_HISTORY = Path(os.getenv(
    "BBB_BLURB_HISTORY", "/var/lib/bristolbusbot/blurb-pending/history"))
EDITORIAL_CONTEXT = Path(os.getenv(
    "BBB_EDITORIAL_CONTEXT",
    "/var/lib/bristolbusbot-editorial/editorial-context.json"))


def _post(text: str) -> bool:
    if not WEBHOOK_CONF.exists():
        print("no Slack webhook configured")
        return False
    url = WEBHOOK_CONF.read_text().strip().splitlines()[0].strip()
    req = urllib.request.Request(
        url, data=json.dumps({"text": text}).encode(),
        headers={"Content-Type": "application/json"})
    urllib.request.urlopen(req, timeout=15).read()
    return True


ATTENTION = ("Bus bot: something needs your attention", "Details are in Slack.")


def phone_summary(snapshot: dict, today: date | None = None) -> tuple[str, str, int]:
    """(title, message, ntfy priority) for the daily phone note.

    Anyone who knows the topic can read it, so it only ever says the state;
    the details are in the Slack update. All fine is quiet."""
    if recovery_status(snapshot, today)[0]:
        return (*ATTENTION, 4)
    blurbs = _dict(snapshot.get("blurb_generation"))
    if blurbs.get("status") == "pending_review" or snapshot.get("status") == "warning":
        return (*ATTENTION, 3)
    issues = [str(issue) for issue in (snapshot.get("issues") or [])
              if isinstance(snapshot.get("issues"), list)]
    if snapshot.get("status") == "ok" and not issues:
        return ("Bus bot: all fine", "Everything is working.", 2)
    return ("Bus bot: a snag, nothing to do yet", "Details are in Slack.", 3)


def _post_phone(title: str, message: str, priority: int) -> bool:
    try:
        url = PHONE_CONF.read_text(encoding="utf-8").splitlines()[0].strip()
    except (OSError, IndexError):
        return False
    topic = url.removeprefix("https://ntfy.sh/").strip("/")
    if not url.startswith("https://ntfy.sh/") \
            or not re.fullmatch(r"[A-Za-z0-9_-]{12,64}", topic):
        return False
    request = urllib.request.Request(
        "https://ntfy.sh/", data=json.dumps({
            "topic": topic, "title": title, "message": message,
            "priority": priority, "tags": ["bus"],
        }).encode(), headers={"Content-Type": "application/json"})
    try:
        urllib.request.urlopen(request, timeout=15).read()
        return True
    except (OSError, ValueError):
        return False


def collector_lines() -> list[str]:
    try:
        conn = sqlite3.connect(LIVE_DB.resolve().as_uri() + "?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        cutoff = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
        total = conn.execute(
            "SELECT COUNT(*) FROM vehicles WHERE updated_at > ?", (cutoff,)
        ).fetchone()[0]
        matched = conn.execute(
            "SELECT COUNT(*) FROM vehicles WHERE updated_at > ? "
            "AND trip_id IS NOT NULL", (cutoff,)).fetchone()[0]
        # matched but delay NULL: schedule found, every reading refused by
        # the distance gates -> likely a wrong-schedule match
        suspect = conn.execute(
            "SELECT COUNT(*) FROM vehicles WHERE updated_at > ? "
            "AND trip_id IS NOT NULL AND delay_seconds IS NULL "
            "AND at_depot IS NOT 1", (cutoff,)).fetchone()[0]
        newest = conn.execute(
            "SELECT MAX(updated_at) FROM vehicles").fetchone()[0]
        age = "?"
        if newest:
            dt = datetime.fromisoformat(newest)
            age = f"{(datetime.now(timezone.utc) - dt).total_seconds():.0f}s"
        rate = f"{matched}/{total}" + (f" ({matched / total:.0%})" if total else "")
        flag = " :warning:" if total and suspect / max(matched, 1) > 0.15 else ""
        return [f"*collector*  freshest data {age} old · {total} active · matched {rate}",
                f"*matching*  {suspect} matched-but-ungated (mismatch canary){flag}"]
    except Exception as e:  # noqa: BLE001 - digest must survive any probe
        return [f"*collector*  probe failed: {e}"]


def bot_line() -> str:
    try:
        if not BOT_DB.exists():
            return "*bot*  durable delivery database not found"
        today = datetime.now().strftime("%Y-%m-%d")
        conn = sqlite3.connect(BOT_DB.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            real = conn.execute(
                "SELECT COUNT(*) FROM engagement_analytics "
                "WHERE post_uri IS NOT NULL AND substr(timestamp,1,10)=?",
                (today,),
            ).fetchone()[0]
        finally:
            conn.close()
        return f"*bot*  {real} post(s) to Bluesky today"
    except Exception as e:  # noqa: BLE001
        return f"*bot*  probe failed: {e}"


def site_line() -> str:
    try:
        with urllib.request.urlopen(SITE_URL, timeout=10) as r:
            body = r.read(200).decode(errors="replace")
        return f"*site*  :white_check_mark: healthz {r.status}: {body.strip()[:80]}"
    except Exception as e:  # noqa: BLE001
        return f"*site*  :x: {e}"


def timetable_line() -> str:
    """Read only the aggregate health contract, never raw timetable job files."""
    try:
        snapshot = json.loads(AGGREGATE_HEALTH.read_text(encoding="utf-8"))
        automation = snapshot.get("timetable_automation")
        if not isinstance(automation, dict):
            return "*timetable*  aggregate status unavailable"
        accepted = automation.get("last_accepted")
        accepted = accepted if isinstance(accepted, dict) else {}
        attempt = automation.get("last_attempt")
        attempt = attempt if isinstance(attempt, dict) else {}
        accepted_run = str(accepted.get("run_id") or "none")
        accepted_at = str(accepted.get("accepted_at") or "unknown")[:10]
        attempted_run = str(attempt.get("run_id") or "none")
        outcome = str(attempt.get("outcome") or automation.get("status") or "unknown")
        next_action = str(automation.get("next_action") or "next scheduled check")
        return (
            f"*timetable*  accepted run {accepted_run} ({accepted_at}) - "
            f"last run {attempted_run}: {outcome} - {next_action}"
        )
    except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
        return f"*timetable*  aggregate probe failed: {type(exc).__name__}"


def social_line() -> str:
    """Read the curation status from the same aggregate health contract."""
    try:
        snapshot = json.loads(AGGREGATE_HEALTH.read_text(encoding="utf-8"))
        social = snapshot.get("social_deliveries")
        if not isinstance(social, dict):
            return "*social*  aggregate status unavailable"
        status = str(social.get("status") or "unknown")
        mode = str(social.get("mode") or "shadow")
        deliveries = social.get("deliveries")
        deliveries = deliveries if isinstance(deliveries, dict) else {}
        by_status = deliveries.get("by_status")
        by_status = by_status if isinstance(by_status, dict) else {}
        delivered = int(by_status.get("delivered", 0))
        return f"*social*  {status} - {mode} mode - {delivered} card(s) delivered"
    except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
        return f"*social*  aggregate probe failed: {type(exc).__name__}"


def fleet_line() -> str:
    """Render the single low-touch fleet automation result."""
    try:
        snapshot = json.loads(AGGREGATE_HEALTH.read_text(encoding="utf-8"))
        automation = snapshot.get("fleet_automation")
        if not isinstance(automation, dict):
            return "*fleet*  aggregate status unavailable"
        status = str(automation.get("status") or "unknown")
        if status == "disabled":
            return "*fleet*  weekly safe refresh is off"
        if status == "pending":
            return "*fleet*  weekly safe refresh enabled - first run pending"
        attempt = automation.get("last_attempt")
        attempt = attempt if isinstance(attempt, dict) else {}
        outcome = str(attempt.get("outcome") or "unknown")
        finished = str(attempt.get("finished_at") or "unknown")[:10]
        before = attempt.get("live_records_before")
        after = attempt.get("candidate_records")
        added = attempt.get("added")
        removed = attempt.get("removed")
        changed = attempt.get("changed")
        flag = ":white_check_mark:" if status == "healthy" else ":warning:"
        return (
            f"*fleet*  {flag} {outcome} ({finished}) - records {before}->{after} - "
            f"+{added}/-{removed}/{changed} changed"
        )
    except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
        return f"*fleet*  aggregate probe failed: {type(exc).__name__}"


def data_health_line() -> str:
    """Render the bounded, report-only data-health result from aggregate health."""
    try:
        snapshot = json.loads(AGGREGATE_HEALTH.read_text(encoding="utf-8"))
        report = snapshot.get("data_health")
        if not isinstance(report, dict):
            return "*data*  report unavailable"
        status = str(report.get("status") or "unavailable")
        if status in {"unavailable", "stale"}:
            return f"*data*  :warning: report {status}"
        summary = report.get("summary")
        summary = summary if isinstance(summary, dict) else {}
        observed = int(summary.get("observed_identities", 0))
        if status == "clean":
            age = float(summary.get("fleet_age_days", 0))
            return (f"*data*  :white_check_mark: {observed} recent buses checked"
                    f" - fleet file {age:.1f}d old - report-only")

        collapses = int(summary.get("operator_collapses", 0))
        if collapses:
            fleet = report.get("fleet")
            fleet = fleet if isinstance(fleet, dict) else {}
            details = fleet.get("operator_collapses")
            details = details if isinstance(details, list) else []
            first = details[0] if details and isinstance(details[0], dict) else {}
            operator = str(first.get("operator") or "operator")
            previous = int(first.get("previous", 0))
            current = int(first.get("current", 0))
            return (f"*data*  :warning: {operator} fleet count collapsed "
                    f"{previous}->{current} - report-only")

        missing_fleet = int(summary.get("missing_fleet", 0))
        current_missing_fleet = int(
            summary.get("current_missing_fleet", missing_fleet))
        missing_livery = int(summary.get("missing_livery", 0))
        current_missing_livery = int(
            summary.get("current_missing_livery", missing_livery))
        thresholds = report.get("thresholds")
        thresholds = thresholds if isinstance(thresholds, dict) else {}
        observed_days = int(thresholds.get("observed_days", 56))
        current_hours = int(thresholds.get("current_vehicle_hours", 24))
        missing_stops = int(summary.get("missing_stop_localities", 0))
        blurbs = summary.get("missing_blurbs")
        blurbs = blurbs if isinstance(blurbs, dict) else {}
        in_service = int(blurbs.get("in_service", 0))
        waiting = int(blurbs.get("waiting", 0))
        depot = int(blurbs.get("depot", 0))
        return (
            f"*data*  :information_source: {missing_fleet} identities unmatched "
            f"across {observed_days}d ({current_missing_fleet} in the last "
            f"{current_hours}h) - {missing_livery} source livery gaps "
            f"({current_missing_livery} current) - blurb gaps "
            f"{in_service}/{waiting}/{depot} (service/wait/depot) - "
            f"{missing_stops} locality gaps - report-only"
        )
    except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
        return f"*data*  aggregate probe failed: {type(exc).__name__}"


def blurb_line() -> str:
    """Show only whether a review is waiting and this month's bounded use."""
    try:
        snapshot = json.loads(AGGREGATE_HEALTH.read_text(encoding="utf-8"))
        generation = snapshot.get("blurb_generation")
        if not isinstance(generation, dict):
            return "*blurbs*  aggregate status unavailable"
        status = str(generation.get("status") or "unknown")
        if status == "disabled":
            return "*blurbs*  weekly missing-description check is off"
        usage = generation.get("month_usage")
        usage = usage if isinstance(usage, dict) else {}
        requests = int(usage.get("requests", 0))
        tokens = int(usage.get("input_tokens", 0)) \
            + int(usage.get("output_tokens", 0))
        if status == "pending_review":
            pending = generation.get("pending_review")
            pending = pending if isinstance(pending, dict) else {}
            return (f"*blurbs*  {int(pending.get('buses', 0))} bus(es) "
                    f"waiting for your review - {requests} request(s), "
                    f"{tokens} token(s) this month")
        if status == "healthy":
            return (f"*blurbs*  :white_check_mark: nothing waiting - "
                    f"{requests} request(s), {tokens} token(s) this month")
        if status == "pending":
            return "*blurbs*  weekly safe generation enabled - first run pending"
        return (f"*blurbs*  :warning: {status} - "
                f"{str(generation.get('failure_code') or 'check the job record')}")
    except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
        return f"*blurbs*  aggregate probe failed: {type(exc).__name__}"


def anomaly_line() -> str:
    """Render the latest bounded collector-quality report from aggregate health."""
    try:
        snapshot = json.loads(AGGREGATE_HEALTH.read_text(encoding="utf-8"))
        report = snapshot.get("collector_anomaly")
        if not isinstance(report, dict):
            return "*anomalies*  report unavailable"
        status = str(report.get("status") or "unavailable")
        if status in {"unavailable", "stale"}:
            return f"*anomalies*  :warning: report {status}"

        coverage = report.get("coverage")
        coverage = coverage if isinstance(coverage, dict) else {}
        detectors = report.get("detectors")
        detectors = detectors if isinstance(detectors, dict) else {}
        metrics = report.get("poll_metrics")
        metrics = metrics if isinstance(metrics, dict) else {}
        older = metrics.get("older_half")
        older = older if isinstance(older, dict) else {}
        recent = metrics.get("recent_half")
        recent = recent if isinstance(recent, dict) else {}

        def detector_count(name: str) -> int:
            value = detectors.get(name)
            value = value if isinstance(value, dict) else {}
            return int(value.get("count", 0))

        def percent(value: object) -> str:
            return (f"{float(value):.1%}"
                    if isinstance(value, (int, float)) else "?")

        gps = detectors.get("gps_distance_m")
        gps = gps if isinstance(gps, dict) else {}
        counts = {
            "extreme": detector_count("extreme_delays"),
            "backwards": detector_count("backwards_stop_progress"),
            "speeds": detector_count("timetable_stop_transition_speeds")
            or detector_count("impossible_implied_speeds"),
            "overlaps": detector_count("overlapping_vehicle_trips"),
            "near_gate": detector_count("gps_near_match_gate"),
        }
        flag = ":warning:" if any(counts.values()) else ":white_check_mark:"
        return (
            f"*anomalies*  {flag} 48h/{int(coverage.get('observations', 0)):,} obs - "
            f"extreme-delay readings {counts['extreme']:,} - backwards flags "
            f"{counts['backwards']:,} - trip-overlap flags {counts['overlaps']:,} - "
            f"stop-transition speed flags {counts['speeds']:,} - near GPS gate "
            f"{counts['near_gate']:,} - "
            f"match {percent(older.get('match_rate'))}->{percent(recent.get('match_rate'))} - "
            f"GPS p95 {int(gps.get('p95', 0))}m - report-only"
        )
    except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
        return f"*anomalies*  aggregate probe failed: {type(exc).__name__}"


def pi_line() -> str:
    try:
        du = shutil.disk_usage("/")
        disk = f"{du.free / 1e9:.1f}GB free of {du.total / 1e9:.0f}GB"
        temp = "?"
        tz = Path("/sys/class/thermal/thermal_zone0/temp")
        if tz.exists():
            temp = f"{int(tz.read_text().strip()) / 1000:.0f}C"
        mem = "?"
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable"):
                mem = f"{int(re.sub(r'[^0-9]', '', line)) / 1048576:.1f}GB avail"
                break
        return f"*pi*  {disk} · {mem} · cpu {temp}"
    except Exception as e:  # noqa: BLE001
        return f"*pi*  probe failed: {e}"


def _dict(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _read_json(path: Path) -> dict:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"{path} does not contain an object")
    return value


def _current_release_fingerprints() -> dict[str, str]:
    releases: dict[str, str] = {}
    for component in ("collector", "pipeline", "site", "bot", "social"):
        path = CURRENT_RELEASES / component
        try:
            releases[component] = path.resolve(strict=True).name
        except OSError:
            continue
    return releases


def _progress_fingerprints(snapshot: dict) -> dict[str, object]:
    timetable = _dict(snapshot.get("timetable_automation"))
    accepted = _dict(timetable.get("last_accepted"))
    fleet = _dict(snapshot.get("fleet_automation"))
    fleet_attempt = _dict(fleet.get("last_attempt"))
    locality = _dict(snapshot.get("locality_automation"))
    locality_attempt = _dict(locality.get("last_attempt"))
    blurbs = _dict(snapshot.get("blurb_generation"))
    blurb_job = _dict(blurbs.get("job"))
    jobs = _dict(snapshot.get("jobs"))
    audit_publish = _dict(jobs.get("audit-publish"))
    return {
        "timetable": accepted.get("run_id"),
        "fleet": fleet_attempt.get("finished_at"),
        "localities": locality_attempt.get("finished_at"),
        "descriptions": blurb_job.get("last_finished_at"),
        "audit_publish": audit_publish.get("last_success_at"),
        "releases": _current_release_fingerprints(),
    }


def _changed(current: dict, previous: dict, key: str) -> bool:
    value = current.get(key)
    return value not in (None, {}, "") and value != previous.get(key)


def progress_lines(snapshot: dict, previous_state: dict,
                   today: date | None = None) -> tuple[str, list[str]]:
    """Summarise meaningful progress without exposing release or job IDs."""
    today = today or date.today()
    previous = _dict(previous_state.get("fingerprints"))
    current = _progress_fingerprints(snapshot)
    if not previous:
        return "Since yesterday", []

    lines: list[str] = []
    if _changed(current, previous, "timetable"):
        lines.append("A new timetable passed its safety checks and went live.")
    if _changed(current, previous, "audit_publish"):
        lines.append("Yesterday's public performance report published successfully.")
    if _changed(current, previous, "releases"):
        lines.append("A software update was installed and the live checks passed.")
    return "Since yesterday", lines


def _count(value: object) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _day(value: object) -> str | None:
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return f"{moment.day} {moment.strftime('%b')}"


def _days_since(value: object, today: date) -> int | None:
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00")).date()
    except (TypeError, ValueError):
        return None
    return max(0, (today - moment).days)


STANDING_COUNTS_VERSION = 3


def weekly_missing_details(snapshot: dict) -> dict:
    report = _dict(snapshot.get("data_health"))
    if report.get("status") in {"unavailable", "stale"}:
        return {}
    return _dict(report.get("weekly_missing_details"))


def odd_reading_counts(snapshot: dict) -> dict[str, int] | None:
    anomalies = _dict(snapshot.get("collector_anomaly"))
    if str(anomalies.get("status") or "unavailable") in {"unavailable", "stale"}:
        return None
    detectors = _dict(anomalies.get("detectors"))

    def count(name: str) -> int:
        return _count(_dict(detectors.get(name)).get("count"))

    speed_detector = ("timetable_stop_transition_speeds"
                      if "timetable_stop_transition_speeds" in detectors
                      else "impossible_implied_speeds")
    return {
        "very late or early": count("extreme_delays"),
        "stops in reverse order": count("backwards_stop_progress"),
        "impossible speed": count(speed_detector),
        "bus on two journeys at once": count("overlapping_vehicle_trips"),
        "far from the stop": count("gps_near_match_gate"),
    }


def standing_counts(snapshot: dict) -> dict[str, int | None]:
    """The counts behind the two standing notes, for day-to-day comparison."""
    missing = weekly_missing_details(snapshot).get("distinct_buses")
    odd = odd_reading_counts(snapshot)
    return {"missing_details": _count(missing) if missing is not None else None,
            "odd_readings": sum(odd.values()) if odd is not None else None}


def timetable_days_failing(snapshot: dict, today: date) -> int | None:
    return timetable_failing_days(snapshot, today)


TIMETABLE_MAX_AGE_DAYS = 7


def _timetable_verification_age(timetable: dict, accepted_at: object, today: date) -> int | None:
    accepted_age = _days_since(accepted_at, today)
    if accepted_age is None:
        return None
    ages = [accepted_age]
    if timetable.get("status") == "healthy":
        for section in (timetable, _dict(timetable.get("promotion"))):
            attempt = _dict(section.get("last_attempt"))
            if attempt.get("outcome") in {"accepted", "no_change"}:
                attempt_age = _days_since(attempt.get("finished_at"), today)
                if attempt_age is not None:
                    ages.append(attempt_age)
    return min(ages)


def problems(snapshot: dict, today: date | None = None) -> list[str]:
    """Sentences for what is wrong today, each naming the thing and why."""
    today = today or datetime.now(timezone.utc).date()
    found: list[str] = [str(item) for item in snapshot.get("failures") or []
                        if isinstance(snapshot.get("failures"), list)]
    timetable = _dict(snapshot.get("timetable_automation"))
    accepted = _dict(timetable.get("last_accepted"))
    if timetable.get("status") == "failed":
        stuck = timetable_failing_days(snapshot, today) or 0
        what = str(snapshot.get("timetable_problem") or
                   "It failed a safety check that has no plain description yet.")
        if stuck >= TIMETABLE_STUCK_DAYS:
            found.append(f"Timetable updates have been rejected for {stuck} days running. "
                         f"{what} The current timetable stays live, but retries are not fixing it.")
    size = _dict(snapshot.get("timetable_size"))
    if _count(size.get("limit_bytes")) and \
            _count(size.get("bytes")) >= TIMETABLE_SIZE_WARNING * _count(size.get("limit_bytes")):
        found.append(f"The timetable file is {_count(size.get('bytes')) / MIB:.0f} MiB, over 90% of "
                     f"the {_count(size.get('limit_bytes')) / MIB:.0f} MiB the Pi accepts; "
                     "the next update may be refused.")
    age = _days_since(accepted.get("accepted_at"), today)
    verified_age = _timetable_verification_age(timetable, accepted.get("accepted_at"), today)
    if age is None or verified_age is None:
        found.append("The timetable's last update date is unknown.")
    elif verified_age > TIMETABLE_MAX_AGE_DAYS:
        found.append(f"The timetable was last updated {age} days ago "
                     f"({_day(accepted.get('accepted_at'))}), longer than the usual week.")
    anomalies = _dict(snapshot.get("collector_anomaly"))
    if str(anomalies.get("status") or "unavailable") in {"unavailable", "stale"}:
        found.append("The overnight odd-reading check did not produce a current report.")
    return found


def recovery_status(snapshot: dict, today: date | None = None) -> tuple[list[str], list[str]]:
    """Kept for the phone note: (problems, nothing)."""
    return problems(snapshot, today), []


def overall_line(snapshot: dict, found: list[str] | None = None) -> str:
    issues = snapshot.get("issues")
    issues = issues if isinstance(issues, list) else []
    if found:
        return ":warning: *Something needs looking at.*"
    if snapshot.get("status") == "warning" or _dict(
            snapshot.get("blurb_generation")).get("status") == "pending_review":
        return ":large_yellow_circle: *Service update*"
    if issues == ["job:timetable-automation"] and _dict(
            snapshot.get("timetable_automation")).get("status") == "failed":
        return ":large_yellow_circle: *Timetable update delayed*"
    if snapshot.get("status") != "ok" or issues:
        return ":warning: *Something needs looking at.*"
    return ":white_check_mark: *Everything is working.*"


def timetable_today_line(snapshot: dict, today: date) -> str | None:
    """Only on a day the timetable is not otherwise mentioned."""
    timetable = _dict(snapshot.get("timetable_automation"))
    accepted = _dict(timetable.get("last_accepted"))
    if timetable.get("status") == "failed":
        what = str(snapshot.get("timetable_problem") or "")
        return ("A proposed timetable update was rejected. " + (what + " " if what else "")
                + "The current timetable stays live and the Pi will retry at the next check.")
    when = _day(accepted.get("accepted_at"))
    verified_age = _timetable_verification_age(timetable, accepted.get("accepted_at"), today)
    if when is None or verified_age is None or verified_age > TIMETABLE_MAX_AGE_DAYS:
        return None    # reported as a problem instead
    if accepted.get("source") == "by_hand":
        return f"Timetable: current, put on by hand {when}."
    return f"Timetable: current, last updated {when}."


TIMETABLE_SIZE_WARNING = 0.9
MIB = 1024 * 1024


def timetable_size_lines(snapshot: dict, previous_state: dict, today: date) -> list[str]:
    """Mondays: the timetable's size and its change over the week (#130)."""
    size = _dict(snapshot.get("timetable_size"))
    current, limit = _count(size.get("bytes")), _count(size.get("limit_bytes"))
    if not current or not limit or today.weekday() != 0:
        return []
    history = _dict(previous_state.get("timetable_bytes"))
    week_ago = (today - timedelta(days=7)).isoformat()
    earlier = [value for day, value in sorted(history.items()) if day <= week_ago]
    line = (f"Timetable file: {current / MIB:.0f} MiB, {100 * current / limit:.0f}% of the "
            f"{limit / MIB:.0f} MiB the Pi accepts")
    if earlier:
        change = (current - _count(earlier[-1])) / MIB
        line += f" ({'up' if change >= 0 else 'down'} {abs(change):.0f} MiB on last week)"
    return [line + "."]


DAILY_EXPORT_NAMES = {"readings": "readings", "rare-workings": "rare workings",
                      "writer-drafts": "writer drafts", "reports": "reports"}
DAILY_EXPORT_REASONS = {
    "store_not_configured": "the private store is not set up yet",
    "push_failed": "it could not reach the private store",
    "source_missing": "its source file is missing",
    "source_unreadable": "its source could not be read",
    "source_table_missing": "a table it needs is missing",
    "query_would_scan": "it would have had to read a whole table, so it stopped",
    "secret_scan_finding": "the secret scan flagged its contents",
    "file_too_large": "the file was larger than allowed",
}


def daily_export_lines(snapshot: dict, today: date) -> list[str]:
    """One plain line on the nightly small data export (#152)."""
    status = _dict(snapshot.get("daily_export"))
    if not status:
        return []
    try:
        finished = datetime.fromisoformat(str(status.get("finished_at")))
        stale = (today - finished.astimezone(timezone.utc).date()).days > 1
    except ValueError:
        stale = True
    if stale:
        return ["Data export for the PC: no run since "
                f"{str(status.get('finished_at'))[:10]}."]
    parts = _dict(status.get("parts"))
    failed = {name: _dict(part) for name, part in parts.items() if not _dict(part).get("ok")}
    left = sum(_count(_dict(part).get("days_left")) or 0 for part in parts.values())
    sent = [label for name, label in DAILY_EXPORT_NAMES.items() if name in parts and name not in failed]
    sent_names = f"{', '.join(sent[:-1])} and {sent[-1]}" if len(sent) > 1 else "".join(sent)
    if not failed:
        if not sent_names:
            return []
        line = f"Data export for the PC: {sent_names} all sent"
        return [line + (f"; {left} catch-up days still to go." if left else ".")]
    reasons = {_dict(part).get("reason") for part in failed.values()}
    if reasons == {"store_not_configured"}:
        return ["Data export for the PC: not running yet, the private store is not set up."]
    failures = "; ".join(
        f"{DAILY_EXPORT_NAMES.get(name, name)} failed because "
        f"{DAILY_EXPORT_REASONS.get(str(part.get('reason')), 'of an unexpected error')}"
        for name, part in failed.items())
    return [f"Data export for the PC: {failures}"
            + (f"; {sent_names} sent." if sent_names else ".")]


def change_lines(snapshot: dict, previous_state: dict) -> list[str]:
    """Compare Sunday snapshots only. Each anomaly count covers 48 hours."""
    before = (_dict(previous_state.get("counts"))
              if previous_state.get("standing_counts_version") == STANDING_COUNTS_VERSION
              else {})
    result = []
    for key, value in standing_counts(snapshot).items():
        earlier = before.get(key)
        if not isinstance(earlier, int) or value is None or value == earlier:
            continue
        label = ("Buses with incomplete details over seven days" if key == "missing_details"
                 else "Diagnostic flags over 48 hours")
        result.append(f"{label} changed from {earlier:,} to {value:,} since last Sunday.")
    return result


def timetable_failing_days(snapshot: dict, today: date | None = None) -> int | None:
    """Days since the timetable check last succeeded, while it is failing."""
    timetable = _dict(snapshot.get('timetable_automation'))
    if timetable.get('status') != 'failed':
        return None
    today = today or datetime.now(timezone.utc).date()
    job = _dict(_dict(timetable.get('delivery')).get('job'))
    days = []
    # A routine "nothing due yet" skip also means the check was working.
    for key in ('last_success_at', 'last_skipped_at', 'last_ok_at'):
        try:
            days.append(max(0, (today - datetime.fromisoformat(
                str(job.get(key)).replace('Z', '+00:00')).date()).days))
        except (ValueError, TypeError):
            continue
    return min(days) if days else None  # unknown is reported separately


TIMETABLE_STUCK_DAYS = 2


def moving_occasion_lines(today: date | None = None,
                          path: Path | None = None) -> list[str]:
    """Moving-date occasions (Easter, Diwali...) are one entry per year. When
    the latest entry for one ended over 30 days ago, next year's is missing."""
    today = today or date.today()
    try:
        document = json.loads((path or EDITORIAL_CONTEXT).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    latest: dict[str, tuple[date, str]] = {}
    for item in document.get("occasions", []) if isinstance(document, dict) else []:
        schedule = _dict(_dict(item).get("schedule"))
        if schedule.get("kind") != "date_range":
            continue
        name = re.sub(r"-\d{4}$", "", str(item.get("id", "")))
        try:
            end = date.fromisoformat(str(schedule.get("end")))
        except ValueError:
            continue
        if name not in latest or end > latest[name][0]:
            latest[name] = (end, str(item.get("label") or name))
    overdue = sorted(label for end, label in latest.values() if (today - end).days > 30)
    if not overdue:
        return []
    return [f"Occasions needing next year's dates: {', '.join(overdue)}. "
            "Ask Claude to add them, checked against a source."]


FACT_CHECK_WORDS = {
    "unverified": "its source no longer shows it",
    "unfetchable": "its source could not be read",
    "needs_review": "it is too vague to check automatically, so it needs a person",
}


def fact_check_lines(today: date | None = None, path: Path | None = None) -> list[str]:
    """One line per live fact the weekly re-check (planning #170) could not
    verify. It still retires on its own review date; nothing else happens."""
    today = today or date.today()
    try:
        document = json.loads((path or EDITORIAL_CONTEXT).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    lines = []
    for item in document.get("facts", []) if isinstance(document, dict) else []:
        fact = _dict(item)
        words = FACT_CHECK_WORDS.get(_dict(fact.get("verification")).get("result"))
        due = _day(fact.get("review_due"))
        try:
            live = date.fromisoformat(str(fact.get("review_due"))) >= today
        except ValueError:
            live = False
        if words and due and live:
            lines.append(f"Fact {fact.get('id')} was not re-checked: {words}. "
                         f"It retires on {due}.")
    return lines


def published_description_lines(today: date | None = None,
                                history: Path | None = None,
                                since: datetime | None = None) -> list[str]:
    """One line: descriptions published in the last week. The 'pull any you
    don't like' prompt only when some are new since the previous message."""
    today = today or datetime.now(timezone.utc).date()
    count, new = 0, 0
    for path in sorted((history or DESCRIPTION_HISTORY).glob("*.approved.json")):
        try:
            batch = json.loads(path.read_text(encoding="utf-8"))
            created = datetime.fromisoformat(
                str(batch.get("created_at", "")).replace("Z", "+00:00"))
        except (OSError, ValueError):
            continue
        if not 0 <= (today - created.date()).days <= 7:
            continue
        items = sum(len(_dict(entries)) for entries in _dict(batch.get("additions")).values())
        count += items
        if since is not None and created.tzinfo is not None and created > since:
            new += items
    if not new:
        return []
    noun = "description" if new == 1 else "descriptions"
    return [f"{new} new bus {noun} went live ({count} this week). They show on each "
            "bus's page on bristolbuses.live; ask Claude to pull any you don't like."]


def action_line(snapshot: dict, found: list[str]) -> str:
    if found:
        return "*You need to do:* Ask Claude to look at the problem above."
    blurbs = _dict(snapshot.get("blurb_generation"))
    if blurbs.get("status") == "pending_review":
        buses = int(_dict(blurbs.get("pending_review")).get("buses", 0) or 0)
        noun = "bus" if buses == 1 else "buses"
        return (f"*You need to do:* Review descriptions for {buses} {noun} when "
                "convenient. Nothing will publish by itself.")
    return ""


# The bot's posting interval, measured from its own recent posts (#163). The
# last few gaps are used, so a change shows in the next morning's message.
POSTING_SAMPLE_POSTS = 7


def posting_interval_minutes(now: datetime | None = None) -> int | None:
    """How often the bot is posting now, to the nearest 5 minutes, or None."""
    now = now or datetime.now(timezone.utc)
    try:
        if not BOT_DB.exists():
            return None
        conn = sqlite3.connect(BOT_DB.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            rows = conn.execute(
                "SELECT timestamp FROM engagement_analytics "
                "WHERE post_uri IS NOT NULL ORDER BY id DESC LIMIT 200"
            ).fetchall()
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        return None
    times = []
    for (value,) in rows:
        try:
            moment = datetime.fromisoformat(str(value))
        except ValueError:
            continue
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        if timedelta(0) <= now - moment <= timedelta(hours=24):
            times.append(moment)
    times = sorted(times)[-POSTING_SAMPLE_POSTS:]
    gaps = sorted((later - earlier).total_seconds() / 60
                  for earlier, later in zip(times, times[1:]))
    if len(gaps) < 3:
        return None
    middle = gaps[len(gaps) // 2] if len(gaps) % 2 else (
        gaps[len(gaps) // 2 - 1] + gaps[len(gaps) // 2]) / 2
    return max(5, int(5 * round(middle / 5)))


def posting_interval_lines(minutes: int | None, previous_state: dict) -> list[str]:
    """One line when the posting interval is new or has changed, else nothing."""
    if minutes is None:
        return []
    before = previous_state.get("posting_interval_minutes")
    if before == minutes:
        return []
    if isinstance(before, int) and before > 0:
        return [f"Bot: now posting about every {minutes} minutes (was every {before})."]
    return [f"Bot: posting about every {minutes} minutes."]


REPORTS_DB = Path("/var/lib/bristolbusbot/reports/reports.db")


def reports_line(today: date) -> str:
    label = "Spot-checks logged yesterday: "
    london = ZoneInfo("Europe/London")
    bounds = [datetime.combine(day, datetime.min.time(), london)
              .astimezone(timezone.utc).isoformat()
              for day in (today - timedelta(days=1), today)]
    try:
        if not REPORTS_DB.exists():
            return label + "unavailable"
        with closing(sqlite3.connect(REPORTS_DB.as_uri() + "?mode=ro", uri=True, timeout=1)) as conn:
            count = conn.execute(
                "SELECT count(*) FROM reports WHERE deleted_at IS NULL "
                "AND received_at >= ? AND received_at < ?", bounds).fetchone()[0]
        return label + str(count)
    except (OSError, sqlite3.Error):
        return label + "unavailable"


def daily_message(snapshot: dict, previous_state: dict | None = None,
                  today: date | None = None,
                  history: Path | None = None,
                  posting_minutes: int | None = None) -> str:
    """Only what is true today: no fixed text beyond the heading (#141)."""
    today = today or datetime.now(timezone.utc).date()
    previous_state = previous_state or {}
    found = problems(snapshot, today)
    heading, progress = progress_lines(snapshot, previous_state, today)
    try:
        since = datetime.fromisoformat(str(previous_state.get("sent_at")))
    except (TypeError, ValueError):
        since = None
    expiry = set(snapshot.get("expiry_notes") or [])
    seen = set(previous_state.get("expiry_notes") or [])
    notes = [str(note) for note in snapshot.get("notes") or []
             if note not in expiry or note not in seen]
    issues = snapshot.get("issues") or []
    areas = _dict(snapshot.get("issue_areas"))
    warning = []
    for issue in issues:
        if issue == "job:timetable-automation" and _dict(
                snapshot.get("timetable_automation")).get("status") == "failed":
            continue
        area = areas.get(issue) or "an automatic check"
        if issue == "timetable:operator-missing":
            warning.append(snapshot.get("operator_impact") or "Check missing timetable services.")
        elif issue == "feed:positions":
            warning.append("Fresh local bus positions have dropped. The latest check still shows a gap.")
        elif snapshot.get("status") == "warning":
            warning.append(f"Check {area}.")
        elif not (issue.startswith("job:") and snapshot.get("failures")):
            found.append(f"Check {area}.")
    if snapshot.get("status") in {"warning", "error"} and not issues and not found:
        found.append("The health check did not identify which service is affected.")
    if snapshot.get("status") not in {"ok", "warning", "error"}:
        found.append("The latest health status is unavailable.")
    if _dict(snapshot.get("data_health")).get("status") in {"stale", "unavailable"}:
        found.append("The fleet data check did not produce a current report.")
    if "generated_at" in snapshot:
        try:
            at = datetime.fromisoformat(snapshot["generated_at"].replace("Z", "+00:00"))
            if datetime.now(timezone.utc) - at > timedelta(minutes=45):
                found.append("The health check is over 45 minutes old.")
        except (ValueError, TypeError, AttributeError):
            found.append("The health check time is unavailable.")
    timetable_note = timetable_today_line(snapshot, today)
    reviews = _dict(snapshot.get("editorial_reviews"))
    overdue_count = _count(reviews.get("count"))
    oldest_due = _day(reviews.get("oldest_due"))
    if any(line.startswith("Timetable updates have been rejected") for line in found):
        timetable_note = None    # already said under the problem
    weekly = _dict(previous_state.get("sunday"))
    comparisons = (change_lines(snapshot, weekly) if today.weekday() == 6 and
                   weekly.get("date") == (today - timedelta(days=7)).isoformat() else [])
    report = reports_line(today)
    exports = daily_export_lines(snapshot, today)
    parts = _dict(_dict(snapshot.get("daily_export")).get("parts"))
    if exports and (any(not _dict(part).get("ok") for part in parts.values())
                    or exports[0].startswith("Data export for the PC: no run")):
        found.extend(exports)
        exports = []
    elif not any(_count(_dict(part).get("days_left")) for part in parts.values()):
        exports = []
    today_items = [
        *warning,
        *([timetable_note] if timetable_note and not timetable_note.startswith(
            "Timetable: current, last updated") else []),
        *timetable_size_lines(snapshot, previous_state, today),
        *exports, *notes,
        *published_description_lines(today, history, since),
        *moving_occasion_lines(today),
        *fact_check_lines(today),
        *posting_interval_lines(posting_minutes, previous_state),
        *([f"Facts due a check: {overdue_count} (oldest due {oldest_due})"]
          if overdue_count > 0 and oldest_due else []),
        *([report] if not report.endswith(": 0") else []),
    ]
    headline = overall_line(snapshot, found)
    if not found and (overdue_count or report.endswith(": unavailable")):
        headline = ":large_yellow_circle: *Service update*"
    lines = [f":bus: *Bristol Bus Bot - {today:%A} {today.day} {today:%B}*",
             headline]
    if found:
        lines += [f"- {line}" for line in found]
    for title, items in (("Today", today_items), (heading, progress),
                         ("Weekly comparison", comparisons)):
        if items:
            lines += ["", f"*{title}*", *(f"- {line}" for line in items)]
    action = action_line(snapshot, found)
    if action:
        lines += ["", action]
    return "\n".join(lines)


def _size_history(snapshot: dict, previous: dict) -> dict[str, int]:
    """The last five weeks of daily timetable sizes, for the weekly change."""
    history = {day: _count(value) for day, value in _dict(previous.get("timetable_bytes")).items()}
    size = _count(_dict(snapshot.get("timetable_size")).get("bytes"))
    if size:
        history[datetime.now(timezone.utc).date().isoformat()] = size
    return dict(sorted(history.items())[-35:])


def _write_state(snapshot: dict, previous: dict | None = None,
                 posting_minutes: int | None = None) -> None:
    previous = previous or {}
    payload = {
        "schema_version": 2,
        "sent_at": datetime.now(timezone.utc).isoformat(),
        "fingerprints": _progress_fingerprints(snapshot),
        "standing_counts_version": STANDING_COUNTS_VERSION,
        "counts": standing_counts(snapshot),
        "timetable_bytes": _size_history(snapshot, previous),
    }
    payload["expiry_notes"] = snapshot.get("expiry_notes") or []
    today = datetime.now(timezone.utc).date()
    payload["sunday"] = ({"date": today.isoformat(),
                          "standing_counts_version": STANDING_COUNTS_VERSION,
                          "counts": standing_counts(snapshot)}
                         if today.weekday() == 6 else previous.get("sunday"))
    minutes = posting_minutes or previous.get("posting_interval_minutes")
    if isinstance(minutes, int) and minutes > 0:
        payload["posting_interval_minutes"] = minutes
    DAILY_STATE.parent.mkdir(parents=True, exist_ok=True)
    temporary = DAILY_STATE.with_name(DAILY_STATE.name + ".tmp")
    temporary.write_text(json.dumps(payload, sort_keys=True) + "\n",
                         encoding="utf-8")
    os.replace(temporary, DAILY_STATE)


def main() -> None:
    try:
        snapshot = _read_json(AGGREGATE_HEALTH)
    except (OSError, ValueError):
        snapshot = {"status": "error", "failures": ["The health report could not be read."]}
    snapshot.setdefault("generated_at", None)
    try:
        previous = _read_json(DAILY_STATE)
    except (OSError, json.JSONDecodeError, ValueError):
        previous = {}
    posting_minutes = posting_interval_minutes()
    message = daily_message(snapshot, previous, posting_minutes=posting_minutes)
    phone_payload = phone_summary(snapshot)
    phone_ok = _post_phone(*phone_payload) or _post_phone(*phone_payload)
    print("daily phone summary sent" if phone_ok else "daily phone summary failed")
    if not phone_ok:
        message += "\n\n:warning: The phone service did not confirm this morning's notification."
    for _ in range(2):
        try:
            sent = _post(message)
        except (OSError, ValueError, IndexError):
            continue
        if sent:
            _write_state(snapshot, previous, posting_minutes)
            print("daily update posted")
            return
    raise SystemExit("Daily Slack delivery failed")


if __name__ == "__main__":
    main()
