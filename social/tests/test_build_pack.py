from __future__ import annotations

import sys
import sqlite3
from datetime import datetime, timezone
import json
from pathlib import Path

import pytest


SOCIAL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SOCIAL))

import build_pack  # noqa: E402

try:
    from collector import audit_db  # noqa: E402
except ModuleNotFoundError:
    sys.path.insert(0, str(SOCIAL.parent / "collector" / "src"))
    from collector import audit_db  # noqa: E402


def audit_payload(*, gap: bool = False, readings: int = 200):
    days = []
    for index in range(7):
        day = 20 + index + (1 if gap and index == 6 else 0)
        on_time = 120 + index
        overall = {
            "readings_in_gate": readings,
            "on_time": on_time,
            "early": 20,
            "late": readings - on_time - 20,
            "on_time_pct": round(100 * on_time / readings, 1),
            "sample_support": dict(readings=readings,on_time=on_time,journeys=readings,
                                   squared_weights=readings,service_days=1),
        }
        fleet = [
            {
                "model": "Electric model", "electric": True,
                "fuel": "electric", "readings_in_gate": 80,
                "on_time": 50, "on_time_pct": 62.5,
                "sample_support": dict(readings=80,on_time=50,journeys=80,squared_weights=80,service_days=1),
            },
            {
                "model": "Diesel model", "electric": False,
                "fuel": "diesel", "readings_in_gate": 100,
                "on_time": 70, "on_time_pct": 70.0,
                "sample_support": dict(readings=100,on_time=70,journeys=100,squared_weights=100,service_days=1),
            },
        ]
        days.append({
            "service_date": f"202607{day:02d}",
            "by_operator": {
                "ALL": {"overall": dict(overall), "fleet": fleet},
                "FBRI": {"overall": dict(overall), "fleet": fleet},
                "SCGL": {
                    "overall": {
                        "readings_in_gate": 80,
                        "on_time": 52,
                        "on_time_pct": 65.0,
                        "sample_support": dict(readings=80,on_time=52,journeys=80,
                                               squared_weights=80,service_days=1),
                    },
                    "fleet": fleet,
                },
            },
        })
    return {
        "operator": "FBRI",
        "operator_name": "First Bristol",
        "operators": [
            {"code": "ALL", "name": "WECA network"},
            {"code": "FBRI", "name": "First Bristol"},
            {"code": "SCGL", "name": "Stagecoach West"},
        ],
        "target_pct": 95,
        "target_year": 2030,
        "current_target_pct": 87,
        "current_target_financial_year": "2026-27",
        "current_target_source": (
            "West of England Enhanced Partnership Scheme V7.02 (July 2025), "
            "Appendix 5, Table 9"
        ),
        "current_target_source_short": "EP Scheme V7.02, Appendix 5, Table 9",
        "current_target_source_url": "https://example.test/ep-scheme.pdf",
        "current_target_starts_on": "2026-04-01",
        "current_target_ends_on": "2027-03-31",
        "days": days,
    }


def recent_payload():
    return {"posts": [{
        "postText": "Exact final Bluesky text.",
        "postUrl": "https://bsky.app/profile/bristolbusbot.live/post/abc",
        "line": "75", "eventTimestamp": "2026-07-26T12:30:00Z",
        "operatorRef": "FBRI", "vehicleRef": "FBRI-100",
        "journeyRef": "J-1", "stopCode": "0100BRP", "stopName": "Bedminster Parade",
        "delaySeconds": 330,
    }]}


