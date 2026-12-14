import sqlite3
import sys
from datetime import date, datetime, timezone
from datetime import timedelta
from pathlib import Path

import shutil

import pytest


ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "deploy"
sys.path.insert(0, str(DEPLOY))
sys.path.insert(0, str(ROOT / "pipeline"))

import timetable_service_profile as service_profile
from timetable_journey_dedupe import collapse_same_day_copies
from timetable_service_profile import (
    ServiceProfileError,
    bristol_today,
    compare_databases,
)


START = date(2026, 7, 29)
EXACT_CURRENT = Path(r"C:\tmp\bbb-run-29944744744\timetable.db")
EXACT_CANDIDATE = Path(r"C:\tmp\bbb-run-30421182234\timetable.db")


def make_service_database(path: Path, services: list[dict], *,
                          exceptions: list[tuple[str, str, int]] | None = None):
    connection = sqlite3.connect(path)
    connection.executescript("""
        CREATE TABLE agency (
            agency_id TEXT PRIMARY KEY, agency_noc TEXT);
        CREATE TABLE routes (
            route_id TEXT PRIMARY KEY, agency_id TEXT, route_short_name TEXT);
        CREATE TABLE trips (
            trip_id TEXT PRIMARY KEY, route_id TEXT, service_id TEXT,
            direction_id INTEGER);
        CREATE TABLE stop_times (
            trip_id TEXT, stop_id TEXT, stop_sequence INTEGER);
        CREATE TABLE calendar (
            service_id TEXT PRIMARY KEY, monday INTEGER, tuesday INTEGER,
            wednesday INTEGER, thursday INTEGER, friday INTEGER,
            saturday INTEGER, sunday INTEGER, start_date TEXT, end_date TEXT);
        CREATE TABLE calendar_dates (
            service_id TEXT, date TEXT, exception_type INTEGER);
        CREATE TABLE route_shapes (
            route_name TEXT, operator_noc TEXT, direction_id INTEGER,
            variant INTEGER, points_json TEXT);
    """)
    agencies = sorted({str(item["operator"]) for item in services})
    connection.executemany(
        "INSERT INTO agency VALUES (?, ?)",
        [(f"A{index}", operator) for index, operator in enumerate(agencies)],
    )
    agency_ids = {operator: f"A{index}" for index, operator in enumerate(agencies)}
    for index, item in enumerate(services):
        service_id = str(item.get("service_id", f"S{index}"))
        route_id = f"R{index}"
        operator = str(item["operator"])
        route = str(item["route"])
        direction = int(item.get("direction", 0))
        connection.execute(
            "INSERT INTO routes VALUES (?, ?, ?)",
            (route_id, agency_ids[operator], route),
        )
        weekdays = item.get("weekdays", (1, 1, 1, 1, 1, 1, 1))
        connection.execute(
            "INSERT INTO calendar VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (service_id, *weekdays, item.get("start", "20200101"),
             item.get("end", "20271231")),
        )
        trips = int(item.get("trips", 10))
        stops = int(item.get("stops", 10))
        for trip_number in range(trips):
            trip_id = f"T{index}-{trip_number}"
            connection.execute(
                "INSERT INTO trips VALUES (?, ?, ?, ?)",
                (trip_id, route_id, service_id, direction),
            )
            connection.executemany(
                "INSERT INTO stop_times VALUES (?, ?, ?)",
                [(trip_id, f"STOP-{stop}", stop) for stop in range(stops)],
            )
        connection.execute(
            "INSERT INTO route_shapes VALUES (?, ?, ?, 0, ?)",
            (route, operator, direction,
             item.get("shape", "[[51.45,-2.59],[51.46,-2.58]]")),
        )
    connection.executemany(
        "INSERT INTO calendar_dates VALUES (?, ?, ?)", exceptions or [])
    connection.commit()
    connection.close()


def compare(tmp_path: Path, current_services: list[dict],
            candidate_services: list[dict], *,
            current_exceptions=None, candidate_exceptions=None):
    current = tmp_path / "current.db"
    candidate = tmp_path / "candidate.db"
    make_service_database(
        current, current_services, exceptions=current_exceptions)
    make_service_database(
        candidate, candidate_services, exceptions=candidate_exceptions)
    return compare_databases(current, candidate, start_date=START)


