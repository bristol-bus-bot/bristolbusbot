import json
import sqlite3
from contextlib import closing
from datetime import timedelta
from types import SimpleNamespace

import pytest

from app import create_app
from app.routes import reports
from conftest import NOW

ROOT = "/test-only-page"
TOKEN = "a" * 64
SETUP = ROOT + "/setup?token=" + TOKEN
BOARD = ROOT + "/buses/0100B"
SAVE = ROOT + "/reports"
WHEN = NOW + timedelta(minutes=31)


@pytest.fixture
def private(app, tmp_path, monkeypatch):
    monkeypatch.setenv("BBB_REPORT_SLUG", ROOT[1:])
    monkeypatch.setenv("BBB_REPORT_TOKEN", TOKEN)
    monkeypatch.setattr(reports, "PATH", tmp_path / "reports.db")
    monkeypatch.setattr(reports, "_now", lambda: WHEN)
    cfg = app.config["BBB"]
    with closing(sqlite3.connect(cfg.live_db)) as live, live:
        live.execute("""UPDATE vehicles SET lat=51.452,stop_sequence=3,delay_seconds=1440,
                     updated_at=?, recorded_at=? WHERE vehicle_ref='FBRI-36205'""",
                     (WHEN.isoformat(), WHEN.isoformat()))
        affected = json.dumps({"lines": [{"operator": "FBRI", "line": "75"}],
                               "validity_periods": [{"StartTime": NOW.isoformat(),
                                                     "EndTime": (WHEN + timedelta(hours=1)).isoformat()}]})
        live.execute("""INSERT INTO situations
            (situation_number, participant, progress, summary, affected_json, updated_at)
            VALUES ('N1','WestofEngland','open','Road closed',?,?)""", (affected, WHEN.isoformat()))
    return create_app(cfg).test_client()


def confirmation(browser):
    page = browser.get(SETUP)
    assert page.status_code == 200 and "Trust this phone" in page.text
    assert TOKEN not in page.text and "phone.js" not in page.text
    assert "form-action 'self'" in page.headers["Content-Security-Policy"]
    assert page.headers["Cache-Control"] == "private, no-store"
    assert page.headers["Referrer-Policy"] == "no-referrer"
    return {"trust": page.text.split('name="trust" value="')[1].split('"')[0]}


def test_preview_and_unconfirmed_visits_cannot_claim_phone(private):
    preview = private.application.test_client()
    assert preview.head(SETUP).status_code == 200
    preview_form = confirmation(preview)
    assert preview.get(ROOT).status_code == 404
    assert private.post(SETUP, data=preview_form).status_code == 404
    form = confirmation(private)
    assert private.post(SETUP, data=preview_form).status_code == 404
    assert private.post(SETUP).status_code == 404
    assert private.post(ROOT + "/setup", data=form).status_code == 404
    assert not reports.PATH.exists()
    assert private.post(SETUP, data=form).status_code == 303
    assert private.get(ROOT).status_code == 200
    assert preview.post(SETUP, data=preview_form).status_code == 404
    assert preview.get(ROOT).status_code == 404
    assert private.get_cookie("pairing", path=ROOT + "/setup") is None


@pytest.fixture
def phone(private):
    response = private.post(SETUP, data=confirmation(private))
    assert response.status_code == 303 and response.location == ROOT
    for attribute in ("Path=" + ROOT, "HttpOnly", "SameSite=Strict", "Secure"):
        assert attribute in response.headers["Set-Cookie"]
    assert private.get(SETUP).status_code == 404
    return private


def test_every_path_is_private(private, app):
    for path in ("", "/setup", "/phone.js", "/stops", "/buses/0100B", "/reports",
                 "/reports/1/note", "/reports/1/delete", "/reports.csv", "/missing"):
        for method in ("GET", "POST", "OPTIONS"):
            response = private.open(ROOT + path, method=method)
            assert response.status_code == 404
            assert "Set-Cookie" not in response.headers
    assert private.get(ROOT + "/setup?token=no").status_code == 404
    private.set_cookie("phone", "b" * 64, path=ROOT)
    assert private.get(ROOT).status_code == 404
    public = private.get("/")
    assert public.data == app.test_client().get("/").data
    assert "Set-Cookie" not in public.headers and ROOT.encode() not in public.data
    assert not reports.PATH.exists()


def payload(bus):
    return dict(stop=bus["stop_code"], choice=bus["choice"], tap=bus["tap"],
                category="Came, not in service", delay_seconds=-999,
                fleet_number="fake", note="fake", journey_key="fake", disruption="fake")


