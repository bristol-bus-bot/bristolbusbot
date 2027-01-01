from dataclasses import replace
from datetime import date
from pathlib import Path
import sqlite3
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import timetable_calendar_evidence as calendar

PROFILE = b'''<OperatingProfile><RegularDayType><DaysOfWeek>
<MondayToFriday/></DaysOfWeek></RegularDayType><BankHolidayOperation>
<DaysOfNonOperation><ChristmasDay/><BoxingDayHoliday/><NewYearsDayHoliday/>
<OtherPublicHoliday><Description>One off</Description><Date>2022-06-03</Date>
</OtherPublicHoliday></DaysOfNonOperation></BankHolidayOperation></OperatingProfile>'''
DAY = date(2026, 12, 1)
PROOF = calendar.Evidence(('service', 'X4'), date(2026, 9, 13), None,
                          PROFILE, 'archive-hash', 'xml-hash', 'source.xml')


def test_first_regular_weekday_source_contradicts_december_exclusion():
    assert calendar.ordinary_operating_day(PROFILE, DAY)


def test_unused_organisation_definitions_do_not_invalidate_simple_profile():
    assert calendar.ordinary_operating_day(
        PROFILE + b'<ServicedOrganisation><OrganisationCode>UOB</OrganisationCode></ServicedOrganisation>', DAY)
    assert not calendar.ordinary_operating_day(PROFILE + b'<Unknown/>', DAY)
    assert not calendar.ordinary_operating_day(PROFILE + PROFILE, DAY)


@pytest.mark.parametrize('day', [date(2026, 12, 25), date(2026, 12, 28),
                               date(2027, 1, 1), date(2026, 12, 24),
                               date(2026, 12, 5), date(2022, 6, 3)])
def test_holidays_and_nonoperating_weekdays_stay_excluded(day):
    assert not calendar.ordinary_operating_day(PROFILE, day)


@pytest.mark.parametrize('extra', [b'<SpecialDaysOperation/>',
                                  b'<ServicedOrganisationDayType/>',
                                  b'<PeriodicDayType/>', b'<UnknownRule/>'])
def test_complex_or_unknown_profile_is_not_proof(extra):
    profile = PROFILE.replace(b'</OperatingProfile>', extra + b'</OperatingProfile>')
    assert not calendar.ordinary_operating_day(profile, DAY)


def test_unknown_holiday_and_explicit_date_are_not_overridden():
    assert not calendar.ordinary_operating_day(PROFILE.replace(b'ChristmasDay/', b'UnknownHoliday/'), DAY)
    assert not calendar.ordinary_operating_day(PROFILE.replace(b'2022-06-03', b'2026-12-01'), DAY)


def test_expired_superseded_and_conflicting_sources_are_not_proof():
    editions = {PROOF.scope: {PROOF.start}}
    assert calendar.witnesses_for(DAY, [PROOF], editions) == [PROOF]
    assert not calendar.witnesses_for(DAY, [replace(PROOF, end=date(2026, 11, 30))], editions)
    assert not calendar.witnesses_for(DAY, [PROOF], {PROOF.scope: {PROOF.start, date(2026, 11, 1)}})
    opposite = replace(PROOF, profile=PROFILE.replace(b'MondayToFriday', b'Saturday'))
    assert not calendar.witnesses_for(DAY, [PROOF, opposite], editions)


def database(path):
    db = sqlite3.connect(path)
    db.executescript('''
    CREATE TABLE agency(agency_id TEXT,agency_noc TEXT);
    CREATE TABLE routes(route_id TEXT,agency_id TEXT,route_short_name TEXT);
    CREATE TABLE trips(trip_id TEXT,route_id TEXT,service_id TEXT,direction_id INT,vehicle_journey_code TEXT);
    CREATE TABLE calendar(service_id TEXT,monday INT,tuesday INT,wednesday INT,thursday INT,
        friday INT,saturday INT,sunday INT,start_date TEXT,end_date TEXT);
    CREATE TABLE calendar_dates(service_id TEXT,date TEXT,exception_type INT);
    CREATE TABLE stop_times(trip_id TEXT,stop_id TEXT,stop_sequence INT,arrival_time TEXT,departure_time TEXT);
    INSERT INTO agency VALUES('a','FBRI');
    INSERT INTO routes VALUES('r','a','X4');
    INSERT INTO calendar VALUES('shared',1,1,1,1,1,0,0,'20260913','20270613');
    INSERT INTO calendar_dates VALUES('shared','20261201',2),('shared','20261225',2),('shared','20261206',1);
    INSERT INTO trips VALUES('proved','r','shared',1,'VJ1'),('unproved','r','shared',1,'VJ2');
    INSERT INTO stop_times VALUES('proved','A',0,'10:17:00','10:17:00'),('proved','B',1,'11:34:00','11:34:00');
    ''')
    db.commit()
    return db


