import assert from 'node:assert/strict';
import test from 'node:test';
import { DateTime } from 'luxon';

import {
  BASE_POSTING_INTERVAL_MS,
  REDUCED_POSTING_INTERVAL_MS,
  SocialMediaManager,
  postingIntervalMs,
} from '../dist/services/social-media.js';

const uk = iso => DateTime.fromISO(iso, { zone: 'Europe/London' });

function makeState() {
  return {
    postsTodayCount: 0,
    summariesPosted: 0,
    lastResetDate: '2026-12-31',
    resetDailyCounters() {},
    getAndClearBusEvents: () => [],
  };
}

test('postingIntervalMs switches from 20 to 30 minutes at midnight going into 2027 UK time for gemini-3.6-flash only', () => {
  assert.equal(BASE_POSTING_INTERVAL_MS, 20 * 60 * 1000);
  assert.equal(REDUCED_POSTING_INTERVAL_MS, 30 * 60 * 1000);

  assert.equal(postingIntervalMs(uk('2026-12-31T23:59'), 'gemini-3.6-flash'), BASE_POSTING_INTERVAL_MS);
  assert.equal(postingIntervalMs(uk('2027-01-01T00:00'), 'gemini-3.6-flash'), REDUCED_POSTING_INTERVAL_MS);
  assert.equal(postingIntervalMs(uk('2027-01-01T00:00'), 'gemini-3.5-flash-lite'), BASE_POSTING_INTERVAL_MS);

  // Explicit UTC and offset boundaries convert to Europe/London before checking the year.
  assert.equal(postingIntervalMs(DateTime.fromISO('2026-12-31T23:59:59Z'), 'gemini-3.6-flash'), BASE_POSTING_INTERVAL_MS);
  assert.equal(postingIntervalMs(DateTime.fromISO('2027-01-01T00:00:00Z'), 'gemini-3.6-flash'), REDUCED_POSTING_INTERVAL_MS);
  assert.equal(postingIntervalMs(DateTime.fromISO('2027-01-01T00:30:00+02:00'), 'gemini-3.6-flash'), BASE_POSTING_INTERVAL_MS);
  assert.equal(postingIntervalMs(DateTime.fromISO('2026-12-31T23:30:00-02:00'), 'gemini-3.6-flash'), REDUCED_POSTING_INTERVAL_MS);
  assert.equal(postingIntervalMs(DateTime.fromISO('2026-07-01T12:00:00Z'), 'gemini-3.6-flash'), BASE_POSTING_INTERVAL_MS);
  assert.equal(postingIntervalMs(DateTime.fromISO('2027-07-01T12:00:00Z'), 'gemini-3.6-flash'), REDUCED_POSTING_INTERVAL_MS);
});

test('SocialMediaManager switches from 20 to 30 minutes across midnight without restarting and cancels on close', async t => {
  let currentTime = uk('2026-12-31T23:50');
  let nextHandleId = 0;
  const scheduled = [];
  const cancelled = [];

  const manager = new SocialMediaManager(
    { dailyLimit: 10, postLimit: 300, testMode: false },
    makeState(),
    {
      aiModel: 'gemini-3.6-flash',
      now: () => currentTime,
      scheduleTimer: (fn, ms) => {
        const handle = { id: ++nextHandleId };
        scheduled.push({ fn, ms, handle });
        return handle;
      },
      cancelTimer: handle => {
        cancelled.push(handle);
      },
    },
  );
  t.after(() => manager.close());

  let collectorCalls = 0;
  manager.processEventCollector = async () => {
    collectorCalls++;
  };

  assert.equal(manager.getStatus().config.postingIntervalMinutes, 20);

  manager.startPeriodicPosting();
  assert.equal(collectorCalls, 1);
  assert.equal(scheduled.length, 1);
  assert.equal(scheduled[0].ms, BASE_POSTING_INTERVAL_MS);

  // Advance across midnight UK into 2027 without restarting the manager.
  currentTime = uk('2027-01-01T00:10');
  assert.equal(manager.getStatus().config.postingIntervalMinutes, 30);

  scheduled[0].fn();
  assert.equal(collectorCalls, 2);
  assert.equal(scheduled.length, 2);
  assert.equal(scheduled[1].ms, REDUCED_POSTING_INTERVAL_MS);

  await manager.close();
  assert.deepEqual(cancelled, [scheduled[1].handle]);

  // Firing a stale handle after close() must neither reschedule nor post.
  scheduled[1].fn();
  assert.equal(scheduled.length, 2);
  assert.equal(collectorCalls, 2);
});

test('SocialMediaManager stays on 20-minute intervals in 2027 when using another writer model', async t => {
  let currentTime = uk('2026-12-31T23:50');
  let nextHandleId = 0;
  const scheduled = [];
  const cancelled = [];

  const manager = new SocialMediaManager(
    { dailyLimit: 10, postLimit: 300, testMode: false },
    makeState(),
    {
      aiModel: 'gemini-3.5-flash-lite',
      now: () => currentTime,
      scheduleTimer: (fn, ms) => {
        const handle = { id: ++nextHandleId };
        scheduled.push({ fn, ms, handle });
        return handle;
      },
      cancelTimer: handle => {
        cancelled.push(handle);
      },
    },
  );
  t.after(() => manager.close());

  manager.processEventCollector = async () => {};
  manager.startPeriodicPosting();
  assert.equal(scheduled[0].ms, BASE_POSTING_INTERVAL_MS);

  currentTime = uk('2027-01-01T00:10');
  assert.equal(manager.getStatus().config.postingIntervalMinutes, 20);

  scheduled[0].fn();
  assert.equal(scheduled.length, 2);
  assert.equal(scheduled[1].ms, BASE_POSTING_INTERVAL_MS);

  await manager.close();
  assert.deepEqual(cancelled, [scheduled[1].handle]);
});

test('SocialMediaManager keeps two-argument callers compatible', async t => {
  const manager = new SocialMediaManager(
    { dailyLimit: 10, postLimit: 300, testMode: false },
    makeState(),
  );
  t.after(() => manager.close());

  const expectedMinutes = Math.round(postingIntervalMs(DateTime.now(), 'gemini-3.6-flash') / 60000);
  assert.equal(manager.getStatus().config.postingIntervalMinutes, expectedMinutes);
});
