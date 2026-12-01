"""BoardOps-Agent FastAPI 后端服务入口（第 1 周基础调试接口，启动后访问 /docs 可视化测试）。"""

from __future__ import annotations

import json
import threading
import time
import uuid
from collections import defaultdict, deque
from pathlib import Path
from typing import Annotated, Any

from fastapi import FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel

from boardops.agent.graph import BoardDiagnosisAgent
from boardops.agent.state import DiagnosisReport
from boardops.auth import (
    ROLE_POLICIES,
    AuthService,
    Principal,
    RoleName,
    can_access_admin,
    can_connect_external_mcp,
    can_manage_iam,
    can_use_plugin,
    get_role_policy,
)
from boardops.config import get_settings
from boardops.harness.builtins import register_builtin_primitives
from boardops.harness.cancellation import CancellationRegistry
from boardops.harness.context import build_context_telemetry
from boardops.harness.hooks import HarnessHookRunner, PolicyHookEngine
from boardops.harness.loop import UniversalAgentLoop
from boardops.harness.mcp_hub import MCPHub
from boardops.harness.orchestrator import UnifiedChatOrchestrator
from boardops.harness.registry import PluginRegistry
from boardops.harness.sandbox import create_sandbox_executor
from boardops.harness.tool_hub import ToolHub
from boardops.llm.client import LLMGateway, LLMResponse, ProviderName, list_available_models
from boardops.ops.audit_sink import get_audit_sink
from boardops.ops.guardrails import GuardrailCheckResult, run_input_guardrail
from boardops.ops.pg_store import (
    PostgresTraceStore,
    create_langgraph_checkpointer,
    create_trace_store,
)
from boardops.ops.quota import FinOpsQuotaManager, QuotaExceededError
from boardops.ops.redis_layer import RedisDistributedLayer
from boardops.ops.security import ACLContext, infer_document_acl
from boardops.ops.telemetry import init_telemetry
from boardops.ops.trace_store import TraceAndMemoryStore, TraceRecord
from boardops.plugins_builtin import register_all_builtin_plugin_adapters
from boardops.rag.baseline import BaselineRAG, IngestReport, RagAnswer, create_qdrant_client
from boardops.rag.hybrid_v2 import HybridRAGv2
from boardops.rag.multimodal import (
    DATASHEET_DIAGRAM_PRESETS,
    MultimodalAnalysisResult,
    MultimodalHardwareAnalyzer,
    load_preset_png_bytes,
)
from boardops.simulator.board_sim import (
    AlarmStormSummary,
    aggregate_alarm_storm,
    build_builtin_scenarios,
)
from boardops.tools.mcp_client import MCPHardwareToolClient
from boardops.tools.mcp_server import set_audit_store
from boardops.tools.register_tools import (
    RegisterParseResult,
    list_register_schemas,
    parse_register_hex,
)

# 初始化 FastAPI 应用实例，会自动生成 OpenAPI/Swagger 交互文档（/docs）
app = FastAPI(
    title="BoardOps-Agent API",
    version="4.2.0",
    description="通用微内核插件化 Agent Harness + 企业级 IAM/RBAC/PG RLS + 容器真沙箱/OIDC/防风暴 SIEM + 自动化评测与硬件分布式诊断平台",
)
init_telemetry(app)


