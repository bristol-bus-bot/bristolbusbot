"""Route pages: one server-rendered page per route, from the audit files."""
import json
import re

from app.services.route_pages import RoutePages, _in_ten, slugify

from test_audit_integration import SLUG, install_snapshot


def route_row(route, **extra):
    row = {
        "route": route, "on_time_pct": 60.6, "readings_in_gate": 3717, "on_time": 2252,
        "early": 358, "late": 1108, "very_late": 212, "median_delay_s": 204,
        "expected_trips": 992, "observed_trips": 959, "coverage_withheld": None,
        "qualification": {"status": "indicative"},
        "description": "Frenchay to Temple Meads, via Horfield and Kingsdown",
    }
    row.update(extra)
    return row


def install_routes(app, tmp_path):
    folder = tmp_path / "audit_site"
    (folder / "hourly").mkdir(parents=True)
    (folder / "segments").mkdir()
    (folder / "audit_summary.json").write_text(json.dumps({
        "operators": [{"code": "ALL", "name": "WECA network"},
                      {"code": "FBRI", "name": "First Bristol"},
                      {"code": "LEMB", "name": "The Big Lemon"}],
        "period": {"from": "20261004", "to": "20261031", "by_operator": {
            "ALL": {"routes": [route_row("72")]},
            "FBRI": {"routes": [
                route_row("72"), route_row("75"),
                route_row("4 Bath", description="Weston to Bath City Centre"),
                route_row("N43", on_time_pct=None, qualification={"status": "unavailable"},
                          description=None),
            ]},
            "LEMB": {"routes": [route_row("20", description=None)]},
        }},
    }), encoding="utf-8")
    weekday = {str(h): [80, 10, 10] for h in range(6, 23)}
    weekday["18"] = [36, 7, 114]
    (folder / "hourly" / "FBRI.json").write_text(json.dumps({
        "window": {"from": "20261004", "to": "20261031"}, "min_readings": 30,
        "routes": {"72": {"weekday": weekday}},
        "journeys": {"duty_checked": True, "routes": {
            "72": {"total": [992, 959, 4, 7]}, "75": {"total": [500, 490, 2]}}}}),
        encoding="utf-8")
    (folder / "segments" / "FBRI.json").write_text(json.dumps({"routes": {"72": [{
        "kind": "tight", "from": "Cotham Hill", "to": "Baldwin Street",
        "from_place": "Kingsdown", "to_place": "Bristol City Centre",
        "timetable_min": 9.0, "typical_min": 13.2, "band": "pm_peak", "day_type": "weekday",
    }]}}), encoding="utf-8")
    app.extensions["bbb_route_pages"] = RoutePages(str(folder))


def test_slugs_are_plain_and_readable():
    assert slugify("4 Bath") == "4-bath"
    assert slugify("The Big Lemon") == "big-lemon"
    assert slugify("Swindon's Bus Company") == "swindons-bus-company"


def test_a_route_page_shows_its_figures_in_plain_words(app, client, tmp_path):
    install_routes(app, tmp_path)
    response = client.get("/routes/first/72")
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert "<title>72 bus punctuality: Frenchay to Temple Meads · Bristol Buses LIVE</title>" in html
    assert html.count("<h1>") == 1 and "<h1>First 72</h1>" in html
    assert "?" not in re.search(r"<title>(.*?)</title>", html).group(1)
    assert "on time <strong>6 in 10</strong> times, and late 3 in 10" in html
    assert "959 of 992" in html and "+3 min" in html
    assert "(4 to 31 October)" in html
    assert "worst around 6pm" in html
    assert 'role="radiogroup" aria-label="Weekday readings by hour"' in html
    assert 'type="radio" name="weekday-hour" aria-label="6pm: 23% on time"' in html
    assert '6pm · 23% on time' in html
    assert "Cotham Hill (Kingsdown) to Baldwin Street (Bristol City Centre)" in html
    assert '<link rel="canonical" href="https://bristolbuses.live/routes/first/72">' in html
    assert response.headers["Cache-Control"] == "public, max-age=0, s-maxage=3600"
    assert chr(0x2014) not in html  # no em-dashes
    # Planning #146: both groups, the second labelled as an estimate.
    assert "<strong>4</strong><span>very likely didn't run</span>" in html
    assert "<strong>7</strong><span>bus was on another journey (estimate)</span>" in html
    assert "Neither is proof of cancellation." in html


def test_shared_numbers_resolve_to_the_right_town(app, client, tmp_path):
    install_routes(app, tmp_path)
    html = client.get("/routes/first/4-bath").get_data(as_text=True)
    assert "<h1>First 4 Bath</h1>" in html and "Weston to Bath City Centre" in html


def test_a_route_without_enough_readings_says_so_but_isnt_in_the_sitemap(app, client, tmp_path):
    install_routes(app, tmp_path)
    response = client.get("/routes/first/n43")
    assert response.status_code == 200
    assert "Not enough readings yet" in response.get_data(as_text=True)
    sitemap = client.get("/sitemap.xml").get_data(as_text=True)
    assert "/routes/first/n43" not in sitemap
    assert "<loc>https://bristolbuses.live/routes/first/72</loc><lastmod>2026-10-31</lastmod>" in sitemap
    assert "<loc>https://bristolbuses.live/routes</loc>" in sitemap