def test_exact_proof_changes_only_proven_trip_and_preserves_other_exceptions(tmp_path, monkeypatch):
    path = tmp_path / 'candidate.db'
    db = database(path)
    key = ('X4', 1, 'VJ1', (('A', '10:17:00', '10:17:00'), ('B', '11:34:00', '11:34:00')))
    monkeypatch.setattr(calendar, 'source_evidence', lambda *_: ({key: [PROOF]}, {PROOF.scope: {PROOF.start}}))
    assert calendar.reconcile_database(path, tmp_path) == {'trips_corrected': 1, 'exclusions_corrected': 1}
    new = db.execute("SELECT service_id FROM trips WHERE trip_id='proved'").fetchone()[0]
    assert new != 'shared'
    assert db.execute("SELECT service_id FROM trips WHERE trip_id='unproved'").fetchone()[0] == 'shared'
    assert db.execute('SELECT date,exception_type FROM calendar_dates WHERE service_id=? ORDER BY date', (new,)).fetchall() == [('20261206', 1), ('20261225', 2)]
    assert db.execute("SELECT count(*) FROM calendar_dates WHERE service_id='shared'").fetchone()[0] == 3
    assert 'xml-hash' in db.execute('SELECT evidence_json FROM calendar_source_corrections').fetchone()[0]
    assert calendar.reconcile_database(path, tmp_path)['trips_corrected'] == 0


@pytest.mark.parametrize('position,value', [(0, 'U2'), (1, 0), (2, 'VJwrong'),
                                          (3, (('A','10:18:00','10:18:00'),))])
def test_route_direction_code_or_schedule_mismatch_cannot_remove_exclusion(tmp_path, monkeypatch, position, value):
    path = tmp_path / 'candidate.db'
    db = database(path)
    key = ['X4', 1, 'VJ1', (('A', '10:17:00', '10:17:00'), ('B', '11:34:00', '11:34:00'))]
    key[position] = value
    monkeypatch.setattr(calendar, 'source_evidence', lambda *_: ({tuple(key): [PROOF]}, {PROOF.scope: {PROOF.start}}))
    assert calendar.reconcile_database(path, tmp_path)['trips_corrected'] == 0
    assert db.execute('SELECT DISTINCT service_id FROM trips').fetchall() == [('shared',)]


HOLIDAY_PROFILE = b'''<OperatingProfile><RegularDayType><DaysOfWeek>
<Friday/></DaysOfWeek></RegularDayType><BankHolidayOperation>
<DaysOfOperation><NewYearsDay/></DaysOfOperation>
<DaysOfNonOperation><ChristmasDay/><GoodFriday/></DaysOfNonOperation>
</BankHolidayOperation></OperatingProfile>'''
NEW_YEAR = date(2027, 1, 1)


def test_a_holiday_the_source_names_as_operating_is_proven():
    assert calendar.holiday_operating_day(HOLIDAY_PROFILE, NEW_YEAR) is True
    assert calendar.proven_operating_day(HOLIDAY_PROFILE, NEW_YEAR)
    assert calendar.holiday_operating_day(HOLIDAY_PROFILE, date(2027, 3, 26)) is False
    dated = HOLIDAY_PROFILE.replace(b'<NewYearsDay/>', b'<OtherPublicHoliday><Description>x</Description>'
                                    b'<Date>2027-01-01</Date></OtherPublicHoliday>')
    assert calendar.holiday_operating_day(dated, NEW_YEAR) is True


@pytest.mark.parametrize('profile', [
    PROFILE,  # weekday pattern alone, holiday never mentioned
    HOLIDAY_PROFILE.replace(b'<ChristmasDay/>', b'<NewYearsDay/>'),
    HOLIDAY_PROFILE.replace(b'<ChristmasDay/>', b'<AllBankHolidays/>'),
    HOLIDAY_PROFILE.replace(b'</OperatingProfile>', b'<SpecialDaysOperation/></OperatingProfile>'),
    HOLIDAY_PROFILE.replace(b'</OperatingProfile>',
                            b'<ServicedOrganisationDayType/></OperatingProfile>'),
    b'', b'<broken'])
