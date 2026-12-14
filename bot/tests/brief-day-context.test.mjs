import assert from 'node:assert/strict';
import test from 'node:test';
import { buildStoryPrompt, ukDayContext } from '../dist/services/story-brief.js';

const baseEvent = {
  collectorEventId: 1,
  operatorRef: 'FBRI',
  vehicleRef: 'FBRI-37000',
  line: '42',
  direction: 'outbound',
  datedJourneyRef: 'j42',
  originAimedDepartureTimeStr: '2026-12-26T08:45:00Z',
  timestamp: '2026-12-26T09:15:00Z',
  lastStopCode: '0100BRP90001',
  lastStopName: 'Two Mile Hill',
  delayMinutes: 4,
  delaySeconds: 240,
  eventType: 'delay',
  significance: 4,
  lastStopTime: '',
};

function promptEvidence(timestamp) {
  const prompt = buildStoryPrompt({ ...baseEvent, timestamp }, timestamp, null, []);
  const evidenceLine = prompt.split('\n').find(line => line.startsWith('{"observationTime":'));
  assert.ok(evidenceLine, 'expected EVIDENCE JSON line in prompt');
  return { prompt, evidence: JSON.parse(evidenceLine) };
}

test('buildStoryPrompt includes UK day background for named dates and substitute bank holidays', () => {
  const boxingDay = promptEvidence('2026-12-26T09:15:00Z');
  assert.equal(boxingDay.evidence.day, 'Saturday 26 December 2026, Boxing Day');
  assert.match(
    boxingDay.prompt,
    /The supplied day is background: mention it only when it fits naturally, and do not open every post with a greeting\./,
  );
  assert.doesNotMatch(boxingDay.prompt, /GMT[+-]|BST/);

  const substituteBoxingDay = promptEvidence('2026-12-28T10:00:00Z');
  assert.equal(substituteBoxingDay.evidence.day, 'Monday 28 December 2026, Boxing Day substitute bank holiday');

  const easterMonday = promptEvidence('2027-03-29T10:00:00Z');
  assert.equal(easterMonday.evidence.day, 'Monday 29 March 2027, Easter Monday bank holiday');

  const ordinaryWeekday = promptEvidence('2026-06-10T14:00:00+01:00');
  assert.equal(ordinaryWeekday.evidence.day, 'Wednesday 10 June 2026');
});

test('UK timezone governs midnight boundaries and moving/substitute bank holidays', () => {
  assert.equal(
    promptEvidence('2026-12-31T23:59:00Z').evidence.day,
    "Thursday 31 December 2026, New Year's Eve",
  );
  assert.equal(
    promptEvidence('2027-01-01T00:01:00Z').evidence.day,
    "Friday 1 January 2027, New Year's Day",
  );
  // 23:30 UTC on 28 March 2027 is 00:30 BST on 29 March 2027 (Easter Monday).
  assert.equal(
    promptEvidence('2027-03-28T23:30:00Z').evidence.day,
    'Monday 29 March 2027, Easter Monday bank holiday',
  );

  // Additional rule-calculated bank holidays and named dates.
  assert.equal(ukDayContext('2026-12-24T12:00:00Z'), 'Thursday 24 December 2026, Christmas Eve');
  assert.equal(ukDayContext('2026-12-25T12:00:00Z'), 'Friday 25 December 2026, Christmas Day');
  assert.equal(ukDayContext('2027-03-26T12:00:00Z'), 'Friday 26 March 2027, Good Friday bank holiday');
  assert.equal(ukDayContext('2027-05-03T12:00:00+01:00'), 'Monday 3 May 2027, Early May bank holiday');
  assert.equal(ukDayContext('2027-05-31T12:00:00+01:00'), 'Monday 31 May 2027, Spring bank holiday');
  assert.equal(ukDayContext('2027-08-30T12:00:00+01:00'), 'Monday 30 August 2027, Summer bank holiday');
  // 2027 Christmas falls on Saturday -> substitutes on Mon 27 and Tue 28 Dec.
  assert.equal(ukDayContext('2027-12-27T12:00:00Z'), 'Monday 27 December 2027, Christmas Day substitute bank holiday');
  assert.equal(ukDayContext('2027-12-28T12:00:00Z'), 'Tuesday 28 December 2027, Boxing Day substitute bank holiday');
  // 2028 New Year's Day falls on Saturday -> substitute on Mon 3 Jan.
  assert.equal(ukDayContext('2028-01-03T12:00:00Z'), "Monday 3 January 2028, New Year's Day substitute bank holiday");
});