@app.middleware("http")
async def _attach_instance_header(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Upstream-Instance"] = get_settings().instance_id
    return response


PROJECT_ROOT = Path(__file__).resolve().parents[3]
UI_INDEX_PATH = PROJECT_ROOT / "ui" / "index.html"
UI_ADMIN_PATH = PROJECT_ROOT / "ui" / "admin.html"
REPORTS_DIR = PROJECT_ROOT / "eval" / "reports"

# 启动时在内存中加载内置仿真场景；无状态 API 实例共享 PG/Redis/Qdrant/MCP
SCENARIOS = build_builtin_scenarios()
_QDRANT_SINGLETON: tuple[object, str] | None = None
_RAG_V1_ENGINE: BaselineRAG | None = None
_RAG_V2_ENGINE: HybridRAGv2 | None = None
_DIAGNOSIS_AGENT: BoardDiagnosisAgent | None = None
_TRACE_STORE: TraceAndMemoryStore | PostgresTraceStore | None = None
_REDIS_LAYER: RedisDistributedLayer | None = None
_MCP_CLIENT: MCPHardwareToolClient | None = None
_CHECKPOINTER_BUNDLE: tuple[Any | None, Any | None] | None = None
_PLUGIN_REGISTRY: PluginRegistry | None = None
_HOOK_RUNNER: PolicyHookEngine | None = None
_CHAT_ORCHESTRATOR: UnifiedChatOrchestrator | None = None
_AUTH_SERVICE: AuthService | None = None
_QUOTA_MANAGER: FinOpsQuotaManager | None = None
_CANCEL_REGISTRY: CancellationRegistry | None = None
_MCP_HUB: MCPHub | None = None
_TOOL_HUB: ToolHub | None = None
_UNIVERSAL_LOOP: UniversalAgentLoop | None = None
# 并发背压信号量：防止突发大量推理请求直接打爆本地 GPU 显存队列
_LLM_SEMAPHORE = threading.BoundedSemaphore(get_settings().max_concurrent_llm_requests)
_DEMO_RATE_LOCK = threading.Lock()
_DEMO_IP_BUCKETS: dict[str, deque[float]] = defaultdict(deque)


def get_redis_layer() -> RedisDistributedLayer:
    global _REDIS_LAYER
    if _REDIS_LAYER is None:
        settings = get_settings()
        _REDIS_LAYER = RedisDistributedLayer(
            settings.redis_url,
            socket_timeout_sec=settings.redis_socket_timeout_sec,
        )
    return _REDIS_LAYER


def get_mcp_client() -> MCPHardwareToolClient:
    global _MCP_CLIENT
    if _MCP_CLIENT is None:
        _MCP_CLIENT = MCPHardwareToolClient(get_settings().mcp_tools_url)
    return _MCP_CLIENT


def _extract_acl_context(request: Request) -> ACLContext | None:
    """解析请求头中的多租户与 Chunk 级 ACL 鉴权上下文；未携带时返回 None 保持 v1/v2 兼容。"""
    tenant = request.headers.get("x-tenant-id")
    dept = request.headers.get("x-user-dept")
    clearance = request.headers.get("x-security-clearance")
    role = request.headers.get("x-user-role")
    if tenant is None and dept is None and clearance is None and role is None:
        return None
    try:
        clr_int = int(clearance) if clearance is not None else 0
    except ValueError as exc:
        raise HTTPException(
            status_code=400, detail="Invalid X-Security-Clearance header; expected integer 0..2."
        ) from exc
    return ACLContext(
        tenant_id=(tenant or "default").strip(),
        user_dept=(dept or "guest").strip().lower(),
        security_clearance=max(0, min(2, clr_int)),
        role=(role or "viewer").strip().lower(),
    )


def _enforce_demo_rate_limit(request: Request) -> None:
    """统一限流入口：Demo 模式走进程内小时限流；分布式模式走 Redis 原子 Lua 滑动窗口（严格 Fail-Open）。"""
    settings = get_settings()
    xff = request.headers.get("x-forwarded-for", "")
    client_ip = (
        xff.split(",")[0].strip() if xff else (request.client.host if request.client else "unknown")
    )
    if settings.demo_mode:
        now = time.time()
        cutoff = now - 3600.0
        with _DEMO_RATE_LOCK:
            bucket = _DEMO_IP_BUCKETS[client_ip]
            while bucket and bucket[0] < cutoff:
                bucket.popleft()
            if len(bucket) >= settings.demo_rate_limit_per_hour:
                raise HTTPException(
                    status_code=429,
                    detail=f"公开演示环境限流：每小时最多 {settings.demo_rate_limit_per_hour} 次实时大模型推理（确定性解码器与评测看板不限次）。",
                )
            bucket.append(now)
        return

    redis_layer = get_redis_layer()
    if redis_layer.enabled:
        allowed, _, _ = redis_layer.check_rate_limit(
            client_ip,
            limit=settings.distributed_rate_limit_per_min,
            window_sec=60,
        )
        if not allowed:
            raise HTTPException(
                status_code=429,
                detail=f"分布式滑动窗口限流触发：单 IP 每分钟上限 {settings.distributed_rate_limit_per_min} 次请求。",
            )


def _get_shared_qdrant():
    global _QDRANT_SINGLETON
    if _QDRANT_SINGLETON is None:
        _QDRANT_SINGLETON = create_qdrant_client(get_settings())
    return _QDRANT_SINGLETON


def get_rag_engine() -> BaselineRAG:
    """获取进程内单例 V1 BaselineRAG 引擎。"""
    global _RAG_V1_ENGINE
    if _RAG_V1_ENGINE is None:
        client, mode = _get_shared_qdrant()
        _RAG_V1_ENGINE = BaselineRAG(qdrant_client=client, qdrant_mode=mode)  # type: ignore[arg-type]
    return _RAG_V1_ENGINE


def get_rag_v2_engine() -> HybridRAGv2:
    """获取进程内单例 V2/V3 HybridRAGv2 引擎（支持 Qdrant 原生 Dense+Sparse+ACL 与 Redis 5 维缓存）。"""
    global _RAG_V2_ENGINE
    if _RAG_V2_ENGINE is None:
        client, mode = _get_shared_qdrant()
        _RAG_V2_ENGINE = HybridRAGv2(
            qdrant_client=client,
            qdrant_mode=mode,  # type: ignore[arg-type]
            redis_layer=get_redis_layer(),
        )
    return _RAG_V2_ENGINE


def get_trace_store() -> TraceAndMemoryStore | PostgresTraceStore:
    """获取进程内单例持久化审计与状态存储（PG_DSN 配置时自动切 PostgreSQL 16，否则 SQLite）。"""
    global _TRACE_STORE
    if _TRACE_STORE is None:
        _TRACE_STORE = create_trace_store(get_settings())
        set_audit_store(_TRACE_STORE)
    return _TRACE_STORE


def get_diagnosis_agent() -> BoardDiagnosisAgent:
    """获取进程内单例 LangGraph 单板告警诊断 Agent（自动挂载 PostgresSaver 与独立 MCP 客户端）。"""
    global _DIAGNOSIS_AGENT, _CHECKPOINTER_BUNDLE
    if _DIAGNOSIS_AGENT is None:
        if _CHECKPOINTER_BUNDLE is None:
            _CHECKPOINTER_BUNDLE = create_langgraph_checkpointer(get_settings())
        checkpointer, _ = _CHECKPOINTER_BUNDLE
        _DIAGNOSIS_AGENT = BoardDiagnosisAgent(
            scenarios=SCENARIOS,
            rag_engine=get_rag_v2_engine(),
            checkpointer=checkpointer,
            trace_store=get_trace_store(),
            mcp_client=get_mcp_client(),
        )
    return _DIAGNOSIS_AGENT


def get_plugin_registry() -> PluginRegistry:
    """获取进程内标准双插件包注册表（plugins/boardops-rag & plugins/boardops-diagnostics）。"""
    global _PLUGIN_REGISTRY
    if _PLUGIN_REGISTRY is None:
        _PLUGIN_REGISTRY = PluginRegistry(PROJECT_ROOT / "plugins")
    return _PLUGIN_REGISTRY


def get_hook_runner() -> HarnessHookRunner:
    global _HOOK_RUNNER
    if _HOOK_RUNNER is None:
        _HOOK_RUNNER = HarnessHookRunner(get_plugin_registry())
    return _HOOK_RUNNER


def get_chat_orchestrator() -> UnifiedChatOrchestrator:
    """获取兼容硬件确定性快速路径的编排器。"""
    global _CHAT_ORCHESTRATOR
    if _CHAT_ORCHESTRATOR is None:
        _CHAT_ORCHESTRATOR = UnifiedChatOrchestrator(
            registry=get_plugin_registry(),
            hook_runner=get_hook_runner(),
            scenarios=SCENARIOS,
            rag_engine=get_rag_v2_engine(),
            diagnosis_agent=get_diagnosis_agent(),
            trace_store=get_trace_store(),
            redis_layer=get_redis_layer(),
            mcp_client=get_mcp_client(),
        )
    return _CHAT_ORCHESTRATOR


def get_auth_service() -> AuthService:
    global _AUTH_SERVICE
    if _AUTH_SERVICE is None:
        _AUTH_SERVICE = AuthService(get_trace_store(), get_settings())
    return _AUTH_SERVICE


def get_quota_manager() -> FinOpsQuotaManager:
    global _QUOTA_MANAGER
    if _QUOTA_MANAGER is None:
        _QUOTA_MANAGER = FinOpsQuotaManager(get_trace_store(), get_redis_layer(), get_settings())
    return _QUOTA_MANAGER


def get_cancel_registry() -> CancellationRegistry:
    global _CANCEL_REGISTRY
    if _CANCEL_REGISTRY is None:
        _CANCEL_REGISTRY = CancellationRegistry(get_redis_layer())
    return _CANCEL_REGISTRY


def get_mcp_hub() -> MCPHub:
    global _MCP_HUB
    if _MCP_HUB is None:
        _MCP_HUB = MCPHub(get_trace_store(), settings=get_settings())
    return _MCP_HUB


def get_tool_hub() -> ToolHub:
    global _TOOL_HUB
    if _TOOL_HUB is None:
        hub = ToolHub(mcp_hub=get_mcp_hub())
        register_builtin_primitives(hub, get_plugin_registry())
        register_all_builtin_plugin_adapters(
            hub,
            rag_engine=get_rag_v2_engine(),
            diagnosis_agent=get_diagnosis_agent(),
            mcp_client=get_mcp_client(),
            scenarios=SCENARIOS,
            settings=get_settings(),
        )
        _TOOL_HUB = hub
    return _TOOL_HUB


def get_universal_loop() -> UniversalAgentLoop:
    global _UNIVERSAL_LOOP
    if _UNIVERSAL_LOOP is None:
        _UNIVERSAL_LOOP = UniversalAgentLoop(
            registry=get_plugin_registry(),
            tool_hub=get_tool_hub(),
            hook_engine=get_hook_runner(),
            llm_gateway=LLMGateway(get_settings()),
            store=get_trace_store(),
            quota_manager=get_quota_manager(),
            cancel_registry=get_cancel_registry(),
            settings=get_settings(),
        )
    return _UNIVERSAL_LOOP


def _extract_bearer_token(request: Request) -> str:
    auth_hdr = request.headers.get("authorization", "").strip()
    if auth_hdr.lower().startswith("bearer "):
        return auth_hdr[7:].strip()
    return (request.cookies.get("boardops_token") or "").strip()


def _resolve_principal(request: Request, *, require_explicit: bool = False) -> Principal:
    """服务端可信身份解析：严禁信任客户端 Body 伪造 ACL；双模无缝支持生产强登录与演示换签真 JWT。"""
    settings = get_settings()
    auth_svc = get_auth_service()
    tok = _extract_bearer_token(request)
    if tok:
        principal = auth_svc.authenticate_token(tok)
        if principal is None:
            raise HTTPException(status_code=401, detail="无效或已过期的认证令牌（JWT / API Key）。")
        return principal

    if settings.auth_mode == "required" or require_explicit:
        raise HTTPException(status_code=401, detail="未认证请求：请先通过 /auth/login 登录或携带有效 Bearer Token。")

    # AUTH_MODE=demo_impersonate 无头兼容回退（便于首次打开与离线单测）
    res = auth_svc.demo_switch("oncall_lead")
    if res is None:
        raise HTTPException(status_code=401, detail="演示账号未就绪，请先登录。")
    return res[0]


def _should_use_hardware_fastpath(
    req: ChatStreamRequest,
    permitted_plugins: list[str],
) -> bool:
    """混合执行分流：显式硬件图纸/场景/斜杠快路径保留 8B DPO 确定性通道，其余所有通用与自然对话交由 UniversalAgentLoop 自主调度。"""
    msg = req.message.strip()
    low = msg.lower()
    if low.startswith(("/use ", "/plugin ", "/web", "/sandbox")):
        return False
    if req.preset_diagram_id or req.image_base64 or req.scenario_id:
        return True
    if low.startswith(("/diagnose", "/decode", "/multi", "/rag", "/diagram")):
        return True
    if not ({"boardops-rag", "boardops-diagnostics"} & set(permitted_plugins)):
        return False
    # 明确包含已知单板故障场景 ID 时走确定性 7 节点 LangGraph 通道
    for sid in SCENARIOS:
        if sid in low:
            return True
    return False


def _format_sse(event_name: str, payload: dict[str, Any], *, event_id: str | None = None) -> str:
    """编码标准 Server-Sent Events (SSE) 帧（携带 id 字段支持 Last-Event-ID 断线重连）。"""
    prefix = f"id: {event_id}\n" if event_id else ""
    return f"{prefix}event: {event_name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


class RegisterParseRequest(BaseModel):
    """寄存器解码接口请求体（FastAPI 自动按此模型校验入参 JSON）。"""

    schema_id: str
    hex_value: str


class LLMPingRequest(BaseModel):
    """模型网关连通性测试请求体。"""

    prompt: str = "用一句话说明什么是锁相环（PLL）失锁。"
    provider: ProviderName | None = None
    model: str | None = None


class ScenarioPreprocessResponse(BaseModel):
    """告警预处理接口返回体：包含降噪后的告警摘要 + 自动解码出的异常寄存器清单。"""

    scenario_id: str
    title: str
    storm_summary: AlarmStormSummary
    decoded_registers: list[RegisterParseResult]


@app.get("/health")
def health() -> dict[str, Any]:
    """健康检查接口：查看模型后端、无状态副本 ID 及 PG/Redis/Qdrant/MCP/Redpanda 分布式状态。"""
    settings = get_settings()
    redis_layer = get_redis_layer()
    return {
        "status": "ok",
        "instance_id": settings.instance_id,
        "default_provider": settings.default_llm_provider,
        "local_model": settings.local_llm_model,
        "gemini_configured": bool(settings.gemini_api_key),
        "demo_mode": settings.demo_mode,
        "pg_enabled": bool(settings.pg_dsn.strip()),
        "redis_enabled": redis_layer.enabled,
        "redis_ok": redis_layer.ping() if redis_layer.enabled else False,
        "native_hybrid": settings.use_qdrant_native_hybrid,
        "mcp_remote": bool(settings.mcp_tools_url.strip()),
        "kafka_enabled": bool(settings.kafka_bootstrap_servers.strip()),
        "kb_version": redis_layer.get_kb_version() if redis_layer.enabled else 1,
    }


@app.get("/tools/register-schemas")
def get_register_schemas() -> list[dict[str, str | int]]:
    """查询系统已支持的芯片寄存器位域模板列表。"""
    return list_register_schemas()


@app.post("/tools/parse-register", response_model=RegisterParseResult)
def api_parse_register(req: RegisterParseRequest) -> RegisterParseResult:
    """精确解析十六进制寄存器值，输出每个位域含义及异常清单。"""
    try:
        return parse_register_hex(req.schema_id, req.hex_value)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/sim/scenarios")
def list_scenarios() -> list[dict[str, str | int]]:
    """列出所有内置单板故障仿真场景。"""
    return [
        {
            "scenario_id": s.scenario_id,
            "title": s.title,
            "description": s.description,
            "raw_event_count": len(s.events),
        }
        for s in SCENARIOS.values()
    ]


@app.get("/sim/scenarios/{scenario_id}/preprocess", response_model=ScenarioPreprocessResponse)
def preprocess_scenario(scenario_id: str) -> ScenarioPreprocessResponse:
    """对指定故障场景执行确定性预处理：告警风暴去噪聚合 + 自动解析附带寄存器快照。"""
    scenario = SCENARIOS.get(scenario_id)
    if not scenario:
        raise HTTPException(status_code=404, detail=f"Scenario '{scenario_id}' not found.")

    summary = aggregate_alarm_storm(scenario.events)
    decoded: list[RegisterParseResult] = []
    for cluster in summary.clusters:
        if cluster.register_schema and cluster.register_hex:
            decoded.append(parse_register_hex(cluster.register_schema, cluster.register_hex))

    return ScenarioPreprocessResponse(
        scenario_id=scenario.scenario_id,
        title=scenario.title,
        storm_summary=summary,
        decoded_registers=decoded,
    )


@app.post("/llm/ping", response_model=LLMResponse)
def llm_ping(req: LLMPingRequest) -> LLMResponse:
    """测试本地 Ollama/vLLM 或云端 Gemini 模型网关是否连通，并返回耗时与 Token 统计。"""
    gateway = LLMGateway()
    try:
        return gateway.generate(req.prompt, provider=req.provider, model=req.model)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"LLM call failed: {exc}") from exc


