import assert from 'node:assert/strict';
import { randomBytes } from 'node:crypto';
import { chmodSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { delimiter, join } from 'node:path';
import test from 'node:test';

import express from 'express';

import { APIRoutes } from '../dist/api/routes.js';

// The fake journalctl is a POSIX script, which Windows cannot run from PATH.
// /api/logs only runs on the Pi, and CI runs this test on Linux.
test('GET /api/logs splits multi-line journalctl output into separate entries', {
  skip: process.platform === 'win32' ? 'needs a POSIX shell for the fake journalctl' : false,
}, async (t) => {
  const binDir = mkdtempSync(join(tmpdir(), 'bbb-fake-journalctl-'));
  const fakeJournalctl = join(binDir, 'journalctl');
  writeFileSync(
    fakeJournalctl,
    '#!/usr/bin/env node\nprocess.stdout.write(process.env.FAKE_JOURNALCTL_STDOUT ?? "");\n',
  );
  chmodSync(fakeJournalctl, 0o755);

  const previousPath = process.env.PATH;
  const previousToken = process.env.API_AUTH_TOKEN;
  const previousStdout = process.env.FAKE_JOURNALCTL_STDOUT;
  const token = randomBytes(16).toString('hex');

  process.env.PATH = `${binDir}${delimiter}${previousPath ?? ''}`;
  process.env.API_AUTH_TOKEN = token;
  process.env.FAKE_JOURNALCTL_STDOUT =
    '{"level":30,"msg":"a"}\n{"level":40,"msg":"b"}\nplain line\n';

  t.after(() => {
    if (previousPath === undefined) delete process.env.PATH;
    else process.env.PATH = previousPath;
    if (previousToken === undefined) delete process.env.API_AUTH_TOKEN;
    else process.env.API_AUTH_TOKEN = previousToken;
    if (previousStdout === undefined) delete process.env.FAKE_JOURNALCTL_STDOUT;
    else process.env.FAKE_JOURNALCTL_STDOUT = previousStdout;
    rmSync(binDir, { recursive: true, force: true });
  });

  const apiRoutes = new APIRoutes({}, {});
  const app = express();
  app.use(apiRoutes.getRouter());

  const server = app.listen(0, '127.0.0.1');
  await new Promise((resolve) => server.once('listening', resolve));
  t.after(() => new Promise((resolve, reject) => {
    server.close((error) => error ? reject(error) : resolve());
  }));

  const address = server.address();
  assert.ok(address && typeof address === 'object');

  const response = await fetch(`http://127.0.0.1:${address.port}/api/logs`, {
    headers: { authorization: `Bearer ${token}` },
  });
  assert.equal(response.status, 200);
  const body = await response.json();
  assert.equal(body.length, 3);
  assert.deepEqual(body[0], { level: 30, msg: 'a' });
  assert.deepEqual(body[1], { level: 40, msg: 'b' });
  assert.equal(body[2].type, 'raw');
  assert.equal(body[2].msg, 'plain line');
  assert.equal(body[2].level, 30);
});
