import assert from 'node:assert/strict';
import { test } from 'node:test';
import { authStorageKeys, createApiClient, sameSession, withAuthLock } from './apiClient.ts';

const tokenKey = 'test-access';
const userKey = 'test-user';
const token = (sid, nonce, sub = 'test') => `header.${Buffer.from(JSON.stringify({ sid, sub, nonce })).toString('base64url')}.signature`;
const first = token('session-one', 1);
const second = token('session-one', 2);

// Node 22 does not provide the browser LockManager. Model its exclusive FIFO
// request contract here; real cross-document Web Locks are covered in Chromium.
const originalNavigator = Object.getOwnPropertyDescriptor(globalThis, 'navigator');
test.beforeEach(() => {
  const pending = new Map();
  const locks = {
    request(name, action) {
      const result = (pending.get(name) ?? Promise.resolve()).catch(() => {}).then(action);
      pending.set(name, result);
      return result;
    },
  };
  Object.defineProperty(globalThis, 'navigator', { configurable: true, value: { locks } });
});
test.afterEach(() => {
  if (originalNavigator) Object.defineProperty(globalThis, 'navigator', originalNavigator);
  else delete globalThis.navigator;
});

function setup(t, fetch, singleNativeView = false) {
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
  return { storage, ...createApiClient('https://test.invalid', 'admin', tokenKey, userKey, '/admin/login', singleNativeView) };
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

test('versioned storage keys isolate both clients from cached pre-upgrade bundles', () => {
  assert.deepEqual(authStorageKeys('admin'), { tokenKey: 'meridian_admin_access_v2', userKey: 'meridian_admin_user_v2' });
  assert.deepEqual(authStorageKeys('member'), { tokenKey: 'meridian_member_access_v2', userKey: 'meridian_member_user_v2' });
});

for (const endpoint of ['refresh', 'logout']) {
  test(`${endpoint} conflict clears only the initiating credentials`, async (t) => {
    const { apiFetch, authLock, storage } = setup(t, async (url, options) => {
      if (!url.includes('/auth/')) return new Response(null, { status: 401 });
      assert.equal(new Headers(options.headers).get('X-Meridian-Auth-Version'), '2');
      return Response.json({ detail: 'Session changed' }, { status: 409 });
    });
    const request = endpoint === 'logout'
      ? authLock(() => apiFetch('/auth/logout?client=admin', { method: 'POST' }))
      : apiFetch('/protected');
    await assert.rejects(request, /Session changed/);
    assert.equal(storage.getItem(tokenKey), null);
    assert.equal(storage.getItem(userKey), null);
    assert.equal(window.location.href, '/admin/login');
  });

  test(`${endpoint} conflict preserves a replacement token and cache`, async (t) => {
    const replacement = token('session-two', 1);
    const { apiFetch, authLock, storage } = setup(t, async (url) => {
      if (!url.includes('/auth/')) return new Response(null, { status: 401 });
      localStorage.setItem(tokenKey, replacement);
      localStorage.setItem(userKey, 'replacement-user');
      return Response.json({ detail: 'Session changed' }, { status: 409 });
    });
    const request = endpoint === 'logout'
      ? authLock(() => apiFetch('/auth/logout?client=admin', { method: 'POST' }))
      : apiFetch('/protected');
    await assert.rejects(request, /Session changed/);
    assert.equal(storage.getItem(tokenKey), replacement);
    assert.equal(storage.getItem(userKey), 'replacement-user');
    assert.equal(window.location.href, '');
  });
}

test('ordinary API conflicts preserve credentials', async (t) => {
  const { apiFetch, storage } = setup(t, async (_url, options) => {
    assert.equal(options.headers.has('X-Meridian-Auth-Version'), false);
    return Response.json({ detail: 'Duplicate' }, { status: 409 });
  });
  await assert.rejects(apiFetch('/protected'), /Duplicate/);
  assert.equal(storage.getItem(tokenKey), first);
  assert.equal(storage.getItem(userKey), 'cached-user');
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

test('a stale document never sends a mutation or logout with a replacement account', async (t) => {
  const replacement = token('session-two', 1);
  const { apiFetch, storage } = setup(t, async () => assert.fail('Stale document sent a request'));
  storage.setItem(tokenKey, replacement);
  await assert.rejects(apiFetch('/protected', { method: 'POST' }), /Session changed/);
  await assert.rejects(apiFetch('/auth/logout?client=admin', { method: 'POST' }), /Session changed/);
  assert.equal(storage.getItem(tokenKey), replacement);
});

test('a rotated access token for the same document remains usable', async (t) => {
  const { apiFetch, storage } = setup(t, async (_url, options) => {
    assert.equal(options.headers.get('Authorization'), `Bearer ${second}`);
    return Response.json({ ok: true });
  });
  storage.setItem(tokenKey, second);
  assert.deepEqual(await apiFetch('/protected'), { ok: true });
});

test('a reused session id with a different account is a different session', async (t) => {
  const replacement = token('session-one', 3, 'replacement-account');
  const { apiFetch, storage } = setup(t, async () => assert.fail('Stale document sent a request'));
  storage.setItem(tokenKey, replacement);
  await assert.rejects(apiFetch('/protected', { method: 'POST' }), /Session changed/);
  assert.equal(sameSession(first, replacement), false);
});

test('authentication uses the same Web Locks key across independently loaded clients', async () => {
  const [firstTab, secondTab] = await Promise.all([
    import('./apiClient.ts?tab=first'),
    import('./apiClient.ts?tab=second'),
  ]);
  let active = 0;
  let maximumActive = 0;
  const run = (tab) => tab.withAuthLock(tokenKey, async () => {
    active++;
    maximumActive = Math.max(maximumActive, active);
    await new Promise((resolve) => setTimeout(resolve, 30));
    active--;
  });
  await Promise.all([run(firstTab), run(secondTab)]);
  assert.equal(maximumActive, 1);
});

test('authentication changes fail closed without Web Locks', async (t) => {
  let requests = 0;
  const { apiFetch, storage } = setup(t, async (url) => {
    requests++;
    assert.ok(url.endsWith('/protected'));
    return new Response(null, { status: 401 });
  });
  Object.defineProperty(globalThis, 'navigator', { configurable: true, value: { locks: undefined } });
  for (const path of ['/auth/login?client=admin', '/auth/logout?client=admin']) {
    await assert.rejects(
      withAuthLock(tokenKey, () => apiFetch(path, { method: 'POST' })),
      /Secure authentication coordination is unavailable/,
    );
  }
  await assert.rejects(apiFetch('/protected'), /Secure authentication coordination is unavailable/);
  assert.equal(requests, 1);
  assert.equal(storage.getItem(tokenKey), first);
  assert.equal(storage.getItem(userKey), 'cached-user');
  assert.equal(window.location.href, '');
});

test('the single native WebView serializes refresh and other credential changes without Web Locks', async (t) => {
  Object.defineProperty(globalThis, 'navigator', { configurable: true, value: { locks: undefined } });
  let notifyRefresh, finishRefresh;
  const refreshStarted = new Promise(resolve => { notifyRefresh = resolve; });
  const refreshResponse = new Promise(resolve => { finishRefresh = resolve; });
  let rotations = 0;
  let otherChangeStarted = false;
  const { apiFetch, authLock, storage } = setup(t, async (url, options) => {
    if (url.includes('/auth/refresh')) {
      rotations++;
      notifyRefresh();
      return refreshResponse;
    }
    return options.headers.get('Authorization') === `Bearer ${second}`
      ? Response.json({ ok: true }) : new Response(null, { status: 401 });
  }, true);
  const requests = Promise.all([apiFetch('/protected'), apiFetch('/protected')]);
  await refreshStarted;
  const change = authLock(async () => { otherChangeStarted = true; });
  try {
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(otherChangeStarted, false);
  } finally {
    finishRefresh(Response.json({ access_token: second }));
    await Promise.all([requests, change]);
  }
  assert.equal(rotations, 1);
  assert.equal(storage.getItem(tokenKey), second);
  assert.equal(otherChangeStarted, true);
  await assert.rejects(authLock(async () => { throw new Error('Synthetic failure'); }), /Synthetic failure/);
  assert.equal(await authLock(async () => 'recovered'), 'recovered');
});

test('a retried 401 invalidates the rejected token when it is still current', async (t) => {
  const { apiFetch, storage } = setup(t, async (url) => url.includes('/auth/refresh')
    ? Response.json({ access_token: second })
    : Response.json({ detail: 'Session invalid' }, { status: 401 }));
  await assert.rejects(apiFetch('/protected'), /Session invalid/);
  assert.equal(storage.getItem(tokenKey), null);
  assert.equal(storage.getItem(userKey), null);
  assert.equal(window.location.href, '/admin/login');
});

test('a delayed retried 401 waits for replacement login before invalidating credentials', async (t) => {
  const replacement = token('session-two', 1);
  let notifyRetry, finishRetry, notifyLogin, finishLogin;
  const retryStarted = new Promise((resolve) => { notifyRetry = resolve; });
  const retryResponse = new Promise((resolve) => { finishRetry = resolve; });
  const loginStarted = new Promise((resolve) => { notifyLogin = resolve; });
  const loginResponse = new Promise((resolve) => { finishLogin = resolve; });
  const { apiFetch, storage } = setup(t, async (url, options) => {
    if (url.includes('/auth/refresh')) return Response.json({ access_token: second });
    if (url.includes('/auth/login')) {
      notifyLogin();
      return loginResponse;
    }
    if (options.headers.get('Authorization') === `Bearer ${second}`) {
      notifyRetry();
      return retryResponse;
    }
    return new Response(null, { status: 401 });
  });
  const rejected = assert.rejects(apiFetch('/protected'), /Session invalid/);
  await retryStarted;
  const login = withAuthLock(tokenKey, async () => {
    const startingToken = storage.getItem(tokenKey);
    const result = await apiFetch('/auth/login?client=admin', { method: 'POST' });
    assert.equal(storage.getItem(tokenKey), startingToken);
    storage.setItem(tokenKey, result.access_token);
    storage.removeItem(userKey);
  });
  try {
    await loginStarted;
    finishRetry(Response.json({ detail: 'Session invalid' }, { status: 401 }));
    await new Promise((resolve) => setImmediate(resolve));
    assert.equal(storage.getItem(tokenKey), second);
    assert.equal(window.location.href, '');
  } finally {
    finishLogin(Response.json({ access_token: replacement }));
    await Promise.all([login, rejected]);
  }
  assert.equal(storage.getItem(tokenKey), replacement);
  assert.equal(window.location.href, '');
});