def test_pack_uses_exact_counts_and_successful_post_provenance():
    pack = build_pack.build_pack(
        audit_payload(), recent_payload(),
        now=datetime(2026, 7, 28, tzinfo=timezone.utc))
    assert pack["busWeek"]["readings"] == 1400
    assert pack["busWeek"]["onTimePct"] == 61.5
    assert pack["busWeek"]["operatorCode"] == "FBRI"
    assert pack["busWeek"]["operatorName"] == "First Bristol"
    assert pack["busWeek"]["operatorComparison"] == [
        {
            "operatorCode": "FBRI", "operatorName": "First Bristol",
            "readings": 1400, "onTime": 861, "onTimePct": 61.5,
        },
        {
            "operatorCode": "SCGL", "operatorName": "Stagecoach West",
            "readings": 560, "onTime": 364, "onTimePct": 65.0,
        },
    ]
    assert pack["busWeek"]["targetPct"] == 87
    assert pack["busWeek"]["targetGapPoints"] == 25.5
    assert pack["busWeek"]["targetFinancialYear"] == "2026-27"
    assert pack["busWeek"]["targetSourceShort"] == (
        "EP Scheme V7.02, Appendix 5, Table 9")
    assert pack["busWeek"]["longTermTargetPct"] == 95
    assert pack["busWeek"]["longTermTargetGapPoints"] == 33.5
    assert pack["busWeek"]["powertrain"]["identifiedReadings"] == 1260
    assert pack["busWeek"]["powertrain"]["unidentifiedReadings"] == 140
    assert pack["busWeek"]["powertrain"]["electric"]["sharePct"] == 44.4
    assert pack["busWeek"]["powertrain"]["electric"]["onTimePct"] == 62.5
    assert pack["busWeek"]["powertrain"]["dieselOther"]["onTimePct"] == 70.0
    assert pack["busWeek"]["serviceDays"] == 7
    assert pack["botSaid"]["postText"] == "Exact final Bluesky text."
    assert pack["botSaid"]["operatorName"] == "First Bristol"
    assert pack["botSaid"]["stop"] == "Bedminster Parade"
    assert pack["botSaid"]["delayMinutes"] == 6
    assert pack["botSaid"]["recentDepartures"] == [
        {"delaySeconds": 330, "isCurrent": True}]


def test_pack_uses_real_recent_stop_observations_for_receipt_strip():
    conn = sqlite3.connect(":memory:")
    conn.execute(
        """CREATE TABLE timepoint_observations (
               stop_code TEXT, observed_delay_s INTEGER,
               gps_distance_m INTEGER, recorded_at TEXT,
               siri_journey_ref TEXT, vehicle_ref TEXT
           )""")
    rows = []
    for index in range(20):
        rows.append((
            "0100BRP", index * 30, 25,
            f"2026-07-26T12:{index:02d}:00Z",
            "J-1" if index == 11 else f"J-{index}",
            "FBRI-100" if index == 11 else f"FBRI-{index}",
        ))
    conn.executemany(
        "INSERT INTO timepoint_observations VALUES (?,?,?,?,?,?)", rows)
    bot = build_pack.build_bot_said(recent_payload(), conn)
    observations = bot["recentDepartures"]
    assert len(observations) == 20
    assert sum(bool(item.get("isCurrent")) for item in observations) == 1
    assert next(item for item in observations if item.get("isCurrent"))[
        "delaySeconds"] == 330


def test_weekly_distribution_uses_raw_rows_and_matches_rollup_counts():
    conn = sqlite3.connect(":memory:")
    conn.execute(
        """CREATE TABLE timepoint_observations (
               service_date TEXT, operator TEXT,
               observed_delay_s INTEGER, gps_distance_m INTEGER
           )""")
    payload = audit_payload()
    rows = []
    for index, day in enumerate(payload["days"]):
        on_time = 120 + index
        rows.extend((day["service_date"], "FBRI", 120, 25)
                    for _ in range(on_time))
        rows.extend((day["service_date"], "FBRI", 600, 25)
                    for _ in range(200 - on_time))
    conn.executemany(
        "INSERT INTO timepoint_observations VALUES (?,?,?,?)", rows)
    week = build_pack.build_week(payload)
    distribution = build_pack.build_distribution(conn, payload, week)
    assert sum(distribution["counts"]) == week["readings"]
    assert distribution["medianDelaySeconds"] == 120
    assert distribution["p90DelaySeconds"] == 600
    assert distribution["postRollupExtrasExcluded"] == 0


