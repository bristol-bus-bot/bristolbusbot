import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from snapshot_quality import (inspect_snapshot, record_quality, denominator_reasons,
                              withheld_routes, backfill_route_withholds)


def fixture():
    c = sqlite3.connect(':memory:')
    c.execute('CREATE TABLE stop_times (trip_id, stop_sequence, stop_id, departure_time, arrival_time, pickup_type, drop_off_type)')
    rows = []
    for trip, end, route, block in [('old','B','R','old-block'),('new','B','R','new-block'),('short','C','R','x'),('other-town','B','OTHER','y')]:
        c.executemany('INSERT INTO stop_times VALUES (?,?,?,?,?,?,?)',
                      [(trip,0,'A','08:00:00','08:00:00',0,0),(trip,1,end,'08:30:00','08:30:00',0,0)])
        rows.append((trip,'FBRI','6',0,'08:00:00',route,'calendar',block,'code','A','code','20260906','08:30:00'))
    return c, rows


def test_collision_requires_complete_same_route_schedule_and_keeps_all_trips():
    c, rows = fixture()
    result = inspect_snapshot(c, rows)
    assert result['collision_examples'] == [['new','old']]
    assert result['trip_count'] == 4
    assert result['reasons'] == ['unresolved_identical_schedules']
    assert c.execute('SELECT count(*) FROM stop_times').fetchone()[0] == 8


def test_pickup_restriction_preserves_distinct_service():
    c, rows = fixture()
    c.execute("UPDATE stop_times SET pickup_type=1 WHERE trip_id='new' AND stop_sequence=0")
    assert inspect_snapshot(c, rows)['collision_groups'] == 0


def test_same_trip_id_retiming_is_preserved_as_changed_not_silently_certified():
    c, rows = fixture()
    rows = rows[2:]
    first = inspect_snapshot(c, rows)
    record_quality(c,'20260906','a'*64,first)
    assert denominator_reasons(c,'20260906') == []
    c.execute("UPDATE stop_times SET departure_time='08:35:00' WHERE trip_id='short' AND stop_sequence=1")
    second = inspect_snapshot(c, rows)
    assert first['snapshot_sha256'] != second['snapshot_sha256']
    record_quality(c,'20260906','b'*64,second)
    record_quality(c,'20260906','b'*64,second)
    assert denominator_reasons(c,'20260906') == ['snapshot_changed']
    assert c.execute('SELECT count(*) FROM expected_snapshot_versions').fetchone()[0] == 2


def test_missing_historical_provenance_is_unavailable_not_zero():
    c = sqlite3.connect(':memory:')
    assert denominator_reasons(c,'20260722') == ['snapshot_provenance_unavailable']


def test_a_collision_withholds_only_its_own_route():
    c, rows = fixture()
    result = inspect_snapshot(c, rows)
    assert result['collision_routes'] == [['FBRI', '6', 2]]
    record_quality(c, '20260929', 'a'*64, result)
    # The day as a whole publishes; route 6 is withheld on its own.
    assert denominator_reasons(c, '20260929') == []
    assert withheld_routes(c, '20260929') == {('FBRI', '6'): ['unresolved_identical_schedules']}
    # The day-level record keeps the original reason for the history.
    assert 'unresolved_identical_schedules' in c.execute(
        'SELECT reasons_json FROM expected_snapshot_quality').fetchone()[0]


def test_old_days_stay_withheld_whole_until_routes_are_attributed():
    c, rows = fixture()
    c.execute('CREATE TABLE expected_trips (service_date, operator, route, trip_id, route_id, '
              'direction, first_departure, last_departure, first_stop_id)')
    # A day recorded before route attribution existed.
    from snapshot_quality import init_schema
    init_schema(c)
    c.execute("INSERT INTO expected_snapshot_quality VALUES ('20260929','t','a','b',4,1,"
              "'[\"unresolved_identical_schedules\"]')")
    assert denominator_reasons(c, '20260929') == ['unresolved_identical_schedules']
    c.executemany('INSERT INTO expected_trips VALUES (?,?,?,?,?,?,?,?,?)', [
        ('20260929', 'SSWL', '10', 'a', 'R10', 0, '08:00:00', '09:00:00', 'S1'),
        ('20260929', 'SSWL', '10', 'b', 'R10', 0, '08:00:00', '09:00:00', 'S1'),
        ('20260929', 'SSWL', '10', 'c', 'R10', 0, '08:15:00', '09:15:00', 'S1'),
        ('20260929', 'FBRI', '72', 'd', 'R72', 0, '08:00:00', '09:00:00', 'S1'),
        ('20260929', 'FBRI', '72', 'e', 'R72', 1, '08:00:00', '09:00:00', 'S1'),
        # Incomplete identity never groups with anything.
        ('20260929', 'FBRI', '2', 'f', None, 0, '08:00:00', '09:00:00', 'S1'),
        ('20260929', 'FBRI', '2', 'g', None, 0, '08:00:00', '09:00:00', 'S1'),
    ])
    assert backfill_route_withholds(c, '20260929') == {'routes': [['SSWL', '10', 2]]}
    assert denominator_reasons(c, '20260929') == []
    assert set(withheld_routes(c, '20260929')) == {('SSWL', '10')}


