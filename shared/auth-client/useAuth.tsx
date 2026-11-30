/**
 * Shared authentication context and hook.
 *
 * Both the PWA and admin dashboard import from here to avoid duplicating
 * JWT parsing, token refresh, and localStorage caching logic.
 *
 * Usage:
 *   import { createAuthProvider, useAuth } from '../../shared/auth-client/useAuth';
 *   const { AuthProvider } = createAuthProvider({ storageKeyToken: '...', storageKeyUser: '...' });
 */
import { createContext, useContext, useState, useEffect, useCallback, type ReactNode } from 'react';
import { sameSession, tokenPayload, withAuthLock } from './apiClient';

// ---------------------------------------------------------------------------
// Types
// ---------------------------------------------------------------------------

interface User {
  id: string;
  member_number: string;
  name: string;
  email: string;
  role: string;
  [key: string]: unknown;
}

interface AuthContextValue {
  user: User | null;
  role: string;
  loading: boolean;
  isAuthenticated: boolean;
  login: (email: string, password: string, extra?: Record<string, unknown>) => Promise<void>;
  logout: () => Promise<void>;
}

interface AuthConfig {
  /** localStorage key for the access token (e.g. 'access_token' or 'admin_access_token') */
  storageKeyToken: string;
  /** localStorage key for cached user data */
  storageKeyUser: string;
  /** apiFetch function from the app's api/client module */
  apiFetch: <T = unknown>(path: string, options?: RequestInit) => Promise<T>;
  client: 'admin' | 'member';
}

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

function getCachedUser(key: string): User | null {
  try {
    const raw = localStorage.getItem(key);
    return raw ? (JSON.parse(raw) as User) : null;
  } catch {
    return null;
  }
}

function cacheUser(key: string, u: User | null) {
  if (u) {
    localStorage.setItem(key, JSON.stringify(u));
  } else {
    localStorage.removeItem(key);
  }
}

// ---------------------------------------------------------------------------
// Factory
// ---------------------------------------------------------------------------

const AuthContext = createContext<AuthContextValue | null>(null);

export function createAuthProvider(config: AuthConfig) {
  const {
    storageKeyToken,
    storageKeyUser,
    apiFetch,
    client,
  } = config;

  function AuthProvider({ children }: { children: ReactNode }) {
    const [user, setUser] = useState<User | null>(() => getCachedUser(storageKeyUser));
    const [loading, setLoading] = useState(true);

    const fetchUser = useCallback(async () => {
      const token = localStorage.getItem(storageKeyToken);
      if (!token) {
        setUser(null);
        cacheUser(storageKeyUser, null);
        setLoading(false);
        return false;
      }
      try {
        const { sub } = tokenPayload(token);
        if (!sub) throw new Error('Invalid token structure');
        const data = await apiFetch<User>(`/members/${sub}`);
        if (!sameSession(token, localStorage.getItem(storageKeyToken))) return false;
        setUser(data);
        cacheUser(storageKeyUser, data);
        return true;
      } catch {
        const current = localStorage.getItem(storageKeyToken);
        if (!current || sameSession(token, current)) {
          setUser(null);
          cacheUser(storageKeyUser, null);
        }
        return false;
      } finally {
        setLoading(false);
      }
    }, []);

    useEffect(() => {
      void fetchUser();
      const onStorage = (event: StorageEvent) => {
        if (event.key !== storageKeyToken || sameSession(event.oldValue, event.newValue)) return;
        setUser(null);
        setLoading(true);
        void fetchUser();
      };
      window.addEventListener('storage', onStorage);
      return () => window.removeEventListener('storage', onStorage);
    }, [fetchUser]);

    const login = async (email: string, password: string, extra?: Record<string, unknown>) => {
      await withAuthLock(storageKeyToken, async () => {
        const res = await apiFetch<{ access_token: string }>(`/auth/login?client=${client}`, {
          method: 'POST',
          body: JSON.stringify({ email, password, ...extra }),
        });
        localStorage.setItem(storageKeyToken, res.access_token);
        cacheUser(storageKeyUser, null);
        setUser(null);
      });
      if (!await fetchUser()) throw new Error('Unable to verify your session');
    };

    const logout = async () => {
      const token = localStorage.getItem(storageKeyToken);
      await withAuthLock(storageKeyToken, async () => {
        if (!sameSession(token, localStorage.getItem(storageKeyToken))) return;
        await apiFetch(`/auth/logout?client=${client}`, { method: 'POST' });
        if (!sameSession(token, localStorage.getItem(storageKeyToken))) return;
        localStorage.removeItem(storageKeyToken);
        setUser(null);
        cacheUser(storageKeyUser, null);
      });
    };

    return (
      <AuthContext.Provider
        value={{
          user,
          role: user?.role ?? '',
          loading,
          isAuthenticated: !!user,
          login,
          logout,
        }}
      >
        {children}
      </AuthContext.Provider>
    );
  }

  return { AuthProvider };
}

export function useAuth(): AuthContextValue {
  const ctx = useContext(AuthContext);
  if (!ctx) throw new Error('useAuth must be used within AuthProvider');
  return ctx;
}
