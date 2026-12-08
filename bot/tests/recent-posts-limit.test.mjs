import assert from 'node:assert/strict';
import test from 'node:test';

process.env.ENABLE_FILE_LOGS = 'false';
process.env.LOG_LEVEL = 'error';

const { default: express } = await import('express');
const { APIRoutes, clampRecentPostsLimit } = await import('../dist/api/routes.js');

test('clampRecentPostsLimit bounds negative, missing, and oversized inputs', () => {
  assert.equal(clampRecentPostsLimit('-1'), 1);
  assert.equal(clampRecentPostsLimit('-999'), 1);
  assert.equal(clampRecentPostsLimit('0'), 5);
  assert.equal(clampRecentPostsLimit('abc'), 5);
  assert.equal(clampRecentPostsLimit(undefined), 5);
  assert.equal(clampRecentPostsLimit('100'), 20);
  assert.equal(clampRecentPostsLimit('12'), 12);
  assert.equal(clampRecentPostsLimit('20'), 20);
  assert.equal(clampRecentPostsLimit(['-1']), 5);
});

test('GET /api/recent-posts clamps query limit before calling getRecentPosts', async (t) => {
  const receivedLimits = [];
  const apiRoutes = new APIRoutes({}, {});
  apiRoutes.setDatabaseManager({
    async getRecentPosts(limit) {
      receivedLimits.push(limit);
      return [];
    },
  });

  const app = express();
  app.use(apiRoutes.getRouter());

  const server = app.listen(0, '127.0.0.1');
  await new Promise((resolve) => server.once('listening', resolve));
  t.after(() => new Promise((resolve, reject) => {
    server.close((error) => (error ? reject(error) : resolve()));
  }));

  const address = server.address();
  assert.ok(address && typeof address === 'object');
  const baseUrl = `http://127.0.0.1:${address.port}/api/recent-posts`;

  for (const query of [
    '?limit=-1',
    '?limit=-999',
    '?limit=0',
    '?limit=abc',
    '',
    '?limit=12',
    '?limit=20',
    '?limit=999',
  ]) {
    const response = await fetch(`${baseUrl}${query}`);
    assert.equal(response.status, 200);
    assert.deepEqual(await response.json(), { posts: [] });
  }

  assert.deepEqual(receivedLimits, [1, 1, 5, 5, 5, 12, 20, 20]);
  assert.ok(receivedLimits.every((limit) => limit >= 1 && limit <= 20));
});
