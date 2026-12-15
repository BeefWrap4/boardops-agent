import type {
  ApiKeyRecord,
  AuthPayload,
  ChatSession,
  DifyKnowledgeBasesPayload,
  DifyRetrievalResponse,
  DifyWorkflowDslPayload,
  IamAuditRecord,
  IamUserRecord,
  KbCollectionRecord,
  KbCollectionsPayload,
  KbDocumentRecord,
  LogBundleRecord,
  LogInspectionReport,
  ModelProviderRecord,
  ModelProviderTestResult,
  ModelProviderWritePayload,
  ModelProvidersListPayload,
  ModelsCatalogPayload,
  OpsOverviewPayload,
  OpsTimeseriesPayload,
  PendingCheckpoint,
  PluginsCatalogPayload,
  ProjectRecord,
  ProjectRegisterDef,
  ProjectsListPayload,
  ProjectTicketRecord,
  RoleName,
  SessionEventsPayload,
  SessionMessagesPayload,
  SetupInitializePayload,
  SetupStatusPayload,
  SouthboundConnectionRecord,
  SouthboundTestResult,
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
  const isFormData = typeof FormData !== 'undefined' && init.body instanceof FormData;
  if (init.body && !isFormData && !headers.has('Content-Type')) {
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

  changePassword: (currentPassword: string, newPassword: string) =>
    apiRequest<AuthPayload & { changed: boolean }>('/auth/change-password', {
      method: 'POST',
      body: JSON.stringify({ current_password: currentPassword, new_password: newPassword }),
    }),

  listMyApiKeys: () => apiRequest<ApiKeyRecord[]>('/auth/api-keys'),

  createMyApiKey: (name: string, scopes: string[]) =>
    apiRequest<ApiKeyRecord>('/auth/api-keys', {
      method: 'POST',
      body: JSON.stringify({ name, scopes }),
    }),

  revokeMyApiKey: (keyId: string) =>
    apiRequest<{ revoked: boolean; key_id: string }>(
      `/auth/api-keys/${encodeURIComponent(keyId)}`,
      { method: 'DELETE' },
    ),

  listIamUsers: () => apiRequest<IamUserRecord[]>('/iam/users'),

  createIamUser: (payload: {
    username: string;
    display_name: string;
    password: string;
    role: RoleName;
    dept: string;
    security_clearance: number;
  }) =>
    apiRequest<IamUserRecord>('/iam/users', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  updateIamUser: (
    userId: string,
    payload: {
      role?: RoleName;
      dept?: string;
      security_clearance?: number;
      is_active?: boolean;
    },
  ) =>
    apiRequest<IamUserRecord>(`/iam/users/${encodeURIComponent(userId)}`, {
      method: 'PATCH',
      body: JSON.stringify(payload),
    }),

  listIamAuditLogs: (limit = 50) =>
    apiRequest<IamAuditRecord[]>(`/iam/audit-logs?limit=${limit}`),

  updateTenantQuota: (quotaRpm: number, quotaDailyTokens: number) =>
    apiRequest<Record<string, unknown>>('/iam/tenant/quota', {
      method: 'PATCH',
      body: JSON.stringify({ quota_rpm: quotaRpm, quota_daily_tokens: quotaDailyTokens }),
    }),

  listOpsToolCheckpoints: (limit = 40) =>
    apiRequest<PendingCheckpoint[]>(`/ops/tool-checkpoints?limit=${limit}`),

  listKbCollections: () => apiRequest<KbCollectionsPayload>('/knowledge/collections'),

  createKbCollection: (payload: {
    name: string;
    slug?: string;
    description?: string;
    default_security_level?: number;
    allowed_depts?: string[];
  }) =>
    apiRequest<KbCollectionRecord>('/knowledge/collections', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  deleteKbCollection: (collectionId: string) =>
    apiRequest<{ deleted: boolean; collection_id: string; removed_documents: number }>(
      `/knowledge/collections/${encodeURIComponent(collectionId)}`,
      { method: 'DELETE' },
    ),

  listKbDocuments: (collectionId?: string) =>
    apiRequest<KbDocumentRecord[]>(
      collectionId
        ? `/knowledge/documents?collection_id=${encodeURIComponent(collectionId)}`
        : '/knowledge/documents',
    ),

  uploadKbDocument: (payload: {
    file: File;
    collectionId?: string;
    securityLevel?: number;
    allowedDepts?: string;
  }) => {
    const form = new FormData();
    form.append('file', payload.file);
    if (payload.collectionId) {
      form.append('collection_id', payload.collectionId);
    }
    if (payload.securityLevel !== undefined) {
      form.append('security_level', String(payload.securityLevel));
    }
    if (payload.allowedDepts) {
      form.append('allowed_depts', payload.allowedDepts);
    }
    return apiRequest<{
      document: KbDocumentRecord;
      collection: KbCollectionRecord;
      indexing: Record<string, unknown>;
    }>('/knowledge/documents/upload', {
      method: 'POST',
      body: form,
    });
  },

  reindexKbDocument: (docId: string) =>
    apiRequest<{ document: KbDocumentRecord; indexing: Record<string, unknown> }>(
      `/knowledge/documents/${encodeURIComponent(docId)}/reindex`,
      { method: 'POST' },
    ),

  deleteKbDocument: (docId: string) =>
    apiRequest<{ deleted: boolean; doc_id: string; removed_chunks: number }>(
      `/knowledge/documents/${encodeURIComponent(docId)}`,
      { method: 'DELETE' },
    ),

  listLogBundles: () => apiRequest<{ bundles: LogBundleRecord[] }>('/workspace/logs'),

  uploadLogBundle: (file: File, name?: string) => {
    const form = new FormData();
    form.append('file', file);
    if (name && name.trim()) {
      form.append('name', name.trim());
    }
    return apiRequest<{ bundle: LogBundleRecord; report: LogInspectionReport }>(
      '/workspace/logs/upload',
      {
        method: 'POST',
        body: form,
      },
    );
  },

  inspectLogBundle: (bundleId: string) =>
    apiRequest<{ bundle: LogBundleRecord; report: LogInspectionReport }>(
      `/workspace/logs/${encodeURIComponent(bundleId)}/inspect`,
      { method: 'POST' },
    ),

  deleteLogBundle: (bundleId: string) =>
    apiRequest<{ deleted: boolean; bundle_id: string }>(
      `/workspace/logs/${encodeURIComponent(bundleId)}`,
      { method: 'DELETE' },
    ),

  listSessions: (limit = 50, projectId?: string) => {
    const qs = new URLSearchParams({ limit: String(limit) });
    if (projectId) {
      qs.set('project_id', projectId);
    }
    return apiRequest<ChatSession[]>(`/chat/sessions?${qs.toString()}`);
  },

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

  // ---- v7.0 Phase 3 项目工作区、SVD/YAML 寄存器、自定义问题单与南向连接 ----
  listProjects: () => apiRequest<ProjectsListPayload>('/workspace/projects'),

  createProject: (payload: {
    name: string;
    description?: string;
    repo_path?: string;
    repo_git_url?: string;
    kb_collection_ids?: string[];
  }) =>
    apiRequest<ProjectRecord>('/workspace/projects', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  updateProject: (
    projectId: string,
    payload: {
      name?: string;
      description?: string;
      repo_path?: string;
      repo_git_url?: string;
      kb_collection_ids?: string[];
    },
  ) =>
    apiRequest<ProjectRecord>(`/workspace/projects/${encodeURIComponent(projectId)}`, {
      method: 'PATCH',
      body: JSON.stringify(payload),
    }),

  deleteProject: (projectId: string) =>
    apiRequest<{ deleted: boolean; project_id: string }>(
      `/workspace/projects/${encodeURIComponent(projectId)}`,
      { method: 'DELETE' },
    ),

  listProjectRegisters: (projectId: string) =>
    apiRequest<{ project_id: string; registers: ProjectRegisterDef[] }>(
      `/workspace/projects/${encodeURIComponent(projectId)}/registers`,
    ),

  uploadProjectRegisterSpec: (projectId: string, file: File) => {
    const fd = new FormData();
    fd.append('file', file);
    return apiRequest<{
      project_id: string;
      imported_count: number;
      registers: ProjectRegisterDef[];
    }>(`/workspace/projects/${encodeURIComponent(projectId)}/registers/upload`, {
      method: 'POST',
      body: fd,
    });
  },

  deleteProjectRegister: (projectId: string, regDefId: string) =>
    apiRequest<{ deleted: boolean; reg_def_id: string }>(
      `/workspace/projects/${encodeURIComponent(projectId)}/registers/${encodeURIComponent(regDefId)}`,
      { method: 'DELETE' },
    ),

  listProjectTickets: (projectId: string) =>
    apiRequest<{ project_id: string; tickets: ProjectTicketRecord[] }>(
      `/workspace/projects/${encodeURIComponent(projectId)}/tickets`,
    ),

  createProjectTicket: (
    projectId: string,
    payload: {
      ticket_id?: string;
      title: string;
      symptom?: string;
      target_module?: string;
      reported_version?: string;
      severity?: 'low' | 'medium' | 'high' | 'critical';
    },
  ) =>
    apiRequest<ProjectTicketRecord>(
      `/workspace/projects/${encodeURIComponent(projectId)}/tickets`,
      {
        method: 'POST',
        body: JSON.stringify(payload),
      },
    ),

  updateProjectTicket: (
    projectId: string,
    ticketId: string,
    payload: {
      status?: 'open' | 'investigating' | 'resolved';
      severity?: 'low' | 'medium' | 'high' | 'critical';
    },
  ) =>
    apiRequest<ProjectTicketRecord>(
      `/workspace/projects/${encodeURIComponent(projectId)}/tickets/${encodeURIComponent(ticketId)}`,
      {
        method: 'PATCH',
        body: JSON.stringify(payload),
      },
    ),

  deleteProjectTicket: (projectId: string, ticketId: string) =>
    apiRequest<{ deleted: boolean; ticket_id: string }>(
      `/workspace/projects/${encodeURIComponent(projectId)}/tickets/${encodeURIComponent(ticketId)}`,
      { method: 'DELETE' },
    ),

  listSouthboundConnections: (projectId?: string) => {
    const qs = projectId ? `?project_id=${encodeURIComponent(projectId)}` : '';
    return apiRequest<{ connections: SouthboundConnectionRecord[]; can_manage: boolean }>(
      `/workspace/projects/connections${qs}`,
    );
  },

  createSouthboundConnection: (payload: {
    project_id: string;
    name: string;
    driver_type: 'ssh' | 'http_webhook' | 'simulated_lab';
    host: string;
    port: number;
    username: string;
    auth_kind: 'private_key' | 'bearer_token' | 'none';
    secret: string;
    readonly_whitelist?: string[];
    max_sessions?: number;
    timeout_sec?: number;
  }) =>
    apiRequest<SouthboundConnectionRecord>('/workspace/projects/connections', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  deleteSouthboundConnection: (connectionId: string) =>
    apiRequest<{ deleted: boolean; connection_id: string }>(
      `/workspace/projects/connections/${encodeURIComponent(connectionId)}`,
      { method: 'DELETE' },
    ),

  testSouthboundConnection: (connectionId: string) =>
    apiRequest<SouthboundTestResult>(
      `/workspace/projects/connections/${encodeURIComponent(connectionId)}/test`,
      { method: 'POST' },
    ),
};