def test_weekly_distribution_excludes_only_newest_frozen_bucket_extras():
    conn = sqlite3.connect(":memory:")
    conn.executescript(
        """CREATE TABLE timepoint_observations (
               service_date TEXT, operator TEXT,
               observed_delay_s INTEGER, gps_distance_m INTEGER,
               recorded_at TEXT
           );
           CREATE TABLE daily_delay_histogram (
               service_date TEXT, operator TEXT, route TEXT,
               bucket TEXT, n INTEGER
           );""")
    payload = audit_payload()
    raw_rows = []
    frozen_rows = []
    for index, day in enumerate(payload["days"]):
        service_date = day["service_date"]
        on_time = 120 + index
        late = 200 - on_time
        raw_rows.extend(
            (service_date, "FBRI", 120, 25,
             f"2026-07-{20 + index:02d}T05:00:00Z")
            for _ in range(on_time))
        raw_rows.extend(
            (service_date, "FBRI", 600, 25,
             f"2026-07-{20 + index:02d}T05:00:00Z")
            for _ in range(late))
        # This reading settled after the frozen rollup. It is in the same broad
        # bucket, but its newest recorded_at makes it the one safe exclusion.
        raw_rows.append((
            service_date, "FBRI", 359, 25,
            f"2026-07-{20 + index:02d}T09:00:00Z"))
        frozen_rows.extend([
            (service_date, "FBRI", None, "on_time", on_time),
            (service_date, "FBRI", None, "late_6_10", late),
        ])
    conn.executemany(
        "INSERT INTO timepoint_observations VALUES (?,?,?,?,?)", raw_rows)
    conn.executemany(
        "INSERT INTO daily_delay_histogram VALUES (?,?,?,?,?)", frozen_rows)

    week = build_pack.build_week(payload)
    distribution = build_pack.build_distribution(conn, payload, week)

    assert sum(distribution["counts"]) == week["readings"]
    assert sum(distribution["counts"][5:12]) == week["onTimeReadings"]
    assert distribution["postRollupExtrasExcluded"] == 7
    assert distribution["medianDelaySeconds"] == 120


def test_week_can_explicitly_build_the_whole_network():
    week = build_pack.build_week(audit_payload(), "ALL")
    assert week["operatorCode"] == "ALL"
    assert week["operatorName"] == "WECA network"


def test_week_gate_rejects_gaps_and_small_samples():
    try:
        build_pack.build_week(audit_payload(gap=True))
    except ValueError as exc:
        assert "not consecutive" in str(exc)
    else:
        raise AssertionError("date gap must fail")
    try:
        build_pack.build_week(audit_payload(readings=100))
    except ValueError as exc:
        assert "1,000 timing-point" in str(exc)
    else:
        raise AssertionError("small sample must fail")


def test_week_gate_rejects_dates_crossing_target_periods():
    audit = audit_payload()
    audit["current_target_starts_on"] = "2026-07-23"

    with pytest.raises(ValueError, match="crosses WECA punctuality target"):
        build_pack.build_week(audit)


def make_app_db(path: Path, *, uri: str =
                "at://did:plc:bot/app.bsky.feed.post/abc",
                low_confidence: int = 0) -> None:
    conn = sqlite3.connect(path)
    conn.execute(
        """CREATE TABLE engagement_analytics (
               id INTEGER PRIMARY KEY, operator_ref TEXT, vehicle_ref TEXT,
               line TEXT, journey_ref TEXT, event_timestamp TEXT,
               delay_seconds INTEGER, stop_code TEXT, stop_name TEXT,
               post_uri TEXT, post_content TEXT, low_confidence INTEGER
           )""")
    conn.execute(
        "INSERT INTO engagement_analytics VALUES (1,?,?,?,?,?,?,?,?,?,?,?)",
        ("FBRI", "FBRI-100", "75", "J-1",
         "2026-07-26T12:30:00Z", 330, "0100BRP",
         "Bedminster Parade", uri, "Exact final Bluesky text.",
         low_confidence))
    conn.commit()
    conn.close()


