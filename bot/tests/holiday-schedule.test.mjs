import assert from 'node:assert/strict';
import { mkdirSync, mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';
import { DateTime } from 'luxon';

import { ApplicationState } from '../dist/services/application-state.js';
import { greetingDay, HolidaySchedule, holidayMessage, noServiceDay } from '../dist/services/holiday-schedule.js';
import { SocialMediaManager } from '../dist/services/social-media.js';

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
    'The one day of the year with a flawless punctuality record: no buses. Merry Christmas from the Pi.',
  ]);
  assert.equal(JSON.parse(readFileSync(h.path, 'utf8'))['2026-12-25'], 'Christmas Day');

  await h.manager.processEventCollector();
  assert.equal(h.published.length, 1, 'periodic timer still stays silent after the Christmas greeting');

  // Crossing midnight into Boxing Day resumes both monitoring and normal posting.
  await h.schedule.tick(uk('2026-12-26T00:00'));
  assert.deepEqual(h.log, ['start', 'stop', 'start']);
  await h.manager.processEventCollector();
  assert.equal(h.published.length, 2, 'periodic posting resumes on Boxing Day');
});

test('Boxing Day pauses neither monitoring nor periodic posting and posts greeting once from 8am', async () => {
  const h = integratedHarness();

  await h.schedule.tick(uk('2026-12-26T06:00'));
  await h.schedule.tick(uk('2026-12-26T07:59'));
  assert.deepEqual(h.log, ['start']);
  await h.manager.processEventCollector();
  assert.equal(h.published.length, 1, 'periodic posting runs normally before 8am on Boxing Day');

  await h.schedule.tick(uk('2026-12-26T08:00'));
  await h.schedule.tick(uk('2026-12-26T08:01'));
  assert.equal(h.published.length, 2);
  assert.equal(
    h.published[1],
    "Holiday timetable today, so fewer buses about. I'll be keeping an eye on the ones that are. Happy Boxing Day.",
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

test('the greetings match exact wording and omit any resumption date', () => {
  assert.equal(
    holidayMessage('Christmas Day'),
    'The one day of the year with a flawless punctuality record: no buses. Merry Christmas from the Pi.',
  );
  assert.equal(
    holidayMessage('Boxing Day'),
    "Holiday timetable today, so fewer buses about. I'll be keeping an eye on the ones that are. Happy Boxing Day.",
  );
  for (const day of ['Christmas Day', 'Boxing Day']) {
    assert.doesNotMatch(holidayMessage(day), /resumes|27th|tomorrow/i);
    assert.ok(holidayMessage(day).length <= 300);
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
    'post:The one day of the year with a flawless punctuality record: no buses. Merry Christmas from the Pi.',
    'start',
    "post:Holiday timetable today, so fewer buses about. I'll be keeping an eye on the ones that are. Happy Boxing Day.",
  ]);
});
