import assert from 'node:assert/strict';
import { test } from 'node:test';
import { createApiClient } from './apiClient.ts';

const tokenKey = 'test-access';
const userKey = 'test-user';
const token = (sid, nonce) => `header.${Buffer.from(JSON.stringify({ sid, sub: 'test', nonce })).toString('base64url')}.signature`;
const first = token('session-one', 1);
const second = token('session-one', 2);

function setup(t, fetch) {
  const values = new Map([[tokenKey, first], [userKey, 'cached-user']]);
  const storage = {
    getItem: (key) => values.get(key) ?? null,
    setItem: (key, value) => values.set(key, value),
    removeItem: (key) => values.delete(key),
  };
  t.mock.property(globalThis, 'fetch', fetch);
  Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: storage });
  Object.defineProperty(globalThis, 'window', { configurable: true, value: { location: { href: '' } } });
  t.after(() => {
    delete globalThis.localStorage;
    delete globalThis.window;
  });
  return { storage, ...createApiClient('https://test.invalid', 'admin', tokenKey, userKey, '/admin/login') };
}

test('concurrent unauthorized requests share rotation, including FormData and binary responses', async (t) => {
  let rotations = 0;
  const form = new FormData();
  form.append('file', new Blob(['example']), 'example.csv');
  const { apiRequest, apiFetch, storage } = setup(t, async (url, options) => {
    if (url.endsWith('/auth/refresh?client=admin')) {
      rotations++;
      return Response.json({ access_token: second });
    }
    if (url.endsWith('/import')) {
      assert.equal(options.body, form);
      assert.equal(options.headers.has('Content-Type'), false);
    }
    if (options.headers.get('Authorization') === `Bearer ${first}`) return new Response(null, { status: 401 });
    assert.equal(options.headers.get('Authorization'), `Bearer ${second}`);
    return url.endsWith('/download') ? new Response('binary-data') : new Response(null, { status: 204 });
  });
  const [file, result] = await Promise.all([
    apiRequest('/download'), apiFetch('/import', { method: 'POST', body: form }),
  ]);
  assert.equal(await file.text(), 'binary-data');
  assert.equal(result, undefined);
  assert.equal(rotations, 1);
  assert.equal(storage.getItem(tokenKey), second);
});

test('invalid credentials do not refresh a previous session', async (t) => {
  let requests = 0;
  const { apiFetch, storage } = setup(t, async (url) => {
    requests++;
    assert.ok(url.endsWith('/auth/login?client=admin'));
    return Response.json({ detail: 'Invalid credentials' }, { status: 401 });
  });
  await assert.rejects(apiFetch('/auth/login?client=admin', { method: 'POST' }), /Invalid credentials/);
  assert.equal(requests, 1);
  assert.equal(storage.getItem(tokenKey), first);
});

test('temporary refresh outage preserves credentials and cache', async (t) => {
  const { apiFetch, storage } = setup(t, async (url) => url.includes('/auth/refresh')
    ? Response.json({ detail: 'Unavailable' }, { status: 503 })
    : new Response(null, { status: 401 }));
  await assert.rejects(apiFetch('/protected'), /Unavailable/);
  assert.equal(storage.getItem(tokenKey), first);
  assert.equal(storage.getItem(userKey), 'cached-user');
  assert.equal(window.location.href, '');
});

test('rejected refresh clears session and cache', async (t) => {
  const { apiFetch, storage } = setup(t, async () => Response.json({ detail: 'Session invalid' }, { status: 401 }));
  await assert.rejects(apiFetch('/protected'), /Session invalid/);
  assert.equal(storage.getItem(tokenKey), null);
  assert.equal(storage.getItem(userKey), null);
  assert.equal(window.location.href, '/admin/login');
});

test('a request from an old session never retries using a replacement account', async (t) => {
  const replacement = token('session-two', 1);
  let requests = 0;
  const { apiFetch, storage } = setup(t, async () => {
    requests++;
    localStorage.setItem(tokenKey, replacement);
    return new Response(null, { status: 401 });
  });
  await assert.rejects(apiFetch('/protected', { method: 'POST' }), /Session changed/);
  assert.equal(requests, 1);
  assert.equal(storage.getItem(tokenKey), replacement);
});