def test_single_card_reads_one_exact_full_uri_from_bot_db(tmp_path):
    app_db = tmp_path / "app_data.db"
    make_app_db(app_db)
    uri = "at://did:plc:bot/app.bsky.feed.post/abc"
    card = build_pack.read_bot_post(
        app_db, uri,
        "https://bsky.app/profile/bristolbusbot.live/post/abc")
    assert card["postUri"] == uri
    assert card["postText"] == "Exact final Bluesky text."
    assert card["operatorName"] == "First Bristol"
    assert card["journeyRef"] == "J-1"


def test_single_card_refuses_rkey_only_or_low_confidence(tmp_path):
    app_db = tmp_path / "app_data.db"
    make_app_db(app_db, low_confidence=1)
    with pytest.raises(ValueError, match="full Bluesky post AT URI"):
        build_pack.read_bot_post(
            app_db, "abc", "https://bsky.app/profile/x/post/abc")
    with pytest.raises(ValueError, match="low-confidence"):
        build_pack.read_bot_post(
            app_db, "at://did:plc:bot/app.bsky.feed.post/abc",
            "https://bsky.app/profile/bristolbusbot.live/post/abc")


def test_single_card_cli_writes_bot_only_pack(tmp_path):
    app_db = tmp_path / "app_data.db"
    output = tmp_path / "pack.json"
    make_app_db(app_db)
    assert build_pack.main([
        "--app-db", str(app_db),
        "--post-uri", "at://did:plc:bot/app.bsky.feed.post/abc",
        "--post-url", "https://bsky.app/profile/bristolbusbot.live/post/abc",
        "--output", str(output),
    ]) == 0
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert set(payload) == {"generatedAt", "botSaid"}
    assert payload["botSaid"]["postUri"].endswith("/abc")


def test_weekly_existing_floor_still_applies_to_independent_journeys():
    payload = audit_payload()
    for day in payload["days"]:
        row = day["by_operator"]["FBRI"]["overall"]
        row.update(readings_in_gate=140,on_time=100,on_time_pct=71.4,
                   sample_support=dict(readings=140,on_time=100,journeys=140,
                                       squared_weights=140,service_days=1))
    with pytest.raises(ValueError,match="1,000 timing-point"):
        build_pack.build_week(payload)


def test_week_explains_a_target_not_yet_published():
    audit = audit_payload()
    audit.update(current_target_status="not_yet_published", current_target_pct=None,
                 current_target_financial_year="2027-28")

    with pytest.raises(ValueError, match="not published a punctuality target for 2027-28"):
        build_pack.build_week(audit)


def christmas_audit_payload(service_dates: list[str], *, readings: int = 200):
    payload = audit_payload(readings=readings)
    template = payload["days"][0]
    days = []
    for index, service_date in enumerate(service_dates):
        on_time = 120 + index
        overall = {
            "readings_in_gate": readings,
            "on_time": on_time,
            "early": 20,
            "late": readings - on_time - 20,
            "on_time_pct": round(100 * on_time / readings, 1),
            "sample_support": dict(
                readings=readings, on_time=on_time, journeys=readings,
                squared_weights=readings, service_days=1),
        }
        days.append({
            "service_date": service_date,
            "by_operator": {
                "ALL": {"overall": dict(overall), "fleet": template["by_operator"]["ALL"]["fleet"]},
                "FBRI": {"overall": dict(overall), "fleet": template["by_operator"]["FBRI"]["fleet"]},
                "SCGL": dict(template["by_operator"]["SCGL"]),
            },
        })
    payload["days"] = days
    return payload


