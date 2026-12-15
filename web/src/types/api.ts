export type RoleName = 'guest' | 'viewer' | 'engineer' | 'oncall_admin' | 'platform_admin';

export type PermissionPreset = 'readonly_patrol' | 'guarded_standard' | 'lab_auto_review';

export type ProviderName = 'local' | 'gemini' | 'openai_compat' | 'minimax';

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
  project_id?: string;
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
  provider_id?: string;
  provider_name?: string;
  source?: 'dynamic' | 'static' | string;
  badge?: string;
  available?: boolean;
  context_window?: number;
  context_window_tokens?: number;
  supports_vision?: boolean;
}

export interface ModelsCatalogPayload {
  default_provider?: string;
  default_model?: string;
  dynamic_provider_count?: number;
  models: ModelDescriptor[];
}

export interface ProviderPreset {
  preset_id: string;
  label: string;
  provider_type: ProviderName;
  base_url: string;
  default_model: string;
  models: string[];
  is_cloud: boolean;
  requires_api_key: boolean;
}

export interface SetupStatusPayload {
  needs_setup: boolean;
  initialized: boolean;
  auth_mode: string;
  demo_mode: boolean;
  has_configured_provider: boolean;
  default_tenant_id: string;
  provider_presets: ProviderPreset[];
}

export interface ModelProviderWritePayload {
  name: string;
  provider_type: ProviderName;
  base_url?: string;
  api_key?: string;
  models?: string[];
  default_model?: string;
  is_default?: boolean;
  is_cloud?: boolean;
  enabled?: boolean;
}

export interface SetupInitializePayload {
  org_name: string;
  username: string;
  display_name: string;
  password: string;
  initial_provider?: ModelProviderWritePayload | null;
}

export interface ModelProviderRecord {
  provider_id: string;
  tenant_id: string;
  name: string;
  provider_type: ProviderName;
  base_url: string;
  has_api_key: boolean;
  api_key_masked: string;
  models: string[];
  default_model: string;
  is_default: boolean;
  is_cloud: boolean;
  enabled: boolean;
  last_test_status: string;
  last_test_latency_ms: number | null;
  last_test_error: string;
  last_tested_at: string;
  created_at: string;
  updated_at: string;
}

export interface ModelProvidersListPayload {
  providers: ModelProviderRecord[];
  presets: ProviderPreset[];
  effective_default_provider: string;
  effective_default_model: string;
  can_manage: boolean;
}

export interface ModelProviderTestResult {
  ok: boolean;
  provider_id: string;
  status_code: number;
  latency_ms: number;
  discovered_models: string[];
  error: string;
  provider: ModelProviderRecord | null;
}

export interface OpsTimeseriesBucket {
  bucket_start: string;
  label: string;
  requests: number;
  cache_hits: number;
  verified_pass: number;
  verified_fail: number;
  total_tokens: number;
  avg_latency_ms: number;
  p50_latency_ms: number;
  p95_latency_ms: number;
  approvals_created: number;
  approvals_pending: number;
  tool_calls: number;
  tool_errors: number;
}

export interface OpsModelBreakdown {
  provider: string;
  model: string;
  requests: number;
  total_tokens: number;
  avg_latency_ms: number;
  p95_latency_ms: number;
}

export interface OpsEndpointBreakdown {
  endpoint: string;
  requests: number;
  total_tokens: number;
  avg_latency_ms: number;
}

export interface OpsTimeseriesPayload {
  window_hours: number;
  bucket: 'hour' | 'day' | string;
  generated_at: string;
  summary: {
    total_requests: number;
    total_tokens: number;
    cache_hits: number;
    cache_hit_rate_pct: number;
    avg_latency_ms: number;
    p50_latency_ms: number;
    p95_latency_ms: number;
    verified_total: number;
    verifier_pass_rate_pct: number;
    tool_calls: number;
    tool_errors: number;
    pending_approvals: number;
    approvals_by_status: Record<string, number>;
    ingest_jobs_by_status: Record<string, number>;
  };
  series: OpsTimeseriesBucket[];
  by_model: OpsModelBreakdown[];
  by_endpoint: OpsEndpointBreakdown[];
}

export interface OpsOverviewPayload {
  instance_id: string;
  auth_mode: string;
  demo_mode: boolean;
  pg_enabled: boolean;
  pg_rls_enabled: boolean;
  redis_enabled: boolean;
  redis_ok: boolean;
  rag_backend: string;
  rag_collection: string;
  sandbox_backend: string;
  dynamic_provider_count?: number;
  stats: Record<string, unknown>;
}

export interface ApiKeyRecord {
  key_id: string;
  user_id: string;
  tenant_id: string;
  name: string;
  key_prefix: string;
  scopes: string[];
  expires_at: string;
  revoked_at: string;
  last_used_at: string;
  created_at: string;
  plaintext_key?: string;
}

