import assert from 'node:assert/strict';
import test from 'node:test';

import { ApplicationState } from '../dist/services/application-state.js';
import { SocialMediaManager } from '../dist/services/social-media.js';

function makeEvent(id, timestamp = new Date().toISOString()) {
  return {
    collectorEventId: id,
    operatorRef: 'FBRI',
    vehicleRef: `FBRI-${id}`,
    line: '75',
    direction: 'outbound',
    datedJourneyRef: `journey-${id}`,
    originAimedDepartureTimeStr: new Date(Date.now() - 1800_000).toISOString(),
    timestamp,
    lastStopCode: '0100BRP90001',
    lastStopName: 'Bedminster Parade',
    delayMinutes: 8,
    delaySeconds: 480,
    eventType: 'delay',
    significance: 8,
    lastStopTime: '',
  };
}

test('processEventCollector drains queued bus events even when daily limit is reached', async () => {
  const appState = new ApplicationState();
  appState.attachCounterStore(undefined);
  appState.postsTodayCount = 1;
  appState.addBusEvents([makeEvent(1), makeEvent(2)]);

  const manager = new SocialMediaManager(
    { dailyLimit: 1, postLimit: 300, testMode: true, handle: '', appPassword: '' },
    appState,
  );
  let postAttempts = 0;
  const originalPostUpdate = manager.postUpdate.bind(manager);
  manager.postUpdate = async (...args) => {
    postAttempts += 1;
    return originalPostUpdate(...args);
  };

  await manager.processEventCollector();

  assert.equal(postAttempts, 0);
  assert.equal(appState.postsTodayCount, 1);
  assert.equal(appState.busEventCollector.length, 0);
  assert.deepEqual(appState.getAndClearBusEvents(), []);
});

test('processEventCollector posts until daily limit then keeps clearing subsequent queued batches', async () => {
  const appState = new ApplicationState();
  appState.attachCounterStore(undefined);
  const manager = new SocialMediaManager(
    { dailyLimit: 1, postLimit: 300, testMode: true, handle: '', appPassword: '' },
    appState,
  );

  manager.setObservationValidator(() => true);
  appState.addBusEvents([makeEvent(10)]);
  await manager.processEventCollector();
  assert.equal(appState.postsTodayCount, 1);
  assert.equal(appState.busEventCollector.length, 0);

  appState.addBusEvents([makeEvent(11), makeEvent(12)]);
  await manager.processEventCollector();
  assert.equal(appState.postsTodayCount, 1);
  assert.equal(appState.busEventCollector.length, 0);
  assert.deepEqual(appState.getAndClearBusEvents(), []);
});