class RagIngestRequest(BaseModel):
    """V1 手册入库参数。"""

    chunk_size: int = 800
    chunk_overlap: int = 120
    recreate: bool = True


class RagQueryRequest(BaseModel):
    """V1 手册问答请求体。"""

    question: str
    top_k: int = 5
    provider: ProviderName | None = None
    model: str | None = None


@app.post("/rag/ingest", response_model=IngestReport)
def rag_ingest(req: RagIngestRequest) -> IngestReport:
    """扫描 data/datasheets/*.pdf 并写入 Qdrant 向量库（V1 固定切片 + bge-m3）。"""
    try:
        return get_rag_engine().ingest_directory(
            chunk_size=req.chunk_size,
            chunk_overlap=req.chunk_overlap,
            recreate=req.recreate,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"RAG ingest failed: {exc}") from exc


@app.post("/rag/query", response_model=RagAnswer)
def rag_query(req: RagQueryRequest) -> RagAnswer:
    """基于 V1 Baseline RAG 检索芯片手册并生成带页码溯源的回答。"""
    try:
        return get_rag_engine().query(
            req.question,
            top_k=req.top_k,
            provider=req.provider,
            model=req.model,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"RAG query failed: {exc}") from exc


class RagV2IngestRequest(BaseModel):
    """V2 结构化混合检索入库参数。"""

    max_chunk_chars: int = 1000
    max_table_chars: int = 2400
    recreate: bool = True


class RagV2QueryRequest(BaseModel):
    """V2/V3 混合检索 + 多源过滤 + ACL 隔离 + 精排问答请求体。"""

    question: str
    top_k: int = 5
    use_reranker: bool = False
    use_cache: bool = True
    doc_types: list[str] | None = None
    subsystems: list[str] | None = None
    chip_models: list[str] | None = None
    provider: ProviderName | None = None
    model: str | None = None
    run_id: str | None = None


@app.post("/rag/v2/ingest", response_model=IngestReport)
def rag_v2_ingest(req: RagV2IngestRequest) -> IngestReport:
    """V2 全量入库：Markdown 表格解析 + 父子分块 + Qdrant 稠密向量 + BM25 稀疏索引。"""
    try:
        return get_rag_v2_engine().ingest_directory(
            max_chunk_chars=req.max_chunk_chars,
            max_table_chars=req.max_table_chars,
            recreate=req.recreate,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"RAG V2 ingest failed: {exc}") from exc


@app.post("/rag/v2/sync")
def rag_v2_sync(force_recreate: bool = False) -> dict[str, Any]:
    """V2.1/V3 多源异构知识库 SHA-256 增量同步（仅重建新增/修改/删除文件，同步刷新 ACL 与 kb_version）。"""
    try:
        return get_rag_v2_engine().sync_knowledge_directories(
            force_rebuild=force_recreate
        ).model_dump(mode="json")
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"RAG V2 incremental sync failed: {exc}") from exc


@app.post("/rag/v3/retrieve")
def rag_v3_retrieve(req: RagV2QueryRequest, request: Request) -> dict[str, Any]:
    """纯检索端点（用于验证 Qdrant Native Dense+Sparse RRF 与 Chunk 级 ACL 前置过滤及压测）。"""
    _enforce_demo_rate_limit(request)
    acl = _extract_acl_context(request)
    t0 = time.perf_counter()
    try:
        engine = get_rag_v2_engine()
        hits = engine.retrieve(
            req.question,
            top_k=req.top_k,
            use_reranker=req.use_reranker,
            doc_types=req.doc_types,
            subsystems=req.subsystems,
            chip_models=req.chip_models,
            acl_context=acl,
        )
        return {
            "question": req.question,
            "instance_id": get_settings().instance_id,
            "collection": engine.collection,
            "native_hybrid": engine.use_native_hybrid,
            "acl_context": acl.model_dump() if acl else None,
            "retrieve_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "hits": [h.model_dump(mode="json") for h in hits],
        }
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"RAG V3 retrieve failed: {exc}") from exc


@app.post("/rag/v2/documents/upload", status_code=202)
async def upload_rag_document_outbox(
    file: Annotated[UploadFile, File()],
    doc_type: Annotated[str, Form()] = "auto",
    security_level: Annotated[int | None, Form()] = None,
    allowed_depts: Annotated[str, Form()] = "",
) -> dict[str, Any]:
    """异步文档入库入口（Transactional Outbox 模式）：文件落盘 + 单事务原子写 ingest_jobs 与 outbox_events。"""
    settings = get_settings()
    raw = await file.read()
    filename = Path(file.filename or f"doc_{uuid.uuid4().hex[:8]}.txt").name
    staging_dir = settings.upload_staging_dir
    staging_dir.mkdir(parents=True, exist_ok=True)
    staged_path = staging_dir / f"{uuid.uuid4().hex[:8]}_{filename}"
    staged_path.write_bytes(raw)

    inferred_depts, inferred_level = infer_document_acl(filename, doc_type)
    final_depts = (
        [d.strip().lower() for d in allowed_depts.split(",") if d.strip()]
        if allowed_depts.strip()
        else inferred_depts
    )
    final_level = security_level if security_level is not None else inferred_level
    job_info = get_trace_store().create_ingest_job_with_outbox(
        filename=filename,
        file_path=str(staged_path),
        doc_type=doc_type,
        security_level=final_level,
        allowed_depts=final_depts,
    )
    return {
        **job_info,
        "staged_path": str(staged_path),
        "security_level": final_level,
        "allowed_depts": final_depts,
        "instance_id": settings.instance_id,
    }


@app.get("/rag/v2/ingest-jobs")
def list_rag_ingest_jobs(limit: int = 50) -> list[dict[str, Any]]:
    """只读查询异步文档入库 Outbox / DLQ 任务列表（供监控后台展示）。"""
    return get_trace_store().list_ingest_jobs(limit=min(max(1, limit), 200))


@app.get("/rag/v2/ingest-jobs/{job_id}")
def get_rag_ingest_job(job_id: str) -> dict[str, Any]:
    """查询异步文档入库任务状态（QUEUED / PROCESSING / COMPLETED / DLQ_FAILED）。"""
    job = get_trace_store().get_ingest_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"Ingest job '{job_id}' not found.")
    return job


@app.post("/rag/v2/query", response_model=RagAnswer)
def rag_v2_query(req: RagV2QueryRequest, request: Request) -> RagAnswer:
    """基于 V2.1/V3 多源混合 RAG（安全护栏 + 5 维隔离缓存 + ACL 前置过滤 + RRF + 父上下文）生成带页码溯源的回答。"""
    _enforce_demo_rate_limit(request)
    guard = run_input_guardrail(req.question)
    if guard.blocked:
        raise HTTPException(status_code=400, detail=guard.reason)
    acl = _extract_acl_context(request)

    with _LLM_SEMAPHORE:
        try:
            ans = get_rag_v2_engine().query(
                req.question,
                top_k=req.top_k,
                use_reranker=req.use_reranker,
                use_cache=req.use_cache,
                doc_types=req.doc_types,
                subsystems=req.subsystems,
                chip_models=req.chip_models,
                provider=req.provider,
                model=req.model,
                acl_context=acl,
            )
            ans.trace_id = get_trace_store().save_trace(
                endpoint="/rag/v2/query",
                provider=ans.provider,
                model=ans.model,
                latency_ms=ans.retrieve_ms + ans.generate_ms,
                total_tokens=ans.total_tokens,
                cache_hit=ans.cache_hit,
                input_summary=req.question,
                output_summary=ans.answer,
                detail={"citations": [f"{c.source_file} P.{c.page}" for c in ans.citations]},
            )
            return ans
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"RAG V2 query failed: {exc}") from exc