def test_backfill_refuses_a_day_without_a_snapshot():
    import pytest
    c = sqlite3.connect(':memory:')
    c.execute('CREATE TABLE expected_trips (service_date, operator, route, trip_id, route_id, '
              'direction, first_departure, last_departure, first_stop_id)')
    with pytest.raises(RuntimeError):
        backfill_route_withholds(c, '20260929')


def _setup_route_withhold_db():
    import audit_rollup
    from snapshot_quality import init_schema

    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    audit_rollup.init_summary_tables(conn)
    init_schema(conn)
    return conn


def _insert_route_row(conn, day, operator, route, expected=10, observed=9):
    pct = round(100.0 * observed / expected, 1) if expected else None
    conn.execute(
        """INSERT INTO daily_route_summary (service_date, operator, route,
               readings_in_gate, on_time, early, late, on_time_pct, mean_delay_s,
               median_delay_s, readings_total, excluded_distance, expected_trips,
               observed_trips, coverage_pct)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (day, operator, route, 20, 16, 2, 2, 80.0, 30, 20, 20, 0, expected, observed, pct),
    )


def _insert_overall_row(conn, day, operator, expected=50, observed=45):
    conn.execute(
        """INSERT INTO daily_overall_summary (service_date, operator, readings_in_gate,
               on_time, early, late, on_time_pct, mean_delay_s, median_delay_s,
               readings_total, excluded_distance, median_gate_dist_m, expected_trips,
               observed_trips, coverage_pct)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (day, operator, 100, 80, 10, 10, 80.0, 30, 20, 100, 0, None, expected, observed, 90.0),
    )


def _record_day_withhold(conn, day, *pairs):
    conn.execute(
        "INSERT OR REPLACE INTO expected_snapshot_route_scope VALUES (?,?,?)",
        (day, 'snapshot_calls', '2026-10-23T00:00:00+00:00'),
    )
    for op, route in pairs:
        conn.execute(
            "INSERT OR REPLACE INTO expected_snapshot_route_withholds VALUES (?,?,?,?,?)",
            (day, op, route, 'unresolved_identical_schedules', 2),
        )


def test_town_split_withholds_match_daily_and_period_without_colliding():
    import audit_export
    import audit_period

    conn = _setup_route_withhold_db()
    day = '20261023'
    for op in ('FBRI', 'ALL'):
        _insert_overall_row(conn, day, op)
        _insert_route_row(conn, day, op, '4 Bath', expected=10, observed=9)
        _insert_route_row(conn, day, op, '4 Bristol', expected=12, observed=11)
        _insert_route_row(conn, day, op, '40', expected=20, observed=19)
    _insert_route_row(conn, day, 'ALL', '4 Stagecoach', expected=8, observed=7)
    _record_day_withhold(conn, day, ('FBRI', '4'))
    conn.commit()

    cur = conn.cursor()
    for op in ('FBRI', 'ALL'):
        exported = audit_export.build_operator(cur, day, op, coverage_valid=True)
        by_route = {r['route']: r for r in exported['routes']}
        for split_label in ('4 Bath', '4 Bristol'):
            assert by_route[split_label]['coverage_withheld'] == ['unresolved_identical_schedules']
            assert by_route[split_label]['coverage_pct'] is None
            assert by_route[split_label]['expected_trips'] is None
            assert by_route[split_label]['observed_trips'] is None
        assert by_route['40']['coverage_withheld'] is None
        assert by_route['40']['coverage_pct'] == 95.0
        assert exported['coverage_withheld_routes'] == ['4 Bath', '4 Bristol']
        if op == 'ALL':
            assert by_route['4 Stagecoach']['coverage_withheld'] is None
            assert by_route['4 Stagecoach']['coverage_pct'] == 87.5
            assert by_route['4 Stagecoach']['expected_trips'] == 8
            assert by_route['4 Stagecoach']['observed_trips'] == 7

        period_routes, period_withheld = audit_period._routes(cur, [day], op, {day}, {})
        period_by_route = {r['route']: r for r in period_routes}
        for split_label in ('4 Bath', '4 Bristol'):
            assert period_by_route[split_label]['coverage_withheld'] == ['unresolved_identical_schedules']
            assert period_by_route[split_label]['coverage_pct'] is None
            assert period_by_route[split_label]['expected_trips'] is None
            assert period_by_route[split_label]['observed_trips'] is None
        assert period_by_route['40']['coverage_withheld'] is None
        assert period_by_route['40']['coverage_pct'] == 95.0
        assert period_withheld == ['4 Bath', '4 Bristol']
        if op == 'ALL':
            assert period_by_route['4 Stagecoach']['coverage_withheld'] is None
            assert period_by_route['4 Stagecoach']['coverage_pct'] == 87.5