def test_bearing_import_skips_ambiguous_and_inactive_stops(tmp_path):
    from scripts.stop_bearings import bearings

    source = tmp_path / "stops.csv"
    source.write_text(
        "Status,StopType,NaptanCode,Latitude,Longitude,Bearing\n"
        "active,BCT,abc,51.45,-2.58,W\n"
        "active,BCT,abc,51.45,-2.58,E\n"
        "inactive,BCT,old,51.45,-2.58,N\n"
        "active,BCT,unknown,51.45,-2.58,\n"
        "active,BCT,North,51.45,-2.58,NE\n", encoding="utf-8")
    assert bearings([source]) == {"NE": ["north"]}


@pytest.mark.parametrize("contents", [None, "{", "null", "[]", '{"N": "abc", "S": [1, null]}'])
def test_missing_or_malformed_directions_are_unknown(tmp_path, contents):
    path = tmp_path / "bearings.json"
    if contents is not None:
        path.write_text(contents, encoding="utf-8")
    assert reports._read_directions(path) == {}
    assert reports._read_directions(tmp_path) == {}


def test_stop_directions_never_guess_an_ambiguous_code(tmp_path):
    groups = {key: [key.lower()] for key in ("N", "NE", "E", "SE", "S", "SW", "W", "NW")}
    groups["E"].append("ambiguous")
    groups["W"].append("ambiguous")
    path = tmp_path / "bearings.json"
    path.write_text(json.dumps(groups), encoding="utf-8")
    directions = reports._read_directions(path)
    assert directions.pop("ambiguous") == ""
    assert directions == {
        "n": "Northbound", "ne": "North-eastbound", "e": "Eastbound", "se": "South-eastbound",
        "s": "Southbound", "sw": "South-westbound", "w": "Westbound", "nw": "North-westbound",
    }


def test_same_name_stops_show_their_own_bearings(phone):
    with closing(sqlite3.connect(phone.application.config["BBB"].timetable_db)) as gtfs, gtfs:
        gtfs.executemany("UPDATE stops SET stop_name='Church Road', stop_code=? WHERE stop_id=?",
                         [("bstgtat", "S1"), ("bstgtdp", "S2")])
    stops = {row[0]: row for row in phone.get(ROOT + "/stops").json}
    assert stops["bstgtat"] == ["bstgtat", "Church Road", 51.46, -2.589, "Westbound"]
    assert stops["bstgtdp"] == ["bstgtdp", "Church Road", 51.455, -2.589, "Eastbound"]
    assert stops["0100C"][-1] == ""
    bus, = phone.get(ROOT + "/buses/bstgtdp").json
    assert phone.post(SAVE, json=payload(bus)).status_code == 200
    assert "Eastbound" in phone.get(SAVE).text


def test_snapshot_double_tap_note_and_undo(phone):
    assert len(phone.get(ROOT + "/stops").json) == 3
    assert phone.get(ROOT).headers["Cache-Control"] == "private, no-store"
    bus, = phone.get(BOARD).json
    assert bus["minutes_since_passed"] == 2 and bus["row_type"] == "passed"
    data = payload(bus)
    saved = phone.post(SAVE, json=data).json
    assert saved == phone.post(SAVE, json=data).json
    assert saved["id"] == 1
    with closing(sqlite3.connect(reports.PATH)) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        row, = conn.execute("SELECT received_at, note, evidence FROM reports").fetchall()
        assert row[:2] == (WHEN.isoformat(), "")
        evidence = json.loads(row[2])
        assert evidence["delay_seconds"] == 1440 and evidence["delay_minutes"] == 24
        assert evidence["fleet_number"] == "36205"
        assert evidence["match_tier"] == "fuzzy" and evidence["low_confidence"] == 0
        assert evidence["recorded_at"] == WHEN.isoformat()
        assert evidence["distance_m"] > 0
        assert evidence["journey_key"] == "FBRI|75|S1|2026-07-01T22:00:00+01:00"
        assert evidence["disruption"] == "N1 · Road closed"
        assert "trip_id" not in evidence
        assert phone.post(SAVE + "/1/note", json={"note": "x"*201}).status_code == 400
        assert phone.post(SAVE + "/1/note", json={"note": "Test note"}).status_code == 204
        assert b"Test note" in phone.get(SAVE).data
        assert b"Test note" in phone.get(SAVE + ".csv").data
        assert phone.post(SAVE + "/1/delete", json={}).status_code == 204
        assert b"Test note" not in phone.get(SAVE + ".csv").data
        assert b"Test note" not in phone.get(SAVE).data
        assert conn.execute("SELECT deleted_at FROM reports").fetchone()[0]


