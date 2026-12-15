import { useCallback, useEffect, useState } from 'react';
import { ApiError, boardopsApi } from '../api/client';
import type { AuthPayload } from '../types/api';

export interface UseAuthState {
  auth: AuthPayload | null;
  loading: boolean;
  error: string | null;
  refreshAuth: () => Promise<AuthPayload | null>;
  loginWithPassword: (username: string, password: string) => Promise<AuthPayload>;
  switchDemoAccount: (username: string) => Promise<AuthPayload>;
  logout: () => Promise<void>;
}

export function useAuth(): UseAuthState {
  const [auth, setAuth] = useState<AuthPayload | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const refreshAuth = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const payload = await boardopsApi.getMe();
      setAuth(payload);
      return payload;
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        setAuth(null);
        return null;
      }
      setError(err instanceof Error ? err.message : '认证状态加载失败');
      return null;
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void refreshAuth();
  }, [refreshAuth]);

  const loginWithPassword = useCallback(async (username: string, password: string) => {
    const payload = await boardopsApi.login(username, password);
    setAuth(payload);
    setError(null);
    return payload;
  }, []);

  const switchDemoAccount = useCallback(async (username: string) => {
    const payload = await boardopsApi.demoSwitch(username);
    setAuth(payload);
    setError(null);
    return payload;
  }, []);

  const logout = useCallback(async () => {
    try {
      await boardopsApi.logout();
    } finally {
      setAuth(null);
    }
  }, []);

  return {
    auth,
    loading,
    error,
    refreshAuth,
    loginWithPassword,
    switchDemoAccount,
    logout,
  };
}