def make_duplicate_journey_database(path: Path, *, duplicated: bool):
    """Create production-shaped data with one journey repeated by its source."""
    connection = sqlite3.connect(path)
    connection.executescript("""
        CREATE TABLE agency (
            agency_id TEXT PRIMARY KEY, agency_noc TEXT);
        CREATE TABLE routes (
            route_id TEXT PRIMARY KEY, agency_id TEXT, route_short_name TEXT);
        CREATE TABLE trips (
            trip_id TEXT PRIMARY KEY, route_id TEXT, service_id TEXT,
            trip_headsign TEXT, direction_id INTEGER);
        CREATE TABLE stop_times (
            trip_id TEXT, arrival_time TEXT, departure_time TEXT,
            stop_id TEXT, stop_sequence INTEGER);
        CREATE TABLE calendar (
            service_id TEXT PRIMARY KEY, monday INTEGER, tuesday INTEGER,
            wednesday INTEGER, thursday INTEGER, friday INTEGER,
            saturday INTEGER, sunday INTEGER, start_date TEXT, end_date TEXT);
        CREATE TABLE calendar_dates (
            service_id TEXT, date TEXT, exception_type INTEGER);
        CREATE TABLE route_shapes (
            route_name TEXT, operator_noc TEXT, direction_id INTEGER,
            variant INTEGER, points_json TEXT);
    """)
    connection.execute("INSERT INTO agency VALUES ('A1', 'SSWL')")
    connection.executemany(
        "INSERT INTO routes VALUES (?, 'A1', '505')",
        [("R1",), ("R2",)],
    )
    connection.execute(
        "INSERT INTO calendar VALUES "
        "('S1', 1, 1, 1, 1, 1, 1, 1, '20200101', '20271231')")
    journeys = [
        ("T-0800-A", "R1", "08:00:00", "08:30:00"),
        ("T-0900", "R1", "09:00:00", "09:30:00"),
    ]
    if duplicated:
        journeys.append(("T-0800-B", "R2", "08:00:00", "08:30:00"))
    for trip_id, route_id, first_time, last_time in journeys:
        connection.execute(
            "INSERT INTO trips VALUES (?, ?, 'S1', 'Portishead', 0)",
            (trip_id, route_id),
        )
        connection.executemany(
            "INSERT INTO stop_times VALUES (?, ?, ?, ?, ?)",
            [
                (trip_id, first_time, first_time, "START", 1),
                (trip_id, last_time, last_time, "FINISH", 2),
            ],
        )
    connection.execute(
        "INSERT INTO route_shapes VALUES "
        "('505', 'SSWL', 0, 0, '[[51.45,-2.59],[51.46,-2.58]]')")
    connection.commit()
    connection.close()


def test_historical_row_shrink_does_not_hide_complete_current_service(tmp_path):
    live = [{"operator": "MAIN", "route": "1", "trips": 10, "stops": 10}]
    candidate = [{"operator": "MAIN", "route": "1", "trips": 10, "stops": 10}]

    result = compare(tmp_path, live, candidate)

    assert result["status"] == "pass"
    assert result["near_term_totals"][1]["ratio"] == 1.0


def test_duplicate_source_journeys_do_not_create_a_false_service_collapse(
        tmp_path):
    current = tmp_path / "duplicated-current.db"
    candidate = tmp_path / "deduplicated-candidate.db"
    make_duplicate_journey_database(current, duplicated=True)
    make_duplicate_journey_database(candidate, duplicated=False)

    result = compare_databases(current, candidate, start_date=START)

    assert result["status"] == "pass"
    assert result["current_profile"]["journey_identity"] == "canonical_schedule"
    assert result["current_profile"]["duplicate_trips_removed"] == 1
    assert result["candidate_profile"]["duplicate_trips_removed"] == 0
    totals = {gate["metric"]: gate for gate in result["near_term_totals"]}
    assert totals["trips"]["ratio"] == 1.0
    assert totals["stop_times"]["ratio"] == 1.0


def test_missing_near_term_day_fails_with_date_and_metric(tmp_path):
    services = [{"operator": "MAIN", "route": "1"}]
    removed = [("S0", START.strftime("%Y%m%d"), 2)]

    with pytest.raises(ServiceProfileError) as failure:
        compare(tmp_path, services, services, candidate_exceptions=removed)

    assert failure.value.code == "candidate_service_collapse"
    assert failure.value.context["date"] == START.isoformat()
    assert failure.value.context["metric"] == "trips"
    losses = failure.value.context["operators"]
    assert [item["operator"] for item in losses] == ["MAIN"]
    assert losses[0]["candidate"] == 0 and losses[0]["current"] > 0