export interface IamUserRecord {
  user_id: string;
  tenant_id: string;
  username: string;
  display_name: string;
  role: RoleName;
  dept: string;
  security_clearance: number;
  quota_daily_tokens: number | null;
  is_active: boolean;
  created_at: string;
  last_login_at: string;
}

export interface IamAuditRecord {
  audit_id: string;
  actor_user_id: string;
  tenant_id: string;
  action: string;
  target_id: string;
  detail: Record<string, unknown>;
  created_at: string;
}

export interface KbCollectionRecord {
  collection_id: string;
  tenant_id: string;
  slug: string;
  name: string;
  description: string;
  default_security_level: number;
  allowed_depts: string[];
  created_by: string;
  created_at: string;
  updated_at: string;
  document_count?: number;
  total_chunks?: number;
}

export interface KbCollectionsPayload {
  collections: KbCollectionRecord[];
  supported_extensions: string[];
  can_write: boolean;
}

export interface KbDocumentRecord {
  doc_id: string;
  tenant_id: string;
  collection_id: string;
  filename: string;
  logical_source_file: string;
  content_type: string;
  byte_size: number;
  sha256: string;
  security_level: number;
  allowed_depts: string[];
  status: string;
  chunk_count: number;
  index_mode: string;
  error_message: string;
  uploaded_by: string;
  created_at: string;
  updated_at: string;
}

export interface LogBundleRecord {
  bundle_id: string;
  tenant_id: string;
  owner_user_id: string;
  name: string;
  source_filename: string;
  file_count: number;
  total_bytes: number;
  last_health_status: string;
  last_summary: {
    stats?: Record<string, number>;
    files_inspected?: string[];
    affected_modules?: string[];
    tainted_external_log?: boolean;
  };
  created_at: string;
  updated_at: string;
}

export interface LogInspectionReport {
  ok: boolean;
  bundle_id: string;
  files_inspected: string[];
  health_status: string;
  stats: {
    total_lines: number;
    noise_folded_lines: number;
    noise_compression_pct: number;
    finding_count: number;
    active_alarm_count: number;
    blackbox_event_count: number;
  };
  affected_modules: string[];
  module_versions: Record<string, string>;
  first_anomaly_anchor: Record<string, unknown> | null;
  findings: Array<{
    category: string;
    severity: string;
    module: string;
    summary: string;
    evidence: string;
  }>;
  active_alarms: Array<Record<string, unknown>>;
  decoded_registers: Array<Record<string, unknown>>;
  injection_warnings: Array<{ file: string; line: number; excerpt: string }>;
  tainted_external_log: boolean;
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

export interface ProjectRecord {
  project_id: string;
  tenant_id: string;
  slug: string;
  name: string;
  description: string;
  repo_path: string;
  repo_git_url: string;
  kb_collection_ids: string[];
  default_plugins: string[];
  created_by: string;
  created_at: string;
  updated_at: string;
  register_count?: number;
  ticket_count?: number;
  connection_count?: number;
}

export interface ProjectsListPayload {
  projects: ProjectRecord[];
  can_write: boolean;
  can_manage_connections: boolean;
  default_ssh_whitelist: string[];
  default_http_paths: string[];
}

export interface ProjectRegisterDef {
  reg_def_id: string;
  tenant_id: string;
  project_id: string;
  schema_id: string;
  device_name: string;
  register_name: string;
  address: string;
  bit_width: number;
  read_only: boolean;
  source_format: string;
  source_filename: string;
  datasheet_ref: string;
  fields: Array<{
    name: string;
    msb: number;
    lsb: number;
    description: string;
    value_map: Record<string, string>;
    abnormal_values: number[];
  }>;
  created_at: string;
}

export interface ProjectTicketRecord {
  ticket_id: string;
  tenant_id: string;
  project_id: string;
  title: string;
  symptom: string;
  target_module: string;
  upstream_module: string;
  reported_version: string;
  log_bundle_id: string;
  severity: 'low' | 'medium' | 'high' | 'critical';
  status: 'open' | 'investigating' | 'resolved';
  source: string;
  created_at: string;
  updated_at: string;
}

export interface SouthboundConnectionRecord {
  connection_id: string;
  tenant_id: string;
  project_id: string;
  name: string;
  driver_type: 'ssh' | 'http_webhook' | 'simulated_lab';
  host: string;
  port: number;
  username: string;
  auth_kind: string;
  has_secret: boolean;
  secret_masked: string;
  readonly_whitelist: string[];
  max_sessions: number;
  timeout_sec: number;
  enabled: boolean;
  last_health_status: string;
  last_health_latency_ms: number | null;
  last_health_error: string;
  last_checked_at: string;
}

export interface SouthboundTestResult {
  ok: boolean;
  driver_type: string;
  target: string;
  latency_ms: number;
  message: string;
  error: string;
  connection: SouthboundConnectionRecord | null;
}