@app.post("/rag/v2/query/stream")
def rag_v2_query_stream(req: RagV2QueryRequest, request: Request) -> StreamingResponse:
    """SSE 真流式 V2.1/V3 RAG 问答接口：支持 Redis Stream 帧缓冲与 Last-Event-ID 断线重连零丢帧。"""
    _enforce_demo_rate_limit(request)
    guard = run_input_guardrail(req.question)
    if guard.blocked:
        raise HTTPException(status_code=400, detail=guard.reason)
    acl = _extract_acl_context(request)
    run_id = req.run_id or f"run_{uuid.uuid4().hex[:12]}"
    last_event_id = request.headers.get("last-event-id", "").strip()
    redis_layer = get_redis_layer()

    def _event_gen():
        if last_event_id and req.run_id:
            replayed = redis_layer.replay_sse_events(run_id, last_event_id=last_event_id)
            if replayed:
                for frame in replayed:
                    yield _format_sse(frame["event"], frame["data"], event_id=frame["id"])
                return

        with _LLM_SEMAPHORE:
            for item in get_rag_v2_engine().query_stream(
                req.question,
                top_k=req.top_k,
                use_reranker=req.use_reranker,
                use_cache=req.use_cache,
                doc_types=req.doc_types,
                subsystems=req.subsystems,
                chip_models=req.chip_models,
                provider=req.provider,
                model=req.model,
                acl_context=acl,
            ):
                ev = item["event"]
                item["run_id"] = run_id
                if ev == "done":
                    tid = get_trace_store().save_trace(
                        endpoint="/rag/v2/query/stream",
                        provider=str(item.get("provider", "local")),
                        model=str(item.get("model", "")),
                        latency_ms=float(item.get("retrieve_ms", 0))
                        + float(item.get("generate_ms", 0)),
                        cache_hit=bool(item.get("cache_hit", False)),
                        input_summary=req.question,
                        output_summary=str(item.get("answer", "")),
                        detail={"ttft_ms": item.get("ttft_ms", 0), "run_id": run_id},
                    )
                    item["trace_id"] = tid
                ev_id = redis_layer.publish_sse_event(run_id, ev, item)
                yield _format_sse(ev, item, event_id=ev_id)

    return StreamingResponse(
        _event_gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "X-Run-Id": run_id,
        },
    )


@app.get("/streams/{run_id}/replay")
def replay_sse_stream(
    run_id: str,
    request: Request,
    last_event_id: str = "",
) -> StreamingResponse:
    """SSE 断线重连补发端点：根据 Last-Event-ID 从 Redis Stream 精确续传遗漏事件帧。"""
    cursor = request.headers.get("last-event-id", "").strip() or last_event_id.strip() or "0-0"
    events = get_redis_layer().replay_sse_events(run_id, last_event_id=cursor)

    def _replay_gen():
        for frame in events:
            yield _format_sse(frame["event"], frame["data"], event_id=frame["id"])

    return StreamingResponse(
        _replay_gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "X-Run-Id": run_id,
            "X-Replayed-Count": str(len(events)),
        },
    )


class AgentDiagnoseRequest(BaseModel):
    """LangGraph 单板告警诊断 Agent 请求体（支持 PG Checkpoint thread_id 与高危操作审批中断）。"""

    scenario_id: str
    session_id: str | None = None
    thread_id: str | None = None
    run_id: str | None = None
    require_approval: bool = False
    provider: ProviderName | None = None
    model: str | None = None
    max_retries: int = 1


class AgentApprovalResumeRequest(BaseModel):
    """人工审批恢复请求体（通过 LangGraph Command(resume=...) 从 PG Checkpoint 精确续跑）。"""

    approved: bool
    approver: str = "oncall_lead"
    idempotency_key: str | None = None
    reason: str = ""


class AgentFollowupRequest(BaseModel):
    """基于多轮会话记忆的故障追问请求体。"""

    session_id: str
    question: str
    provider: ProviderName | None = None
    model: str | None = None


def _persist_diagnosis_trace_and_memory(
    report: DiagnosisReport,
    session_id: str | None,
) -> str:
    store = get_trace_store()
    trace_id = store.save_trace(
        endpoint="/agent/diagnose",
        provider=report.provider,
        model=report.model,
        latency_ms=report.total_latency_ms,
        verified=report.verified,
        retry_count=report.retry_count,
        input_summary=f"{report.scenario_id}: {report.scenario_title}",
        output_summary=f"{report.diagnosis.root_device}/{report.diagnosis.root_category} - {report.diagnosis.root_cause_summary}",
        detail=report.model_dump(mode="json"),
    )
    if session_id:
        anchor = (
            f"场景={report.scenario_id}({report.scenario_title}) | "
            f"根因={report.diagnosis.root_device}/{report.diagnosis.root_category} | "
            f"结论={report.diagnosis.root_cause_summary} | "
            f"异常寄存器={json.dumps([r.get('anomalies', []) for r in report.decoded_registers], ensure_ascii=False)}"
        )
        store.append_turn(session_id, "system_context", anchor)
    return trace_id


@app.post("/agent/diagnose", response_model=DiagnosisReport)
def agent_diagnose(req: AgentDiagnoseRequest, request: Request) -> DiagnosisReport:
    """触发 LangGraph 状态机执行端到端告警诊断（支持 PG Checkpoint 挂起等待人工审批与多副本恢复）。"""
    _enforce_demo_rate_limit(request)
    if req.scenario_id not in SCENARIOS:
        raise HTTPException(status_code=404, detail=f"Scenario '{req.scenario_id}' not found.")
    acl = _extract_acl_context(request)
    with _LLM_SEMAPHORE:
        try:
            report = get_diagnosis_agent().diagnose(
                req.scenario_id,
                provider=req.provider,
                model=req.model,
                max_retries=req.max_retries,
                thread_id=req.thread_id,
                require_approval=req.require_approval,
                acl_context=acl,
            )
            _persist_diagnosis_trace_and_memory(report, req.session_id or req.scenario_id)
            return report
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"Agent diagnosis failed: {exc}") from exc


@app.post("/agent/diagnose/{thread_id}/resume", response_model=DiagnosisReport)
def agent_diagnose_resume(
    thread_id: str,
    req: AgentApprovalResumeRequest,
    request: Request,
) -> DiagnosisReport:
    """从 PostgreSQL Checkpoint 恢复被 interrupt() 挂起的高危写修复流程（支持 API 容器全量重启后跨实例恢复）。"""
    _enforce_demo_rate_limit(request)
    try:
        report = get_diagnosis_agent().resume_approval(
            thread_id,
            approved=req.approved,
            approver=req.approver,
            idempotency_key=req.idempotency_key,
            reason=req.reason,
        )
        _persist_diagnosis_trace_and_memory(report, thread_id)
        return report
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Approval resume failed: {exc}") from exc


@app.get("/agent/approvals")
def list_agent_approvals(limit: int = 30) -> list[dict[str, Any]]:
    """查询持久化的人工审批工单列表（PENDING / APPROVED_EXECUTED / REJECTED）。"""
    return get_trace_store().list_approval_tickets(limit=min(max(1, limit), 100))


@app.post("/agent/diagnose/stream")
def agent_diagnose_stream(req: AgentDiagnoseRequest, request: Request) -> StreamingResponse:
    """SSE 实时推送 LangGraph 诊断状态机每个节点的完成进度与耗时，支持 Redis Stream 断线续传。"""
    _enforce_demo_rate_limit(request)
    if req.scenario_id not in SCENARIOS:
        raise HTTPException(status_code=404, detail=f"Scenario '{req.scenario_id}' not found.")
    acl = _extract_acl_context(request)
    run_id = req.run_id or f"run_{uuid.uuid4().hex[:12]}"
    last_event_id = request.headers.get("last-event-id", "").strip()
    redis_layer = get_redis_layer()

    def _event_gen():
        if last_event_id and req.run_id:
            replayed = redis_layer.replay_sse_events(run_id, last_event_id=last_event_id)
            if replayed:
                for frame in replayed:
                    yield _format_sse(frame["event"], frame["data"], event_id=frame["id"])
                return

        with _LLM_SEMAPHORE:
            for item in get_diagnosis_agent().diagnose_stream(
                req.scenario_id,
                provider=req.provider,
                model=req.model,
                max_retries=req.max_retries,
                thread_id=req.thread_id,
                require_approval=req.require_approval,
                acl_context=acl,
            ):
                ev = item["event"]
                item["run_id"] = run_id
                if ev == "done":
                    report = DiagnosisReport.model_validate(item["report"])
                    tid = _persist_diagnosis_trace_and_memory(
                        report, req.session_id or req.scenario_id
                    )
                    item["trace_id"] = tid
                ev_id = redis_layer.publish_sse_event(run_id, ev, item)
                yield _format_sse(ev, item, event_id=ev_id)

    return StreamingResponse(
        _event_gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "X-Run-Id": run_id,
        },
    )