def test_short_day_names_the_operators_losing_most_first(tmp_path):
    services = [
        {"operator": "BIG", "route": "1", "trips": 100},
        {"operator": "SMALL", "route": "2", "trips": 20},
        {"operator": "KEPT", "route": "3", "trips": 30},
    ]
    removed = [("S0", START.strftime("%Y%m%d"), 2),
               ("S1", START.strftime("%Y%m%d"), 2)]

    with pytest.raises(ServiceProfileError) as failure:
        compare(tmp_path, services, services, candidate_exceptions=removed)

    names = [item["operator"] for item in failure.value.context["operators"]]
    assert names == ["BIG", "SMALL"]


def test_material_operator_cannot_be_hidden_by_an_unrelated_operator(tmp_path):
    current = [
        {"operator": "MAIN", "route": "1", "trips": 100},
        {"operator": "LOST", "route": "X", "trips": 30,
         "shape": "[[51.40,-2.60],[51.41,-2.61]]"},
    ]
    candidate = [
        {"operator": "MAIN", "route": "1", "trips": 130},
        {"operator": "OTHER", "route": "X", "trips": 30,
         "shape": "[[52.00,-1.00],[52.10,-1.10]]"},
    ]

    with pytest.raises(ServiceProfileError) as failure:
        compare(tmp_path, current, candidate)

    assert failure.value.code == "candidate_operator_collapse"
    assert failure.value.context["operator"] == "LOST"


def test_unrelated_new_routes_cannot_hide_missing_live_routes(tmp_path):
    current = [
        {"operator": "MAIN", "route": f"LIVE-{number}"}
        for number in range(10)
    ]
    candidate = [
        {"operator": "MAIN", "route": f"LIVE-{number}"}
        for number in range(7)
    ] + [
        {"operator": "MAIN", "route": f"NEW-{number}", "trips": 10}
        for number in range(10)
    ]

    with pytest.raises(ServiceProfileError) as failure:
        compare(tmp_path, current, candidate)

    assert failure.value.code == "candidate_service_collapse"
    assert failure.value.context["kind"] == "route_coverage"


def test_compatible_operator_transfer_warns_and_passes(tmp_path):
    shape = "[[51.40,-2.60],[51.41,-2.61]]"
    current = [{"operator": "OLD", "route": "Y2C", "trips": 30,
                "shape": shape}]
    candidate = [{"operator": "NEW", "route": "Y2C", "trips": 30,
                  "shape": shape}]

    result = compare(tmp_path, current, candidate)

    assert result["status"] == "pass"
    assert result["warnings"][0]["code"] == "operator_transfer"
    assert result["warnings"][0]["from_operator"] == "OLD"
    assert result["warnings"][0]["to_operator"] == "NEW"


def test_historical_bulk_without_usable_service_fails(tmp_path):
    current = [{"operator": "MAIN", "route": "1", "trips": 10}]
    candidate = [{"operator": "MAIN", "route": "1", "trips": 1000,
                  "end": "20260728"}]

    with pytest.raises(ServiceProfileError) as failure:
        compare(tmp_path, current, candidate)

    assert failure.value.code == "candidate_service_collapse"


def test_future_coverage_cliff_fails_after_the_near_term_window(tmp_path):
    current = [{"operator": "MAIN", "route": "1", "trips": 10}]
    candidate = [{"operator": "MAIN", "route": "1", "trips": 10,
                  "end": "20260831"}]

    with pytest.raises(ServiceProfileError) as failure:
        compare(tmp_path, current, candidate)

    assert failure.value.code == "candidate_future_coverage_cliff"


@pytest.mark.parametrize('day', [date(2026,12,24), date(2026,12,26),
                               date(2027,3,29), date(2027,5,3)])
def test_distant_special_date_is_visible_and_has_a_review_deadline(tmp_path, day):
    services = [{'operator': 'MAIN', 'route': '1'}]
    result = compare(tmp_path, services, services,
                     candidate_exceptions=[('S0', day.strftime('%Y%m%d'), 2)])
    warnings = result['warnings']
    assert len(warnings) == 2
    assert {w['metric'] for w in warnings} == {'trips', 'stop_times'}
    assert all(w['code'] == 'provisional_holiday_coverage' for w in warnings)
    lead = service_profile.AcceptancePolicy().provisional_holiday_lead_days
    assert all(w['review_by'] == (day-timedelta(days=lead)).isoformat() for w in warnings)


