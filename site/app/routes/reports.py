"""Phone-only reporting. Nothing is registered until both settings are present."""
import csv
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import shutil
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

from flask import (Blueprint, Response, abort, current_app, jsonify, redirect,
                   render_template, request, send_from_directory)

from .. import db
from ..services import reports
from ..services.stops import all_stops

PATH = Path("/var/lib/bristolbusbot/reports/reports.db")
CATEGORIES = ("Didn't turn up", "Came, not in service", "Full, didn't stop",
              "Drove past (not full)", "Map or stop sign wrong")
FAILURE = "Spot-checks are unavailable. Please try again later."
bp = Blueprint("reports", __name__)


def _now():
    return datetime.now(timezone.utc)


def _hash(value):
    return hashlib.sha256(value.encode()).hexdigest()


@contextmanager
def _write():
    if ((PATH.exists() and PATH.stat().st_size > 50_000_000)
            or shutil.disk_usage(PATH.parent).free < 1_000_000_000):
        raise OSError("Reports storage limit")
    with closing(sqlite3.connect(PATH, timeout=1)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        yield conn


def _read():
    conn = sqlite3.connect(PATH.as_uri() + "?mode=ro", uri=True, timeout=1)
    conn.row_factory = sqlite3.Row
    return closing(conn)


def _pair(token, prefix):
    cookie = secrets.token_hex(32)
    with _write() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS phones (setup TEXT PRIMARY KEY, digest TEXT)")
        conn.execute("""CREATE TABLE IF NOT EXISTS reports (
            id INTEGER PRIMARY KEY, tap TEXT UNIQUE, received_at TEXT NOT NULL,
            category TEXT NOT NULL, evidence TEXT NOT NULL, note TEXT DEFAULT '',
            deleted_at TEXT)""")
        if not conn.execute("INSERT OR IGNORE INTO phones VALUES (?, ?)",
                            (_hash(token), _hash(cookie))).rowcount:
            abort(404)
    response = redirect(prefix, code=303)
    _remember(response, cookie, prefix)
    return response


def _remember(response, cookie, prefix):
    # Renew when the shortcut is opened so regular use needs no annual setup.
    response.set_cookie("phone", cookie, secure=True, httponly=True, samesite="Strict",
                        path=prefix, max_age=400 * 86400)


def register(app):
    slug = os.getenv("BBB_REPORT_SLUG", "")
    token = os.getenv("BBB_REPORT_TOKEN", "")
    if not (re.fullmatch("[a-z]+-[a-z]+-[a-z]+", slug) and re.fullmatch("[a-f0-9]{64}", token)):
        return
    prefix = "/" + slug

    def private():
        return request.path == prefix or request.path.startswith(prefix + "/")

    setup_path = prefix + "/setup"

    @app.route(setup_path, methods=["GET", "POST"])
    def setup_phone():
        try:
            if request.method == "POST":
                # A same-site tap proves this browser accepted the temporary
                # cookie before we spend the one-time link.
                challenge = request.cookies.get("pairing", "")
                proof = request.form.get("trust", "")
                if not challenge or not hmac.compare_digest(_hash(challenge).encode(), proof.encode()):
                    abort(404)
                response = _pair(token, prefix)
                response.delete_cookie("pairing", path=setup_path, secure=True,
                                       httponly=True, samesite="Strict")
                return response

            # Preview fetches must never claim the phone or create a database.
            if PATH.exists():
                with _read() as conn:
                    if conn.execute("SELECT 1 FROM phones WHERE setup=?", (_hash(token),)).fetchone():
                        abort(404)
            challenge = secrets.token_hex(32)
            response = app.make_response(render_template("trust_phone.html", proof=_hash(challenge)))
            response.set_cookie("pairing", challenge, path=setup_path, max_age=600,
                                secure=True, httponly=True, samesite="Strict")
            response.headers["Content-Security-Policy"] = (
                "default-src 'none'; style-src 'unsafe-inline'; img-src 'self'; "
                "form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
            return response
        except (OSError, sqlite3.Error):
            return FAILURE, 503

    @app.before_request
    def check_phone():
        # Check before routing errors too, so even OPTIONS and wrong methods
        # cannot reveal which private endpoints exist.
        if not private():
            return
        if request.path == setup_path:
            supplied = request.args.get("token", "")
            if request.method not in ("GET", "HEAD", "POST") or not hmac.compare_digest(
                    supplied.encode(), token.encode()):
                abort(404)
            return
        cookie = request.cookies.get("phone", "")
        if not re.fullmatch("[a-f0-9]{64}", cookie):
            abort(404)
        try:
            with _read() as conn:
                phone = conn.execute("SELECT digest FROM phones WHERE setup=?", (_hash(token),)).fetchone()
        except (OSError, sqlite3.Error):
            abort(404)
        if not phone or not hmac.compare_digest(phone["digest"], _hash(cookie)):
            abort(404)

    @app.after_request
    def private_headers(response):
        if request.endpoint == "reports.home" and response.status_code == 200:
            _remember(response, request.cookies["phone"], prefix)
        if private() and response.status_code != 404:
            response.headers["Cache-Control"] = "private, no-store"
            response.headers["Referrer-Policy"] = "no-referrer"
        return response

    app.register_blueprint(bp, url_prefix=prefix)


@bp.errorhandler(sqlite3.Error)
@bp.errorhandler(OSError)
def unavailable(_error):
    return FAILURE, 503


@bp.get("")
def home():
    return render_template("reports.html", categories=CATEGORIES)


@bp.get("/phone.js")
def script():
    return send_from_directory(current_app.template_folder, "phone.js", conditional=False)


@lru_cache(maxsize=1)
def _directions():
    return _read_directions(Path(__file__).resolve().parents[1] / "data/stop_bearings.json")


def _read_directions(path: Path) -> dict[str, str]:
    labels = {
        "N": "Northbound", "NE": "North-eastbound", "E": "Eastbound", "SE": "South-eastbound",
        "S": "Southbound", "SW": "South-westbound", "W": "Westbound", "NW": "North-westbound",
    }
    try:
        groups = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(groups, dict):
        return {}
    directions = {}
    for bearing, codes in groups.items():
        if bearing not in labels or not isinstance(codes, list):
            continue
        for code in codes:
            if isinstance(code, str) and code.strip():
                previous = directions.setdefault(code, labels[bearing])
                if previous != labels[bearing]:
                    directions[code] = ""
    return directions


@bp.get("/stops")
def stops():
    directions = _directions()
    return jsonify([[s["stop_code"], s["common_name"], s["latitude"], s["longitude"],
                     directions.get((s["stop_code"] or "").lower(), "")]
                    for s in all_stops(db.gtfs())])


def _buses(code, now):
    return reports.buses(db.gtfs(), db.live(), current_app.extensions["bbb_fleet"], code, now)


def _summary(bus):
    fields = ("stop_code", "stop_name", "destination", "scheduled", "route", "row_type",
              "fleet_number", "delay_minutes", "delay_seconds", "minutes_since_passed")
    return {field: bus[field] for field in fields}


@bp.get("/buses/<code>")
def buses(code):
    return jsonify([dict(choice=key, tap=secrets.token_hex(16), **_summary(bus))
                    for key, bus in _buses(code, _now()).items()])


def _input(*keys):
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not all(isinstance(data.get(k), str) for k in keys):
        abort(400)
    return (data[key] for key in keys)


@bp.post("/reports")
def save():
    now = _now()
    code, choice, category, tap = _input("stop", "choice", "category", "tap")
    if category not in CATEGORIES or not re.fullmatch("[a-f0-9]{32}", tap):
        abort(400)
    bus = _buses(code, now).get(choice)
    if not bus:
        return "The board has changed. Please choose the bus again.", 409
    bus["disruption"] = reports.disruptions(db.live(), bus, now)
    with _write() as conn:
        conn.execute("""INSERT INTO reports(tap,received_at,category,evidence)
                        VALUES (?,?,?,?) ON CONFLICT(tap) DO NOTHING""",
                     (tap, now.isoformat(), category, json.dumps(bus)))
        report_id, evidence = conn.execute(
            "SELECT id, evidence FROM reports WHERE tap=?", (tap,)).fetchone()
    return jsonify(id=report_id, bus=_summary(json.loads(evidence)))


@bp.post("/reports/<int:report_id>/note")
def note(report_id):
    text, = _input("note")
    if len(text) > 200:
        abort(400)
    with _write() as conn:
        if not conn.execute("UPDATE reports SET note=? WHERE id=? AND deleted_at IS NULL",
                            (text, report_id)).rowcount:
            abort(404)
    return "", 204


@bp.post("/reports/<int:report_id>/delete")
def delete(report_id):
    if not request.is_json:
        abort(400)
    with _write() as conn:
        if not conn.execute("UPDATE reports SET deleted_at=? WHERE id=? AND deleted_at IS NULL",
                            (_now().isoformat(), report_id)).rowcount:
            abort(404)
    return "", 204


def _saved():
    with _read() as conn:
        for row in conn.execute("SELECT * FROM reports WHERE deleted_at IS NULL ORDER BY id DESC"):
            yield dict(id=row["id"], received_at=row["received_at"], category=row["category"],
                       note=row["note"], **json.loads(row["evidence"]))


@bp.get("/reports")
def saved():
    return render_template("report_list.html", rows=_saved(), directions=_directions())


@bp.get("/reports.csv")
def download():
    output = io.StringIO()
    writer = csv.writer(output)
    for index, row in enumerate(_saved()):
        if not index:
            writer.writerow(row)
        writer.writerow("'" + v if isinstance(v, str) and v.lstrip().startswith(("=", "+", "-", "@"))
                        else v for v in row.values())
    return Response(output.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=reports.csv"})