def test_quiet_tracker_keeps_evidence_when_tapped(phone, monkeypatch):
    path = ROOT + "/buses/0100C"
    monkeypatch.setattr(reports, "_now", lambda: NOW + timedelta(seconds=90))
    bus = next(row for row in phone.get(path).json if row["fleet_number"] == "30052")
    assert bus["row_type"] == "live"
    monkeypatch.setattr(reports, "_now", lambda: NOW + timedelta(seconds=91))
    receipt = phone.post(SAVE, json=payload(bus)).json
    assert receipt["bus"]["row_type"] == "last known"
    assert receipt["bus"]["fleet_number"] == "30052"
    with closing(sqlite3.connect(reports.PATH)) as conn:
        evidence = json.loads(conn.execute("SELECT evidence FROM reports").fetchone()[0])
    assert evidence["row_type"] == "last known"
    assert evidence["recorded_at"] == NOW.isoformat()
    assert evidence["vehicle_ref"] == "FBRI-30052"
    assert (evidence["lat"], evidence["lon"]) == (51.46, -2.589)
    assert evidence["delay_seconds"] == -120
    assert evidence["match_tier"] == "fuzzy"
    assert "last known" in phone.get(SAVE).text
    assert "FBRI-30052" in phone.get(SAVE + ".csv").text

    def same_call(seconds):
        monkeypatch.setattr(reports, "_now", lambda: NOW + timedelta(seconds=seconds))
        return next(row for row in phone.get(path).json if row["choice"] == bus["choice"])

    assert same_call(900)["row_type"] == "last known"
    expired = same_call(901)
    assert expired["row_type"] == "scheduled only" and expired["fleet_number"] is None


def test_scheduled_only_past_and_midnight(phone, monkeypatch):
    path = ROOT + "/buses/0100C"
    rows = phone.get(path).json
    extra = next(bus for bus in rows if bus["destination"] == "Extra Day Trip")
    assert extra["row_type"] == "scheduled only"
    assert phone.post(SAVE, json=payload(extra)).status_code == 200
    assert b"Extra Day Trip" in phone.get(SAVE).data
    monkeypatch.setattr(reports, "_now", lambda: NOW + timedelta(minutes=35, seconds=1))
    assert all(bus["destination"] != "Extra Day Trip" for bus in phone.get(path).json)
    monkeypatch.setattr(reports, "_now", lambda: NOW + timedelta(minutes=141))
    assert phone.get(path).json[0]["destination"] == "Night Trip"


@pytest.mark.parametrize("problem", ["size", "disk", "readonly"])
def test_failure_is_private(phone, monkeypatch, problem):
    data = payload(phone.get(BOARD).json[0])
    if problem == "size":
        with reports.PATH.open("ab") as file:
            file.truncate(50_000_001)
    elif problem == "disk":
        monkeypatch.setattr(reports.shutil, "disk_usage", lambda _: SimpleNamespace(free=999_999_999))
    else:
        connect = sqlite3.connect

        def readonly(path, *args, **kwargs):
            if path == reports.PATH:
                return connect(path.as_uri() + "?mode=ro", uri=True)
            return connect(path, *args, **kwargs)

        monkeypatch.setattr(sqlite3, "connect", readonly)
    response = phone.post(SAVE, json=data)
    assert response.status_code == 503 and "try again" in response.text
    assert phone.get("/").status_code == phone.get("/api/departures/0100B").status_code == 200
    assert b"No reports yet" in phone.get(SAVE).data


def test_live_and_missed_calls_and_token_rotation(phone, monkeypatch):
    monkeypatch.setattr(reports, "_now", lambda: NOW)
    rows = phone.get(ROOT + "/buses/0100C").json
    assert {bus["fleet_number"] for bus in rows if bus["row_type"] == "live"} == {"30052"}
    assert "Set-Cookie" in phone.get(ROOT).headers
    assert "Set-Cookie" not in phone.get("/").headers
    monkeypatch.setenv("BBB_REPORT_TOKEN", "b" * 64)
    rotated = create_app(phone.application.config["BBB"]).test_client()
    rotated.set_cookie("phone", phone.get_cookie("phone", path=ROOT).value, path=ROOT)
    assert rotated.get(ROOT).status_code == 404
    assert rotated.get(SETUP).status_code == 404