@app.post("/agent/followup")
def agent_followup(req: AgentFollowupRequest, request: Request) -> dict[str, Any]:
    """基于持久化长短期记忆与滑动窗口裁剪的多轮故障排查追问接口。"""
    _enforce_demo_rate_limit(request)
    guard = run_input_guardrail(req.question)
    if guard.blocked:
        raise HTTPException(status_code=400, detail=guard.reason)
    acl = _extract_acl_context(request)
    with _LLM_SEMAPHORE:
        try:
            res = get_diagnosis_agent().followup(
                req.session_id,
                req.question,
                get_trace_store(),
                provider=req.provider,
                model=req.model,
                acl_context=acl,
            )
            res["trace_id"] = get_trace_store().save_trace(
                endpoint="/agent/followup",
                provider=res["provider"],
                model=res["model"],
                latency_ms=res["latency_ms"],
                input_summary=f"[{req.session_id}] {req.question}",
                output_summary=res["answer"],
                detail=res,
            )
            return res
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"Followup failed: {exc}") from exc


# ==================== 生产可观测性（Trace 审计 / 事故列表）与安全护栏调试接口 ====================


@app.get("/ops/traces", response_model=list[TraceRecord])
def list_ops_traces(limit: int = 20) -> list[TraceRecord]:
    """查询持久化的最近请求审计 Trace 列表。"""
    return get_trace_store().list_recent_traces(limit=min(max(1, limit), 100))


@app.get("/ops/traces/{trace_id}", response_model=TraceRecord)
def get_ops_trace_detail(trace_id: str) -> TraceRecord:
    """按 trace_id 回溯完整推理与核验明细（线上 Bad Case 排查入口）。"""
    rec = get_trace_store().get_trace(trace_id)
    if rec is None:
        raise HTTPException(status_code=404, detail=f"Trace '{trace_id}' not found.")
    return rec


@app.get("/ops/incidents")
def list_ops_incidents(limit: int = 50) -> list[dict[str, Any]]:
    """查询 Kafka alarm-worker 实时聚合去噪并落盘的单板告警事故单。"""
    return get_trace_store().list_incidents(limit=min(max(1, limit), 200))


@app.get("/ops/overview")
def get_ops_overview(request: Request) -> dict[str, Any]:
    """只读 Harness 全局可观测性聚合指标（供 /admin 可视化监控大盘消费，严禁介入执行流）。"""
    principal = _resolve_principal(request)
    if _extract_bearer_token(request) and not can_access_admin(principal):
        raise HTTPException(status_code=403, detail=f"角色 '{principal.role}' 无权访问全局监控大盘。")
    settings = get_settings()
    redis_layer = get_redis_layer()
    store = get_trace_store()
    stats = store.get_ops_overview_stats()
    plugins = get_plugin_registry().list_public_metadata()
    return {
        "read_only_mode": True,
        "auth_mode": settings.auth_mode,
        "instance_id": settings.instance_id,
        "demo_mode": settings.demo_mode,
        "pg_enabled": bool(settings.pg_dsn.strip()),
        "pg_rls_enabled": bool(getattr(store, "rls_enabled", False)),
        "redis_enabled": redis_layer.enabled,
        "redis_ok": redis_layer.ping() if redis_layer.enabled else False,
        "native_hybrid": settings.use_qdrant_native_hybrid,
        "mcp_remote": bool(settings.mcp_tools_url.strip()),
        "kafka_enabled": bool(settings.kafka_bootstrap_servers.strip()),
        "kb_version": redis_layer.get_kb_version() if redis_layer.enabled else 1,
        "plugin_count": len(plugins),
        "plugins": plugins,
        "stats": stats,
        "quota": get_quota_manager().get_tenant_snapshot(principal.tenant_id),
        "audit_sink": get_audit_sink().get_stats(),
        "sandbox_backend": create_sandbox_executor(settings).backend_name,
        "oidc_configured": get_auth_service().oidc_provider.configured,
        "runtime_mcp_servers": store.list_runtime_mcp_servers(tenant_id=principal.tenant_id, include_all_tenant=True),
        "tool_checkpoints": store.list_tool_checkpoints(limit=30, tenant_id=principal.tenant_id),
        "observability_links": {
            "grafana": "http://127.0.0.1:3000/d/boardops-v3-sre",
            "jaeger": "http://127.0.0.1:16686/",
            "prometheus": "http://127.0.0.1:9090/targets",
        },
    }


@app.get("/ops/tool-checkpoints")
def list_ops_tool_checkpoints(request: Request, limit: int = 40) -> list[dict[str, Any]]:
    """只读审计视图：查询跨插件通用高危工具审批历史（无写回按钮）。"""
    principal = _resolve_principal(request)
    if _extract_bearer_token(request) and not can_access_admin(principal):
        raise HTTPException(status_code=403, detail="无权查看全局审批审计记录。")
    return get_trace_store().list_tool_checkpoints(
        limit=min(max(1, limit), 100),
        tenant_id=principal.tenant_id,
    )


# ==================== v4.0 企业级双模真鉴权（JWT / API Key）与静态 IAM 治理接口 ====================


class AuthLoginRequest(BaseModel):
    username: str
    password: str


class DemoSwitchRequest(BaseModel):
    username: str = "oncall_lead"


class ApiKeyCreateRequest(BaseModel):
    name: str
    scopes: list[str] = ["chat", "rag", "tools:read"]


class IamUserCreateRequest(BaseModel):
    username: str
    display_name: str = ""
    password: str
    role: RoleName = "engineer"
    dept: str = "general"
    security_clearance: int = 1
    quota_daily_tokens: int | None = None


class IamUserUpdateRequest(BaseModel):
    role: RoleName | None = None
    dept: str | None = None
    security_clearance: int | None = None
    quota_daily_tokens: int | None = None
    is_active: bool | None = None


class TenantQuotaUpdateRequest(BaseModel):
    quota_rpm: int = 120
    quota_daily_tokens: int = 500_000


class OidcExchangeRequest(BaseModel):
    id_token: str


def _auth_payload(principal: Principal, token: str | None = None) -> dict[str, Any]:
    settings = get_settings()
    pol = get_role_policy(principal.role)
    body: dict[str, Any] = {
        "auth_mode": settings.auth_mode,
        "oidc_configured": get_auth_service().oidc_provider.configured,
        "principal": principal.model_dump(),
        "policy": pol.model_dump(),
        "quota": get_quota_manager().check_pre_request(principal)
        if principal.role != "guest"
        else {"tenant_limit": settings.default_tenant_daily_tokens, "user_limit": settings.default_user_daily_tokens},
    }
    if token:
        body["token"] = token
    if settings.auth_mode == "demo_impersonate":
        body["demo_accounts"] = [
            {"username": "admin", "label": "👑 平台管理员 · L2 全局观测 + 静态 IAM", "role": "platform_admin"},
            {"username": "oncall_lead", "label": "🛡️ 值班专家 · L2 全插件 + 高危审批", "role": "oncall_admin"},
            {"username": "rf_eng", "label": "🔧 射频研发 · L2 本部门 + 个人沙箱", "role": "engineer"},
            {"username": "guest_user", "label": "👤 外部访客 · L0 公开只读", "role": "guest"},
        ]
    return body


@app.post("/auth/login")
def auth_login(req: AuthLoginRequest, response: Response) -> dict[str, Any]:
    res = get_auth_service().login(req.username, req.password)
    if res is None:
        raise HTTPException(status_code=401, detail="用户名或密码错误，或账号已停用。")
    principal, token = res
    response.set_cookie("boardops_token", token, httponly=True, samesite="lax", max_age=86400)
    return _auth_payload(principal, token)


@app.post("/auth/oidc/exchange")
def auth_oidc_exchange(req: OidcExchangeRequest, response: Response) -> dict[str, Any]:
    """企业 OIDC / SSO ID Token 验签并换签会话 JWT（RS256/ES256 JWKS 验证 + JIT 建档）。"""
    svc = get_auth_service()
    if not svc.oidc_provider.configured:
        raise HTTPException(status_code=501, detail="OIDC_ISSUER_URL 未配置，当前未开启企业 SSO。")
    res = svc.oidc_exchange(req.id_token)
    if res is None:
        raise HTTPException(status_code=401, detail="OIDC ID Token 验签失败、已过期或账号已禁用。")
    principal, token = res
    response.set_cookie("boardops_token", token, httponly=True, samesite="lax", max_age=86400)
    return _auth_payload(principal, token)


@app.post("/auth/logout")
def auth_logout(response: Response) -> dict[str, bool]:
    response.delete_cookie("boardops_token")
    return {"logged_out": True}


@app.post("/auth/demo-bootstrap")
@app.post("/auth/demo-switch")
def auth_demo_switch(req: DemoSwitchRequest, response: Response) -> dict[str, Any]:
    if get_settings().auth_mode != "demo_impersonate":
        raise HTTPException(status_code=404, detail="Demo role switch is disabled when AUTH_MODE=required.")
    res = get_auth_service().demo_switch(req.username)
    if res is None:
        raise HTTPException(status_code=400, detail=f"无效演示账号：{req.username}")
    principal, token = res
    response.set_cookie("boardops_token", token, httponly=True, samesite="lax", max_age=86400)
    return _auth_payload(principal, token)


