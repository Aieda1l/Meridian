type Client = 'admin' | 'member';

export function authStorageKeys(client: Client) {
  return { tokenKey: `meridian_${client}_access_v2`, userKey: `meridian_${client}_user_v2` };
}

const nativeQueues = new Map<string, Promise<unknown>>();

/** Serialize credential-changing requests in this origin, including other tabs. */
export async function withAuthLock<T>(key: string, action: () => Promise<T>, singleNativeView = false): Promise<T> {
  if (navigator.locks) return navigator.locks.request(`meridian:${key}`, action);
  // The packaged member app has one WebView, with no other tabs sharing its
  // credentials. Its queue has no clock-based expiry while the app is suspended.
  if (singleNativeView) {
    const result = (nativeQueues.get(key) ?? Promise.resolve()).catch(() => {}).then(action);
    nativeQueues.set(key, result);
    try {
      return await result;
    } finally {
      if (nativeQueues.get(key) === result) nativeQueues.delete(key);
    }
  }
  throw new Error('Secure authentication coordination is unavailable. Update your browser or app to sign in or out.');
}

export function tokenPayload(token: string | null): { sub?: string; sid?: string } {
  if (!token) return {};
  try {
    const encoded = token.split('.')[1].replace(/-/g, '+').replace(/_/g, '/');
    const payload = JSON.parse(atob(encoded.padEnd(Math.ceil(encoded.length / 4) * 4, '=')));
    return payload && typeof payload === 'object' ? payload : {};
  } catch {
    return {};
  }
}

export function sameSession(first: string | null, second: string | null): boolean {
  if (!first || !second) return false;
  if (first === second) return true;
  const firstPayload = tokenPayload(first);
  const secondPayload = tokenPayload(second);
  return !!firstPayload.sid && firstPayload.sid === secondPayload.sid && firstPayload.sub === secondPayload.sub;
}

async function responseError(response: Response): Promise<Error> {
  const text = await response.text();
  try {
    const json = JSON.parse(text);
    return new Error(typeof json.detail === 'string' ? json.detail : typeof json.message === 'string' ? json.message : text.slice(0, 200));
  } catch {
    return new Error(text.slice(0, 200) || `HTTP ${response.status}`);
  }
}

export function createApiClient(base: string, client: Client, tokenKey: string, userKey: string, loginPath: string, singleNativeView = false) {
  const authLock = <T>(action: () => Promise<T>) => withAuthLock(tokenKey, action, singleNativeView);
  // This document belongs to the session it started with. Replacing the account
  // requires a fresh document so delayed callbacks cannot act as the new user.
  const documentToken = localStorage.getItem(tokenKey);

  function invalidate(token: string) {
    if (localStorage.getItem(tokenKey) !== token) return;
    localStorage.removeItem(tokenKey);
    localStorage.removeItem(userKey);
    window.location.href = loginPath;
  }

  async function refresh(staleToken: string): Promise<string> {
    return authLock(async () => {
      const current = localStorage.getItem(tokenKey);
      if (!current || !sameSession(staleToken, current)) throw new Error('Session changed');
      if (current !== staleToken) return current;

      const res = await fetch(`${base}/auth/refresh?client=${client}`, {
        method: 'POST', credentials: 'include',
        headers: { Authorization: `Bearer ${current}`, 'X-Meridian-Auth-Version': '2' },
      });
      if (res.status === 401 || res.status === 403 || res.status === 409) invalidate(current);
      if (!res.ok) throw await responseError(res);

      const { access_token } = await res.json();
      if (typeof access_token !== 'string' || !sameSession(current, access_token)) {
        throw new Error('Invalid refresh response');
      }
      if (localStorage.getItem(tokenKey) !== current) throw new Error('Session changed');
      localStorage.setItem(tokenKey, access_token);
      return access_token;
    });
  }

  async function apiRequest(path: string, options: RequestInit = {}): Promise<Response> {
    const login = /^\/auth\/login(\?|$)/.test(path);
    const authEndpoint = /^\/auth\/(login|logout|refresh)(\?|$)/.test(path);
    const token = login ? null : localStorage.getItem(tokenKey);
    if (!login && !sameSession(documentToken, token)) throw new Error('Session changed');
    function request(accessToken: string | null) {
      const headers = new Headers(options.headers);
      if (authEndpoint) headers.set('X-Meridian-Auth-Version', '2');
      if (!(options.body instanceof FormData) && !headers.has('Content-Type')) {
        headers.set('Content-Type', 'application/json');
      }
      if (accessToken) headers.set('Authorization', `Bearer ${accessToken}`);
      return fetch(`${base}${path}`, { ...options, headers, credentials: 'include' });
    }

    let res = await request(token);
    // The provider already holds the credential lock for logout. Never clear
    // a replacement token written while this request was pending.
    if (token && authEndpoint && !login && res.status === 409) invalidate(token);
    if (res.status === 401 && token && !authEndpoint) {
      const refreshed = await refresh(token);
      if (localStorage.getItem(tokenKey) !== refreshed) throw new Error('Session changed');
      res = await request(refreshed);
      if (res.status === 401) {
        await authLock(async () => { invalidate(refreshed); });
      }
    }
    if (!res.ok) throw await responseError(res);
    if (token && !authEndpoint && !sameSession(token, localStorage.getItem(tokenKey))) {
      throw new Error('Session changed');
    }
    return res;
  }

  async function apiFetch<T = unknown>(path: string, options: RequestInit = {}): Promise<T> {
    const res = await apiRequest(path, options);
    if (res.status === 204) return undefined as T;
    return res.json() as Promise<T>;
  }

  return { apiFetch, apiRequest, authLock };
}