def test_week_allows_missing_christmas_day_in_six_day_window():
    payload = christmas_audit_payload(
        ["20261220", "20261221", "20261222", "20261223", "20261224", "20261226"]
    )
    week = build_pack.build_week(payload)
    assert week["startDate"] == "2026-12-20"
    assert week["endDate"] == "2026-12-26"
    assert week["serviceDays"] == 6
    assert week["readings"] == 1200
    assert week["qualification"]["service_days"] == 6
    assert week["powertrain"]["electric"]["qualification"]["service_days"] == 6
    assert week["daily"] == [60.0, 60.5, 61.0, 61.5, 62.0, None, 62.5]


def test_week_takes_seven_calendar_days_around_christmas_when_more_days_exist():
    payload = christmas_audit_payload(
        [
            "20261219", "20261220", "20261221", "20261222",
            "20261223", "20261224", "20261226", "20261227",
        ]
    )
    week = build_pack.build_week(payload)
    assert week["startDate"] == "2026-12-21"
    assert week["endDate"] == "2026-12-27"
    assert week["serviceDays"] == 6
    assert week["readings"] == 1200
    assert week["daily"] == [61.0, 61.5, 62.0, 62.5, None, 63.0, 63.5]


def test_week_allows_zero_service_christmas_rollup_if_present():
    payload = christmas_audit_payload(
        ["20261220", "20261221", "20261222", "20261223", "20261224", "20261226"]
    )
    christmas = {
        "service_date": "20261225",
        "by_operator": {
            "ALL": {
                "overall": {
                    "readings_in_gate": 0,
                    "on_time": 0,
                    "early": 0,
                    "late": 0,
                    "on_time_pct": None,
                },
                "fleet": [],
            },
        },
    }
    payload["days"].insert(5, christmas)
    week = build_pack.build_week(payload)
    assert week["startDate"] == "2026-12-20"
    assert week["endDate"] == "2026-12-26"
    assert week["serviceDays"] == 6
    assert week["daily"] == [60.0, 60.5, 61.0, 61.5, 62.0, None, 62.5]


def test_week_still_rejects_extra_christmas_week_gaps_and_non_christmas_short_weeks():
    missing_two = christmas_audit_payload(
        ["20261219", "20261220", "20261221", "20261222", "20261223", "20261224", "20261227"]
    )
    with pytest.raises(ValueError, match="not consecutive"):
        build_pack.build_week(missing_two)

    non_christmas_six = christmas_audit_payload(
        ["20260720", "20260721", "20260722", "20260723", "20260724", "20260726"]
    )
    with pytest.raises(ValueError, match="seven published daily rollups"):
        build_pack.build_week(non_christmas_six)


def test_christmas_week_reconciles_frozen_delays_without_christmas_day_rows():
    conn = sqlite3.connect(":memory:")
    conn.executescript(
        """CREATE TABLE timepoint_observations (
               service_date TEXT, operator TEXT,
               observed_delay_s INTEGER, gps_distance_m INTEGER,
               recorded_at TEXT
           );
           CREATE TABLE daily_delay_histogram (
               service_date TEXT, operator TEXT, route TEXT,
               bucket TEXT, n INTEGER
           );""")
    payload = christmas_audit_payload(
        ["20261220", "20261221", "20261222", "20261223", "20261224", "20261226"]
    )
    raw_rows = []
    frozen_rows = []
    for index, day in enumerate(payload["days"]):
        service_date = day["service_date"]
        on_time = 120 + index
        late = 200 - on_time
        raw_rows.extend(
            (service_date, "FBRI", 120, 25,
             f"{service_date[:4]}-{service_date[4:6]}-{service_date[6:8]}T05:00:00Z")
            for _ in range(on_time))
        raw_rows.extend(
            (service_date, "FBRI", 600, 25,
             f"{service_date[:4]}-{service_date[4:6]}-{service_date[6:8]}T05:00:00Z")
            for _ in range(late))
        raw_rows.append((
            service_date, "FBRI", 359, 25,
            f"{service_date[:4]}-{service_date[4:6]}-{service_date[6:8]}T09:00:00Z"))
        frozen_rows.extend([
            (service_date, "FBRI", None, "on_time", on_time),
            (service_date, "FBRI", None, "late_6_10", late),
        ])
    conn.executemany(
        "INSERT INTO timepoint_observations VALUES (?,?,?,?,?)", raw_rows)
    conn.executemany(
        "INSERT INTO daily_delay_histogram VALUES (?,?,?,?,?)", frozen_rows)

    week = build_pack.build_week(payload)
    distribution = build_pack.build_distribution(conn, payload, week)

    assert sum(distribution["counts"]) == week["readings"]
    assert sum(distribution["counts"][5:12]) == week["onTimeReadings"]
    assert distribution["postRollupExtrasExcluded"] == 6

    # Unexpected non-zero frozen counts on missing Christmas Day must still fail closed.
    conn.execute(
        "INSERT INTO daily_delay_histogram VALUES ('20261225', 'FBRI', NULL, 'on_time', 1)"
    )
    with pytest.raises(ValueError, match="20261225"):
        build_pack.build_distribution(conn, payload, week)