@app.get("/auth/me")
def auth_me(request: Request) -> dict[str, Any]:
    principal = _resolve_principal(request)
    try:
        return _auth_payload(principal)
    except QuotaExceededError:
        pol = get_role_policy(principal.role)
        return {
            "auth_mode": get_settings().auth_mode,
            "principal": principal.model_dump(),
            "policy": pol.model_dump(),
            "quota_exceeded": True,
        }


@app.get("/auth/api-keys")
def list_my_api_keys(request: Request) -> list[dict[str, Any]]:
    principal = _resolve_principal(request)
    if principal.role == "guest":
        raise HTTPException(status_code=403, detail="访客角色不允许管理 API Key。")
    return get_trace_store().list_api_keys(tenant_id=principal.tenant_id, user_id=principal.user_id)


@app.post("/auth/api-keys")
def create_my_api_key(req: ApiKeyCreateRequest, request: Request) -> dict[str, Any]:
    principal = _resolve_principal(request)
    if principal.role == "guest":
        raise HTTPException(status_code=403, detail="访客角色不允许签发 API Key。")
    return get_auth_service().create_user_api_key(principal, name=req.name, scopes=req.scopes)


@app.delete("/auth/api-keys/{key_id}")
def revoke_my_api_key(key_id: str, request: Request) -> dict[str, Any]:
    principal = _resolve_principal(request)
    ok = get_auth_service().revoke_api_key(principal, key_id, allow_tenant_wide=can_manage_iam(principal))
    if not ok:
        raise HTTPException(status_code=404, detail=f"API Key '{key_id}' not found.")
    return {"revoked": True, "key_id": key_id}


def _require_platform_admin(request: Request) -> Principal:
    principal = _resolve_principal(request)
    if not can_manage_iam(principal):
        raise HTTPException(
            status_code=403,
            detail=f"静态 IAM 治理仅限 platform_admin 角色，当前角色为 '{principal.role}'。",
        )
    return principal


@app.get("/iam/users")
def iam_list_users(request: Request) -> list[dict[str, Any]]:
    admin = _require_platform_admin(request)
    return get_trace_store().list_users(tenant_id=admin.tenant_id)


@app.post("/iam/users")
def iam_create_user(req: IamUserCreateRequest, request: Request) -> dict[str, Any]:
    admin = _require_platform_admin(request)
    if len(req.password) < 8:
        raise HTTPException(status_code=400, detail="密码长度不得少于 8 位。")
    try:
        return get_auth_service().create_user_by_admin(
            admin,
            username=req.username,
            display_name=req.display_name,
            password=req.password,
            role=req.role,
            dept=req.dept,
            security_clearance=req.security_clearance,
            quota_daily_tokens=req.quota_daily_tokens,
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"创建用户失败（可能用户名重复）：{exc}") from exc


@app.patch("/iam/users/{user_id}")
def iam_update_user(user_id: str, req: IamUserUpdateRequest, request: Request) -> dict[str, Any]:
    admin = _require_platform_admin(request)
    updated = get_auth_service().update_user_by_admin(
        admin,
        user_id,
        role=req.role,
        dept=req.dept,
        security_clearance=req.security_clearance,
        quota_daily_tokens=req.quota_daily_tokens,
        is_active=req.is_active,
    )
    if updated is None:
        raise HTTPException(status_code=404, detail=f"User '{user_id}' not found.")
    return updated


@app.get("/iam/policies")
def iam_list_policies(request: Request) -> dict[str, Any]:
    _ = _resolve_principal(request)
    return {"policies": {k: v.model_dump() for k, v in ROLE_POLICIES.items()}}


@app.get("/iam/audit-logs")
def iam_list_audit_logs(request: Request, limit: int = 50) -> list[dict[str, Any]]:
    admin = _require_platform_admin(request)
    return get_trace_store().list_iam_audit_logs(tenant_id=admin.tenant_id, limit=min(max(1, limit), 200))


@app.get("/iam/api-keys")
def iam_list_all_api_keys(request: Request) -> list[dict[str, Any]]:
    admin = _require_platform_admin(request)
    return get_trace_store().list_api_keys(tenant_id=admin.tenant_id, user_id=None)


@app.patch("/iam/tenant/quota")
def iam_update_tenant_quota(req: TenantQuotaUpdateRequest, request: Request) -> dict[str, Any]:
    admin = _require_platform_admin(request)
    t_row = get_trace_store().get_tenant(admin.tenant_id) or {"name": "Default Org", "allowed_models": ["*"]}
    updated = get_trace_store().upsert_tenant(
        tenant_id=admin.tenant_id,
        name=t_row["name"],
        quota_rpm=max(10, req.quota_rpm),
        quota_daily_tokens=max(10_000, req.quota_daily_tokens),
        allowed_models=t_row.get("allowed_models") or ["*"],
    )
    get_trace_store().record_iam_audit(
        actor_user_id=admin.user_id,
        tenant_id=admin.tenant_id,
        action="tenant_quota_update",
        target_id=admin.tenant_id,
        detail={"quota_rpm": req.quota_rpm, "quota_daily_tokens": req.quota_daily_tokens},
    )
    return updated


# ==================== v4.0 动态外部 MCP 热接入与插件生态接口 ====================


class RuntimeMCPConnectRequest(BaseModel):
    name: str
    url: str
    owner_scope: str = "user"  # "user" | "tenant"
    default_risk_level: str = "read"  # "read" | "write"
    auth_headers: dict[str, str] | None = None


@app.get("/plugins/mcp")
def list_runtime_mcp(request: Request) -> list[dict[str, Any]]:
    principal = _resolve_principal(request)
    return get_trace_store().list_runtime_mcp_servers(
        tenant_id=principal.tenant_id,
        user_id=principal.user_id,
        include_all_tenant=can_manage_iam(principal),
    )


@app.post("/plugins/mcp/connect")
def connect_runtime_mcp(req: RuntimeMCPConnectRequest, request: Request) -> dict[str, Any]:
    principal = _resolve_principal(request)
    scope = "tenant" if req.owner_scope == "tenant" else "user"
    if not can_connect_external_mcp(principal, scope):
        raise HTTPException(
            status_code=403,
            detail=f"角色 '{principal.role}' 无权接入作用域为 '{scope}' 的外部 MCP Server。",
        )
    settings = get_settings()
    try:
        return get_mcp_hub().connect_runtime_server(
            name=req.name,
            url=req.url,
            owner_scope=scope,
            tenant_id=principal.tenant_id,
            owner_user_id=principal.user_id,
            default_risk_level=req.default_risk_level if req.default_risk_level in ("read", "write") else "read",
            auth_headers=req.auth_headers,
            allow_private=(not settings.demo_mode and principal.role == "platform_admin"),
        )
    except ValueError as exc:
        get_audit_sink().emit(
            "ssrf_blocked",
            {"tenant_id": principal.tenant_id, "actor": principal.username, "url": req.url, "reason": str(exc)},
            severity="high",
        )
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"无法探测外部 MCP Server ({req.url})：{exc}") from exc


@app.delete("/plugins/mcp/{server_id}")
def delete_runtime_mcp(server_id: str, request: Request) -> dict[str, Any]:
    principal = _resolve_principal(request)
    deleted = get_trace_store().delete_runtime_mcp_server(
        server_id,
        tenant_id=principal.tenant_id,
        owner_user_id=principal.user_id,
        is_admin=can_manage_iam(principal),
    )
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Runtime MCP server '{server_id}' not found or forbidden.")
    return {"deleted": True, "server_id": server_id}


# ==================== V3.1/V4.0 通用微内核对话式 Agent Harness、插件目录与多轮会话接口 ====================


@app.get("/models")
def get_selectable_models() -> dict[str, Any]:
    """返回可选模型目录（本地 Ollama 在线发现 + 云端 Gemini），供对话台 Model Picker 使用。"""
    return list_available_models(get_settings())


@app.get("/plugins")
def list_harness_plugins(request: Request) -> dict[str, Any]:
    """返回按当前认证主体 RBAC 标注可用性的标准插件目录 + 已接入的外部 Runtime MCP 列表。"""
    principal = _resolve_principal(request)
    reg = get_plugin_registry()
    raw_plugins = reg.list_public_metadata()
    enriched: list[dict[str, Any]] = []
    default_enabled: list[str] = []
    for p in raw_plugins:
        permitted = can_use_plugin(principal, p["name"], p["access_mode"])
        enriched.append({**p, "permitted": permitted})
        if permitted:
            default_enabled.append(p["name"])
    runtime_mcps = get_trace_store().list_runtime_mcp_servers(
        tenant_id=principal.tenant_id,
        user_id=principal.user_id,
    )
    return {
        "plugins": enriched,
        "default_enabled": default_enabled,
        "runtime_mcp_servers": runtime_mcps,
    }


class ChatSessionCreateRequest(BaseModel):
    title: str = "新对话"
    enabled_plugins: list[str] | None = None
    model_provider: ProviderName = "local"
    model_name: str = ""


class ChatStreamRequest(BaseModel):
    session_id: str | None = None
    message: str
    enabled_plugins: list[str] | None = None
    provider: ProviderName | None = None
    model: str | None = None
    use_cache: bool = True
    scenario_id: str | None = None
    image_base64: str | None = None
    image_mime: str = "image/png"
    preset_diagram_id: str | None = None
    run_id: str | None = None


class InChatApprovalRequest(BaseModel):
    thread_id: str = ""
    checkpoint_id: str = ""
    approved: bool
    approver: str = ""
    reason: str = ""
    idempotency_key: str | None = None


