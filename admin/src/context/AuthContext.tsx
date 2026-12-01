/**
 * Admin dashboard authentication context — delegates to the shared auth-client module.
 */
import { createAuthProvider, useAuth } from '../../../shared/auth-client/useAuth';
import { apiFetch, authLock, tokenKey, userKey } from '../api/client';

const { AuthProvider } = createAuthProvider({
  client: 'admin',
  storageKeyToken: tokenKey,
  storageKeyUser: userKey,
  apiFetch,
  authLock,
});

export { AuthProvider, useAuth };
