import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { DateTime } from 'luxon';
import { ApplicationState } from '../dist/services/application-state.js';
import { HolidaySchedule } from '../dist/services/holiday-schedule.js';
import { SocialMediaManager } from '../dist/services/social-media.js';

function resetState(state) {
  state.busEventCollector = [];
  state.postsTodayCount = 0;
  state.lastSummaryPostTimestamp = 0;
  state.aiCallsToday = 0;
  state.summariesPosted = 0;
  state.recentPosts = [];
}

function makeSampleEvent() {
  return {
    collectorEventId: 1,
    operatorRef: 'FBRI',
    vehicleRef: 'FBRI-37000',
    line: '75',
    direction: 'outbound',
    datedJourneyRef: 'j75',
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

function makeManager(state, published) {
  const manager = new SocialMediaManager({
    handle: 'test.example',
    appPassword: 'pw',
    testMode: false,
    dailyLimit: 10,
    postLimit: 300,
  }, state);
  manager.bluesky = {
    configured: true,
    ensureSession: async () => {},
    agent: {
      session: { did: 'did:plc:test' },
      post: async (record) => {
        published.push(record.text);
        return { uri: `at://did:plc:test/app.bsky.feed.post/${published.length}`, cid: `cid${published.length}` };
      },
    },
  };
  return manager;
}

test('pausing periodic posting drains queued events without publishing reserve filler, and resuming restores posting', async () => {
  const state = ApplicationState.getInstance();
  resetState(state);
  const published = [];
  const manager = makeManager(state, published);

  let storyLookups = 0;
  manager.setStoryProvider(() => {
    storyLookups += 1;
    return [];
  });

  state.addBusEvents([makeSampleEvent()]);
  assert.equal(state.busEventCollector.length, 1);

  manager.setPeriodicPostingPaused(true);
  await manager.processEventCollector();

  assert.equal(published.length, 0);
  assert.equal(storyLookups, 0);
  assert.equal(state.busEventCollector.length, 0);
  assert.equal(state.postsTodayCount, 0);

  manager.setPeriodicPostingPaused(false);
  await manager.processEventCollector();

  assert.equal(storyLookups, 1);
  assert.equal(published.length, 1);
  assert.equal(state.postsTodayCount, 1);
});

test('HolidaySchedule greeting via postUpdate still posts while periodic posting is paused', async (t) => {
  const state = ApplicationState.getInstance();
  resetState(state);
  const published = [];
  const manager = makeManager(state, published);
  manager.setStoryProvider(() => []);

  const tempDir = fs.mkdtempSync(path.join(os.tmpdir(), 'bbb-holiday-pause-'));
  t.after(() => fs.rmSync(tempDir, { recursive: true, force: true }));
  const statePath = path.join(tempDir, 'holiday-greeting.json');

  const schedule = new HolidaySchedule(statePath, {
    startMonitoring: () => manager.setPeriodicPostingPaused(false),
    stopMonitoring: () => manager.setPeriodicPostingPaused(true),
    post: (text) => manager.postUpdate(text),
  });

  await schedule.tick(DateTime.fromISO('2026-12-25T08:05:00', { zone: 'Europe/London' }));
  assert.equal(published.length, 1);
  assert.match(published[0], /Christmas/);

  await manager.processEventCollector();
  await manager.processEventCollector();
  assert.equal(published.length, 1, 'no reserve posts should go out while paused on Christmas Day');

  await schedule.tick(DateTime.fromISO('2026-12-27T00:05:00', { zone: 'Europe/London' }));
  await manager.processEventCollector();
  assert.equal(published.length, 2, 'periodic posting should resume once normal service restarts');
});
