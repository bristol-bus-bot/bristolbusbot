import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import Database from 'better-sqlite3';
import { DateTime } from 'luxon';

import { RareWorkingShadowReader } from '../dist/ingest/rare-working-shadow-reader.js';
import { DatabaseManager } from '../dist/services/database-manager.js';


test('rare-working shadow handoff records each materialised event once', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'bbb-rare-shadow-'));
  const snapshot = path.join(dir, 'integration.json');
  const stateDb = path.join(dir, 'state.db');
  fs.writeFileSync(snapshot, JSON.stringify({
    schema: 1,
    published_at: '2026-07-17T08:00:00+00:00',
    rare_workings: {
      mode: 'shadow',
      events: [{
        event_id: 'event-1', service_date: '20260716', operator: 'FBRI',
        vehicle_ref: 'FBRI-123', route: 'X1', profile_slug: 'fbri-deadbeef',
      }],
    },
  }));

  const reader = new RareWorkingShadowReader(snapshot, stateDb);
  assert.equal(reader.pollOnce(), 1);
  assert.equal(reader.pollOnce(), 0);
  reader.stop();

  const db = new Database(stateDb, { readonly: true });
  assert.equal(db.prepare('SELECT COUNT(*) AS n FROM rare_working_shadow_seen').get().n, 1);
  db.close();
  fs.rmSync(dir, { recursive: true, force: true });
});

function visitorEvent(eventId, vehicleRef, sharedRegularsPct = 0) {
  return {
    event_id: eventId,
    service_date: '20261027',
    operator: 'FBRI',
    vehicle_ref: vehicleRef,
    route: '37',
    evidence: {
      visitor: true,
      pair_days: 0,
      usual_route: '8',
      usual_route_days: 38,
      shared_regulars_pct: sharedRegularsPct,
    },
  };
}

test('publishVisitors skips stale seen rows without JSON-parsing them and bounds rare_working_posted lookback', async t => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'bbb-rare-window-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const now = DateTime.fromISO('2026-10-28T09:00', { zone: 'Europe/London' });
  const db = new Database(path.join(dir, 'state.db'));
  const sent = [];
  const reader = new RareWorkingShadowReader(
    path.join(dir, 'missing.json'),
    db,
    60_000,
    async text => { sent.push(text); return true; },
  );
  try {
    const insertSeen = db.prepare(
      'INSERT INTO rare_working_shadow_seen (event_id, observed_at, payload_json) VALUES (?, ?, ?)');
    insertSeen.run('stale-malformed', now.minus({ days: 10 }).toUTC().toISO(), 'STALE_NOT_JSON');
    insertSeen.run('already-1', now.minus({ days: 1 }).toUTC().toISO(), JSON.stringify(visitorEvent('already-1', 'FBRI-101', 0)));
    insertSeen.run('recent-1', now.minus({ hours: 1 }).toUTC().toISO(), JSON.stringify(visitorEvent('recent-1', 'FBRI-102', 0)));
    insertSeen.run('stale-posted-id', now.minus({ hours: 2 }).toUTC().toISO(), JSON.stringify(visitorEvent('stale-posted-id', 'FBRI-103', 1)));

    const insertPosted = db.prepare(
      'INSERT INTO rare_working_posted (event_id, posted_at) VALUES (?, ?)');
    insertPosted.run('already-1', now.minus({ days: 2 }).toUTC().toISO());
    // Older than the 10-day posted lookback window: excluded from the posted query.
    insertPosted.run('stale-posted-id', now.minus({ days: 20 }).toUTC().toISO());

    const origParse = JSON.parse;
    const parsedPayloads = [];
    JSON.parse = (text, ...rest) => {
      parsedPayloads.push(text);
      return origParse(text, ...rest);
    };
    let posted;
    try {
      posted = await reader.publishVisitors(now);
    } finally {
      JSON.parse = origParse;
    }

    assert.equal(parsedPayloads.includes('STALE_NOT_JSON'), false);
    assert.equal(posted, 2);
    assert.equal(sent.length, 2);
    assert.ok(sent.some(text => text.includes('bus 102')));
    assert.ok(sent.some(text => text.includes('bus 103')));
    assert.equal(sent.some(text => text.includes('bus 101')), false);
  } finally {
    reader.stop();
    db.close();
  }
});

test('DatabaseManager.cleanupOldData prunes rare_working tables older than 30 days and skips missing tables', async t => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'bbb-rare-cleanup-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const timetablePath = path.join(dir, 'timetable.db');
  const tt = new Database(timetablePath);
  tt.exec('CREATE TABLE stops(stop_id TEXT, stop_code TEXT, stop_name TEXT)');
  tt.close();

  const appDataPath = path.join(dir, 'app_data.db');
  const manager = new DatabaseManager({ timetablePath, appDataPath, maxConnections: 1 });
  await manager.initialize();
  try {
    // Missing optional rare_working tables in a bare app_data.db do not cause errors.
    await manager.cleanupOldData();
    const db = manager.getAppDataDb();
    assert.equal(
      db.prepare("SELECT COUNT(*) AS n FROM sqlite_master WHERE type='table' AND name='rare_working_shadow_seen'").get().n,
      0,
    );

    const reader = new RareWorkingShadowReader(path.join(dir, 'missing.json'), db, 60_000);
    try {
      const oldUtc = DateTime.now().minus({ days: 35 }).toUTC().toISO();
      const freshUtc = DateTime.now().minus({ days: 5 }).toUTC().toISO();
      db.prepare('INSERT INTO rare_working_shadow_seen (event_id, observed_at, payload_json) VALUES (?, ?, ?)')
        .run('seen-old', oldUtc, '{}');
      db.prepare('INSERT INTO rare_working_shadow_seen (event_id, observed_at, payload_json) VALUES (?, ?, ?)')
        .run('seen-fresh', freshUtc, '{}');
      db.prepare('INSERT INTO rare_working_posted (event_id, posted_at) VALUES (?, ?)')
        .run('posted-old', oldUtc);
      db.prepare('INSERT INTO rare_working_posted (event_id, posted_at) VALUES (?, ?)')
        .run('posted-fresh', freshUtc);
      db.prepare('INSERT INTO engagement_analytics (post_content, timestamp) VALUES (?, ?)')
        .run('old', oldUtc);
      db.prepare('INSERT INTO engagement_analytics (post_content, timestamp) VALUES (?, ?)')
        .run('fresh', freshUtc);

      await manager.cleanupOldData();

      assert.deepEqual(
        db.prepare('SELECT event_id FROM rare_working_shadow_seen ORDER BY event_id').all().map(r => r.event_id),
        ['seen-fresh'],
      );
      assert.deepEqual(
        db.prepare('SELECT event_id FROM rare_working_posted ORDER BY event_id').all().map(r => r.event_id),
        ['posted-fresh'],
      );
      assert.deepEqual(
        db.prepare('SELECT post_content FROM engagement_analytics ORDER BY post_content').all().map(r => r.post_content),
        ['fresh'],
      );
    } finally {
      reader.stop();
    }
  } finally {
    await manager.close();
  }
});
