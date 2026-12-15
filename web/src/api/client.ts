import type {
  AuthPayload,
  ChatSession,
  DifyKnowledgeBasesPayload,
  DifyRetrievalResponse,
  DifyWorkflowDslPayload,
  ModelProviderRecord,
  ModelProviderTestResult,
  ModelProviderWritePayload,
  ModelProvidersListPayload,
  ModelsCatalogPayload,
  OpsOverviewPayload,
  OpsTimeseriesPayload,
  PluginsCatalogPayload,
  SessionEventsPayload,
  SessionMessagesPayload,
  SetupInitializePayload,
  SetupStatusPayload,
} from '../types/api';

export class ApiError extends Error {
  readonly status: number;
  readonly errorCode?: number;

  constructor(message: string, status: number, errorCode?: number) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.errorCode = errorCode;
  }
}

export async function apiRequest<T>(
  path: string,
  init: RequestInit = {},
): Promise<T> {
  const headers = new Headers(init.headers);
  if (init.body && !headers.has('Content-Type')) {
    headers.set('Content-Type', 'application/json');
  }
  const resp = await fetch(path, {
    credentials: 'same-origin',
    ...init,
    headers,
  });

  if (!resp.ok) {
    let message = `请求失败 (${resp.status})`;
    let errorCode: number | undefined;
    try {
      const payload = (await resp.json()) as {
        detail?: string;
        error_msg?: string;
        error_code?: number;
      };
      message = payload.detail || payload.error_msg || message;
      errorCode = payload.error_code;
    } catch {
      // ignore non-json error body
    }
    throw new ApiError(message, resp.status, errorCode);
  }
  return (await resp.json()) as T;
}

