from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from app.services.audit_integration import AuditIntegration
from app.routes.pages import _delay_plot


SLUG = "fbri-0123456789ab"


def test_server_delay_plot_keeps_zero_inside_the_on_time_band():
    profile = {
        "readings": 6,
        "delay_bins_s": [-600, -60, 0, 360, 1200],
        "delay_counts": [1, 1, 1, 1, 1, 1],
    }
    plot = _delay_plot(profile)
    assert plot["zero_pct"] > plot["on_time_start_pct"]
    assert plot["zero_pct"] < (
        plot["on_time_start_pct"] + plot["on_time_width_pct"])
    assert _delay_plot({**profile, "readings": 7}) is None


def install_snapshot(app, tmp_path, *, published_at=None, readings=45, qualification_status='supported'):
    path = tmp_path / "audit_integration.json"
    path.write_text(json.dumps({
        "schema": 1,
        "published_at": (published_at or datetime.now(timezone.utc)).isoformat(),
        "audit_url": "https://bristol-bus-bot.github.io/weca-bus-audit/",
        "headline": {
            "measurement_start": "20260714",
            "through_date": "20260716",
            "readings": readings,
            "on_time_pct": 55.0,
            "minimum_readings": 30,
            "eligible": True,
            "qualification": {'status':qualification_status,'journeys':15,'service_days':3},
        },
        "profiles": [{
            "slug": SLUG,
            "operator": "FBRI",
            "operator_name": "First Bristol",
            "vehicle_ref": "FBRI-36205",
            "measurement_start": "20260714",
            "through_date": "20260716",
            "observed_days": 3,
            "readings": 45,
            "on_time": 30,
            "early": 5,
            "late": 10,
            "on_time_pct": 66.7,
            "delay_bins_s": [
                -600, -300, -180, -120, -60, 0, 60, 120, 180,
                240, 300, 360, 480, 600, 900, 1200,
            ],
            "delay_counts": [
                0, 0, 0, 0, 5, 0, 30, 0, 0, 0, 0, 0, 0, 0, 10, 0, 0,
            ],
            "routes": [{
                "route": "75", "observed_days": 3, "readings": 45,
                "on_time": 30, "early": 5, "late": 10,
                "on_time_pct": 66.7,
                "delay_counts": [
                    0, 0, 0, 0, 5, 0, 30, 0, 0, 0, 0, 0, 0, 0, 10, 0, 0,
                ],
                "days": [{
                    "service_date": "20260716", "readings": 15,
                    "on_time": 10, "early": 1, "late": 4,
                    "on_time_pct": 66.7,
                }],
            }],
        }],
        "rare_workings": {"mode": "shadow", "events": []},
    }), encoding="utf-8")
    app.extensions["bbb_audit_integration"] = AuditIntegration(str(path))
    return path


def test_compact_headline_and_vehicle_links_use_fresh_published_snapshot(
        app, client, tmp_path):
    install_snapshot(app, tmp_path)

    index = client.get("/")
    assert index.status_code == 200
    assert b"55.0% on time" in index.data
    assert b'popovertarget="timing-help"' in index.data
    assert b'id="timing-help" class="about-panel" popover' in index.data
    assert b"14 to 16 July" in index.data
    assert b"15 journeys and 45 timing-point readings" in index.data
    assert b"Full methodology" not in index.data
    header_start = index.data.index(b"<header")
    header_end = index.data.index(b"</header>", header_start)
    audit_link = index.data.index(b'id="audit-headline-link"')
    bluesky_link = index.data.index(b'id="bsky-link"')
    assert header_start < audit_link < bluesky_link < header_end

    now = datetime(2026, 7, 1, 21, 0, 30, tzinfo=timezone.utc)
    with patch("app.services.buses.datetime") as mocked:
        mocked.now.return_value = now
        buses = client.get("/api/buses").get_json()["buses"]
    bus = next(item for item in buses if item["vehicleRef"] == "FBRI-36205")
    assert bus["profileUrl"] == f"/vehicles/{SLUG}"
    assert bus["profileApiUrl"] == f"/api/vehicle-profiles/{SLUG}"

    profile = client.get(f"/vehicles/{SLUG}")
    assert profile.status_code == 200
    assert b"66.7%" in profile.data
    assert b"45" in profile.data
    assert b"16 July 2026" in profile.data
    assert b"profile-delay-chart" in profile.data
    assert b"One dot per timing-point reading" in profile.data
    assert b"Full audit and method" in profile.data

    profile_data = client.get(f"/api/vehicle-profiles/{SLUG}")
    assert profile_data.status_code == 200
    assert profile_data.get_json()["profile"]["routes"][0]["days"][0][
        "service_date"] == "20260716"
    assert sum(profile_data.get_json()["profile"]["delay_counts"]) == 45
    assert profile_data.headers["Cache-Control"] == "no-cache"


def test_fleet_search_gets_profile_link_from_unambiguous_fleet_code(
        app, client, tmp_path):
    install_snapshot(app, tmp_path)
    fleet_file = tmp_path / "fleet_list.json"
    fleet_file.write_text(json.dumps([{
        "id": 1, "fleet_code": "36205", "fleet_number": 36205,
        "reg": "YX23 ABC", "vehicle_type": {"name": "Yutong E12"},
    }]), encoding="utf-8")
    from app.services.fleet import Fleet
    app.extensions["bbb_fleet"] = Fleet(str(fleet_file))
    app.extensions.get("bbb_cache", {}).pop("fleet_search", None)

    vehicle = client.get("/api/fleet").get_json()["fleet"][0]
    assert vehicle["profile_url"] == f"/vehicles/{SLUG}"
    assert vehicle["profile_api_url"] == f"/api/vehicle-profiles/{SLUG}"


def test_stale_or_small_snapshot_hides_every_public_surface(
        app, client, tmp_path):
    install_snapshot(
        app, tmp_path,
        published_at=datetime.now(timezone.utc) - timedelta(hours=49),
    )
    assert b"55.0% on time" not in client.get("/").data
    assert client.get(f"/vehicles/{SLUG}").status_code == 404
    assert client.get(f"/api/vehicle-profiles/{SLUG}").status_code == 404

    install_snapshot(app, tmp_path, readings=10000, qualification_status='unavailable')
    assert b"55.0% on time" not in client.get("/").data
    # Headline and profile samples are independent; an eligible profile remains.
    assert client.get(f"/vehicles/{SLUG}").status_code == 200
