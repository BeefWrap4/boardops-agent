import { useCallback, useEffect, useState } from 'react';
import { ApiError, boardopsApi } from '../api/client';
import type { AuthPayload, SetupInitializePayload, SetupStatusPayload } from '../types/api';

export interface UseAuthState {
  auth: AuthPayload | null;
  setupStatus: SetupStatusPayload | null;
  needsSetup: boolean;
  loading: boolean;
  error: string | null;
  refreshAuth: () => Promise<AuthPayload | null>;
  completeSetup: (payload: SetupInitializePayload) => Promise<AuthPayload>;
  loginWithPassword: (username: string, password: string) => Promise<AuthPayload>;
  switchDemoAccount: (username: string) => Promise<AuthPayload>;
  logout: () => Promise<void>;
}

export function useAuth(): UseAuthState {
  const [auth, setAuth] = useState<AuthPayload | null>(null);
  const [setupStatus, setSetupStatus] = useState<SetupStatusPayload | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const refreshAuth = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [statusRes, meRes] = await Promise.allSettled([
        boardopsApi.getSetupStatus(),
        boardopsApi.getMe(),
      ]);
      if (statusRes.status === 'fulfilled') {
        setSetupStatus(statusRes.value);
      }
      if (meRes.status === 'fulfilled') {
        setAuth(meRes.value);
        return meRes.value;
      }
      if (meRes.reason instanceof ApiError && meRes.reason.status === 401) {
        setAuth(null);
        return null;
      }
      setError(meRes.reason instanceof Error ? meRes.reason.message : '认证状态加载失败');
      return null;
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void refreshAuth();
  }, [refreshAuth]);

  const completeSetup = useCallback(async (payload: SetupInitializePayload) => {
    const res = await boardopsApi.initializeSetup(payload);
    setAuth(res);
    setSetupStatus((prev) =>
      prev
        ? {
            ...prev,
            needs_setup: false,
            initialized: true,
            has_configured_provider: prev.has_configured_provider || Boolean(res.provider),
          }
        : {
            needs_setup: false,
            initialized: true,
            auth_mode: res.auth_mode,
            demo_mode: false,
            has_configured_provider: Boolean(res.provider),
            default_tenant_id: res.principal.tenant_id,
            provider_presets: [],
          },
    );
    setError(null);
    if (window.location.pathname === '/setup') {
      window.history.replaceState({}, '', '/studio');
    }
    return res;
  }, []);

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
    setupStatus,
    needsSetup: Boolean(setupStatus?.needs_setup),
    loading,
    error,
    refreshAuth,
    completeSetup,
    loginWithPassword,
    switchDemoAccount,
    logout,
  };
}
