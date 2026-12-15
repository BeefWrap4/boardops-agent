"""BoardOps-Agent FastAPI 请求/响应 Pydantic 契约模型集合（从 api/main.py 抽离以解耦接口契约与路由编排）。"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from boardops.auth import RoleName
from boardops.llm.client import ProviderName
from boardops.simulator.board_sim import AlarmStormSummary
from boardops.tools.register_tools import RegisterParseResult


class RegisterParseRequest(BaseModel):
    """寄存器解码接口请求体（FastAPI 自动按此模型校验入参 JSON）。"""

    schema_id: str = Field(min_length=1, max_length=128)
    hex_value: str = Field(min_length=1, max_length=64)


class LLMPingRequest(BaseModel):
    """模型网关连通性测试请求体。"""

    prompt: str = Field(
        default="用一句话说明什么是锁相环（PLL）失锁。", min_length=1, max_length=4000
    )
    provider: ProviderName | None = None
    model: str | None = None


class ScenarioPreprocessResponse(BaseModel):
    """告警预处理接口返回体：包含降噪后的告警摘要 + 自动解码出的异常寄存器清单。"""

    scenario_id: str
    title: str
    storm_summary: AlarmStormSummary
    decoded_registers: list[RegisterParseResult]


class RagIngestRequest(BaseModel):
    """V1 手册入库参数。"""

    chunk_size: int = Field(default=800, ge=200, le=4000)
    chunk_overlap: int = Field(default=120, ge=0, le=1000)
    recreate: bool = True


class RagQueryRequest(BaseModel):
    """V1 手册问答请求体。"""

    question: str = Field(min_length=1, max_length=12000)
    top_k: int = Field(default=5, ge=1, le=20)
    provider: ProviderName | None = None
    model: str | None = None


class RagV2IngestRequest(BaseModel):
    """V2 结构化混合检索入库参数。"""

    max_chunk_chars: int = Field(default=1000, ge=200, le=4000)
    max_table_chars: int = Field(default=2400, ge=400, le=8000)
    recreate: bool = True


class RagV2QueryRequest(BaseModel):
    """V2/V3 混合检索 + 多源过滤 + ACL 隔离 + 精排问答请求体。"""

    question: str = Field(min_length=1, max_length=12000)
    top_k: int = Field(default=5, ge=1, le=20)
    use_reranker: bool = False
    use_cache: bool = True
    doc_types: list[str] | None = None
    subsystems: list[str] | None = None
    chip_models: list[str] | None = None
    provider: ProviderName | None = None
    model: str | None = None
    run_id: str | None = Field(default=None, max_length=64)


class AgentDiagnoseRequest(BaseModel):
    """LangGraph 单板告警诊断 Agent 请求体（支持 PG Checkpoint thread_id 与高危操作审批中断）。"""

    scenario_id: str = Field(min_length=1, max_length=128)
    session_id: str | None = Field(default=None, max_length=128)
    thread_id: str | None = Field(default=None, max_length=128)
    run_id: str | None = Field(default=None, max_length=64)
    require_approval: bool = False
    provider: ProviderName | None = None
    model: str | None = None
    max_retries: int = Field(default=1, ge=0, le=3)


class AgentApprovalResumeRequest(BaseModel):
    """人工审批恢复请求体（审批人强制取服务端 JWT Principal，忽略客户端伪造字段）。"""

    approved: bool
    approver: str = ""
    idempotency_key: str | None = Field(default=None, max_length=128)
    reason: str = Field(default="", max_length=1000)


class AgentFollowupRequest(BaseModel):
    """基于多轮会话记忆的故障追问请求体。"""

    session_id: str = Field(min_length=1, max_length=128)
    question: str = Field(min_length=1, max_length=12000)
    provider: ProviderName | None = None
    model: str | None = None


class AuthLoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)


class DemoSwitchRequest(BaseModel):
    username: str = Field(default="oncall_lead", min_length=1, max_length=64)


class ApiKeyCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    scopes: list[str] = ["chat", "rag", "tools:read"]


class IamUserCreateRequest(BaseModel):
    # 细粒度字符集与长度校验放在 AuthService.create_user_by_admin 中（确保先执行 RBAC 403 再校验业务字段）
    username: str = Field(min_length=1, max_length=64)
    display_name: str = Field(default="", max_length=128)
    password: str = Field(min_length=1, max_length=128)
    role: RoleName = "engineer"
    dept: str = Field(default="general", max_length=64)
    security_clearance: int = Field(default=1, ge=0, le=3)
    quota_daily_tokens: int | None = Field(default=None, ge=0, le=2_000_000_000)


class IamUserUpdateRequest(BaseModel):
    role: RoleName | None = None
    dept: str | None = Field(default=None, max_length=64)
    security_clearance: int | None = Field(default=None, ge=0, le=3)
    quota_daily_tokens: int | None = Field(default=None, ge=0, le=2_000_000_000)
    is_active: bool | None = None


class TenantQuotaUpdateRequest(BaseModel):
    quota_rpm: int = Field(default=120, ge=0, le=100_000)
    quota_daily_tokens: int = Field(default=500_000, ge=0, le=2_000_000_000)


class OidcExchangeRequest(BaseModel):
    id_token: str = Field(min_length=1, max_length=16384)


class RuntimeMCPConnectRequest(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    url: str = Field(min_length=1, max_length=2048)
    owner_scope: str = Field(default="user", max_length=16)  # "user" | "tenant"
    default_risk_level: str = Field(default="read", max_length=16)  # "read" | "write"
    auth_headers: dict[str, str] | None = None


class UserPluginSettingsUpdateRequest(BaseModel):
    default_enabled_plugins: list[str] | None = None
    disabled_tools: list[str] | None = None
    plugin_configs: dict[str, dict[str, Any]] | None = None
    expected_revision: int | None = Field(default=None, ge=0)


class ChatSessionCreateRequest(BaseModel):
    title: str = Field(default="新对话", max_length=128)
    enabled_plugins: list[str] | None = None
    model_provider: ProviderName = "local"
    model_name: str = Field(default="", max_length=128)
    project_id: str | None = Field(default=None, max_length=64)


class ChatStreamRequest(BaseModel):
    session_id: str | None = Field(default=None, max_length=128)
    project_id: str | None = Field(default=None, max_length=64)
    message: str = Field(min_length=1, max_length=12000)
    enabled_plugins: list[str] | None = None
    provider: ProviderName | None = None
    model: str | None = None
    use_cache: bool = True
    scenario_id: str | None = Field(default=None, max_length=128)
    image_base64: str | None = Field(default=None, max_length=14_500_000)
    image_mime: str = Field(default="image/png", max_length=64)
    preset_diagram_id: str | None = Field(default=None, max_length=128)
    permission_preset: Literal["readonly_patrol", "guarded_standard", "lab_auto_review"] = (
        "guarded_standard"
    )
    run_id: str | None = Field(default=None, max_length=64)


class InChatApprovalRequest(BaseModel):
    thread_id: str = Field(default="", max_length=128)
    checkpoint_id: str = Field(default="", max_length=128)
    approved: bool
    approver: str = ""
    reason: str = Field(default="", max_length=1000)
    idempotency_key: str | None = Field(default=None, max_length=128)


class MessageFeedbackRequest(BaseModel):
    session_id: str = Field(min_length=1, max_length=128)
    message_id: str = Field(min_length=1, max_length=128)
    rating: Literal[-1, 1]
    reason: str = Field(default="", max_length=1000)
    model_name: str = Field(default="", max_length=128)
    plugins: list[str] = []


class ChatSessionRenameRequest(BaseModel):
    title: str | None = Field(default=None, max_length=128)
    pinned: bool | None = None


class ChatSessionForkRequest(BaseModel):
    title: str | None = Field(default=None, max_length=128)
    up_to_message_id: int | None = Field(default=None, ge=1)


class GuardrailTestRequest(BaseModel):
    text: str = Field(min_length=1, max_length=20000)
    redact_for_cloud: bool = True


class MultimodalPresetRequest(BaseModel):
    preset_id: str = Field(min_length=1, max_length=128)
    question: str | None = Field(default=None, max_length=4000)
    provider: ProviderName | None = None
    model: str | None = None


class ModelProviderCreateRequest(BaseModel):
    """动态模型供应商创建请求体（API Key 服务端 AES-256-GCM 加密存储）。"""

    name: str = Field(min_length=1, max_length=128)
    provider_type: ProviderName = "openai_compat"
    base_url: str = Field(default="", max_length=1024)
    api_key: str = Field(default="", max_length=1024)
    models: list[str] = Field(default_factory=list, max_length=64)
    default_model: str = Field(default="", max_length=128)
    is_default: bool = False
    is_cloud: bool | None = None
    enabled: bool = True


class ModelProviderUpdateRequest(BaseModel):
    """动态模型供应商热更新请求体。"""

    name: str | None = Field(default=None, min_length=1, max_length=128)
    provider_type: ProviderName | None = None
    base_url: str | None = Field(default=None, max_length=1024)
    api_key: str | None = Field(default=None, max_length=1024)
    clear_api_key: bool = False
    models: list[str] | None = Field(default=None, max_length=64)
    default_model: str | None = Field(default=None, max_length=128)
    is_default: bool | None = None
    is_cloud: bool | None = None
    enabled: bool | None = None


class SetupInitializeRequest(BaseModel):
    """零配置首启向导请求体（仅在数据库无任何用户时开放，完成后永久锁定 404）。"""

    org_name: str = Field(default="BoardOps Engineering Org", min_length=1, max_length=128)
    username: str = Field(default="admin", min_length=3, max_length=64)
    display_name: str = Field(default="Platform Administrator", max_length=128)
    password: str = Field(min_length=12, max_length=128)
    initial_provider: ModelProviderCreateRequest | None = None


class PasswordChangeRequest(BaseModel):
    """用户自助修改密码请求体。"""

    current_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=12, max_length=128)


class KbCollectionCreateRequest(BaseModel):
    """自定义知识库集合创建请求体（自动映射为 Dify knowledge_id）。"""

    name: str = Field(min_length=1, max_length=128)
    slug: str | None = Field(default=None, max_length=64)
    description: str = Field(default="", max_length=500)
    default_security_level: int = Field(default=0, ge=0, le=2)
    allowed_depts: list[str] = Field(default_factory=lambda: ["public"], max_length=16)


class ProjectCreateRequest(BaseModel):
    """一等项目工作区创建请求体（隔离代码仓、知识库集合、SVD/YAML 寄存器、问题单与南向连接）。"""

    name: str = Field(min_length=1, max_length=80)
    slug: str | None = Field(default=None, max_length=64)
    description: str = Field(default="", max_length=500)
    repo_path: str = Field(default="", max_length=512)
    repo_git_url: str = Field(default="", max_length=512)
    kb_collection_ids: list[str] = Field(default_factory=list, max_length=32)
    default_plugins: list[str] = Field(default_factory=list, max_length=16)


class ProjectUpdateRequest(BaseModel):
    """项目工作区热更新请求体。"""

    name: str | None = Field(default=None, min_length=1, max_length=80)
    description: str | None = Field(default=None, max_length=500)
    repo_path: str | None = Field(default=None, max_length=512)
    repo_git_url: str | None = Field(default=None, max_length=512)
    kb_collection_ids: list[str] | None = Field(default=None, max_length=32)
    default_plugins: list[str] | None = Field(default=None, max_length=16)


class ProjectTicketCreateRequest(BaseModel):
    """项目级自定义问题单创建请求体。"""

    ticket_id: str | None = Field(default=None, max_length=48)
    title: str = Field(min_length=1, max_length=160)
    symptom: str = Field(default="", max_length=2000)
    target_module: str = Field(default="", max_length=80)
    upstream_module: str = Field(default="", max_length=80)
    reported_version: str = Field(default="", max_length=64)
    log_bundle_id: str = Field(default="", max_length=80)
    severity: Literal["low", "medium", "high", "critical"] = "medium"
    source: str = Field(default="manual", max_length=64)


class ProjectTicketUpdateRequest(BaseModel):
    """项目问题单状态/内容更新请求体。"""

    title: str | None = Field(default=None, min_length=1, max_length=160)
    symptom: str | None = Field(default=None, max_length=2000)
    status: Literal["open", "investigating", "resolved"] | None = None
    severity: Literal["low", "medium", "high", "critical"] | None = None
    log_bundle_id: str | None = Field(default=None, max_length=80)


class SouthboundConnectionCreateRequest(BaseModel):
    """真实南向设备连接（SSH / HTTP Webhook / 可选沙箱）创建请求体。"""

    project_id: str = Field(default="", max_length=64)
    name: str = Field(min_length=1, max_length=80)
    driver_type: Literal["ssh", "http_webhook", "simulated_lab"] = "ssh"
    host: str = Field(default="", max_length=255)
    port: int = Field(default=22, ge=1, le=65535)
    username: str = Field(default="", max_length=128)
    auth_kind: Literal["private_key", "bearer_token", "none"] = "private_key"
    secret: str = Field(default="", max_length=8192)
    readonly_whitelist: list[str] = Field(default_factory=list, max_length=64)
    max_sessions: int = Field(default=3, ge=1, le=20)
    timeout_sec: float = Field(default=15.0, ge=2.0, le=120.0)