def test_silent_contradictory_or_unsupported_holiday_rules_prove_nothing(profile):
    assert calendar.holiday_operating_day(profile, NEW_YEAR) is None
    assert not calendar.proven_operating_day(profile, NEW_YEAR)


def test_substitute_day_rules_only_apply_to_the_substitute_day():
    both = HOLIDAY_PROFILE.replace(b'<ChristmasDay/>', b'<NewYearsDayHoliday/>')
    assert calendar.holiday_operating_day(both, NEW_YEAR) is True  # no substitute in 2027
    assert calendar.holiday_operating_day(both, date(2028, 1, 1)) is True  # a Saturday
    assert calendar.holiday_operating_day(both, date(2028, 1, 3)) is False


def holiday_database(path):
    db = database(path)
    db.executescript("""
    DELETE FROM trips;
    INSERT INTO calendar VALUES('friday',0,0,0,0,1,0,0,'20261227','20270927');
    INSERT INTO calendar_dates VALUES('friday','20270101',2),('friday','20270326',2);
    INSERT INTO trips VALUES('holiday','r','friday',1,'VJ9'),('ordinary','r','friday',1,'VJ8');
    INSERT INTO stop_times VALUES('holiday','A',0,'09:00:00','09:00:00'),('holiday','B',1,'10:00:00','10:00:00'),
        ('ordinary','A',0,'07:00:00','07:00:00'),('ordinary','B',1,'08:00:00','08:00:00');
    """)
    db.commit()
    return db


HOLIDAY_CALLS = (('A', '09:00:00', '09:00:00'), ('B', '10:00:00', '10:00:00'))
HOLIDAY_PROOF = replace(PROOF, start=date(2026, 12, 27), profile=HOLIDAY_PROFILE)


def test_only_the_named_holiday_journey_is_restored(tmp_path, monkeypatch):
    path = tmp_path / 'candidate.db'
    db = holiday_database(path)
    ordinary_calls = (('A', '07:00:00', '07:00:00'), ('B', '08:00:00', '08:00:00'))
    monkeypatch.setattr(calendar, 'source_evidence', lambda *_: (
        {('X4', 1, 'VJ9', HOLIDAY_CALLS): [HOLIDAY_PROOF],
         ('X4', 1, 'VJ8', ordinary_calls): [replace(HOLIDAY_PROOF, profile=PROFILE)]},
        {PROOF.scope: {HOLIDAY_PROOF.start}}))
    assert calendar.reconcile_database(path, tmp_path) == {'trips_corrected': 1, 'exclusions_corrected': 1}
    new = db.execute("SELECT service_id FROM trips WHERE trip_id='holiday'").fetchone()[0]
    assert db.execute('SELECT date FROM calendar_dates WHERE service_id=?', (new,)).fetchall() == [('20270326',)]
    assert db.execute("SELECT service_id FROM trips WHERE trip_id='ordinary'").fetchone()[0] == 'friday'


@pytest.mark.parametrize('start,refused', [
    (date(2026, 12, 18), True), (date(2026, 12, 11), False)])
def test_holiday_shortfall_refuses_close_to_the_day_and_reports_before(tmp_path, start, refused):
    import timetable_quality_gates as gates
    from timetable_source_index import SourceIndex, SourceJourney
    path = tmp_path / 'candidate.db'
    db = holiday_database(path)
    index = SourceIndex()
    index.add(SourceJourney('X4', 1, 'VJ9', HOLIDAY_CALLS, HOLIDAY_PROOF))
    result = gates.holiday_source_coverage(path, index, start)
    assert result['holidays'] == [{'date': '2027-01-01', 'candidate': 0, 'source_holiday': 1,
                                   'lines_without_service': ['X4'], 'short': True, 'refused': refused}]
    assert result['passed'] is not refused
    calendar.reconcile_database(path, tmp_path, index)
    assert db.execute('SELECT count(*) FROM calendar_source_corrections').fetchone()[0] == 1
    fixed = gates.holiday_source_coverage(path, index, start)
    assert fixed['passed'] and not fixed['holidays'][0]['short']