@pytest.mark.parametrize('days_ahead', [0, 7, 13, 14])
def test_approaching_holiday_stays_strict(tmp_path, days_ahead):
    day = date(2026,12,24)
    services = [{'operator': 'MAIN', 'route': '1'}]
    current, candidate = tmp_path/'current.db', tmp_path/'candidate.db'
    make_service_database(current, services)
    make_service_database(candidate, services, exceptions=[('S0','20261224',2)])
    with pytest.raises(ServiceProfileError):
        compare_databases(current, candidate, start_date=day-timedelta(days=days_ahead))


def test_ordinary_future_day_cannot_be_deferred(tmp_path):
    services = [{'operator': 'MAIN', 'route': '1'}]
    with pytest.raises(ServiceProfileError):
        compare(tmp_path, services, services, candidate_exceptions=[('S0','20261201',2)])


def test_original_floor_survives_updates_and_resolves_only_when_filled(tmp_path):
    services = [{'operator': 'MAIN', 'route': '1'}]
    current, sparse = tmp_path/'current.db', tmp_path/'sparse.db'
    make_service_database(current, services)
    make_service_database(sparse, services, exceptions=[('S0','20261224',2)])
    first = compare_databases(current, sparse, start_date=START)
    requirements = first['warnings']
    repeated = compare_databases(sparse, sparse, start_date=START,
                                 provisional_requirements=requirements)
    assert [w['minimum'] for w in repeated['warnings']] == [w['minimum'] for w in requirements]
    # Once the holiday is inside the lead window, the original floor bites.
    review = date(2026,12,24) - timedelta(days=service_profile.AcceptancePolicy().provisional_holiday_lead_days)
    with pytest.raises(ServiceProfileError):
        compare_databases(sparse, sparse, start_date=review,
                          provisional_requirements=requirements)
    resolved = compare_databases(sparse, current, start_date=review,
                                 provisional_requirements=requirements)
    assert resolved['warnings'] == []


def test_recurring_holiday_dates_include_substitutes_without_extra_days():
    for text in ('2026-12-28','2027-03-26','2027-03-29','2027-05-03',
                 '2027-12-27','2027-12-28','2028-01-03'):
        assert service_profile.special_service_date(date.fromisoformat(text))
    for text in ('2026-12-01','2026-12-29','2027-03-30','2027-05-04'):
        assert not service_profile.special_service_date(date.fromisoformat(text))


def test_calendar_date_addition_and_removal_are_applied(tmp_path):
    no_weekdays = (0, 0, 0, 0, 0, 0, 0)
    services = [{"operator": "MAIN", "route": "1", "weekdays": no_weekdays}]
    addition = [("S0", START.strftime("%Y%m%d"), 1)]

    result = compare(
        tmp_path, services, services,
        current_exceptions=addition, candidate_exceptions=addition)

    first = result["near_term_daily"][0]
    assert first["date"] == START.isoformat()
    assert first["current"] > 0


def test_invalid_exception_and_deadline_have_named_bounded_failures(tmp_path):
    services = [{"operator": "MAIN", "route": "1"}]
    invalid = [("S0", START.strftime("%Y%m%d"), 3)]
    current = tmp_path / "current.db"
    candidate = tmp_path / "candidate.db"
    make_service_database(current, services)
    make_service_database(candidate, services, exceptions=invalid)

    with pytest.raises(ServiceProfileError) as malformed:
        compare_databases(current, candidate, start_date=START)
    assert malformed.value.code == "malformed_calendar"

    with pytest.raises(ServiceProfileError) as timeout:
        compare_databases(
            current, current, start_date=START, deadline_seconds=-1)
    assert timeout.value.code == "database_profile_timeout"


def test_invalid_calendar_weekday_flag_is_rejected(tmp_path):
    services = [{
        "operator": "MAIN",
        "route": "1",
        "weekdays": (2, 1, 1, 1, 1, 1, 1),
    }]
    current = tmp_path / "current.db"
    candidate = tmp_path / "candidate.db"
    make_service_database(current, services)
    make_service_database(candidate, services)

    with pytest.raises(ServiceProfileError) as failure:
        compare_databases(current, candidate, start_date=START)

    assert failure.value.code == "malformed_calendar"


