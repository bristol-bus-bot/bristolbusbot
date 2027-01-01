import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { mkdtempSync, readFileSync, rmSync, writeFileSync, existsSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, delimiter } from 'node:path';
import { fileURLToPath } from 'node:url';
import test from 'node:test';
import { ApplicationState } from '../dist/services/application-state.js';
import { SocialMediaManager } from '../dist/services/social-media.js';
import { AICommentary } from '../dist/services/ai-commentary.js';

function fixture(t) {
  const dir = mkdtempSync(join(tmpdir(), 'bot test '));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  return dir;
}

test('Windows commands override live settings on the final process and stop on build failure', t => {
  const dir = fixture(t);
  const { scripts } = JSON.parse(readFileSync(new URL('../package.json', import.meta.url)));
  const bin = fileURLToPath(new URL('../node_modules/.bin', import.meta.url));
  writeFileSync(join(dir, '.env'), 'TEST_MODE=false\nNODE_ENV=production\nPORT=9999\nBSKY_HANDLE=dummy.invalid\nBSKY_APP_PASSWORD=dummy\n');
  // Substitute only the build. The actual start scripts run a harmless probe.
  writeFileSync(join(dir, 'package.json'), JSON.stringify({ scripts: {
    ...scripts, prebuild: 'node -v', build: 'node build.cjs',
  }}));
  writeFileSync(join(dir, 'build.cjs'), `
    const fs = require('node:fs');
    if (process.env.FAIL_BUILD) process.exit(1);
    fs.mkdirSync('dist', { recursive: true });
    fs.copyFileSync('probe.cjs', 'dist/index.js');
  `);
  writeFileSync(join(dir, 'probe.cjs'), `
    const { TEST_MODE, NODE_ENV, PORT, BSKY_HANDLE } = process.env;
    require('node:fs').writeFileSync('result.json', JSON.stringify(
      [TEST_MODE, NODE_ENV, PORT, BSKY_HANDLE, ...process.argv.slice(2)]));
  `);
  const env = { ...process.env };
  for (const key of Object.keys(env)) {
    if (/^(path|test_mode|node_env|port|bsky_.*|fail_build)$/i.test(key)) delete env[key];
  }
  env.PATH = bin + delimiter + process.env.PATH;
  const result = join(dir, 'result.json');
  for (const command of ['windows-test', 'windows-summary']) {
    const run = overrides => spawnSync('npm', ['run', command], {
      cwd: dir, shell: true, encoding: 'utf8', env: { ...env, ...overrides },
    });
    for (const overrides of [{}, { TEST_MODE: 'false', NODE_ENV: 'production', PORT: '9999' }]) {
      const proc = run(overrides);
      assert.equal(proc.status, 0, proc.stdout + proc.stderr);
      assert.deepEqual(JSON.parse(readFileSync(result)), [
        'true', 'test', '3001', 'dummy.invalid', ...(command === 'windows-summary' ? ['--summary'] : []),
      ]);
      rmSync(result);
    }
    assert.notEqual(run({ FAIL_BUILD: '1' }).status, 0);
    assert.equal(existsSync(result), false);
  }
});

test('test mode uses local writer history and never contacts Bluesky', async t => {
  const sessionPath = join(fixture(t), 'session.json');
  writeFileSync(sessionPath, 'unchanged');
  const state = new ApplicationState();
  const manager = new SocialMediaManager({
    testMode: true, handle: 'dummy.invalid', appPassword: 'dummy', sessionPath,
    postLimit: 300, dailyLimit: 10,
  }, state);
  t.after(() => manager.close());
  const calls = [];
  manager.bluesky = {
    configured: true,
    ensureSession: async () => calls.push('session'),
    agent: new Proxy({}, { get: (_, key) => async () => calls.push(key) }),
  };
  await manager.initialize();
  manager.startPeriodicPosting();
  assert.ok(!manager.followerInterval);
  await manager.updateFollowerCounts();
  const writer = { socialMediaManager: manager, getPublicationLedger: () => ({ recentTexts: () => ['fixture'] }) };
  assert.deepEqual(await AICommentary.prototype.getRecentPostsForWriter.call(writer), ['fixture']);
  assert.equal((await manager.postUpdate('A simulated post', null)).bluesky, true);
  assert.equal(await manager.postSummary('A simulated summary'), true);
  assert.deepEqual(calls, []);
  assert.equal(readFileSync(sessionPath, 'utf8'), 'unchanged');
});