class MessageFeedbackRequest(BaseModel):
    session_id: str
    message_id: str
    rating: int  # 1 or -1
    reason: str = ""
    model_name: str = ""
    plugins: list[str] = []


@app.get("/chat/sessions")
def list_chat_sessions(request: Request, limit: int = 50) -> list[dict[str, Any]]:
    """查询当前已认证用户本人的持久化多轮对话列表（严格按 tenant_id + owner_user_id / PG RLS 隔离）。"""
    principal = _resolve_principal(request)
    return get_trace_store().list_chat_sessions(
        limit=min(max(1, limit), 100),
        tenant_id=principal.tenant_id,
        owner_user_id=principal.user_id,
        role=principal.role,
    )


@app.post("/chat/sessions")
def create_chat_session(req: ChatSessionCreateRequest, request: Request) -> dict[str, Any]:
    """创建一个归属于当前 Principal 的新多轮对话会话。"""
    principal = _resolve_principal(request)
    acl = principal.to_acl_context()
    reg = get_plugin_registry()
    candidates = reg.resolve_enabled(req.enabled_plugins)
    plugins = [p.name for p in candidates if can_use_plugin(principal, p.name, p.access_mode)]
    sid = f"sess_{uuid.uuid4().hex[:10]}"
    return get_trace_store().upsert_chat_session(
        session_id=sid,
        title=req.title or "新对话",
        enabled_plugins=plugins,
        model_provider=req.model_provider,
        model_name=req.model_name or get_settings().local_llm_model,
        acl=acl.model_dump(),
        tenant_id=principal.tenant_id,
        owner_user_id=principal.user_id,
    )


@app.get("/chat/sessions/{session_id}/messages")
def get_chat_session_messages(session_id: str, request: Request) -> dict[str, Any]:
    """恢复指定多轮会话的历史消息与遥测（严格校验租户与归属权，跨用户返回 404）。"""
    principal = _resolve_principal(request)
    store = get_trace_store()
    session = store.get_chat_session(
        session_id,
        tenant_id=principal.tenant_id,
        owner_user_id=principal.user_id,
        role=principal.role,
    )
    if session is None:
        raise HTTPException(status_code=404, detail=f"Session '{session_id}' not found or forbidden.")
    messages = store.list_chat_messages(session_id, limit=120)
    history = store.get_trimmed_history(session_id, max_chars=3600, max_recent_turns=10)
    reg = get_plugin_registry()
    prefix, prefix_hash = reg.build_stable_kv_prefix(session.get("enabled_plugins"))
    ctx_tel = build_context_telemetry(
        stable_prefix=prefix,
        stable_prefix_hash=prefix_hash,
        history=history,
        loaded_skills=[],
    )
    return {
        "session": session,
        "messages": messages,
        "context_telemetry": ctx_tel,
    }


@app.delete("/chat/sessions/{session_id}")
def delete_chat_session(session_id: str, request: Request) -> dict[str, Any]:
    """删除当前用户自己的多轮对话及其历史消息（跨用户删除返回 404）。"""
    principal = _resolve_principal(request)
    deleted = get_trace_store().delete_chat_session(
        session_id,
        tenant_id=principal.tenant_id,
        owner_user_id=principal.user_id,
        role=principal.role,
    )
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Session '{session_id}' not found or forbidden.")
    return {"deleted": True, "session_id": session_id}


