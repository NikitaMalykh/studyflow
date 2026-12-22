import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createAuth } from '../auth/index.js';
import { createApp } from '../core/app.js';
import { loadConfig } from '../core/config.js';

test('dev session protects the UI and its modules', async t => {
  const app = createApp({ ...loadConfig({ AUTH_MODE: 'dev' }), port: 0 });
  const { port } = await app.listen();
  t.after(() => app.close());
  const get = (path, cookie = '') => fetch(`http://127.0.0.1:${port}${path}`, {
    redirect: 'manual', headers: { cookie },
  });
  assert.equal((await get('/healthz')).status, 200);
  assert.equal((await get('/')).status, 200);
  assert.equal((await get('/api/session')).status, 401);
  assert.notEqual((await get('/main')).status, 200);
  assert.notEqual((await get('/app/js/main.js')).status, 200);
  const login = await get('/login?user=student');
  assert.equal(login.status, 302);
  const cookie = login.headers.get('set-cookie').split(';')[0];
  for (const path of ['/main', '/app/js/main.js', '/api/session']) {
    assert.equal((await get(path, cookie)).status, 200, path);
  }
  assert.notEqual((await get('/app/server.js', cookie)).status, 200);
});

test('production rejects development settings', () => {
  assert.throws(() => loadConfig({ STUDYFLOW_ENV: 'production', AUTH_MODE: 'dev' }));
});

const external = {
  STUDYFLOW_ENV: 'production',
  INTERNAL_TOKEN: 'test-only-internal-token-123',
  PUBLIC_ORIGIN: 'https://studyflow.example.com',
  AUTH_MODE: 'external',
  AUTH_COOKIE_NAME: 'studyflow_session',
  AUTH_SESSION_URL: 'https://auth.example.com/session',
  AUTH_LOGIN_URL: 'https://auth.example.com/login',
  AUTH_LOGOUT_URL: 'https://auth.example.com/logout',
};

test('production requires explicit external auth settings', () => {
  for (const key of ['AUTH_MODE', 'AUTH_COOKIE_NAME', 'AUTH_SESSION_URL', 'AUTH_LOGIN_URL', 'AUTH_LOGOUT_URL']) {
    assert.throws(() => loadConfig({ ...external, [key]: '' }), /AUTH_/);
  }
  assert.throws(() => loadConfig({ ...external, AUTH_MODE: 'dev' }), /AUTH_MODE/);
  assert.throws(() => loadConfig({ ...external, AUTH_SESSION_URL: 'http://example.com' }), /https/);
});

test('external sessions forward only the configured cookie and require authorization', async () => {
  const request = cookie => ({ headers: { cookie } });
  const auth = createAuth(loadConfig(external), { fetchImpl: async (url, opts) => {
    assert.equal(url, external.AUTH_SESSION_URL);
    assert.equal(opts.redirect, 'manual');
    if (opts.headers.cookie === 'studyflow_session=denied') return new Response(null, { status: 403 });
    assert.equal(opts.headers.cookie, 'studyflow_session=test');
    return Response.json({ id: '42', email: 'user@example.com' });
  } });
  assert.equal(await auth.authenticate(request('studyflow_dev=admin')), null);
  assert.equal(await auth.authenticate(request('studyflow_session=denied')), null);
  assert.deepEqual(await auth.authenticate(request('other=private; studyflow_session=test')),
    { id: 'external:42', email: 'user@example.com' });
});
