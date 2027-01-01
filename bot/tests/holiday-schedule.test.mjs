import assert from 'node:assert/strict';
import { mkdirSync, mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';
import { DateTime } from 'luxon';

import { ApplicationState } from '../dist/services/application-state.js';
import { AICommentary, emDashesToCommas } from '../dist/services/ai-commentary.js';
import {
  cleanEditorialPost,
  containsSourceReference,
  jargonIssues,
  namesAnotherOperator,
} from '../dist/services/editorial-commentary-policy.js';
import {
  greetingDay,
  holidayGreetingIssues,
  HolidaySchedule,
  holidayMessage,
  noServiceDay,
} from '../dist/services/holiday-schedule.js';
import { SocialMediaManager } from '../dist/services/social-media.js';
import { factualStoryIssues, openingIssues } from '../dist/services/story-brief.js';

const uk = iso => DateTime.fromISO(iso, { zone: 'Europe/London' });

function makeEvent(id = 1) {
  return {
    collectorEventId: id,
    operatorRef: 'FBRI',
    vehicleRef: `FBRI-${id}`,
    line: '75',
    direction: 'outbound',
    datedJourneyRef: `journey-${id}`,
    originAimedDepartureTimeStr: new Date(Date.now() - 1800_000).toISOString(),
    timestamp: new Date().toISOString(),
    lastStopCode: '0100BRP90001',
    lastStopName: 'The Centre',
    delayMinutes: 8,
    delaySeconds: 480,
    eventType: 'delay',
    significance: 8,
    lastStopTime: '',
  };
}

function harness({ sends = true, statePath } = {}) {
  const path = statePath || join(mkdtempSync(join(tmpdir(), 'bbb-holiday-')), 'holiday-posts.json');
  const log = [];
  const schedule = new HolidaySchedule(path, {
    startMonitoring: () => log.push('start'),
    stopMonitoring: () => log.push('stop'),
    post: async message => {
      log.push(`post:${message}`);
      return typeof sends === 'function' ? sends() : sends;
    },
  });
  return { schedule, log, path };
}

function integratedHarness(statePath) {
  const path = statePath || join(mkdtempSync(join(tmpdir(), 'bbb-holiday-int-')), 'holiday-posts.json');
  const appState = new ApplicationState();
  appState.attachCounterStore(undefined);
  const manager = new SocialMediaManager(
    { dailyLimit: 10, postLimit: 300, testMode: false, handle: 'test', appPassword: 'pw' },
    appState,
  );
  const published = [];
  const log = [];
  manager.bluesky = {
    configured: true,
    ensureSession: async () => {},
    agent: {
      session: { did: 'did:plc:test' },
      post: async record => {
        published.push(record.text);
        return { uri: `at://did:plc:test/app.bsky.feed.post/${published.length}`, cid: `cid${published.length}` };
      },
    },
  };
  manager.setStoryProvider(() => []);
  manager.setObservationValidator(() => true);

  const schedule = new HolidaySchedule(path, {
    startMonitoring: () => {
      log.push('start');
      manager.setPeriodicPostingPaused(false);
    },
    stopMonitoring: () => {
      log.push('stop');
      manager.setPeriodicPostingPaused(true);
    },
    post: async message => {
      const res = await manager.postUpdate(message);
      return res.bluesky;
    },
  });
  return { appState, manager, published, log, schedule, path };
}

test('only Christmas Day pauses bus monitoring, while both 25 and 26 Dec get a greeting on the UK clock', () => {
  assert.equal(noServiceDay(uk('2026-12-24T23:59')), null);
  assert.equal(noServiceDay(uk('2026-12-25T00:00')), 'Christmas Day');
  assert.equal(noServiceDay(uk('2026-12-25T23:59')), 'Christmas Day');
  assert.equal(noServiceDay(uk('2026-12-26T00:00')), null);
  assert.equal(noServiceDay(uk('2026-12-26T23:59')), null);
  assert.equal(noServiceDay(uk('2026-12-27T00:00')), null);

  assert.equal(greetingDay(uk('2026-12-24T23:59')), null);
  assert.equal(greetingDay(uk('2026-12-25T00:00')), 'Christmas Day');
  assert.equal(greetingDay(uk('2026-12-26T00:00')), 'Boxing Day');
  assert.equal(greetingDay(uk('2026-12-26T23:59')), 'Boxing Day');
  assert.equal(greetingDay(uk('2026-12-27T00:00')), null);
});

test('Christmas Day pauses monitoring and periodic posting, drains events, and posts greeting once from 8am', async () => {
  const h = integratedHarness();

  await h.schedule.tick(uk('2026-12-24T23:58'));
  await h.schedule.tick(uk('2026-12-25T00:01'));
  await h.schedule.tick(uk('2026-12-25T07:59'));
  assert.deepEqual(h.log, ['start', 'stop']);

  h.appState.addBusEvents([makeEvent(1), makeEvent(2)]);
  await h.manager.processEventCollector();
  assert.equal(h.published.length, 0, 'no reserve or filler posts while paused on Christmas Day');
  assert.equal(h.appState.busEventCollector.length, 0, 'queued events are drained while paused');

  await h.schedule.tick(uk('2026-12-25T08:00'));
  await h.schedule.tick(uk('2026-12-25T08:01'));
  assert.deepEqual(h.published, [
    'Every bus in Bristol is exactly where it should be today. In the depot. Merry Christmas.',
  ]);
  assert.equal(JSON.parse(readFileSync(h.path, 'utf8'))['2026-12-25'], 'Christmas Day');

  await h.manager.processEventCollector();
  assert.equal(h.published.length, 1, 'periodic timer still stays silent after the Christmas greeting');

  // Crossing midnight into Boxing Day resumes both monitoring and normal posting.
  await h.schedule.tick(uk('2026-12-26T00:00'));
  assert.deepEqual(h.log, ['start', 'stop', 'start']);
  h.appState.addBusEvents([makeEvent(3)]);
  await h.manager.processEventCollector();
  assert.equal(h.published.length, 2, 'periodic posting resumes on Boxing Day');
});

test('Boxing Day pauses neither monitoring nor periodic posting and posts greeting once from 8am', async () => {
  const h = integratedHarness();

  await h.schedule.tick(uk('2026-12-26T06:00'));
  await h.schedule.tick(uk('2026-12-26T07:59'));
  assert.deepEqual(h.log, ['start']);
  h.appState.addBusEvents([makeEvent(4)]);
  await h.manager.processEventCollector();
  assert.equal(h.published.length, 1, 'periodic posting runs normally before 8am on Boxing Day');

  await h.schedule.tick(uk('2026-12-26T08:00'));
  await h.schedule.tick(uk('2026-12-26T08:01'));
  assert.equal(h.published.length, 2);
  assert.equal(
    h.published[1],
    'Holiday timetable today. Fewer buses out, and fewer excuses for the ones that are.',
  );
  assert.equal(JSON.parse(readFileSync(h.path, 'utf8'))['2026-12-26'], 'Boxing Day');

  // Restart after 8am on Boxing Day keeps monitoring on and does not repost greeting.
  const restarted = integratedHarness(h.path);
  await restarted.schedule.tick(uk('2026-12-26T11:00'));
  assert.deepEqual(restarted.log, ['start']);
  assert.deepEqual(restarted.published, []);
});

test('a restart after 8am on Christmas Day keeps monitoring paused and does not post the greeting again', async () => {
  const first = harness();
  await first.schedule.tick(uk('2026-12-25T09:00'));
  assert.equal(first.log.filter(entry => entry.startsWith('post:')).length, 1);
  assert.equal(JSON.parse(readFileSync(first.path, 'utf8'))['2026-12-25'], 'Christmas Day');
  const restarted = harness({ statePath: first.path });
  await restarted.schedule.tick(uk('2026-12-25T11:00'));
  assert.deepEqual(restarted.log, ['stop']);
});

test('a greeting held back by the daily cap is not recorded, so it is tried again', async () => {
  let allowed = false;
  const { schedule, log } = harness({ sends: () => allowed });
  await schedule.tick(uk('2026-12-25T08:00'));
  allowed = true;
  await schedule.tick(uk('2026-12-25T08:01'));
  await schedule.tick(uk('2026-12-25T08:02'));
  assert.equal(log[0], 'stop');
  assert.equal(log.filter(entry => entry.startsWith('post:')).length, 2);
});

test('the greetings match exact wording, omit banned terms, fit Bluesky, and survive bot checks unchanged', () => {
  const christmas = 'Every bus in Bristol is exactly where it should be today. In the depot. Merry Christmas.';
  const boxing = 'Holiday timetable today. Fewer buses out, and fewer excuses for the ones that are.';
  assert.equal(holidayMessage('Christmas Day'), christmas);
  assert.equal(holidayMessage('Boxing Day'), boxing);

  for (const day of ['Christmas Day', 'Boxing Day']) {
    const message = holidayMessage(day);
    assert.ok(message.length <= 300, `${day} exceeds 300 chars`);
    assert.ok(Buffer.byteLength(message, 'utf8') <= 300);
    assert.doesNotMatch(message, /\bpi\b/i);
    assert.doesNotMatch(message, /raspberry/i);
    assert.doesNotMatch(message, /resumes|27th|tomorrow/i);
    assert.doesNotMatch(message, /happy boxing day/i);
    assert.doesNotMatch(message, /\u2014/);
    assert.doesNotMatch(message, /\p{Emoji_Presentation}|\p{Extended_Pictographic}/u);
    assert.doesNotMatch(message, /#[\p{L}\p{N}_]+/u);

    assert.equal(cleanEditorialPost(message), message);
    assert.equal(emDashesToCommas(message), message);
    assert.equal(containsSourceReference(message), false);
    assert.deepEqual(jargonIssues(message), []);
    assert.deepEqual(factualStoryIssues(message), []);
    assert.deepEqual(openingIssues(message, []), []);
    assert.equal(namesAnotherOperator(message), false);
  }
});

test('an unwritable statePath still prevents repeat posts in the same process', async t => {
  const dir = mkdtempSync(join(tmpdir(), 'bbb-holiday-unwritable-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const unwritable = join(dir, 'holiday-posts.json');
  mkdirSync(unwritable);
  const { schedule, log } = harness({ statePath: unwritable });
  await schedule.tick(uk('2026-12-25T08:00'));
  await schedule.tick(uk('2026-12-25T08:01'));
  await schedule.tick(uk('2026-12-26T08:00'));
  await schedule.tick(uk('2026-12-26T08:01'));
  assert.deepEqual(log, [
    'stop',
    'post:Every bus in Bristol is exactly where it should be today. In the depot. Merry Christmas.',
    'start',
    'post:Holiday timetable today. Fewer buses out, and fewer excuses for the ones that are.',
  ]);
});

test('holidayGreetingIssues rejects duplicate greetings only on 25 and 26 December', () => {
  assert.ok(holidayGreetingIssues('Merry Christmas! The 42 was 4 min late.', uk('2026-12-25T09:15')).length > 0);
  assert.ok(holidayGreetingIssues('Happy Boxing Day! The 42 was 4 min late.', uk('2026-12-26T09:15')).length > 0);
  assert.ok(holidayGreetingIssues("Season's greetings from the 42.", uk('2026-12-26T15:00')).length > 0);
  assert.ok(holidayGreetingIssues('Happy Holidays to the 42.', uk('2026-12-25T15:00')).length > 0);
  assert.deepEqual(
    holidayGreetingIssues('Holiday timetable on Boxing Day: the outbound 42 was four minutes late at Two Mile Hill.', uk('2026-12-26T09:15')),
    [],
  );
  assert.deepEqual(holidayGreetingIssues('Merry Christmas! The 42 was late.', uk('2026-12-24T23:59')), []);
  assert.deepEqual(holidayGreetingIssues('Happy Boxing Day! The 42 was late.', uk('2026-12-27T00:00')), []);
});

function writerFixture(event, responder) {
  const ai = Object.create(AICommentary.prototype);
  ai.appState = { recentPosts: [] };
  ai.subjectHistory = { publishedCount: 1, history: [] };
  ai.pendingPublications = new Map();
  ai.aiConfig = { model: 'test', timeout: 75000 };
  ai.thinkingLevels = { draft: { normal: 'LOW', editorial: 'MEDIUM' }, verifier: 'LOW' };
  const calls = [];
  ai.requestGeminiStructured = async (...args) => {
    calls.push(args);
    return responder(calls.length, ...args);
  };
  return { ai, calls, run: () => ai.callSingleWriterGemini({ event }, 0, null) };
}

test('single writer instructs against and repairs/blocks duplicate AI greetings on 25-26 December', async () => {
  const boxingEvent = {
    ...makeEvent(91),
    line: '42',
    direction: 'outbound',
    lastStopName: 'Two Mile Hill',
    timestamp: '2026-12-26T09:15:00Z',
    delayMinutes: 8,
    busDetails: { livery: { name: 'Olympia' } },
  };
  const out = post => JSON.stringify({ post, hook_used: false });
  const pass = JSON.stringify({ verdict: 'PASS', reasons: [] });

  const repaired = writerFixture(boxingEvent, n => [
    out('Happy Boxing Day! The outbound 42 was eight minutes late at Two Mile Hill.'),
    out('A quiet Boxing Day on the outbound 42: eight minutes late at Two Mile Hill.'),
    pass,
  ][n - 1]);
  const res = await repaired.run();
  assert.equal(res.text, 'A quiet Boxing Day on the outbound 42: eight minutes late at Two Mile Hill.');
  assert.equal(repaired.calls.length, 3);
  assert.match(repaired.calls[0][0], /already posts its own separate Boxing Day message today/);
  assert.match(repaired.calls[1][0], /do not include a Boxing Day or festive greeting/);

  const christmasEvent = { ...boxingEvent, timestamp: '2026-12-25T09:15:00Z' };
  const blocked = writerFixture(christmasEvent, n => [
    out('Merry Christmas! The outbound 42 was eight minutes late at Two Mile Hill.'),
    out('Happy Christmas! The outbound 42 was still eight minutes late at Two Mile Hill.'),
  ][n - 1]);
  assert.equal(await blocked.run(), null);
  assert.equal(blocked.calls.length, 2, 'verifier never runs when both drafts include greetings');
  assert.equal(blocked.ai.pendingPublications.size, 0);
  assert.match(blocked.calls[0][0], /already posts its own separate Christmas Day message today/);
});
