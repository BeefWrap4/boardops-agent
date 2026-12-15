"""强类型全局配置模块（类似于 C 语言中的全局配置结构体 + 宏定义，自动从 .env 读取）。"""

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """应用配置类：启动时自动加载项目根目录下的 .env 文件并做类型校验。"""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",  # 忽略 .env 中未在下方声明的多余变量，避免报错
    )

    # 默认大模型路由：local(本地私有化) / minimax(MiniMax OpenAI兼容云端主力) / openai_compat(通用云端) / gemini
    default_llm_provider: Literal["local", "gemini", "minimax", "openai_compat"] = Field(
        default="local",
        description="默认模型后端：'local' (Ollama/vLLM)、'minimax'、'openai_compat' 或 'gemini'。",
    )

    # 本地私有化推理配置（走 OpenAI 兼容协议，Ollama 和 vLLM 均可无缝对接）
    local_llm_base_url: str = "http://127.0.0.1:11434/v1"
    local_llm_api_key: str = "ollama"
    local_llm_model: str = "qwen3:30b-a3b"
    local_fallback_model: str = "qwen3.5:9b"  # 主模型超时或异常时的自动降级备用模型
    local_vision_model: str = "qwen3.5:9b"  # 本地多模态视觉模型（Ollama/vLLM，如 qwen3.5:9b / qwen3-vl:8b / llava:latest）
    llm_timeout_sec: float = 90.0
    max_concurrent_llm_requests: int = 4  # 并发信号量背压保护上限
    ollama_base_url: str = "http://127.0.0.1:11434"  # Ollama 原生接口地址（用于 /api/embed 向量化）
    local_embed_model: str = "bge-m3"
    embed_provider: Literal["ollama", "openai_compat", "local_hf"] = "ollama"
    embed_base_url: str = ""
    embed_api_key: str = ""
    embed_model_name: str = ""
    embed_mrl_dim: int = 1024
    local_reranker_path: Path = Path("./.local_data/reranker/bge-reranker-v2-m3")
    reranker_backend: Literal["auto", "bge", "qwen3", "none"] = "auto"
    qwen3_reranker_path: Path = Path("./.local_data/reranker/Qwen3-Reranker-4B")

    # 云端主力 API（MiniMax OpenAI 兼容通道，自动读取环境变量 MINIMAX_API_KEY）
    minimax_api_key: str = ""
    minimax_base_url: str = "https://api.minimaxi.com/v1"
    minimax_model: str = "MiniMax-M4"
    minimax_fallback_model: str = "MiniMax-M2.5-highspeed"

    # 通用云端 OpenAI 兼容通道（可接 DeepSeek / 百炼 Qwen / SiliconFlow 等）
    cloud_llm_base_url: str = ""
    cloud_llm_api_key: str = ""
    cloud_llm_model: str = ""

    # 云端 Gemini API 配置（可选，结合 Google AI Ultra / AI Studio 开发者额度使用）
    gemini_api_key: str = ""
    gemini_model: str = "gemini-4-hydrogen"
    gemini_judge_model: str = "gemini-4-neon"
    gemini_decision_model: str = "gemini-decision-1"

    # 向量库与数据目录配置（优先连 Docker Qdrant；未启动 Docker 时自动降级为 D 盘本地模式）
    qdrant_url: str = "http://127.0.0.1:6333"
    qdrant_api_key: str = ""
    qdrant_local_path: Path = Path("./.local_data/qdrant_local")
    qdrant_collection: str = "hardware_datasheets_v1"
    qdrant_collection_v2: str = "hardware_datasheets_v2"
    bm25_index_path: Path = Path("./.local_data/bm25_v2.json")
    index_manifest_path: Path = Path("./.local_data/index_manifest.json")
    datasheets_dir: Path = Path("./data/datasheets")
    knowledge_docs_dir: Path = Path("./data/knowledge_docs")
    trace_db_path: Path = Path("./.local_data/boardops.db")
    database_url: str = "sqlite:///./.local_data/boardops.db"

    # 云端只读/托管演示模式（Google Cloud Run Serverless：无 Ollama/Qdrant 时无缝降级至预打包 2,680 块硬件 BM25+V2.1 软路由 + 预渲染图表 + IP 限流）
    demo_mode: bool = False
    demo_bm25_gzip_path: Path = Path("./data/demo_bm25_v2.json.gz")
    preset_images_dir: Path = Path("./data/preset_images")
    demo_rate_limit_per_hour: int = 40

    # ==================== Phase 2.5 / Phase 3 分布式云原生配置（默认关闭，单机零破坏兼容） ====================
    instance_id: str = "api-local"
    pg_dsn: str = ""
    pg_require_rls: bool = True
    redis_url: str = ""
    redis_socket_timeout_sec: float = 0.15
    qdrant_collection_v3: str = "hardware_datasheets_v3"
    use_qdrant_native_hybrid: bool = False
    qdrant_enable_int8_quantization: bool = False  # 12万+切片启用 Int8 标量量化压缩常驻内存
    qdrant_on_disk_vectors: bool = False
    rag_backend: Literal["qdrant", "elasticsearch"] = (
        "qdrant"  # 企业级检索后端切换：qdrant / elasticsearch
    )
    es_url: str = "http://127.0.0.1:9200"
    es_index_name: str = "boardops_kb_v2"
    es_username: str = ""
    es_password: str = ""
    es_api_key: str = ""
    es_use_ik_analyzer: bool = False
    es_timeout_sec: float = 15.0
    enable_cascading_multimodal_ingest: bool = False  # 开启三阶多模态 PDF 解析漏斗（Tier1/2/3）
    multimodal_crops_dir: Path = Path("./.local_data/multimodal_crops")
    embed_vector_dim: int = 1024
    mcp_tools_url: str = ""
    mcp_approval_secret: str = "boardops-v3-dev-hmac-secret"
    mcp_auth_token: str = ""  # 内部硬件 MCP 服务间鉴权 Bearer Token
    kafka_bootstrap_servers: str = ""
    otel_exporter_otlp_endpoint: str = ""
    otel_exporter_otlp_insecure: bool = False
    otel_service_name: str = "boardops-api"
    metrics_port: int = 0  # 内网独立 Prometheus 指标端口（如 9100/9103，0 表示关闭独立端口）
    public_metrics_enabled: bool = (
        False  # 生产多租户默认在公网端口关闭 /metrics，统一走内网 METRICS_PORT
    )
    upload_staging_dir: Path = Path("./.local_data/uploads")
    distributed_rate_limit_per_min: int = 120
    trusted_proxy_ips: str = "127.0.0.1,::1"
    trust_managed_proxy: bool = (
        False  # Cloud Run / 单跳托管 LB 场景启用，信任单跳 X-Forwarded-Proto 与末端客户端 IP
    )
    system_admin_tenant: str = (
        "default"  # 系统级运维操作（全局 RAG 重建、公网 /metrics 等）归属租户边界
    )
    observability_grafana_url: str = ""
    observability_jaeger_url: str = ""
    observability_prometheus_url: str = ""

    # ==================== v4.0 通用微内核 Harness + 企业级 IAM/RBAC + FinOps 加固配置 ====================
    auth_mode: Literal["required", "demo_impersonate"] = "required"
    allow_dev_defaults: bool = False  # 仅限本地开发或离线测试显式开启，生产严禁开启
    seed_default_users: bool = False  # 仅在显式开启或 demo_mode 下初始化演示种子用户
    bootstrap_admin_username: str = (
        ""  # 生产首启引导管理员用户名（配合 >=16 位 BOOTSTRAP_ADMIN_PASSWORD 使用）
    )
    bootstrap_admin_password: str = ""  # 生产首启引导管理员密码（建议来自 Secret Manager）
    jwt_secret: str = "boardops-v4-dev-jwt-secret-change-in-prod"
    jwt_expire_hours: int = 24
    secret_encryption_key: str = "boardops-v4-dev-envelope-key-32b"
    instance_secrets_path: Path | None = None
    auto_generate_instance_secrets: bool = True
    api_key_default_expire_days: int = 90
    allow_stdio_mcp: bool = False
    llm_fallback_chain: str = (
        ""  # 逗号分隔主备链，如 "gemini:gemini-4-hydrogen,local:boardops-qwen3-8b:v2-dpo"
    )
    allow_cloud_fallback_for_confidential: bool = False
    default_tenant_daily_tokens: int = 50_000_000
    default_user_daily_tokens: int = 10_000_000
    agent_max_steps: int = 16
    agent_max_tool_calls: int = 24
    agent_max_turn_tokens: int = 200_000
    workspace_sandbox_dir: Path = Path("./.local_data/workspaces")
    rd_codebase_dir: Path | None = None
    oidc_issuer_url: str = ""
    oidc_default_tenant_id: str = "default"
    oidc_allowed_tenants: str = ""
    siem_webhook_url: str = ""

    # ==================== v4.1 生产扩展槽位配置（真容器沙箱 / OIDC JWKS / 防风暴 SIEM+IM 告警 / 可信内网 MCP） ====================
    sandbox_backend: Literal["auto", "docker", "ast"] = "auto"
    sandbox_fallback_to_ast: bool = (
        False  # 生产默认 Fail-Closed：Docker 沙箱不可用时严禁静默降级至宿主机 AST 子进程
    )
    sandbox_docker_image: str = "python:3.12-slim"
    sandbox_docker_memory: str = "256m"
    sandbox_docker_cpus: str = "0.5"
    sandbox_docker_pids_limit: int = 64
    oidc_audience: str = ""
    oidc_jwks_uri: str = ""
    oidc_role_claim: str = "roles"
    oidc_group_role_map: str = (
        ""  # JSON 映射，如 '{"boardops-admins":"platform_admin","sre-oncall":"oncall_admin"}'
    )
    oidc_allow_insecure_discovery: bool = False
    siem_webhook_secret: str = ""
    siem_batch_size: int = 20
    siem_flush_interval_sec: float = 5.0
    alert_webhook_url: str = ""
    alert_webhook_format: Literal["generic_json", "feishu", "wecom", "slack"] = "generic_json"
    alert_min_severity: Literal["high", "critical"] = "high"
    alert_cooldown_sec: float = 300.0
    alert_burst_threshold: int = 5
    alert_max_per_min: int = 5
    mcp_allow_private_hosts: str = ""  # 逗号分隔可信内网 MCP 主机白名单（绝不放行云元数据地址）

    def resolve_default_model(self, provider: str) -> str:
        """统一按 provider 解析默认模型名（消除 API/Harness/Gateway 多处硬编码分叉）。"""
        if provider == "gemini":
            return self.gemini_model
        if provider == "minimax":
            return self.minimax_model
        if provider == "openai_compat":
            return self.cloud_llm_model.strip() or self.local_llm_model
        return self.local_llm_model

    def validate_production_security(self) -> None:
        """启动期安全红线校验（Fail-Closed）：拒绝在生产模式使用公开默认密钥或未受控的模拟模式。"""
        if self.allow_dev_defaults:
            return
        if self.auth_mode == "demo_impersonate" and not self.demo_mode:
            raise RuntimeError(
                "安全配置拦截：非 DEMO_MODE 下禁止开启 AUTH_MODE=demo_impersonate（本地开发需显式设置 ALLOW_DEV_DEFAULTS=true）。"
            )
        if self.oidc_issuer_url.strip() and not self.oidc_audience.strip():
            raise RuntimeError(
                "安全配置拦截：配置 OIDC_ISSUER_URL 时必须同时显式配置 OIDC_AUDIENCE 以防跨应用 Token 混用。"
            )
        if (
            self.oidc_issuer_url.strip()
            and not self.demo_mode
            and not self.oidc_allowed_tenants.strip()
        ):
            raise RuntimeError(
                "安全配置拦截：生产环境配置 OIDC_ISSUER_URL 时必须显式配置 OIDC_ALLOWED_TENANTS 租户白名单，禁止开放自动入驻。"
            )
        if self.oidc_allow_insecure_discovery:
            raise RuntimeError(
                "安全配置拦截：生产模式禁止开启 OIDC_ALLOW_INSECURE_DISCOVERY（本地开发需显式设置 ALLOW_DEV_DEFAULTS=true）。"
            )
        if (
            self.bootstrap_admin_password.strip()
            and len(self.bootstrap_admin_password.strip()) < 16
        ):
            raise RuntimeError("安全配置拦截：BOOTSTRAP_ADMIN_PASSWORD 必须至少 16 个字符。")
        from urllib.parse import urlparse

        from boardops.ops.instance_secrets import (
            DEV_PLACEHOLDER_SECRETS,
            is_weak_or_placeholder_secret,
        )

        dev_defaults = DEV_PLACEHOLDER_SECRETS

        for url_name, url_val in (
            ("LOCAL_LLM_BASE_URL", self.local_llm_base_url),
            ("OLLAMA_BASE_URL", self.ollama_base_url),
            ("MINIMAX_BASE_URL", self.minimax_base_url),
            ("CLOUD_LLM_BASE_URL", self.cloud_llm_base_url),
            ("EMBED_BASE_URL", self.embed_base_url),
            ("ES_URL", self.es_url),
            ("QDRANT_URL", self.qdrant_url),
        ):
            raw_u = (url_val or "").strip()
            if not raw_u:
                continue
            parsed_u = urlparse(raw_u)
            if parsed_u.scheme not in ("http", "https") or not parsed_u.hostname:
                raise RuntimeError(f"安全配置拦截：{url_name} 必须为合法 http/https URL。")
        if self.mcp_tools_url.strip() and len(self.mcp_auth_token.strip()) < 32:
            raise RuntimeError(
                "安全配置拦截：启用远程 MCP_TOOLS_URL 时必须配置至少 32 字符的 MCP_AUTH_TOKEN 进行服务间鉴权。"
            )
        try:
            import cryptography  # noqa: F401
        except ImportError as exc:
            raise RuntimeError(
                "安全配置拦截：生产环境必须安装 cryptography 库以启用标准 AES-256-GCM 凭据加密。"
            ) from exc
        if self.demo_mode:
            # DEMO_MODE 下严禁沿用公开仓库默认占位密钥，未显式配置时自动生成进程级随机高熵临时密钥
            import logging as _logging
            import secrets as _secrets

            generated: list[str] = []
            for attr in ("jwt_secret", "secret_encryption_key", "mcp_approval_secret"):
                clean = (getattr(self, attr) or "").strip()
                if len(clean) < 32 or clean in dev_defaults:
                    setattr(self, attr, _secrets.token_urlsafe(36))
                    generated.append(attr)
            if generated:
                _logging.getLogger(__name__).warning(
                    "DEMO_MODE generated ephemeral per-process secrets for %s; set explicit env vars for multi-replica deployments.",
                    ",".join(generated),
                )
            return
        for name, val in (
            ("JWT_SECRET", self.jwt_secret),
            ("SECRET_ENCRYPTION_KEY", self.secret_encryption_key),
            ("MCP_APPROVAL_SECRET", self.mcp_approval_secret),
        ):
            if is_weak_or_placeholder_secret(val):
                raise RuntimeError(
                    f"安全配置拦截：{name} 必须配置为至少 32 字符的随机高熵密钥，严禁使用仓库默认占位值（本地开发请设置 ALLOW_DEV_DEFAULTS=true）。"
                )


@lru_cache
def get_settings() -> Settings:
    """单例模式获取配置对象：lru_cache 确保整个进程生命周期内只解析一次 .env。"""
    return Settings()
