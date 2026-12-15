export type RoleName = 'guest' | 'viewer' | 'engineer' | 'oncall_admin' | 'platform_admin';

export type PermissionPreset = 'readonly_patrol' | 'guarded_standard' | 'lab_auto_review';

export type ProviderName = 'local' | 'gemini' | 'openai' | 'minimax';

export interface Principal {
  user_id: string;
  tenant_id: string;
  username: string;
  display_name: string;
  role: RoleName;
  dept: string;
  security_clearance: number;
  auth_method: string;
  scopes: string[];
  quota_daily_tokens?: number | null;
}

export interface DemoAccountOption {
  username: string;
  label: string;
  role: RoleName;
}

export interface AuthPayload {
  auth_mode: 'required' | 'demo_impersonate' | string;
  oidc_configured?: boolean;
  principal: Principal;
  policy?: Record<string, unknown>;
  quota?: Record<string, unknown>;
  token?: string;
  demo_accounts?: DemoAccountOption[];
  quota_exceeded?: boolean;
}

export interface ChatSession {
  session_id: string;
  title: string;
  enabled_plugins: string[];
  model_provider: string;
  model_name: string;
  pinned?: boolean;
  pending_approval_count?: number;
  updated_at?: string;
  created_at?: string;
  tainted?: boolean;
}

export interface ToolStepItem {
  call_id?: string;
  plugin?: string;
  tool_name?: string;
  status?: string;
  risk_level?: string;
  duration_ms?: number;
  input_preview?: string;
  output_preview?: string;
  summary?: string;
}

export interface PendingCheckpoint {
  checkpoint_id: string;
  session_id: string;
  plugin: string;
  tool_name: string;
  arguments: Record<string, unknown>;
  risk_level: string;
  tainted?: boolean;
  status?: string;
  created_at?: string;
}

export interface ChatMessageRecord {
  id?: number;
  role: 'user' | 'assistant' | 'system';
  content: string;
  created_at?: string;
  meta?: {
    model?: string;
    provider?: string;
    steps?: ToolStepItem[];
    loaded_skills?: string[];
    timing?: { model_ms?: number; tool_ms?: number };
    artifacts?: Array<{ path: string; bytes?: number }>;
    context_telemetry?: ContextTelemetry;
    [key: string]: unknown;
  };
}

export interface ContextTelemetry {
  context_window?: number;
  estimated_tokens?: number;
  utilization_pct?: number;
  loaded_skills?: string[];
  kv_cache?: {
    prefix_hash?: string;
    prompt_tokens?: number;
    cached_tokens?: number;
    hit_ratio?: number;
  };
}

export interface SessionMessagesPayload {
  session: ChatSession;
  messages: ChatMessageRecord[];
  context_telemetry: ContextTelemetry;
  pending_checkpoints: PendingCheckpoint[];
}

export interface SessionEventRecord {
  id?: number;
  event_id?: string;
  session_id: string;
  event_type: string;
  turn_index?: number;
  payload?: Record<string, unknown>;
  created_at?: string;
}

export interface SessionEventsPayload {
  session_id: string;
  count: number;
  events: SessionEventRecord[];
}

export interface ModelDescriptor {
  id?: string;
  model?: string;
  label?: string;
  provider: ProviderName;
  available?: boolean;
  context_window?: number;
  supports_vision?: boolean;
}

export interface ModelsCatalogPayload {
  default_provider?: string;
  default_model?: string;
  models: ModelDescriptor[];
}

export interface PluginToolDescriptor {
  full_name: string;
  short_name: string;
  description: string;
  risk_level: string;
  requires_approval: boolean;
  is_write: boolean;
  timeout_sec: number;
}

export interface PluginDescriptor {
  name: string;
  version: string;
  description: string;
  access_mode: string;
  permitted: boolean;
  tool_descriptors: PluginToolDescriptor[];
}

export interface PluginsCatalogPayload {
  plugins: PluginDescriptor[];
  default_enabled: string[];
  disabled_tools: string[];
  plugin_configs: Record<string, Record<string, unknown>>;
  settings_revision: number;
}

export interface DifyKnowledgeBaseInfo {
  knowledge_id: string;
  display_name: string;
  description: string;
  doc_types: string[];
  default_use_reranker: boolean;
}

export interface DifyKnowledgeBasesPayload {
  endpoint_path: string;
  caller: {
    username: string;
    role: RoleName;
    dept: string;
    tenant_id: string;
    security_clearance: number;
  };
  knowledge_bases: DifyKnowledgeBaseInfo[];
}

export interface DifyRetrievalRecord {
  content: string;
  score: number;
  title: string;
  metadata: Record<string, unknown>;
}

export interface DifyRetrievalResponse {
  records: DifyRetrievalRecord[];
}

export interface RoutingBoundaryItem {
  scenario: string;
  recommended_tier: string;
  reason: string;
  write_allowed: boolean;
  entry_endpoint: string;
}

export interface DifyWorkflowDslPayload {
  filename: string;
  format: string;
  mode: string;
  available: boolean;
  yaml: string;
  knowledge_bases: DifyKnowledgeBaseInfo[];
  routing_boundary: RoutingBoundaryItem[];
}