def test_oversized_and_locked_database_fail_with_named_context(
        tmp_path, monkeypatch):
    database = tmp_path / "timetable.db"
    make_service_database(
        database, [{"operator": "MAIN", "route": "1"}])
    monkeypatch.setattr(service_profile, "MAX_DATABASE_BYTES", 1)
    with pytest.raises(ServiceProfileError) as oversized:
        compare_databases(database, database, start_date=START)
    assert oversized.value.code == "database_too_large"

    monkeypatch.setattr(service_profile, "MAX_DATABASE_BYTES", 256 * 1024 * 1024)

    def locked(*_args, **_kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(sqlite3, "connect", locked)
    with pytest.raises(ServiceProfileError) as unavailable:
        compare_databases(database, database, start_date=START)
    assert unavailable.value.code == "database_profile_failed"


def test_bristol_local_date_handles_dst_instants():
    before_fallback = datetime(2026, 10, 25, 0, 30, tzinfo=timezone.utc)
    after_fallback = datetime(2026, 10, 25, 2, 30, tzinfo=timezone.utc)
    assert bristol_today(before_fallback) == date(2026, 10, 25)
    assert bristol_today(after_fallback) == date(2026, 10, 25)


@pytest.mark.skipif(
    not EXACT_CURRENT.is_file() or not EXACT_CANDIDATE.is_file(),
    reason="exact seven-day GitHub artifacts are not available locally",
)
def test_exact_22_and_29_july_artifacts_pass_semantic_policy(tmp_path, monkeypatch):
    # The 29 July candidate lists 951 FlixBus journeys more than once a day,
    # which policy service-window-v4 refuses. Once the build's duplicate-journey
    # step (#202) has cleaned them, the same artifacts must pass.
    # These July files predate the shared layout (#151) and exceed today's
    # 256 MiB limit; this test is about the journey policy, not size.
    monkeypatch.setattr(service_profile, "MAX_DATABASE_BYTES", 768 * 1024 * 1024)
    with pytest.raises(ServiceProfileError) as error:
        compare_databases(EXACT_CURRENT, EXACT_CANDIDATE, start_date=START,
                          deadline_seconds=10 * 60)
    assert error.value.code == "candidate_duplicate_journeys"

    candidate = tmp_path / "timetable.db"
    shutil.copyfile(EXACT_CANDIDATE, candidate)
    collapse_same_day_copies(candidate)
    result = compare_databases(
        EXACT_CURRENT,
        candidate,
        start_date=START,
        deadline_seconds=10 * 60,
    )

    assert result["status"] == "pass"
    totals = {gate["metric"]: gate for gate in result["near_term_totals"]}
    assert totals["trips"]["ratio"] == pytest.approx(1.003, abs=0.002)
    assert totals["stop_times"]["ratio"] == pytest.approx(1.003, abs=0.002)


def test_duplicated_service_is_refused_as_inflation(tmp_path):
    """A second service carrying the same journeys looks like extra coverage.

    Reproduces the 28 September 2026 candidate: superseded-edition copies of
    First journeys stayed active beside their replacements every Mon-Thu.
    """
    base = [{"operator": "FBRI", "route": "D1x", "trips": 20}]
    doubled = base + [{"operator": "FBRI", "route": "D1x", "trips": 20,
                       "service_id": "stale-copy"}]
    with pytest.raises(ServiceProfileError) as error:
        compare(tmp_path, base, doubled)
    assert error.value.code == "candidate_service_inflation"


def test_growth_explained_by_a_new_route_is_not_inflation(tmp_path):
    base = [{"operator": "FBRI", "route": "D1x", "trips": 20}]
    grown = base + [{"operator": "FBRI", "route": "NEW1", "trips": 20}]
    result = compare(tmp_path, base, grown)
    assert result["status"] == "pass"
    assert all(gate["passed"] for gate in result["inflation"])


def test_small_growth_is_not_inflation(tmp_path):
    base = [{"operator": "FBRI", "route": "D1x", "trips": 20}]
    grown = [{"operator": "FBRI", "route": "D1x", "trips": 24}]
    assert compare(tmp_path, base, grown)["status"] == "pass"


def make_calendar_copies_database(path: Path, operators: dict[str, list[str]],
                                  journeys: dict[str, int] | None = None):
    """Production-shaped data: each operator's journeys, each listed under the
    given calendars. Listing one journey under several daily calendars is the
    FlixBus shape seen in October 2026: removal-only exceptions, so most days
    have several copies active at once."""
    connection = sqlite3.connect(path)
    connection.executescript("""
        CREATE TABLE agency (agency_id TEXT PRIMARY KEY, agency_noc TEXT);
        CREATE TABLE routes (route_id TEXT PRIMARY KEY, agency_id TEXT,
                             route_short_name TEXT);
        CREATE TABLE trips (trip_id TEXT PRIMARY KEY, route_id TEXT,
                            service_id TEXT, trip_headsign TEXT,
                            direction_id INTEGER);
        CREATE TABLE stop_times (trip_id TEXT, arrival_time TEXT,
                                 departure_time TEXT, stop_id TEXT,
                                 stop_sequence INTEGER);
        CREATE TABLE calendar (service_id TEXT PRIMARY KEY, monday INTEGER,
            tuesday INTEGER, wednesday INTEGER, thursday INTEGER,
            friday INTEGER, saturday INTEGER, sunday INTEGER,
            start_date TEXT, end_date TEXT);
        CREATE TABLE calendar_dates (service_id TEXT, date TEXT,
                                     exception_type INTEGER);
        CREATE TABLE route_shapes (route_name TEXT, operator_noc TEXT,
            direction_id INTEGER, variant INTEGER, points_json TEXT);
    """)
    services = set()
    for index, (operator, calendars) in enumerate(sorted(operators.items())):
        connection.execute("INSERT INTO agency VALUES (?, ?)", (f"A{index}", operator))
        connection.execute("INSERT INTO routes VALUES (?, ?, ?)",
                           (f"R{index}", f"A{index}", f"{operator}-1"))
        connection.execute(
            "INSERT INTO route_shapes VALUES (?, ?, 0, 0, '[[51.45,-2.59],[51.46,-2.58]]')",
            (f"{operator}-1", operator))
        for copy, service_id in enumerate(calendars):
            services.add(service_id)
            for hour in range(6, 6 + (journeys or {}).get(operator, 16)):
                trip_id = f"{operator}-{service_id}-{hour}"
                connection.execute(
                    "INSERT INTO trips VALUES (?, ?, ?, 'Bristol', 0)",
                    (trip_id, f"R{index}", service_id))
                connection.executemany(
                    "INSERT INTO stop_times VALUES (?, ?, ?, ?, ?)",
                    [(trip_id, f"{hour:02d}:00:00", f"{hour:02d}:00:00", "START", 1),
                     (trip_id, f"{hour:02d}:45:00", f"{hour:02d}:45:00", "END", 2)])
    for service_id in sorted(services):
        connection.execute(
            "INSERT INTO calendar VALUES (?, 1, 1, 1, 1, 1, 1, 1, '20200101', '20271231')",
            (service_id,))
    connection.commit()
    connection.close()


def test_one_journey_under_several_calendars_is_refused_as_duplicated(tmp_path):
    live, candidate = tmp_path / "live.db", tmp_path / "candidate.db"
    make_calendar_copies_database(live, {"MAIN": ["M1"], "FLIX": ["F1"]})
    make_calendar_copies_database(candidate, {"MAIN": ["M1"], "FLIX": ["F1", "F2", "F3"]})

    with pytest.raises(ServiceProfileError) as error:
        compare_databases(live, candidate, start_date=START)

    assert error.value.code == "candidate_duplicate_journeys"
    assert error.value.context["operator"] == "FLIX"
    assert error.value.context["candidate"] == 32  # two surplus copies of 16 journeys


def test_cleaned_candidate_is_not_a_collapse_against_duplicated_live(tmp_path):
    """Once the builder removes copies, the live timetable still has them.
    Counting each public journey once per day keeps that comparison honest."""
    live, candidate = tmp_path / "live.db", tmp_path / "candidate.db"
    make_calendar_copies_database(live, {"MAIN": ["M1"], "FLIX": ["F1", "F2", "F3", "F4"]})
    make_calendar_copies_database(candidate, {"MAIN": ["M1"], "FLIX": ["F1"]})

    result = compare_databases(live, candidate, start_date=START)

    assert result["status"] == "pass"
    assert result["current_profile"]["cross_calendar_duplicates"] == 28 * 16 * 3
    assert result["candidate_profile"]["cross_calendar_duplicates"] == 0
    flix = next(item for item in result["operators"] if item["operator"] == "FLIX")
    assert all(gate["ratio"] == 1.0 for gate in flix["gates"])


def test_vanished_operator_is_reported_without_blocking_everyone_else(tmp_path):
    """Stagecoach South West's only local route vanished from BODS in October
    2026. Too small for the share gates, so it must be named in a warning."""
    live, candidate = tmp_path / "live.db", tmp_path / "candidate.db"
    others = {f"OP{n}": ["C1"] for n in range(9)}
    make_calendar_copies_database(live, {**others, "SDVN": ["S1"]},
                                  journeys={"SDVN": 1})
    make_calendar_copies_database(candidate, others)

    result = compare_databases(live, candidate, start_date=START)

    assert result["status"] == "pass"
    missing = [w for w in result["warnings"] if w["code"] == "operator_missing"]
    assert missing == [{"code": "operator_missing", "operator": "SDVN",
                        "current": 28, "candidate": 0, "metric": "trips",
                        "routes": ["SDVN-1"]}]


def _yyyymmdd(day):
    return day.strftime("%Y%m%d")


def test_route_continuing_past_where_the_live_timetable_ends_it_is_not_inflation(tmp_path):
    """FSRV route 273, Nov 2026: the live timetable stops it mid-month and the
    new data carries it on. On those days only route 231 is compared."""
    from datetime import timedelta
    live = [{"operator": "FSRV", "route": "231", "trips": 20},
            {"operator": "FSRV", "route": "273", "trips": 20,
             "end": _yyyymmdd(START + timedelta(days=3))}]
    candidate = [{"operator": "FSRV", "route": "231", "trips": 20},
                 {"operator": "FSRV", "route": "273", "trips": 20}]
    result = compare(tmp_path, live, candidate)
    assert result["status"] == "pass"
    assert all(gate["passed"] for gate in result["inflation"])


def test_a_genuinely_doubled_route_still_fails_like_for_like(tmp_path):
    live = [{"operator": "FSRV", "route": "231", "trips": 20},
            {"operator": "FSRV", "route": "273", "trips": 20}]
    candidate = live + [{"operator": "FSRV", "route": "231", "trips": 20,
                         "service_id": "stale-copy"}]
    with pytest.raises(ServiceProfileError) as error:
        compare(tmp_path, live, candidate)
    assert error.value.code == "candidate_service_inflation"
    assert error.value.context["operator"] == "FSRV"


def test_a_doubled_route_on_a_day_with_a_new_route_still_fails(tmp_path):
    """Before v6 a new route excused the whole day and hid the duplication."""
    live = [{"operator": "FBRI", "route": "D1x", "trips": 20}]
    candidate = live + [{"operator": "FBRI", "route": "D1x", "trips": 20,
                         "service_id": "stale-copy"},
                        {"operator": "FBRI", "route": "NEW1", "trips": 20}]
    with pytest.raises(ServiceProfileError) as error:
        compare(tmp_path, live, candidate)
    assert error.value.code == "candidate_service_inflation"


def _allowance(**overrides):
    entry = {"kind": "forward_coverage", "operator": "FBRI", "from_date": "2026-12-27", "reason": "BODS fault",
             "reference": "test", "approved_by": "Tom", "expires": "2026-12-13"}
    entry.update(overrides)
    return entry


def test_forward_coverage_allowance_covers_only_dates_from_its_start(tmp_path):
    from datetime import timedelta
    live = [{"operator": "FBRI", "route": "1", "trips": 20}]
    cliff_day = START + timedelta(days=60)
    candidate = [{"operator": "FBRI", "route": "1", "trips": 20,
                  "end": _yyyymmdd(cliff_day - timedelta(days=1))}]
    active = [_allowance(from_date=cliff_day.isoformat(), expires="2099-01-01")]
    for item in active:
        item["from_date"] = date.fromisoformat(item["from_date"])
    # A failure on the allowed date onwards passes, recorded as a warning.
    make_service_database(tmp_path / "c.db", live)
    make_service_database(tmp_path / "n.db", candidate)
    cur = service_profile.build_service_profile(tmp_path / "c.db", start_date=START)
    new = service_profile.build_service_profile(tmp_path / "n.db", start_date=START)
    result = service_profile.compare_service_profiles(cur, new, allowances=active)
    assert result["status"] == "pass"
    assert any(w.get("code") == "forward_coverage_allowed" for w in result["warnings"])
    # The same failure starting one day before the allowance still fails.
    early = [dict(active[0], from_date=cliff_day + timedelta(days=1))]
    with pytest.raises(ServiceProfileError) as error:
        service_profile.compare_service_profiles(cur, new, allowances=early)
    assert error.value.code == "candidate_future_coverage_cliff"


@pytest.mark.parametrize("lost", [("OTHER",), ("FBRI", "OTHER")])
def test_allowance_cannot_excuse_another_operators_loss(tmp_path, lost):
    live = [{"operator": op, "route": op, "trips": 20} for op in ("FBRI", "OTHER")]
    cliff = START + timedelta(days=60)
    candidate = [dict(row, end=_yyyymmdd(cliff - timedelta(days=1)))
                 if row["operator"] in lost else row for row in live]
    make_service_database(tmp_path / "c.db", live)
    make_service_database(tmp_path / "n.db", candidate)
    cur = service_profile.build_service_profile(tmp_path / "c.db", start_date=START)
    new = service_profile.build_service_profile(tmp_path / "n.db", start_date=START)
    with pytest.raises(ServiceProfileError) as error:
        service_profile.compare_service_profiles(cur, new, allowances=[_allowance(from_date=cliff)])
    assert error.value.code == "candidate_future_coverage_cliff"


def test_allowance_file_entries_expire(tmp_path):
    import json as _json
    path = tmp_path / "a.json"
    path.write_text(_json.dumps([_allowance()]), encoding="utf-8")
    assert len(service_profile.forward_coverage_allowances(date(2026, 12, 13), path)) == 1
    assert service_profile.forward_coverage_allowances(date(2026, 12, 14), path) == []
    path.write_text(_json.dumps([_allowance(operator="")]), encoding="utf-8")
    assert service_profile.forward_coverage_allowances(date(2026, 12, 1), path) == []
    path.write_text(_json.dumps([_allowance(approved_by="")]), encoding="utf-8")
    assert service_profile.forward_coverage_allowances(date(2026, 12, 1), path) == []


def test_committed_allowance_is_the_approved_27_december_one():
    entries = service_profile.forward_coverage_allowances(date(2026, 11, 13))
    assert [(e["from_date"].isoformat(), e["expires"], e["approved_by"], e["operator"],
             e["lapses_when_edition_after"]) for e in entries] == [
        ("2026-12-27", "2027-01-10", "Tom, 13 Nov 2026", "FBRI", "2026-12-27")]
    # Lapses by itself on its hard end date (#138): no manual removal needed.
    assert service_profile.forward_coverage_allowances(date(2027, 1, 11)) == []


def test_allowance_lapses_once_the_operator_publishes_a_later_edition(tmp_path):
    from datetime import timedelta
    live = [{"operator": "FBRI", "route": "1", "trips": 20}]
    cliff = START + timedelta(days=60)
    short = {"operator": "FBRI", "route": "1", "trips": 20,
             "end": _yyyymmdd(cliff - timedelta(days=1))}
    entry = dict(_allowance(from_date=cliff.isoformat(), expires="2099-01-01",
                            operator="FBRI",
                            lapses_when_edition_after=(cliff - timedelta(days=5)).isoformat()))
    entry["from_date"] = date.fromisoformat(entry["from_date"])
    make_service_database(tmp_path / "c.db", live)
    make_service_database(tmp_path / "n.db", [short])
    cur = service_profile.build_service_profile(tmp_path / "c.db", start_date=START)
    new = service_profile.build_service_profile(tmp_path / "n.db", start_date=START)
    assert service_profile.compare_service_profiles(cur, new, allowances=[entry])["status"] == "pass"
    # A later First edition appears (starting after the named date): the
    # allowance no longer applies and the shortfall is judged normally.
    later = dict(short, service_id="NEXT", start=_yyyymmdd(cliff - timedelta(days=2)),
                 end=_yyyymmdd(cliff - timedelta(days=1)), trips=1)
    make_service_database(tmp_path / "n2.db", [short, later])
    new2 = service_profile.build_service_profile(tmp_path / "n2.db", start_date=START)
    assert service_profile.allowance_lapsed_by_edition(entry, new2)
    with pytest.raises(ServiceProfileError) as error:
        service_profile.compare_service_profiles(cur, new2, allowances=[entry])
    assert error.value.code == "candidate_future_coverage_cliff"