@app.post("/chat/sessions/{session_id}/compact")
def compact_chat_session(
    session_id: str,
    request: Request,
    provider: ProviderName | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    """一键压缩当前用户多轮会话历史为浓缩锚点。"""
    principal = _resolve_principal(request)
    sess = get_trace_store().get_chat_session(
        session_id,
        tenant_id=principal.tenant_id,
        owner_user_id=principal.user_id,
        role=principal.role,
    )
    if sess is None:
        raise HTTPException(status_code=404, detail=f"Session '{session_id}' not found or forbidden.")
    return get_universal_loop().compact_session(
        session_id,
        provider=provider,
        model=model,
    )


@app.post("/chat/runs/{run_id}/cancel")
def cancel_active_chat_run(run_id: str, request: Request) -> dict[str, Any]:
    """跨副本级联停止生成：中断正在进行的 LLM 流、并发子代理与待执行工具队列。"""
    principal = _resolve_principal(request)
    try:
        cancelled = get_cancel_registry().cancel(
            run_id,
            tenant_id=principal.tenant_id,
            user_id=principal.user_id,
            is_admin=can_manage_iam(principal),
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return {"cancelled": cancelled, "run_id": run_id}


@app.post("/chat/feedback")
def submit_message_feedback(req: MessageFeedbackRequest, request: Request) -> dict[str, Any]:
    """记录对话回复的 👍/👎 质量反馈（供 /admin 只读统计与未来评测回流）。"""
    principal = _resolve_principal(request)
    return get_trace_store().save_message_feedback(
        tenant_id=principal.tenant_id,
        user_id=principal.user_id,
        session_id=req.session_id,
        message_id=req.message_id,
        rating=req.rating,
        reason=req.reason,
        model_name=req.model_name,
        plugins=req.plugins,
    )


@app.post("/chat/sessions/{session_id}/approve")
def approve_in_chat_action(
    session_id: str,
    req: InChatApprovalRequest,
    request: Request,
) -> dict[str, Any]:
    """对话内通用 HITL 审批端点：同时兼容通用 `ckpt_*` 检查点与 LangGraph `th_*` 检查点，强制校验可信 JWT Principal。"""
    principal = _resolve_principal(request)
    target_id = (req.checkpoint_id or req.thread_id or "").strip()
    if not target_id:
        raise HTTPException(status_code=400, detail="Missing checkpoint_id or thread_id.")

    # 分支 1：v4.0 通用微内核工具审批检查点（适用于任意插件/外部 MCP 的写操作）
    if target_id.startswith("ckpt_"):
        try:
            return get_universal_loop().resume_tool_checkpoint(
                target_id,
                principal=principal,
                approved=req.approved,
                comment=req.reason,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # 分支 2：v3.0/v3.1 LangGraph PostgresSaver 硬件写操作检查点（强制由服务端 Principal 判定权限与审批人）
    if principal.role not in ("oncall_admin", "platform_admin"):
        raise HTTPException(
            status_code=403,
            detail=f"当前已认证身份角色为 '{principal.role}'，无权审批高危硬件写操作；仅 oncall_admin/platform_admin 可审批。",
        )
    try:
        return get_chat_orchestrator().handle_in_chat_approval(
            session_id=session_id,
            thread_id=target_id,
            approved=req.approved,
            approver=principal.username,
            reason=req.reason,
            idempotency_key=req.idempotency_key,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"In-chat approval failed: {exc}") from exc


@app.post("/chat/stream")
def unified_chat_stream(req: ChatStreamRequest, request: Request) -> StreamingResponse:
    """v4.0 通用微内核对话 SSE 流：JWT 真鉴权 + 五维 RBAC + FinOps 配额 + LLM 自主判定插件 + 显式 /命令指派 + 级联 Cancel。"""
    _enforce_demo_rate_limit(request)
    principal = _resolve_principal(request)
    acl = principal.to_acl_context()
    run_id = req.run_id or f"run_{uuid.uuid4().hex[:12]}"
    last_event_id = request.headers.get("last-event-id", "").strip()
    redis_layer = get_redis_layer()

    # 若携带了 session_id，强制校验当前用户拥有该会话，严禁跨用户向他人会话注入消息
    if req.session_id:
        existing_sess = get_trace_store().get_chat_session(req.session_id)
        if existing_sess is not None and (
            existing_sess.get("tenant_id") != principal.tenant_id
            or (principal.role != "platform_admin" and existing_sess.get("owner_user_id") != principal.user_id)
        ):
            raise HTTPException(status_code=403, detail="无权访问或写入其他用户的对话会话。")

    reg = get_plugin_registry()
    permitted_plugins = [
        p.name for p in reg.resolve_enabled(req.enabled_plugins) if can_use_plugin(principal, p.name, p.access_mode)
    ]
    use_hw_fastpath = _should_use_hardware_fastpath(req, permitted_plugins)

    def _event_gen():
        if last_event_id and req.run_id:
            replayed = redis_layer.replay_sse_events(run_id, last_event_id=last_event_id)
            if replayed:
                for frame in replayed:
                    yield _format_sse(frame["event"], frame["data"], event_id=frame["id"])
                return

        with _LLM_SEMAPHORE:
            if use_hw_fastpath:
                # 确定性硬件快速路径同样补齐会话归属绑定与 FinOps 预检
                try:
                    get_quota_manager().check_pre_request(principal)
                except QuotaExceededError as qerr:
                    err_ev = {"event": "error", "code": 429, "message": str(qerr)}
                    yield _format_sse("error", err_ev)
                    return
                stream_iter = get_chat_orchestrator().stream_chat(
                    session_id=req.session_id,
                    message=req.message,
                    enabled_plugins=permitted_plugins,
                    provider=req.provider,
                    model=req.model,
                    use_cache=req.use_cache,
                    acl_context=acl,
                    scenario_id=req.scenario_id,
                    image_base64=req.image_base64,
                    image_mime=req.image_mime,
                    preset_diagram_id=req.preset_diagram_id,
                    run_id=run_id,
                )
            else:
                stream_iter = get_universal_loop().stream_chat(
                    session_id=req.session_id,
                    message=req.message,
                    principal=principal,
                    enabled_plugins=permitted_plugins,
                    provider=req.provider,
                    model=req.model,
                    use_cache=req.use_cache,
                    extra_payload={
                        "scenario_id": req.scenario_id,
                        "preset_diagram_id": req.preset_diagram_id,
                    },
                    run_id=run_id,
                )

            for item in stream_iter:
                ev = item["event"]
                if ev == "session" and use_hw_fastpath:
                    # 将硬件快速路径创建的会话归属显式绑定到当前已认证 Principal
                    sid_created = item.get("session_id")
                    if sid_created:
                        sess_now = get_trace_store().get_chat_session(sid_created)
                        if sess_now is not None:
                            get_trace_store().upsert_chat_session(
                                session_id=sid_created,
                                title=sess_now.get("title", "新对话"),
                                enabled_plugins=sess_now.get("enabled_plugins", permitted_plugins),
                                model_provider=sess_now.get("model_provider", "local"),
                                model_name=sess_now.get("model_name", ""),
                                acl=acl.model_dump(),
                                tenant_id=principal.tenant_id,
                                owner_user_id=principal.user_id,
                            )
                elif ev == "done" and use_hw_fastpath and "quota" not in item:
                    tel = item.get("context_telemetry") or {}
                    kv = tel.get("kv_cache") or {}
                    in_tok = int(kv.get("prompt_tokens") or tel.get("estimated_tokens") or 380)
                    out_tok = int(item.get("output_tokens") or max(140, len(str(item.get("reply") or "")) // 2))
                    cached_tok = int(kv.get("cached_tokens") or 0)
                    item["quota"] = get_quota_manager().record_usage(
                        principal,
                        model=str(item.get("model") or req.model or "local"),
                        input_tokens=in_tok,
                        output_tokens=out_tok,
                        cached_tokens=cached_tok,
                    )
                ev_id = redis_layer.publish_sse_event(run_id, ev, item)
                yield _format_sse(ev, item, event_id=ev_id)

    return StreamingResponse(
        _event_gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "X-Run-Id": run_id,
        },
    )


class GuardrailTestRequest(BaseModel):
    text: str
    redact_for_cloud: bool = True


@app.post("/ops/guardrail/check", response_model=GuardrailCheckResult)
def check_guardrail(req: GuardrailTestRequest) -> GuardrailCheckResult:
    """在线测试提示词注入检测与上云前敏感 IP/MAC/SN/密钥自动脱敏。"""
    return run_input_guardrail(req.text, redact_for_cloud=req.redact_for_cloud)


# ==================== 第 4 周：Stitch 前端控制台、多模态图纸分析与评测看板接口 ====================


@app.get("/", include_in_schema=False)
def serve_console_ui() -> FileResponse:
    """挂载基于 Stitch Bright Studio 设计规范构建的 v3.1 对话式 Agent Harness 工作台。"""
    if not UI_INDEX_PATH.exists():
        raise HTTPException(status_code=404, detail="UI file ui/index.html not found.")
    return FileResponse(UI_INDEX_PATH, media_type="text/html; charset=utf-8")


@app.get("/admin", include_in_schema=False)
def serve_admin_ui() -> FileResponse:
    """挂载基于 Stitch Bright Studio 设计规范构建的纯只读数据可视化 Harness 监控后台。"""
    if not UI_ADMIN_PATH.exists():
        raise HTTPException(status_code=404, detail="UI file ui/admin.html not found.")
    return FileResponse(UI_ADMIN_PATH, media_type="text/html; charset=utf-8")


@app.get("/eval/reports")
def get_eval_reports() -> dict[str, Any]:
    """读取 eval/reports/ 下的全版本（v1.x–v3.0）真实评测、消融与分布式混沌报告 JSON。"""
    files = {
        "rag_ablation": REPORTS_DIR / "rag_v1_vs_v2_report.json",
        "rag_v2_120q_base": REPORTS_DIR / "rag_v2_enterprise_120q_base.json",
        "rag_v2_120q": REPORTS_DIR / "rag_v2_enterprise_120q.json",
        "agent_v3": REPORTS_DIR / "agent_v3_report.json",
        "architecture_comparison": REPORTS_DIR / "architecture_comparison.json",
        "concurrency_bench": REPORTS_DIR / "concurrency_bench.json",
        "gemini_ultra": REPORTS_DIR / "gemini_ultra_eval.json",
        "sft_dataset_quality": Path("data/finetune/dataset_quality_report.json"),
        "dpo_dataset_quality": Path("data/finetune/dpo_dataset_report.json"),
        "qlora_metrics": REPORTS_DIR / "qlora_training_metrics.json",
        "dpo_metrics": REPORTS_DIR / "dpo_training_metrics.json",
        "vllm_benchmark": REPORTS_DIR / "vllm_benchmark_report.json",
        "gpu_rerank": REPORTS_DIR / "gpu_rerank_report.json",
        "finetune_ablation": REPORTS_DIR / "finetune_ablation_report.json",
        "raw_sft_gain": REPORTS_DIR / "raw_sft_gain_probe.json",
        "distributed_v3": REPORTS_DIR / "distributed_v3_report.json",
        "harness_v4": REPORTS_DIR / "harness_v4_eval_report.json",
        "security_redteam": REPORTS_DIR / "security_redteam_report.json",
        "feedback_flywheel": REPORTS_DIR / "feedback_flywheel_report.json",
    }
    payload: dict[str, Any] = {}
    for key, path in files.items():
        if path.exists():
            payload[key] = json.loads(path.read_text(encoding="utf-8"))
        else:
            payload[key] = None
    payload["has_qlora_loss_curve"] = (REPORTS_DIR / "qlora_loss_curve.png").exists()
    payload["has_dpo_curve"] = (REPORTS_DIR / "dpo_training_curve.png").exists()
    return payload


@app.get("/eval/reports/qlora_loss_curve.png")
def get_qlora_loss_curve() -> FileResponse:
    """返回 QLoRA 训练/验证 Loss 曲线图 PNG。"""
    img_path = REPORTS_DIR / "qlora_loss_curve.png"
    if not img_path.exists():
        raise HTTPException(status_code=404, detail="qlora_loss_curve.png not found.")
    return FileResponse(img_path, media_type="image/png")


@app.get("/eval/reports/dpo_training_curve.png")
def get_dpo_training_curve() -> FileResponse:
    """返回 Stage-2 DPO Loss 与 Chosen/Rejected Reward Margin 曲线图 PNG。"""
    img_path = REPORTS_DIR / "dpo_training_curve.png"
    if not img_path.exists():
        raise HTTPException(status_code=404, detail="dpo_training_curve.png not found.")
    return FileResponse(img_path, media_type="image/png")


@app.get("/multimodal/presets")
def get_multimodal_presets() -> list[dict[str, Any]]:
    """列出内置的 4 张公开芯片手册经典图表页（时序图、PLL 框图、DLD 状态流程图）。"""
    return [p.model_dump() for p in DATASHEET_DIAGRAM_PRESETS]


@app.get("/multimodal/presets/{preset_id}/image")
def get_multimodal_preset_image(preset_id: str) -> Response:
    """返回预渲染或实时渲染的公开芯片手册图表 PNG 图片，供前端直观预览。"""
    preset = next((p for p in DATASHEET_DIAGRAM_PRESETS if p.preset_id == preset_id), None)
    if preset is None:
        raise HTTPException(status_code=404, detail=f"Preset '{preset_id}' not found.")
    try:
        png_bytes = load_preset_png_bytes(preset, get_settings(), dpi=140)
    except (FileNotFoundError, ValueError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return Response(content=png_bytes, media_type="image/png")


class MultimodalPresetRequest(BaseModel):
    preset_id: str
    question: str | None = None
    provider: ProviderName | None = None
    model: str | None = None


@app.post("/multimodal/analyze-preset", response_model=MultimodalAnalysisResult)
def analyze_multimodal_preset(req: MultimodalPresetRequest, request: Request) -> MultimodalAnalysisResult:
    """调用多模态模型（Gemini 4 或本地 llava）深度解读内置芯片手册图表页。"""
    _enforce_demo_rate_limit(request)
    analyzer = MultimodalHardwareAnalyzer()
    try:
        res, _ = analyzer.analyze_datasheet_preset(
            req.preset_id,
            question=req.question,
            provider=req.provider,
            model=req.model,
        )
        return res
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Multimodal analysis failed: {exc}") from exc


@app.post("/multimodal/analyze-upload", response_model=MultimodalAnalysisResult)
async def analyze_multimodal_upload(
    request: Request,
    file: Annotated[UploadFile, File()],
    question: Annotated[str, Form()] = "请解读该示波器波形/硬件图纸中的关键信号特征、潜在异常和排查建议。",
    provider: Annotated[ProviderName | None, Form()] = None,
    model: Annotated[str | None, Form()] = None,
) -> MultimodalAnalysisResult:
    """上传示波器波形截图、逻辑分析仪截图或原理图局部，执行多模态硬件分析。"""
    _enforce_demo_rate_limit(request)
    raw_bytes = await file.read()
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="上传文件为空。")
    mime = file.content_type or "image/png"
    analyzer = MultimodalHardwareAnalyzer()
    try:
        return analyzer.analyze_image_bytes(
            raw_bytes,
            mime_type=mime,
            question=question,
            provider=provider,
            model=model,
            source_label=file.filename or "uploaded_image",
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Multimodal upload analysis failed: {exc}") from exc