def test_unknown_routes_and_the_network_view_are_404(app, client, tmp_path):
    install_routes(app, tmp_path)
    assert client.get("/routes/first/999").status_code == 404
    assert client.get("/routes/weca-network/72").status_code == 404
    assert client.get("/routes/nobody/72").status_code == 404


def test_the_index_lists_every_route_by_operator(app, client, tmp_path):
    install_routes(app, tmp_path)
    html = client.get("/routes").get_data(as_text=True)
    assert html.index("First Bristol") < html.index("The Big Lemon")
    for path in ("/routes/first/72", "/routes/first/4-bath", "/routes/first/n43",
                 "/routes/big-lemon/20"):
        assert f'href="{path}"' in html
    assert "few readings" in html


def test_without_audit_files_there_are_no_route_pages(client):
    assert client.get("/routes/first/72").status_code == 404
    assert "/routes" not in client.get("/sitemap.xml").get_data(as_text=True)


def test_route_and_vehicle_pages_link_to_each_other(app, client, tmp_path):
    install_routes(app, tmp_path)
    install_snapshot(app, tmp_path)
    route_html = client.get("/routes/first/75").get_data(as_text=True)
    assert f'href="/vehicles/{SLUG}"' in route_html
    vehicle_html = client.get(f"/vehicles/{SLUG}").get_data(as_text=True)
    assert 'href="/routes/first/75"' in vehicle_html


def test_route_pages_keep_the_strict_script_policy(app, client, tmp_path):
    install_routes(app, tmp_path)
    response = client.get("/routes/first/72")
    csp = response.headers["Content-Security-Policy"]
    assert "'unsafe-inline'" not in csp.split("script-src", 1)[1].split(";", 1)[0]
    assert "<script>" not in response.get_data(as_text=True)


def test_the_map_link_opens_that_route(app, client, tmp_path):
    install_routes(app, tmp_path)
    assert 'href="/?route=FBRI_72">See the 72 live on the map</a>' in client.get(
        "/routes/first/72").get_data(as_text=True)
    # The live map knows "4 Bath" as route 4.
    assert 'href="/?route=FBRI_4">See the 4 live on the map</a>' in client.get(
        "/routes/first/4-bath").get_data(as_text=True)
    from pathlib import Path
    source = (Path(__file__).resolve().parents[1] / "static" / "js" / "app.js").read_text(encoding="utf-8")
    assert "function openRouteFromAddress(" in source and "openRouteFromAddress();" in source


def test_shared_numbers_list_their_own_towns_buses(app, client, tmp_path):
    install_routes(app, tmp_path)
    path = install_snapshot(app, tmp_path)
    import json as _json
    payload = _json.loads(path.read_text(encoding="utf-8"))
    payload["profiles"][0]["routes"][0]["route"] = "4 Bath"
    path.write_text(_json.dumps(payload), encoding="utf-8")
    html = client.get("/routes/first/4-bath").get_data(as_text=True)
    assert f'href="/vehicles/{SLUG}"' in html
    assert 'href="/routes/first/4-bath"' in client.get(f"/vehicles/{SLUG}").get_data(as_text=True)


def test_missed_journeys_need_a_passed_duty_check(app, client, tmp_path):
    install_routes(app, tmp_path)
    hourly = tmp_path / "audit_site" / "hourly" / "FBRI.json"
    data = json.loads(hourly.read_text(encoding="utf-8"))
    data["journeys"]["duty_checked"] = False
    hourly.write_text(json.dumps(data), encoding="utf-8")
    app.extensions["bbb_route_pages"] = RoutePages(str(tmp_path / "audit_site"))
    html = client.get("/routes/first/72").get_data(as_text=True)
    assert "very likely didn't run" not in html
    assert "another journey" not in html


def test_older_files_without_the_estimate_show_zero(app, client, tmp_path):
    install_routes(app, tmp_path)
    html = client.get("/routes/first/75").get_data(as_text=True)
    assert "<strong>2</strong><span>very likely didn't run</span>" in html
    assert "<strong>0</strong><span>bus was on another journey (estimate)</span>" in html


def test_in_ten_rounds_half_up_to_match_audit_site(tmp_path):
    assert _in_ten(5.0) == 1
    assert _in_ten(25.0) == 3
    assert _in_ten(45.0) == 5
    assert _in_ten(65.0) == 7
    assert _in_ten(85.0) == 9
    assert _in_ten(64.9) == 6

    folder = tmp_path / "audit_site"
    folder.mkdir()
    (folder / "audit_summary.json").write_text(json.dumps({
        "operators": [{"code": "FBRI", "name": "First Bristol"}],
        "period": {"from": "20261004", "to": "20261031", "by_operator": {
            "FBRI": {"routes": [route_row("75", on_time_pct=65.0, readings_in_gate=1000,
                                          on_time=650, early=100, late=250, very_late=50)]},
        }},
    }), encoding="utf-8")

    page = RoutePages(str(folder)).page("first", "75")
    assert page is not None
    assert page["in_ten"] == 7
    assert page["late_in_ten"] == 3