def test_town_split_withholds_respect_operator_tags_with_route_split_metadata(monkeypatch):
    import audit_export
    import route_split

    conn = _setup_route_withhold_db()
    day = '20261023'
    conn.execute(
        """CREATE TABLE expected_trips (
               service_date TEXT NOT NULL, operator TEXT NOT NULL, route TEXT,
               trip_id TEXT NOT NULL, direction INTEGER, first_departure TEXT,
               route_id TEXT, first_stop_code TEXT)"""
    )
    conn.executemany(
        "INSERT INTO expected_trips VALUES (?,?,?,?,?,?,?,?)",
        [
            (day, 'FBRI', '4', 'B1', 0, '08:00:00', 'R-BATH', 'bath1'),
            (day, 'FBRI', '4', 'R1', 0, '08:00:00', 'R-BRIS', 'bris1'),
        ],
    )
    geo = {
        'bath1': {'area': 'Bath and North East Somerset', 'ward': 'Odd Down'},
        'bris1': {'area': 'Bristol', 'ward': 'Central'},
    }
    monkeypatch.setattr(route_split, 'load_geo_index', lambda: geo)
    route_split._cache.clear()
    try:
        _insert_overall_row(conn, day, 'ALL')
        _insert_route_row(conn, day, 'ALL', '4 Bath', expected=10, observed=9)
        _insert_route_row(conn, day, 'ALL', '4 Bristol', expected=12, observed=11)
        _insert_route_row(conn, day, 'ALL', '4 Stagecoach', expected=8, observed=7)
        _record_day_withhold(conn, day, ('FBRI', '4'))
        conn.commit()

        fbri_withheld = audit_export.build_operator(conn.cursor(), day, 'ALL', coverage_valid=True)
        by_route = {r['route']: r for r in fbri_withheld['routes']}
        assert by_route['4 Bath']['coverage_withheld'] == ['unresolved_identical_schedules']
        assert by_route['4 Bristol']['coverage_withheld'] == ['unresolved_identical_schedules']
        assert by_route['4 Stagecoach']['coverage_withheld'] is None
        assert by_route['4 Stagecoach']['coverage_pct'] == 87.5
        assert fbri_withheld['coverage_withheld_routes'] == ['4 Bath', '4 Bristol']

        conn.execute("DELETE FROM expected_snapshot_route_withholds WHERE service_date = ?", (day,))
        _record_day_withhold(conn, day, ('SSWL', '4'))
        conn.commit()

        exported = audit_export.build_operator(conn.cursor(), day, 'ALL', coverage_valid=True)
        by_route = {r['route']: r for r in exported['routes']}
        assert by_route['4 Stagecoach']['coverage_withheld'] == ['unresolved_identical_schedules']
        assert by_route['4 Stagecoach']['coverage_pct'] is None
        assert by_route['4 Bath']['coverage_withheld'] is None
        assert by_route['4 Bath']['coverage_pct'] == 90.0
        assert by_route['4 Bristol']['coverage_withheld'] is None
        assert by_route['4 Bristol']['coverage_pct'] == 91.7
        assert exported['coverage_withheld_routes'] == ['4 Stagecoach']
    finally:
        route_split._cache.clear()


def test_period_withholds_majority_withheld_split_route_across_28_days():
    import audit_period

    conn = _setup_route_withhold_db()
    days = [f'202610{d:02d}' for d in range(1, 29)]
    for i, day in enumerate(days):
        for op in ('FBRI', 'ALL'):
            _insert_route_row(conn, day, op, '4 Bath', expected=10, observed=9)
            _insert_route_row(conn, day, op, '40', expected=10, observed=9)
        if i < 20:
            _record_day_withhold(conn, day, ('FBRI', '4'))
    conn.commit()

    cur = conn.cursor()
    valid = set(days)
    for op in ('FBRI', 'ALL'):
        routes, withheld = audit_period._routes(cur, days, op, valid, {})
        by_route = {r['route']: r for r in routes}
        assert by_route['4 Bath']['coverage_withheld'] == ['unresolved_identical_schedules']
        assert by_route['4 Bath']['coverage_pct'] is None
        assert by_route['4 Bath']['expected_trips'] is None
        assert by_route['4 Bath']['observed_trips'] is None
        assert withheld == ['4 Bath']
        assert by_route['40']['coverage_withheld'] is None
        assert by_route['40']['expected_trips'] == 280
        assert by_route['40']['observed_trips'] == 252
        assert by_route['40']['coverage_pct'] == 90.0