export const boardopsApi = {
  getSetupStatus: () => apiRequest<SetupStatusPayload>('/setup/status'),

  initializeSetup: (payload: SetupInitializePayload) =>
    apiRequest<AuthPayload & { initialized: boolean; provider?: ModelProviderRecord | null }>(
      '/setup/initialize',
      {
        method: 'POST',
        body: JSON.stringify(payload),
      },
    ),

  getMe: () => apiRequest<AuthPayload>('/auth/me'),

  login: (username: string, password: string) =>
    apiRequest<AuthPayload>('/auth/login', {
      method: 'POST',
      body: JSON.stringify({ username, password }),
    }),

  demoSwitch: (username: string) =>
    apiRequest<AuthPayload>('/auth/demo-switch', {
      method: 'POST',
      body: JSON.stringify({ username }),
    }),

  logout: () =>
    apiRequest<{ logged_out: boolean }>('/auth/logout', {
      method: 'POST',
    }),

  listSessions: (limit = 50) =>
    apiRequest<ChatSession[]>(`/chat/sessions?limit=${limit}`),

  createSession: (title = '新会话', enabledPlugins?: string[]) =>
    apiRequest<ChatSession>('/chat/sessions', {
      method: 'POST',
      body: JSON.stringify({
        title,
        enabled_plugins: enabledPlugins,
      }),
    }),

  patchSession: (sessionId: string, body: { title?: string; pinned?: boolean }) =>
    apiRequest<ChatSession>(`/chat/sessions/${encodeURIComponent(sessionId)}`, {
      method: 'PATCH',
      body: JSON.stringify(body),
    }),

  deleteSession: (sessionId: string) =>
    apiRequest<{ deleted: boolean; session_id: string }>(
      `/chat/sessions/${encodeURIComponent(sessionId)}`,
      { method: 'DELETE' },
    ),

  forkSession: (sessionId: string, upToMessageId?: number, title?: string) =>
    apiRequest<ChatSession>(`/chat/sessions/${encodeURIComponent(sessionId)}/fork`, {
      method: 'POST',
      body: JSON.stringify({
        title: title || undefined,
        up_to_message_id: upToMessageId,
      }),
    }),

  getSessionMessages: (sessionId: string) =>
    apiRequest<SessionMessagesPayload>(
      `/chat/sessions/${encodeURIComponent(sessionId)}/messages`,
    ),

  getSessionEvents: (sessionId: string, limit = 200) =>
    apiRequest<SessionEventsPayload>(
      `/chat/sessions/${encodeURIComponent(sessionId)}/events?limit=${limit}`,
    ),

  approveInChat: (
    sessionId: string,
    payload: { checkpoint_id?: string; thread_id?: string; approved: boolean; reason?: string },
  ) =>
    apiRequest<Record<string, unknown>>(
      `/chat/sessions/${encodeURIComponent(sessionId)}/approve`,
      {
        method: 'POST',
        body: JSON.stringify(payload),
      },
    ),

  cancelRun: (runId: string) =>
    apiRequest<{ cancelled: boolean; run_id: string }>(
      `/chat/runs/${encodeURIComponent(runId)}/cancel`,
      { method: 'POST' },
    ),

  getModels: () => apiRequest<ModelsCatalogPayload>('/models'),

  listModelProviders: () => apiRequest<ModelProvidersListPayload>('/settings/providers'),

  createModelProvider: (payload: ModelProviderWritePayload) =>
    apiRequest<ModelProviderRecord>('/settings/providers', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  updateModelProvider: (
    providerId: string,
    payload: Partial<ModelProviderWritePayload> & { clear_api_key?: boolean },
  ) =>
    apiRequest<ModelProviderRecord>(`/settings/providers/${encodeURIComponent(providerId)}`, {
      method: 'PATCH',
      body: JSON.stringify(payload),
    }),

  deleteModelProvider: (providerId: string) =>
    apiRequest<{ deleted: boolean; provider_id: string }>(
      `/settings/providers/${encodeURIComponent(providerId)}`,
      { method: 'DELETE' },
    ),

  testModelProvider: (providerId: string) =>
    apiRequest<ModelProviderTestResult>(
      `/settings/providers/${encodeURIComponent(providerId)}/test`,
      { method: 'POST' },
    ),

  getOpsOverview: () => apiRequest<OpsOverviewPayload>('/ops/overview'),

  getOpsTimeseries: (windowHours = 24, bucket: 'hour' | 'day' = 'hour') =>
    apiRequest<OpsTimeseriesPayload>(
      `/ops/metrics/timeseries?window_hours=${windowHours}&bucket=${bucket}`,
    ),

  getPlugins: () => apiRequest<PluginsCatalogPayload>('/plugins'),

  savePluginSettings: (payload: {
    default_enabled_plugins?: string[];
    disabled_tools?: string[];
    expected_revision: number;
  }) =>
    apiRequest<{
      default_enabled_plugins: string[] | null;
      disabled_tools: string[];
      revision: number;
    }>('/plugins/settings', {
      method: 'PUT',
      body: JSON.stringify(payload),
    }),

  getDifyKnowledgeBases: () =>
    apiRequest<DifyKnowledgeBasesPayload>('/integrations/dify/knowledge-bases'),

  getDifyWorkflowDsl: () =>
    apiRequest<DifyWorkflowDslPayload>('/integrations/dify/workflow-dsl'),

  getDifyOpenApi: () =>
    apiRequest<Record<string, unknown>>('/integrations/dify/openapi.json'),

  testDifyRetrieval: (payload: {
    knowledge_id: string;
    query: string;
    top_k: number;
    score_threshold: number;
    doc_type?: string;
    api_key?: string;
  }) => {
    const headers: Record<string, string> = { 'Content-Type': 'application/json' };
    if (payload.api_key && payload.api_key.trim()) {
      headers.Authorization = `Bearer ${payload.api_key.trim()}`;
    }
    const body: Record<string, unknown> = {
      knowledge_id: payload.knowledge_id,
      query: payload.query,
      retrieval_setting: {
        top_k: payload.top_k,
        score_threshold: payload.score_threshold,
      },
    };
    if (payload.doc_type && payload.doc_type.trim()) {
      body.metadata_condition = {
        logical_operator: 'and',
        conditions: [
          {
            name: 'doc_type',
            comparison_operator: 'is',
            value: payload.doc_type.trim(),
          },
        ],
      };
    }
    return apiRequest<DifyRetrievalResponse>('/integrations/dify/retrieval', {
      method: 'POST',
      headers,
      body: JSON.stringify(body),
    });
  },
};
