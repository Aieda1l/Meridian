type Client = 'admin' | 'member';

const pending = new Map<string, Promise<unknown>>();

/** Serialize credential-changing requests in this origin, including other tabs. */
export async function withAuthLock<T>(key: string, action: () => Promise<T>): Promise<T> {
  if (navigator.locks) return await navigator.locks.request(`meridian:${key}`, action);
  const previous = pending.get(key) ?? Promise.resolve();
  const result = previous.catch(() => {}).then(action);
  pending.set(key, result);
  const cleanup = () => { if (pending.get(key) === result) pending.delete(key); };
  void result.then(cleanup, cleanup);
  return result;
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
  const sid = tokenPayload(first).sid;
  return first === second || (!!sid && sid === tokenPayload(second).sid);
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

export function createApiClient(base: string, client: Client, tokenKey: string, userKey: string, loginPath: string) {
  function invalidate(token: string) {
    if (localStorage.getItem(tokenKey) !== token) return;
    localStorage.removeItem(tokenKey);
    localStorage.removeItem(userKey);
    window.location.href = loginPath;
  }

  async function refresh(staleToken: string): Promise<string> {
    return withAuthLock(tokenKey, async () => {
      const current = localStorage.getItem(tokenKey);
      if (!current || !sameSession(staleToken, current)) throw new Error('Session changed');
      if (current !== staleToken) return current;

      const res = await fetch(`${base}/auth/refresh?client=${client}`, {
        method: 'POST', credentials: 'include',
      });
      if (res.status === 401 || res.status === 403) invalidate(current);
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
    const token = localStorage.getItem(tokenKey);
    const authEndpoint = /^\/auth\/(login|logout|refresh)(\?|$)/.test(path);
    function request(accessToken: string | null) {
      const headers = new Headers(options.headers);
      if (!(options.body instanceof FormData) && !headers.has('Content-Type')) {
        headers.set('Content-Type', 'application/json');
      }
      if (accessToken) headers.set('Authorization', `Bearer ${accessToken}`);
      return fetch(`${base}${path}`, { ...options, headers, credentials: 'include' });
    }

    let res = await request(token);
    if (res.status === 401 && token && !authEndpoint) {
      const refreshed = await refresh(token);
      if (localStorage.getItem(tokenKey) !== refreshed) throw new Error('Session changed');
      res = await request(refreshed);
      if (res.status === 401) invalidate(refreshed);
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

  return { apiFetch, apiRequest };
}