def test_recent_departures_uses_service_date_index_and_excludes_origins():
    conn = audit_db.connect(":memory:")
    rows = [
        # Older than 2 days before eventTimestamp -> excluded
        ("20260601", "FBRI", "75", "T-OLD", "J-OLD", 2, "0100BRP",
         "2026-06-01T12:00:00+01:00", 111, 1, 25, "2026-06-01T12:00:00Z",
         "FBRI-OLD", 0),
        # Origin row on the same day -> excluded
        ("20260726", "FBRI", "75", "T-ORIG", "J-ORIG", 1, "0100BRP",
         "2026-07-26T12:10:00+01:00", 222, 1, 25, "2026-07-26T12:10:00Z",
         "FBRI-ORIG", 1),
        # Post-midnight observation on UK service day 20260725 -> included
        ("20260725", "FBRI", "75", "T-NIGHT", "J-NIGHT", 3, "0100BRP",
         "2026-07-26T00:15:00+01:00", 444, 0, 25, "2026-07-26T00:15:00+01:00",
         "FBRI-NIGHT", 0),
        # Current post's observation -> included and matched
        ("20260726", "FBRI", "75", "T-CUR", "J-1", 4, "0100BRP",
         "2026-07-26T13:30:00+01:00", 330, 0, 25, "2026-07-26T12:30:00Z",
         "FBRI-100", 0),
    ]
    conn.executemany(
        """INSERT INTO timepoint_observations
               (service_date, operator, route, trip_id, siri_journey_ref,
                stop_sequence, stop_code, scheduled_local, observed_delay_s,
                on_time, gps_distance_m, recorded_at, vehicle_ref, is_origin)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        rows,
    )
    conn.commit()

    post = recent_payload()["posts"][0]
    traced: list[str] = []
    conn.set_trace_callback(traced.append)
    departures = build_pack._recent_departures(conn, post)
    conn.set_trace_callback(None)

    select_sql = next(
        sql for sql in traced
        if "SELECT" in sql.upper() and "timepoint_observations" in sql
    )
    plan = " | ".join(
        str(row[3])
        for row in conn.execute(f"EXPLAIN QUERY PLAN {select_sql}").fetchall()
    )
    assert "SCAN timepoint_observations" not in plan
    assert "SEARCH timepoint_observations USING" in plan
    assert "service_date" in plan

    assert departures == [
        {"delaySeconds": 444},
        {"delaySeconds": 330, "isCurrent": True},
    ]

    # Post shortly after midnight BST still includes UK service day 20260725.
    midnight_post = {
        **post,
        "eventTimestamp": "2026-07-26T00:30:00+01:00",
        "journeyRef": "J-NIGHT",
        "vehicleRef": "FBRI-NIGHT",
        "delaySeconds": 444,
    }
    assert build_pack._recent_departures(conn, midnight_post) == [
        {"delaySeconds": 444, "isCurrent": True},
    ]
