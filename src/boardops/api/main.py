"""BoardOps-Agent FastAPI 后端服务入口（第 1 周基础调试接口，启动后访问 /docs 可视化测试）。"""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
import uuid
from collections import defaultdict, deque
from collections.abc import Callable
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import quote, urlparse

import anyio
from fastapi import FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, Field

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
    has_scope,
    is_system_operator,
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
from boardops.harness.sandbox import (
    create_sandbox_executor,
    resolve_jailed_path,
    resolve_jailed_workspace_root,
)
from boardops.harness.tool_hub import ToolHub
from boardops.llm.client import LLMGateway, LLMResponse, ProviderName, list_available_models
from boardops.ops.audit_sink import get_audit_sink
from boardops.ops.guardrails import GuardrailCheckResult, run_input_guardrail
from boardops.ops.net_guard import sanitize_url_for_log
from boardops.ops.pg_store import (
    PostgresTraceStore,
    create_langgraph_checkpointer,
    create_trace_store,
)
from boardops.ops.quota import FinOpsQuotaManager, QuotaExceededError
from boardops.ops.redis_layer import RedisDistributedLayer
from boardops.ops.security import infer_document_acl
from boardops.ops.telemetry import init_telemetry, shutdown_telemetry, start_internal_metrics_server
from boardops.ops.trace_store import TraceAndMemoryStore, TraceRecord
from boardops.plugins_builtin import register_all_builtin_plugin_adapters
from boardops.rag.baseline import BaselineRAG, IngestReport, RagAnswer, create_qdrant_client
from boardops.rag.hybrid_v2 import HybridRAGv2
from boardops.rag.multi_format_parser import SUPPORTED_EXTENSIONS
from boardops.rag.multimodal import (
    DATASHEET_DIAGRAM_PRESETS,
    MultimodalAnalysisResult,
    MultimodalHardwareAnalyzer,
    load_preset_png_bytes,
    validate_image_magic_bytes,
)
from boardops.simulator.board_sim import (
    AlarmStormSummary,
    aggregate_alarm_storm,
    build_builtin_scenarios,
)
from boardops.tools.issue_triage import list_issue_tickets
from boardops.tools.log_inspector import list_offline_log_bundles
from boardops.tools.mcp_client import MCPHardwareToolClient
from boardops.tools.mcp_server import set_audit_store
from boardops.tools.oam_gateway import get_station_oam_gateway
from boardops.tools.register_tools import (
    RegisterParseResult,
    list_register_schemas,
    parse_register_hex,
)

logger = logging.getLogger(__name__)

_UI_CSP_HEADER = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "font-src 'self' data:; "
    "img-src 'self' data: blob:; "
    "connect-src 'self'; "
    "form-action 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'self'; "
    "object-src 'none'"
)


def _shutdown_singletons() -> None:
    """进程退出时优雅释放 DB / Qdrant / Redis / MCP / LLM / AuditSink / Checkpointer / OTel 等持久化资源并清空单例引用。"""
    global _QDRANT_SINGLETON, _LLM_GATEWAY, _RAG_V1_ENGINE, _RAG_V2_ENGINE, _DIAGNOSIS_AGENT
    global _TRACE_STORE, _REDIS_LAYER, _MCP_CLIENT, _CHECKPOINTER_BUNDLE
    global _PLUGIN_REGISTRY, _HOOK_RUNNER, _CHAT_ORCHESTRATOR, _AUTH_SERVICE
    global _QUOTA_MANAGER, _CANCEL_REGISTRY, _MCP_HUB, _TOOL_HUB
    global _UNIVERSAL_LOOP, _SANDBOX_EXECUTOR, _EVAL_REPORTS_CACHE

    with _SINGLETON_LOCK:
        seen_ids: set[int] = set()
        candidates: list[Any] = [
            _LLM_GATEWAY,
            _RAG_V1_ENGINE,
            _RAG_V2_ENGINE,
            _TRACE_STORE,
            _REDIS_LAYER,
            _MCP_CLIENT,
            getattr(_UNIVERSAL_LOOP, "llm", None) if _UNIVERSAL_LOOP is not None else None,
            get_audit_sink(),
        ]
        for obj in candidates:
            if obj is None or id(obj) in seen_ids:
                continue
            seen_ids.add(id(obj))
            if hasattr(obj, "close"):
                try:
                    obj.close()
                except Exception as exc:  # noqa: BLE001
                    logger.debug("Singleton close ignored during shutdown: %s", exc)
        if _CHECKPOINTER_BUNDLE is not None and _CHECKPOINTER_BUNDLE[1] is not None:
            try:
                _CHECKPOINTER_BUNDLE[1].close()
            except Exception as exc:  # noqa: BLE001
                logger.debug("Checkpointer close ignored during shutdown: %s", exc)

        _QDRANT_SINGLETON = None
        _LLM_GATEWAY = None
        _RAG_V1_ENGINE = None
        _RAG_V2_ENGINE = None
        _DIAGNOSIS_AGENT = None
        _TRACE_STORE = None
        _REDIS_LAYER = None
        _MCP_CLIENT = None
        _CHECKPOINTER_BUNDLE = None
        _PLUGIN_REGISTRY = None
        _HOOK_RUNNER = None
        _CHAT_ORCHESTRATOR = None
        _AUTH_SERVICE = None
        _QUOTA_MANAGER = None
        _CANCEL_REGISTRY = None
        _MCP_HUB = None
        _TOOL_HUB = None
        _UNIVERSAL_LOOP = None
        _SANDBOX_EXECUTOR = None
        _EVAL_REPORTS_CACHE = None
    if hasattr(get_audit_sink, "cache_clear"):
        get_audit_sink.cache_clear()
    shutdown_telemetry()


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    cfg = get_settings()
    cfg.validate_production_security()
    if cfg.metrics_port > 0:
        start_internal_metrics_server(cfg.metrics_port)
    yield
    _shutdown_singletons()


# 初始化 FastAPI 应用实例，启动期强制执行生产安全红线校验
app = FastAPI(
    title="BoardOps-Agent API",
    version="5.0.0",
    description="通用微内核插件化 Agent Harness + 企业级 IAM/RBAC/PG RLS + 容器真沙箱/OIDC/防风暴 SIEM + 自动化评测与硬件分布式诊断平台",
    lifespan=_lifespan,
)
init_telemetry(app, expose_metrics=False)


@app.exception_handler(QuotaExceededError)
async def _handle_quota_exceeded(_request: Request, exc: QuotaExceededError) -> JSONResponse:
    return JSONResponse(status_code=429, content={"detail": str(exc)})


def _normalize_origin_authority(scheme: str, netloc: str) -> tuple[str, str, int] | None:
    """规范化 (scheme, host, port)：折叠默认端口 80/443，规范化 IPv6 与 IDNA 域名。"""
    s = (scheme or "").strip().lower()
    raw = (netloc or "").strip()
    if s not in ("http", "https") or not raw:
        return None
    parsed = urlparse(f"{s}://{raw}")
    if parsed.username is not None or parsed.password is not None:
        return None
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    if port is None:
        port = 443 if s == "https" else 80
    try:
        host = str(ipaddress.ip_address(host))
    except ValueError:
        try:
            host = host.encode("idna").decode("ascii").lower()
        except UnicodeError:
            return None
    return s, host, port


@app.middleware("http")
async def _attach_instance_header(request: Request, call_next):
    # CSRF 纵深防御：仅当携带有效非空 Bearer Token 时免检；对依赖 HttpOnly Cookie 的写请求强制校验 Sec-Fetch-Site 与规范化 Origin
    auth_hdr = (request.headers.get("authorization") or "").strip()
    has_bearer_auth = auth_hdr.lower().startswith("bearer ") and bool(auth_hdr[7:].strip())
    if (
        request.method in ("POST", "PUT", "PATCH", "DELETE")
        and request.cookies.get("boardops_token")
        and not has_bearer_auth
    ):
        sec_fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
        origin = (request.headers.get("origin") or "").strip()
        if sec_fetch_site and sec_fetch_site not in ("same-origin", "none"):
            return JSONResponse(status_code=403, content={"detail": "跨站或跨子域写请求被 CSRF 防护策略拒绝。"})
        if origin:
            if origin.lower() == "null":
                return JSONResponse(status_code=403, content={"detail": "Origin=null 沙箱来源写请求被 CSRF 防护策略拒绝。"})
            parsed_origin = urlparse(origin)
            origin_auth = _normalize_origin_authority(parsed_origin.scheme or "", parsed_origin.netloc or "")
            expected_scheme = "https" if _is_https_request(request) else "http"
            peer = request.client.host if request.client else "unknown"
            xfh = (
                request.headers.get("x-forwarded-host", "").split(",")[-1].strip()
                if _is_direct_peer_trusted_proxy(peer)
                else ""
            )
            req_host_raw = xfh or request.headers.get("host") or request.url.netloc or ""
            expected_auth = _normalize_origin_authority(expected_scheme, req_host_raw)
            if origin_auth is None or expected_auth is None or origin_auth != expected_auth:
                return JSONResponse(status_code=403, content={"detail": "Origin 协议或 Host 与当前服务不一致，已拦截跨源写请求。"})
        elif not sec_fetch_site and request.url.path not in ("/auth/login", "/auth/oidc/exchange"):
            return JSONResponse(
                status_code=403,
                content={"detail": "Cookie 鉴权写请求缺少 Origin 或 Sec-Fetch-Site 防护头，已拒绝。"},
            )

    response = await call_next(request)
    response.headers["X-Upstream-Instance"] = get_settings().instance_id
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    if _is_https_request(request):
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    if request.url.path.startswith("/static/") and not request.url.path.startswith("/static/vendor/"):
        # 未带内容哈希的前端静态资源强制走 ETag/304 协商，防滚动部署后浏览器启发式磁盘缓存命中旧样式/脚本
        response.headers.setdefault("Cache-Control", "no-cache")
    return response


PROJECT_ROOT = Path(__file__).resolve().parents[3]
UI_INDEX_PATH = PROJECT_ROOT / "ui" / "index.html"
UI_ADMIN_PATH = PROJECT_ROOT / "ui" / "admin.html"
UI_STATIC_DIR = PROJECT_ROOT / "ui" / "static"
UI_STATIC_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/static", StaticFiles(directory=str(UI_STATIC_DIR)), name="static")
REPORTS_DIR = PROJECT_ROOT / "eval" / "reports"
MAX_UPLOAD_BYTES = 20 * 1024 * 1024  # 20 MiB 上传上限

# 启动时在内存中加载内置仿真场景；无状态 API 实例共享 PG/Redis/Qdrant/MCP
SCENARIOS = build_builtin_scenarios()
_SINGLETON_LOCK = threading.RLock()
_QDRANT_SINGLETON: tuple[object, str] | None = None
_LLM_GATEWAY: LLMGateway | None = None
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
_SANDBOX_EXECUTOR: Any | None = None
_EVAL_REPORTS_CACHE: tuple[float, dict[str, Any]] | None = None
_EVAL_REPORTS_LOCK = threading.Lock()
# 并发背压信号量：带超时获取，防止突发推理请求无限堆积耗尽线程池
_LLM_SEMAPHORE = threading.BoundedSemaphore(get_settings().max_concurrent_llm_requests)
_LOGIN_PBKDF2_SEMAPHORE = threading.BoundedSemaphore(8)
_DEMO_RATE_LOCK = threading.Lock()
_DEMO_IP_BUCKETS: dict[str, deque[float]] = defaultdict(deque)
_LOCAL_API_IP_BUCKETS: dict[str, deque[float]] = defaultdict(deque)
_LOCAL_TENANT_RPM_BUCKETS: dict[str, deque[float]] = defaultdict(deque)
_LOGIN_FAIL_BUCKETS: dict[str, deque[float]] = defaultdict(deque)
_LOGIN_ATTEMPT_BUCKETS: dict[str, deque[float]] = defaultdict(deque)


class _ManagedStreamingResponse(StreamingResponse):
    """确保即使客户端在首个 chunk 产出前断开或 ASGI 任务被取消，也能幂等释放并发槽位；若生成器正在线程池阻塞运行，则触发级联取消并由其 finally 释放，杜绝提前释放信号量。"""

    def __init__(
        self,
        content: Any,
        *,
        on_close: Callable[[], None] | None = None,
        on_disconnect: Callable[[], None] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(content, **kwargs)
        self._on_close = on_close
        self._on_disconnect = on_disconnect
        self._closed = False
        self._raw_generator = content

    def _run_cleanup(self) -> None:
        if self._closed:
            return
        self._closed = True
        still_running = False
        close_fn = getattr(self._raw_generator, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except ValueError as exc:
                # 生成器正在线程池中阻塞执行（generator already executing）：通知级联取消，槽位留待生成器 finally 释放
                if "already executing" in str(exc).lower():
                    still_running = True
                    if self._on_disconnect is not None:
                        try:
                            self._on_disconnect()
                        except Exception as disc_exc:  # noqa: BLE001
                            logger.debug("SSE on_disconnect ignored: %s", disc_exc)
                logger.debug("SSE generator close deferred: %s", exc)
            except Exception as exc:  # noqa: BLE001
                logger.debug("SSE generator close ignored: %s", exc)
        if not still_running and self._on_close is not None:
            try:
                self._on_close()
            except Exception as exc:  # noqa: BLE001
                logger.debug("SSE on_close callback ignored: %s", exc)

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._run_cleanup()

    def __del__(self) -> None:
        self._run_cleanup()


def _acquire_llm_slot_now(timeout_sec: float = 15.0) -> None:
    """在返回 StreamingResponse 之前预先获取推理并发槽位，超时返回真实 HTTP 503（避免 200 响应头发出后再抛异常断流）。"""
    acquired = _LLM_SEMAPHORE.acquire(timeout=timeout_sec)
    if not acquired:
        raise HTTPException(
            status_code=503,
            detail="LLM 并发推理队列繁忙，请稍后重试。",
            headers={"Retry-After": "5"},
        )


@contextmanager
def _acquire_llm_slot(timeout_sec: float = 15.0):
    _acquire_llm_slot_now(timeout_sec=timeout_sec)
    try:
        yield
    finally:
        _LLM_SEMAPHORE.release()


async def _read_upload_bounded(upload: UploadFile, max_bytes: int = MAX_UPLOAD_BYTES) -> bytes:
    """分块流式读取上传文件并强制执行字节上限，防止大文件 OOM。"""
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await upload.read(65536)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"上传文件超过大小上限（{max_bytes // (1024 * 1024)} MiB）。",
            )
        chunks.append(chunk)
    return b"".join(chunks)


def get_redis_layer() -> RedisDistributedLayer:
    global _REDIS_LAYER
    if _REDIS_LAYER is None:
        with _SINGLETON_LOCK:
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
        with _SINGLETON_LOCK:
            if _MCP_CLIENT is None:
                _MCP_CLIENT = MCPHardwareToolClient(get_settings().mcp_tools_url)
    return _MCP_CLIENT


def _get_sandbox_executor() -> Any:
    global _SANDBOX_EXECUTOR
    if _SANDBOX_EXECUTOR is None:
        with _SINGLETON_LOCK:
            if _SANDBOX_EXECUTOR is None:
                _SANDBOX_EXECUTOR = create_sandbox_executor(get_settings())
    return _SANDBOX_EXECUTOR


def _is_trusted_proxy_ip(ip_str: str) -> bool:
    """判断对端 IP 是否属于 TRUSTED_PROXY_IPS（同时支持精确 IP 与 CIDR 网段如 10.220.0.0/24）。"""
    clean = (ip_str or "").strip()
    if not clean or clean == "unknown":
        return False
    entries = [e.strip() for e in get_settings().trusted_proxy_ips.split(",") if e.strip()]
    if clean in entries:
        return True
    try:
        addr = ipaddress.ip_address(clean)
    except ValueError:
        return False
    for entry in entries:
        if "/" in entry:
            try:
                if addr in ipaddress.ip_network(entry, strict=False):
                    return True
            except ValueError:
                continue
    return False


def _is_direct_peer_trusted_proxy(peer: str) -> bool:
    """判断直连对端是否为可信代理（命中 TRUSTED_PROXY_IPS，或在受管单跳平台启用 TRUST_MANAGED_PROXY）。"""
    return bool(get_settings().trust_managed_proxy) or _is_trusted_proxy_ip(peer)


def _normalize_ip_bucket(ip_str: str) -> str:
    """规范化限流键 IP：IPv4 映射地址还原为 IPv4，公网 IPv6 归一化到 /64 前缀防海量 /64 地址轮换绕过限流。"""
    clean = (ip_str or "").strip()
    try:
        addr = ipaddress.ip_address(clean)
    except ValueError:
        return clean or "unknown"
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            return str(addr.ipv4_mapped)
        if not addr.is_loopback:
            return str(ipaddress.IPv6Network(f"{addr}/64", strict=False))
    return str(addr)


def _is_https_request(request: Request) -> bool:
    if request.url.scheme == "https":
        return True
    peer = request.client.host if request.client else "unknown"
    if _is_direct_peer_trusted_proxy(peer):
        xfp = request.headers.get("x-forwarded-proto", "")
        last_hop = xfp.split(",")[-1].strip().lower()
        return last_hop == "https"
    return False


def _extract_client_ip(request: Request) -> str:
    """提取真实客户端 IP：仅当直连对端可信（TRUSTED_PROXY_IPS 或 TRUST_MANAGED_PROXY）时采信最右非代理 XFF 跳。"""
    peer = request.client.host if request.client else "unknown"
    xff = request.headers.get("x-forwarded-for", "").strip()
    if xff and _is_direct_peer_trusted_proxy(peer):
        hops = [h.strip() for h in xff.split(",") if h.strip()]
        for hop in reversed(hops):
            if not _is_trusted_proxy_ip(hop):
                return _normalize_ip_bucket(hop)
        if hops:
            return _normalize_ip_bucket(hops[-1])
    return _normalize_ip_bucket(peer)


def _check_local_sliding_window(
    buckets: dict[str, deque[float]],
    key: str,
    *,
    limit: int,
    window_sec: float,
    record: bool = True,
    max_keys: int = 4096,
) -> bool:
    """有界进程内滑动窗口限流（自动回收空桶与超限老旧桶，防内存无界增长）。"""
    now = time.time()
    cutoff = now - window_sec
    with _DEMO_RATE_LOCK:
        if len(buckets) > max_keys:
            stale = [k for k, dq in list(buckets.items()) if not dq or dq[-1] < cutoff]
            for k in stale:
                buckets.pop(k, None)
            while len(buckets) > max_keys:
                buckets.pop(next(iter(buckets)))
        dq = buckets.get(key)
        if dq is None:
            if not record:
                return True
            dq = deque()
            buckets[key] = dq
        while dq and dq[0] < cutoff:
            dq.popleft()
        if not dq and not record:
            buckets.pop(key, None)
            return True
        if len(dq) >= limit:
            return False
        if record:
            dq.append(now)
        return True


def _enforce_demo_rate_limit(request: Request) -> None:
    """统一限流入口：Demo 走小时窗口；生产优先 Redis 滑动窗口，Redis 降级时自动回退进程内兜底限流。"""
    settings = get_settings()
    client_ip = _extract_client_ip(request)
    if settings.demo_mode:
        if not _check_local_sliding_window(
            _DEMO_IP_BUCKETS,
            client_ip,
            limit=settings.demo_rate_limit_per_hour,
            window_sec=3600.0,
        ):
            raise HTTPException(
                status_code=429,
                detail=f"公开演示环境限流：每小时最多 {settings.demo_rate_limit_per_hour} 次实时大模型推理（确定性解码器与评测看板不限次）。",
            )
        return

    redis_layer = get_redis_layer()
    if redis_layer.enabled:
        allowed, _, degraded = redis_layer.check_rate_limit(
            client_ip,
            limit=settings.distributed_rate_limit_per_min,
            window_sec=60,
        )
        if not degraded:
            if not allowed:
                raise HTTPException(
                    status_code=429,
                    detail=f"分布式滑动窗口限流触发：单 IP 每分钟上限 {settings.distributed_rate_limit_per_min} 次请求。",
                )
            return

    if not _check_local_sliding_window(
        _LOCAL_API_IP_BUCKETS,
        client_ip,
        limit=settings.distributed_rate_limit_per_min,
        window_sec=60.0,
    ):
        raise HTTPException(
            status_code=429,
            detail=f"单实例兜底限流触发：单 IP 每分钟上限 {settings.distributed_rate_limit_per_min} 次请求。",
        )


def _enforce_login_rate_limit(request: Request, username: str, *, check_account: bool = True) -> None:
    """登录与 OIDC 接口防暴力破解及 PBKDF2 CPU 耗尽门控（分布式 Redis 失败锁定 + 分层 IP/账号限流）。"""
    client_ip = _extract_client_ip(request)
    uname = username.strip().lower()[:64]
    user_key = f"u:{client_ip}:{uname}"
    ip_key = f"ip:{client_ip}"
    acct_key = f"acct:{uname}"

    redis_layer = get_redis_layer()
    if redis_layer.enabled:
        allowed_ip, _, degraded_ip = redis_layer.check_rate_limit(f"login:attempt:{ip_key}", limit=30, window_sec=60)
        if not degraded_ip and not allowed_ip:
            raise HTTPException(status_code=429, detail="当前 IP 登录尝试过于频繁，请稍后再试。")
        ip_fails, degraded_ipf = redis_layer.get_rate_limit_count(f"login:fail:{ip_key}", window_sec=60)
        if not degraded_ipf and ip_fails >= 25:
            raise HTTPException(status_code=429, detail="当前 IP 登录失败次数过多，请 1 分钟后再试。")
        if check_account and uname:
            u_fails, degraded_uf = redis_layer.get_rate_limit_count(f"login:fail:{user_key}", window_sec=60)
            if not degraded_uf and u_fails >= 10:
                raise HTTPException(status_code=429, detail="登录失败次数过多，请 1 分钟后再试。")
            allowed_pair, _, degraded_pair = redis_layer.check_rate_limit(
                f"login:attempt:{user_key}", limit=15, window_sec=60
            )
            if not degraded_pair and not allowed_pair:
                raise HTTPException(status_code=429, detail="该账号登录尝试过于频繁，请稍后再试。")
            # 宽松全局安全阀（120/min），防止单 IP 恶意锁定他人账号，同时阻断大规模分布式撞库
            allowed_acct, _, degraded_acct = redis_layer.check_rate_limit(
                f"login:attempt:{acct_key}", limit=120, window_sec=60
            )
            if not degraded_acct and not allowed_acct:
                raise HTTPException(status_code=429, detail="目标账号登录尝试过于频繁，请稍后再试。")

    if not _check_local_sliding_window(_LOGIN_ATTEMPT_BUCKETS, ip_key, limit=30, window_sec=60.0, record=True):
        raise HTTPException(status_code=429, detail="当前 IP 登录尝试过于频繁，请稍后再试。")
    if not _check_local_sliding_window(_LOGIN_FAIL_BUCKETS, ip_key, limit=25, window_sec=60.0, record=False):
        raise HTTPException(status_code=429, detail="当前 IP 登录失败次数过多，请稍后再试。")
    if check_account and uname:
        if not _check_local_sliding_window(_LOGIN_ATTEMPT_BUCKETS, user_key, limit=15, window_sec=60.0, record=True):
            raise HTTPException(status_code=429, detail="该账号登录尝试过于频繁，请稍后再试。")
        if not _check_local_sliding_window(_LOGIN_ATTEMPT_BUCKETS, acct_key, limit=120, window_sec=60.0, record=True):
            raise HTTPException(status_code=429, detail="目标账号登录尝试过于频繁，请稍后再试。")
        if not _check_local_sliding_window(_LOGIN_FAIL_BUCKETS, user_key, limit=10, window_sec=60.0, record=False):
            raise HTTPException(status_code=429, detail="登录失败次数过多，请 1 分钟后再试。")


def _record_login_failure(request: Request, username: str, *, record_account: bool = True) -> None:
    client_ip = _extract_client_ip(request)
    uname = username.strip().lower()[:64]
    redis_layer = get_redis_layer()
    if redis_layer.enabled:
        redis_layer.check_rate_limit(f"login:fail:ip:{client_ip}", limit=100, window_sec=60)
        if record_account and uname:
            redis_layer.check_rate_limit(f"login:fail:u:{client_ip}:{uname}", limit=100, window_sec=60)
    _check_local_sliding_window(
        _LOGIN_FAIL_BUCKETS, f"ip:{client_ip}", limit=100, window_sec=60.0, record=True
    )
    if record_account and uname:
        _check_local_sliding_window(
            _LOGIN_FAIL_BUCKETS, f"u:{client_ip}:{uname}", limit=100, window_sec=60.0, record=True
        )


def _set_auth_cookie(request: Request, response: Response, token: str) -> None:
    """下发 HttpOnly + SameSite=Lax + HTTPS 下自动 Secure 的会话 Cookie。"""
    settings = get_settings()
    is_https = _is_https_request(request)
    max_age = max(300, int(settings.jwt_expire_hours) * 3600)
    response.set_cookie(
        "boardops_token",
        token,
        httponly=True,
        secure=is_https,
        samesite="lax",
        max_age=max_age,
    )


def _get_shared_qdrant():
    global _QDRANT_SINGLETON
    if _QDRANT_SINGLETON is None:
        with _SINGLETON_LOCK:
            if _QDRANT_SINGLETON is None:
                _QDRANT_SINGLETON = create_qdrant_client(get_settings())
    return _QDRANT_SINGLETON


def get_llm_gateway() -> LLMGateway:
    """获取进程内唯一共享 LLMGateway 单例，统一复用连接池与跨端点熔断器状态。"""
    global _LLM_GATEWAY
    if _LLM_GATEWAY is None:
        with _SINGLETON_LOCK:
            if _LLM_GATEWAY is None:
                _LLM_GATEWAY = LLMGateway(get_settings())
    return _LLM_GATEWAY


def get_rag_engine() -> BaselineRAG:
    """获取进程内单例 V1 BaselineRAG 引擎。"""
    global _RAG_V1_ENGINE
    if _RAG_V1_ENGINE is None:
        with _SINGLETON_LOCK:
            if _RAG_V1_ENGINE is None:
                client, mode = _get_shared_qdrant()
                _RAG_V1_ENGINE = BaselineRAG(
                    qdrant_client=client,
                    qdrant_mode=mode,  # type: ignore[arg-type]
                    llm_gateway=get_llm_gateway(),
                )
    return _RAG_V1_ENGINE


def get_rag_v2_engine() -> HybridRAGv2:
    """获取进程内单例 V2/V3 HybridRAGv2 引擎（支持 Qdrant 原生 Dense+Sparse+ACL、持久化 kb_version 与多维缓存）。"""
    global _RAG_V2_ENGINE
    if _RAG_V2_ENGINE is None:
        with _SINGLETON_LOCK:
            if _RAG_V2_ENGINE is None:
                client, mode = _get_shared_qdrant()
                _RAG_V2_ENGINE = HybridRAGv2(
                    qdrant_client=client,
                    qdrant_mode=mode,  # type: ignore[arg-type]
                    llm_gateway=get_llm_gateway(),
                    redis_layer=get_redis_layer(),
                    store=get_trace_store(),
                )
    return _RAG_V2_ENGINE


def get_trace_store() -> TraceAndMemoryStore | PostgresTraceStore:
    """获取进程内单例持久化审计与状态存储（PG_DSN 配置时自动切 PostgreSQL 16，否则 SQLite）。"""
    global _TRACE_STORE
    if _TRACE_STORE is None:
        with _SINGLETON_LOCK:
            if _TRACE_STORE is None:
                _TRACE_STORE = create_trace_store(get_settings())
                set_audit_store(_TRACE_STORE)
    return _TRACE_STORE


def get_diagnosis_agent() -> BoardDiagnosisAgent:
    """获取进程内单例 LangGraph 单板告警诊断 Agent（自动挂载 PostgresSaver 与独立 MCP 客户端）。"""
    global _DIAGNOSIS_AGENT, _CHECKPOINTER_BUNDLE
    if _DIAGNOSIS_AGENT is None:
        with _SINGLETON_LOCK:
            if _DIAGNOSIS_AGENT is None:
                if _CHECKPOINTER_BUNDLE is None:
                    _CHECKPOINTER_BUNDLE = create_langgraph_checkpointer(get_settings())
                checkpointer, _ = _CHECKPOINTER_BUNDLE
                _DIAGNOSIS_AGENT = BoardDiagnosisAgent(
                    scenarios=SCENARIOS,
                    rag_engine=get_rag_v2_engine(),
                    llm_gateway=get_llm_gateway(),
                    checkpointer=checkpointer,
                    trace_store=get_trace_store(),
                    mcp_client=get_mcp_client(),
                )
    return _DIAGNOSIS_AGENT


def get_plugin_registry() -> PluginRegistry:
    """获取进程内标准双插件包注册表（plugins/boardops-rag & plugins/boardops-diagnostics）。"""
    global _PLUGIN_REGISTRY
    if _PLUGIN_REGISTRY is None:
        with _SINGLETON_LOCK:
            if _PLUGIN_REGISTRY is None:
                _PLUGIN_REGISTRY = PluginRegistry(PROJECT_ROOT / "plugins")
    return _PLUGIN_REGISTRY


def get_hook_runner() -> HarnessHookRunner:
    global _HOOK_RUNNER
    if _HOOK_RUNNER is None:
        with _SINGLETON_LOCK:
            if _HOOK_RUNNER is None:
                _HOOK_RUNNER = HarnessHookRunner(get_plugin_registry())
    return _HOOK_RUNNER


def get_chat_orchestrator() -> UnifiedChatOrchestrator:
    """获取兼容硬件确定性快速路径的编排器。"""
    global _CHAT_ORCHESTRATOR
    if _CHAT_ORCHESTRATOR is None:
        with _SINGLETON_LOCK:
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
                    cancel_registry=get_cancel_registry(),
                )
    return _CHAT_ORCHESTRATOR


def get_auth_service() -> AuthService:
    global _AUTH_SERVICE
    if _AUTH_SERVICE is None:
        with _SINGLETON_LOCK:
            if _AUTH_SERVICE is None:
                _AUTH_SERVICE = AuthService(
                    get_trace_store(),
                    get_settings(),
                    redis_layer=get_redis_layer(),
                )
    return _AUTH_SERVICE


def get_quota_manager() -> FinOpsQuotaManager:
    global _QUOTA_MANAGER
    if _QUOTA_MANAGER is None:
        with _SINGLETON_LOCK:
            if _QUOTA_MANAGER is None:
                _QUOTA_MANAGER = FinOpsQuotaManager(get_trace_store(), get_redis_layer(), get_settings())
    return _QUOTA_MANAGER


def get_cancel_registry() -> CancellationRegistry:
    global _CANCEL_REGISTRY
    if _CANCEL_REGISTRY is None:
        with _SINGLETON_LOCK:
            if _CANCEL_REGISTRY is None:
                _CANCEL_REGISTRY = CancellationRegistry(get_redis_layer())
    return _CANCEL_REGISTRY


def get_mcp_hub() -> MCPHub:
    global _MCP_HUB
    if _MCP_HUB is None:
        with _SINGLETON_LOCK:
            if _MCP_HUB is None:
                _MCP_HUB = MCPHub(get_trace_store(), settings=get_settings())
    return _MCP_HUB


def get_tool_hub() -> ToolHub:
    global _TOOL_HUB
    if _TOOL_HUB is None:
        with _SINGLETON_LOCK:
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
        with _SINGLETON_LOCK:
            if _UNIVERSAL_LOOP is None:
                _UNIVERSAL_LOOP = UniversalAgentLoop(
                    registry=get_plugin_registry(),
                    tool_hub=get_tool_hub(),
                    hook_engine=get_hook_runner(),
                    llm_gateway=get_llm_gateway(),
                    store=get_trace_store(),
                    quota_manager=get_quota_manager(),
                    cancel_registry=get_cancel_registry(),
                    settings=get_settings(),
                )
    return _UNIVERSAL_LOOP


def _extract_bearer_token(request: Request) -> str:
    raw_auth = request.headers.get("authorization")
    if raw_auth is not None:
        auth_hdr = raw_auth.strip()
        if auth_hdr.lower().startswith("bearer "):
            return auth_hdr[7:].strip()
        return ""
    return (request.cookies.get("boardops_token") or "").strip()


def _resolve_principal(request: Request, *, require_explicit: bool = False) -> Principal:
    """服务端可信身份解析：严禁信任客户端 Header/Body 伪造 ACL；未登录回退严格最小权限 guest。"""
    settings = get_settings()
    auth_svc = get_auth_service()
    raw_auth = request.headers.get("authorization")
    tok = _extract_bearer_token(request)
    if raw_auth is not None and not tok:
        raise HTTPException(status_code=401, detail="无效的 Authorization 请求头格式（仅支持非空 Bearer Token）。")
    if tok:
        principal = auth_svc.authenticate_token(tok)
        if principal is None:
            raise HTTPException(status_code=401, detail="无效或已过期的认证令牌（JWT / API Key）。")
        return principal

    if settings.auth_mode == "required" or require_explicit:
        raise HTTPException(status_code=401, detail="未认证请求：请先通过 /auth/login 登录或携带有效 Bearer Token。")

    # AUTH_MODE=demo_impersonate 无头兼容回退：强制最小权限 L0 guest 且不触发审计写放大
    res = auth_svc.demo_switch("guest_user", record_audit=False)
    if res is None:
        raise HTTPException(status_code=401, detail="演示账号未就绪，请先登录。")
    return res[0]


def _require_admin(request: Request) -> Principal:
    """要求当前认证主体具备全局运维/审计观测权限（oncall_admin / platform_admin 且具备 admin:read scope）。"""
    principal = _resolve_principal(request)
    if not can_access_admin(principal):
        raise HTTPException(
            status_code=403,
            detail=f"角色 '{principal.role}' 或当前令牌权限不足，无权访问管理/运维接口。",
        )
    return principal


def _require_system_operator(request: Request) -> Principal:
    """全局系统级运维权限校验：仅允许主控租户（SYSTEM_ADMIN_TENANT）的 platform_admin + iam:write 执行全局操作。"""
    principal = _resolve_principal(request)
    if not is_system_operator(principal, system_tenant=get_settings().system_admin_tenant):
        raise HTTPException(
            status_code=403,
            detail="全局系统级操作仅限主控租户的 platform_admin（含 iam:write）执行。",
        )
    return principal


def _require_scope(principal: Principal, scope: str) -> None:
    """校验 Scoped API Key / JWT 是否具备所需最小作用域。"""
    if not has_scope(principal, scope):
        raise HTTPException(
            status_code=403,
            detail=f"当前令牌缺少所需作用域 '{scope}'，已拒绝访问。",
        )


def _resolve_effective_provider_model(
    provider: ProviderName | None,
    model: str | None,
) -> tuple[ProviderName, str]:
    settings = get_settings()
    eff_provider: ProviderName = provider or settings.default_llm_provider
    eff_model = (model or "").strip() or (
        settings.local_llm_model if eff_provider == "local" else settings.gemini_model
    )
    return eff_provider, eff_model


def _enforce_llm_budget(
    principal: Principal,
    model: str | None = None,
    *,
    provider: ProviderName | None = None,
) -> tuple[ProviderName, str]:
    """跨全站所有 LLM 端点统一解析实际模型并执行租户模型白名单、租户 RPM 与日 Token 预算检查。"""
    eff_provider, eff_model = _resolve_effective_provider_model(provider, model)
    qm = get_quota_manager()
    if not qm.is_model_allowed(principal, eff_model):
        raise HTTPException(
            status_code=403,
            detail=f"租户 '{principal.tenant_id}' 策略未放行模型 '{eff_model}'。",
        )
    pol = qm.get_tenant_policy(principal.tenant_id)
    raw_rpm = pol.get("quota_rpm")
    tenant_rpm = 120 if raw_rpm is None else int(raw_rpm)
    if tenant_rpm <= 0:
        raise HTTPException(
            status_code=429,
            detail=f"租户 '{principal.tenant_id}' 请求配额已暂停（RPM=0）。",
        )
    redis_layer = get_redis_layer()
    rpm_checked_remotely = False
    if redis_layer.enabled:
        allowed, _, degraded = redis_layer.check_rate_limit(
            f"tenant_rpm:{principal.tenant_id}",
            limit=tenant_rpm,
            window_sec=60,
        )
        if not degraded:
            rpm_checked_remotely = True
            if not allowed:
                raise HTTPException(
                    status_code=429,
                    detail=f"租户 '{principal.tenant_id}' 每分钟请求配额（{tenant_rpm} RPM）已耗尽。",
                )
    if not rpm_checked_remotely and not _check_local_sliding_window(
        _LOCAL_TENANT_RPM_BUCKETS,
        principal.tenant_id,
        limit=tenant_rpm,
        window_sec=60.0,
    ):
        raise HTTPException(
            status_code=429,
            detail=f"租户 '{principal.tenant_id}' 每分钟请求配额（{tenant_rpm} RPM）已耗尽。",
        )
    qm.check_pre_request(principal)
    return eff_provider, eff_model


@contextmanager
def _reserve_llm_inflight(principal: Principal, est_tokens: int = 384):
    """原子校验并预占在途 Token 配额，确保高并发下预算不被多路击穿且跨 UTC 零点精准归还。"""
    qm = get_quota_manager()
    day, reserved = qm.check_and_reserve_inflight(principal, est_tokens)
    try:
        yield day, reserved
    finally:
        qm.release_inflight(principal, reserved, day=day)


def _filter_permitted_plugins_with_mcp(principal: Principal, requested: list[str] | None) -> list[str]:
    """过滤受权插件并保留显式指定的外部 MCP 白名单（`mcp-*`/`mcp_*`），杜绝静默剥离导致 Fail-Open。"""
    reg = get_plugin_registry()
    permitted = [
        p.name for p in reg.resolve_enabled(requested) if can_use_plugin(principal, p.name, p.access_mode)
    ]
    if requested:
        pol = get_role_policy(principal.role)
        can_mcp = (pol.allow_external_mcp_user or pol.allow_external_mcp_tenant) and (
            has_scope(principal, "tools:read") or has_scope(principal, "mcp:connect")
        )
        if can_mcp:
            for raw_ep in requested:
                ep = str(raw_ep or "").strip()
                if ep.startswith(("mcp-", "mcp_")) and ep not in permitted and can_use_plugin(principal, ep, "read-only"):
                    permitted.append(ep)
    return permitted


def _validate_session_ownership(
    session_id: str,
    principal: Principal,
    *,
    allow_admin: bool = True,
) -> str | None:
    """校验会话归属并返回会话实际属主 user_id（同时核验 chat_sessions 与 conversation_turns）。"""
    store = get_trace_store()
    existing_sess = store.get_chat_session(session_id)
    if existing_sess is not None:
        is_owner = existing_sess.get("owner_user_id") == principal.user_id
        if existing_sess.get("tenant_id") != principal.tenant_id or (
            not is_owner and not (allow_admin and principal.role == "platform_admin")
        ):
            raise HTTPException(status_code=403, detail="无权访问或写入其他用户的对话会话。")
        return str(existing_sess.get("owner_user_id") or principal.user_id)
    if hasattr(store, "get_turn_owner"):
        owner = store.get_turn_owner(session_id)
        if owner is not None:
            is_owner = owner.get("owner_user_id") == principal.user_id
            if owner.get("tenant_id") != principal.tenant_id or (
                not is_owner and not (allow_admin and principal.role == "platform_admin")
            ):
                raise HTTPException(status_code=403, detail="无权访问或写入其他用户的历史会话。")
            return str(owner.get("owner_user_id") or principal.user_id)
    return None


_validate_image_magic_bytes = validate_image_magic_bytes


def _should_use_hardware_fastpath(
    req: ChatStreamRequest,
    permitted_plugins: list[str],
) -> bool:
    """混合执行分流：显式硬件图纸/场景/斜杠快路径保留 8B DPO 确定性通道，其余所有通用与自然对话交由 UniversalAgentLoop 自主调度。"""
    msg = req.message.strip()
    low = msg.lower()
    if low.startswith(("/use ", "/plugin ", "/inspect", "/triage", "/oam", "/upgrade")):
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

    schema_id: str = Field(min_length=1, max_length=128)
    hex_value: str = Field(min_length=1, max_length=64)


class LLMPingRequest(BaseModel):
    """模型网关连通性测试请求体。"""

    prompt: str = Field(default="用一句话说明什么是锁相环（PLL）失锁。", min_length=1, max_length=4000)
    provider: ProviderName | None = None
    model: str | None = None


class ScenarioPreprocessResponse(BaseModel):
    """告警预处理接口返回体：包含降噪后的告警摘要 + 自动解码出的异常寄存器清单。"""

    scenario_id: str
    title: str
    storm_summary: AlarmStormSummary
    decoded_registers: list[RegisterParseResult]


@app.get("/health")
async def health() -> dict[str, Any]:
    """非阻塞健康检查接口：避免同步 Redis ping 阻塞事件循环。"""
    settings = get_settings()
    redis_layer = get_redis_layer()
    redis_ok = False
    kb_version = 1
    if redis_layer.enabled:
        redis_ok = await anyio.to_thread.run_sync(redis_layer.ping)
        if redis_ok:
            kb_version = await anyio.to_thread.run_sync(redis_layer.get_kb_version)
    return {
        "status": "ok",
        "instance_id": settings.instance_id,
        "default_provider": settings.default_llm_provider,
        "local_model": settings.local_llm_model,
        "gemini_configured": bool(settings.gemini_api_key),
        "auth_mode": settings.auth_mode,
        "demo_mode": settings.demo_mode,
        "pg_enabled": bool(settings.pg_dsn.strip()),
        "redis_enabled": redis_layer.enabled,
        "redis_ok": redis_ok,
        "native_hybrid": settings.use_qdrant_native_hybrid,
        "mcp_remote": bool(settings.mcp_tools_url.strip()),
        "kafka_enabled": bool(settings.kafka_bootstrap_servers.strip()),
        "kb_version": kb_version,
    }


@app.get("/metrics", include_in_schema=False)
def prometheus_metrics(request: Request) -> Response:
    """公网入口默认关闭 /metrics（仅内网 METRICS_PORT 采集）；显式开启时仅限主控租户系统运维访问。"""
    _require_system_operator(request)
    if not get_settings().public_metrics_enabled:
        raise HTTPException(
            status_code=403,
            detail="公网入口已关闭 /metrics 端点，请通过内网 METRICS_PORT 采集 Prometheus 指标。",
        )
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.get("/oam/topology")
def get_oam_topology(request: Request) -> dict[str, Any]:
    """查询站级 BBU-HUB-RRU 三级拓扑与 WebLMT 并发维护会话池状态（要求已认证主体）。"""
    principal = _resolve_principal(request)
    _require_scope(principal, "tools:read")
    topo = get_station_oam_gateway().query_station_oam("DSP TOPO", owner=principal.username)
    topo["session_pool"] = get_station_oam_gateway().get_session_pool_status()
    return topo


@app.get("/oam/logs/bundles")
def get_oam_log_bundles(request: Request) -> list[dict[str, Any]]:
    """列出内置脱敏现网四类离线日志巡检包。"""
    principal = _resolve_principal(request)
    _require_scope(principal, "tools:read")
    return list_offline_log_bundles()


@app.get("/oam/tickets")
def get_oam_issue_tickets(request: Request) -> list[dict[str, Any]]:
    """列出内置脱敏测试与现网反馈问题单。"""
    principal = _resolve_principal(request)
    _require_scope(principal, "tools:read")
    return list_issue_tickets()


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
def llm_ping(req: LLMPingRequest, request: Request) -> LLMResponse:
    """测试本地 Ollama/vLLM 或云端 Gemini 模型网关是否连通（需登录、Scope、配额、限流与出云 DLP 脱敏）。"""
    principal = _resolve_principal(request)
    if principal.role == "guest":
        raise HTTPException(status_code=403, detail="访客角色不允许调用模型网关探测接口。")
    _require_scope(principal, "chat")
    _enforce_demo_rate_limit(request)
    eff_provider, eff_model = _enforce_llm_budget(principal, req.model, provider=req.provider)
    guard = run_input_guardrail(req.prompt, redact_for_cloud=(eff_provider == "gemini"))
    if guard.blocked:
        raise HTTPException(status_code=400, detail=guard.reason)
    gateway = get_llm_gateway()
    with _acquire_llm_slot(), _reserve_llm_inflight(principal, max(64, len(guard.redacted_text) // 3 + 128)):
        try:
            resp = gateway.generate(guard.redacted_text, provider=eff_provider, model=eff_model)
            get_quota_manager().record_usage(
                principal,
                model=resp.model,
                input_tokens=resp.input_tokens or max(16, len(guard.redacted_text) // 3),
                output_tokens=resp.output_tokens or max(16, len(resp.text) // 3),
                cached_tokens=resp.cached_tokens,
            )
            return resp
        except Exception as exc:
            logger.exception("LLM ping failed")
            raise HTTPException(status_code=502, detail="模型网关探测失败，请检查后端日志。") from exc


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


@app.post("/rag/ingest", response_model=IngestReport)
def rag_ingest(req: RagIngestRequest, request: Request) -> IngestReport:
    """扫描 data/datasheets/*.pdf 并写入 Qdrant 向量库（破坏性全局重建仅限主控租户系统运维）。"""
    _require_system_operator(request)
    try:
        return get_rag_engine().ingest_directory(
            chunk_size=req.chunk_size,
            chunk_overlap=req.chunk_overlap,
            recreate=req.recreate,
        )
    except Exception as exc:
        logger.exception("RAG V1 ingest failed")
        raise HTTPException(status_code=500, detail="RAG V1 入库失败，请检查服务端日志。") from exc


@app.post("/rag/query", response_model=RagAnswer)
def rag_query(req: RagQueryRequest, request: Request) -> RagAnswer:
    """基于 V1 Baseline RAG 检索（无 Chunk 级 ACL 隔离，故仅限主控租户系统运维调试）。"""
    principal = _require_system_operator(request)
    _require_scope(principal, "rag")
    _enforce_demo_rate_limit(request)
    eff_provider, eff_model = _enforce_llm_budget(principal, req.model, provider=req.provider)
    guard = run_input_guardrail(req.question, redact_for_cloud=(eff_provider == "gemini"))
    if guard.blocked:
        raise HTTPException(status_code=400, detail=guard.reason)
    with _acquire_llm_slot(), _reserve_llm_inflight(principal, max(256, len(guard.redacted_text) // 3 + 256)):
        try:
            ans = get_rag_engine().query(
                guard.redacted_text,
                top_k=req.top_k,
                provider=eff_provider,
                model=eff_model,
            )
            get_quota_manager().record_usage(
                principal,
                model=ans.model,
                input_tokens=max(128, ans.total_tokens // 2),
                output_tokens=max(64, ans.total_tokens - max(128, ans.total_tokens // 2)),
            )
            return ans
        except Exception as exc:
            logger.exception("RAG V1 query failed")
            raise HTTPException(status_code=500, detail="RAG V1 检索问答失败。") from exc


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


@app.post("/rag/v2/ingest", response_model=IngestReport)
def rag_v2_ingest(req: RagV2IngestRequest, request: Request) -> IngestReport:
    """V2 全量入库（破坏性全局重建仅限主控租户系统运维）。"""
    _require_system_operator(request)
    try:
        return get_rag_v2_engine().ingest_directory(
            max_chunk_chars=req.max_chunk_chars,
            max_table_chars=req.max_table_chars,
            recreate=req.recreate,
        )
    except Exception as exc:
        logger.exception("RAG V2 ingest failed")
        raise HTTPException(status_code=500, detail="RAG V2 全量入库失败。") from exc


@app.post("/rag/v2/sync")
def rag_v2_sync(request: Request, force_recreate: bool = False) -> dict[str, Any]:
    """V2.1/V3 多源异构知识库 SHA-256 增量同步（全局同步仅限主控租户系统运维）。"""
    _require_system_operator(request)
    try:
        return get_rag_v2_engine().sync_knowledge_directories(
            force_rebuild=force_recreate
        ).model_dump(mode="json")
    except Exception as exc:
        logger.exception("RAG V2 sync failed")
        raise HTTPException(status_code=500, detail="RAG V2 增量同步失败。") from exc


@app.post("/rag/v3/retrieve")
def rag_v3_retrieve(req: RagV2QueryRequest, request: Request) -> dict[str, Any]:
    """纯检索端点：强制由可信认证 Principal 派生 ACLContext，并校验 rag Scope。"""
    principal = _resolve_principal(request)
    _require_scope(principal, "rag")
    _enforce_demo_rate_limit(request)
    acl = principal.to_acl_context()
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
            "acl_context": acl.model_dump(),
            "retrieve_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "hits": [h.model_dump(mode="json") for h in hits],
        }
    except Exception as exc:
        logger.exception("RAG V3 retrieve failed")
        raise HTTPException(status_code=500, detail="RAG V3 检索失败。") from exc


@app.post("/rag/v2/documents/upload", status_code=202)
async def upload_rag_document_outbox(
    request: Request,
    file: Annotated[UploadFile, File()],
    doc_type: Annotated[str, Form()] = "auto",
    security_level: Annotated[int | None, Form()] = None,
    allowed_depts: Annotated[str, Form()] = "",
) -> dict[str, Any]:
    """异步文档入库入口（非阻塞鉴权/限流、tools:write Scope、租户隔离、流式体积限制与安全级别钳制）。"""
    principal = await anyio.to_thread.run_sync(_resolve_principal, request)
    if principal.role not in ("engineer", "oncall_admin", "platform_admin"):
        raise HTTPException(status_code=403, detail=f"角色 '{principal.role}' 无权上传知识库文档。")
    _require_scope(principal, "tools:write")
    await anyio.to_thread.run_sync(_enforce_demo_rate_limit, request)

    filename = Path(file.filename or f"doc_{uuid.uuid4().hex[:8]}.txt").name
    if Path(filename).suffix.lower() not in SUPPORTED_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"不支持的文档格式 '{Path(filename).suffix}'，仅支持: {', '.join(SUPPORTED_EXTENSIONS)}",
        )
    raw = await _read_upload_bounded(file)
    if not raw:
        raise HTTPException(status_code=400, detail="上传文档为空。")

    settings = get_settings()
    inferred_depts, inferred_level = infer_document_acl(filename, doc_type)
    requested_depts = (
        [d.strip().lower() for d in allowed_depts.split(",") if d.strip()]
        if allowed_depts.strip()
        else inferred_depts
    )
    if principal.role != "platform_admin":
        allowed_scope = {principal.dept.lower(), "public"}
        final_depts = [d for d in requested_depts if d in allowed_scope] or [principal.dept.lower()]
    else:
        final_depts = requested_depts or ["public"]

    requested_level = security_level if security_level is not None else inferred_level
    final_level = max(0, min(principal.security_clearance, int(requested_level)))

    def _stage_and_enqueue() -> tuple[Path, dict[str, Any]]:
        staging_dir = settings.upload_staging_dir.resolve()
        staging_dir.mkdir(parents=True, exist_ok=True)
        staged = (staging_dir / f"{uuid.uuid4().hex[:8]}_{filename}").resolve()
        if not staged.is_relative_to(staging_dir):
            raise ValueError("Invalid upload filename.")
        staged.write_bytes(raw)
        try:
            job = get_trace_store().create_ingest_job_with_outbox(
                filename=filename,
                file_path=str(staged),
                doc_type=doc_type,
                security_level=final_level,
                allowed_depts=final_depts,
                tenant_id=principal.tenant_id,
            )
        except Exception:
            staged.unlink(missing_ok=True)
            raise
        return staged, job

    try:
        staged_path, job_info = await anyio.to_thread.run_sync(_stage_and_enqueue)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except OSError as exc:
        logger.exception("Document upload staging failed")
        raise HTTPException(status_code=503, detail="文档暂存存储不可用，请稍后重试。") from exc
    return {
        **job_info,
        "staged_path": staged_path.name,
        "security_level": final_level,
        "allowed_depts": final_depts,
        "instance_id": settings.instance_id,
    }


@app.get("/rag/v2/ingest-jobs")
def list_rag_ingest_jobs(request: Request, limit: int = 50) -> list[dict[str, Any]]:
    """只读查询异步文档入库 Outbox / DLQ 任务列表（仅管理员，按租户隔离且隐藏内部磁盘路径）。"""
    principal = _require_admin(request)
    jobs = get_trace_store().list_ingest_jobs(limit=min(max(1, limit), 200), tenant_id=principal.tenant_id)
    for item in jobs:
        item.pop("file_path", None)
    return jobs


@app.get("/rag/v2/ingest-jobs/{job_id}")
def get_rag_ingest_job(job_id: str, request: Request) -> dict[str, Any]:
    """查询异步文档入库任务状态（仅管理员，按租户隔离且隐藏内部磁盘路径）。"""
    principal = _require_admin(request)
    job = get_trace_store().get_ingest_job(job_id, tenant_id=principal.tenant_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"Ingest job '{job_id}' not found.")
    job.pop("file_path", None)
    return job


@app.post("/rag/v2/query", response_model=RagAnswer)
def rag_v2_query(req: RagV2QueryRequest, request: Request) -> RagAnswer:
    """基于 V2.1/V3 多源混合 RAG（强制可信身份 ACL + Scope + 配额 + 出云 DLP 脱敏 + 多维隔离缓存）。"""
    principal = _resolve_principal(request)
    _require_scope(principal, "rag")
    _enforce_demo_rate_limit(request)
    eff_provider, eff_model = _enforce_llm_budget(principal, req.model, provider=req.provider)
    guard = run_input_guardrail(req.question, redact_for_cloud=(eff_provider == "gemini"))
    if guard.blocked:
        raise HTTPException(status_code=400, detail=guard.reason)
    safe_q = guard.redacted_text
    acl = principal.to_acl_context()

    with _acquire_llm_slot(), _reserve_llm_inflight(principal, max(256, len(safe_q) // 3 + 256)):
        try:
            ans = get_rag_v2_engine().query(
                safe_q,
                top_k=req.top_k,
                use_reranker=req.use_reranker,
                use_cache=req.use_cache,
                doc_types=req.doc_types,
                subsystems=req.subsystems,
                chip_models=req.chip_models,
                provider=eff_provider,
                model=eff_model,
                acl_context=acl,
            )
            if not ans.cache_hit:
                in_tok = max(64, ans.total_tokens // 2) if ans.total_tokens else max(64, len(safe_q) // 3)
                out_tok = max(32, ans.total_tokens - in_tok) if ans.total_tokens else max(32, len(ans.answer) // 3)
                get_quota_manager().record_usage(
                    principal,
                    model=ans.model,
                    input_tokens=in_tok,
                    output_tokens=out_tok,
                )
            ans.trace_id = get_trace_store().save_trace(
                endpoint="/rag/v2/query",
                provider=ans.provider,
                model=ans.model,
                latency_ms=ans.retrieve_ms + ans.generate_ms,
                total_tokens=ans.total_tokens,
                cache_hit=ans.cache_hit,
                input_summary=safe_q,
                output_summary=ans.answer,
                detail={"citations": [f"{c.source_file} P.{c.page}" for c in ans.citations]},
                tenant_id=principal.tenant_id,
                owner_user_id=principal.user_id,
            )
            return ans
        except Exception as exc:
            logger.exception("RAG V2 query failed")
            raise HTTPException(status_code=500, detail="RAG V2 问答失败，请检查服务端日志。") from exc


@app.post("/rag/v2/query/stream")
def rag_v2_query_stream(req: RagV2QueryRequest, request: Request) -> StreamingResponse:
    """SSE 真流式 V2.1/V3 RAG 问答接口：强制可信 Principal ACL、Scope、配额、出云 DLP 与前置并发槽位获取。"""
    principal = _resolve_principal(request)
    _require_scope(principal, "rag")
    _enforce_demo_rate_limit(request)
    last_event_id = request.headers.get("last-event-id", "").strip()
    redis_layer = get_redis_layer()

    is_replay = bool(last_event_id and req.run_id)
    if is_replay and req.run_id:
        if not redis_layer.verify_sse_owner(
            req.run_id,
            tenant_id=principal.tenant_id,
            user_id=principal.user_id,
            is_admin=can_manage_iam(principal),
        ):
            raise HTTPException(status_code=403, detail="无权续传其他用户的 SSE 流。")
        run_id = req.run_id
        eff_provider, eff_model = _resolve_effective_provider_model(req.provider, req.model)
        safe_q = req.question
    else:
        eff_provider, eff_model = _enforce_llm_budget(principal, req.model, provider=req.provider)
        guard = run_input_guardrail(req.question, redact_for_cloud=(eff_provider == "gemini"))
        if guard.blocked:
            raise HTTPException(status_code=400, detail=guard.reason)
        safe_q = guard.redacted_text
        run_id = f"run_{uuid.uuid4().hex[:12]}"
        redis_layer.register_sse_owner(run_id, tenant_id=principal.tenant_id, user_id=principal.user_id)
    acl = principal.to_acl_context()

    slot_lock = threading.Lock()
    slot_held = False
    cancel_token = None
    if not is_replay:
        _acquire_llm_slot_now()
        slot_held = True
        cancel_token = get_cancel_registry().create(
            run_id, tenant_id=principal.tenant_id, user_id=principal.user_id
        )

    def _release_slot() -> None:
        nonlocal slot_held
        with slot_lock:
            if slot_held:
                slot_held = False
                _LLM_SEMAPHORE.release()

    def _event_gen():
        nonlocal slot_held
        done_billed = False
        started_llm = False
        cache_hit_flag = False
        streamed_chars = 0
        seen_model = eff_model
        est_reserve = max(256, len(safe_q) // 3 + 128)
        reserve_day: str | None = None
        reserved_toks = 0
        try:
            if is_replay:
                replayed = redis_layer.replay_sse_events(run_id, last_event_id=last_event_id)
                for frame in replayed:
                    yield _format_sse(frame["event"], frame["data"], event_id=frame["id"])
                return

            try:
                reserve_day, reserved_toks = get_quota_manager().check_and_reserve_inflight(principal, est_reserve)
            except QuotaExceededError as qerr:
                yield _format_sse("error", {"event": "error", "code": 429, "message": str(qerr)})
                return

            started_llm = True
            for item in get_rag_v2_engine().query_stream(
                safe_q,
                top_k=req.top_k,
                use_reranker=req.use_reranker,
                use_cache=req.use_cache,
                doc_types=req.doc_types,
                subsystems=req.subsystems,
                chip_models=req.chip_models,
                provider=eff_provider,
                model=eff_model,
                acl_context=acl,
            ):
                if cancel_token is not None and cancel_token.is_cancelled():
                    break
                ev = item["event"]
                item["run_id"] = run_id
                if item.get("model"):
                    seen_model = str(item["model"])
                if item.get("cache_hit"):
                    cache_hit_flag = True
                if ev == "token":
                    streamed_chars += len(str(item.get("delta") or ""))
                if ev == "done":
                    if not item.get("cache_hit"):
                        ans_txt = str(item.get("answer", ""))
                        get_quota_manager().record_usage(
                            principal,
                            model=str(item.get("model") or seen_model),
                            input_tokens=max(64, len(safe_q) // 3),
                            output_tokens=max(32, len(ans_txt) // 3),
                        )
                    done_billed = True
                    tid = get_trace_store().save_trace(
                        endpoint="/rag/v2/query/stream",
                        provider=str(item.get("provider", "local")),
                        model=str(item.get("model", "")),
                        latency_ms=float(item.get("retrieve_ms", 0))
                        + float(item.get("generate_ms", 0)),
                        cache_hit=bool(item.get("cache_hit", False)),
                        input_summary=safe_q,
                        output_summary=str(item.get("answer", "")),
                        detail={"ttft_ms": item.get("ttft_ms", 0), "run_id": run_id},
                        tenant_id=principal.tenant_id,
                        owner_user_id=principal.user_id,
                    )
                    item["trace_id"] = tid
                ev_id = redis_layer.publish_sse_event(run_id, ev, item)
                yield _format_sse(ev, item, event_id=ev_id)
        except HTTPException as exc:
            yield _format_sse("error", {"event": "error", "code": exc.status_code, "message": exc.detail})
        except Exception:
            logger.exception("RAG v2 SSE stream failed (run_id=%s)", run_id)
            yield _format_sse("error", {"event": "error", "code": 500, "message": "流式检索生成异常，请稍后重试。"})
        finally:
            if reserve_day is not None and reserved_toks > 0:
                get_quota_manager().release_inflight(principal, reserved_toks, day=reserve_day)
            if not done_billed and not cache_hit_flag and (started_llm or streamed_chars > 0):
                try:
                    get_quota_manager().record_usage(
                        principal,
                        model=seen_model,
                        input_tokens=max(64, len(safe_q) // 3),
                        output_tokens=max(16, streamed_chars // 3),
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.debug("Fallback RAG SSE billing skipped: %s", exc)
            if cancel_token is not None:
                get_cancel_registry().release(run_id)
            _release_slot()

    return _ManagedStreamingResponse(
        _event_gen(),
        on_close=_release_slot,
        on_disconnect=lambda: get_cancel_registry().cancel(
            run_id, tenant_id=principal.tenant_id, user_id=principal.user_id, is_admin=True
        ),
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
    """SSE 断线重连补发端点：强制校验流归属权，严禁跨用户窃听 SSE 帧。"""
    principal = _resolve_principal(request)
    if not (has_scope(principal, "chat") or has_scope(principal, "rag")):
        raise HTTPException(status_code=403, detail="当前令牌缺少 chat 或 rag 作用域，无权续传 SSE 流。")
    _enforce_demo_rate_limit(request)
    redis_layer = get_redis_layer()
    if not redis_layer.verify_sse_owner(
        run_id,
        tenant_id=principal.tenant_id,
        user_id=principal.user_id,
        is_admin=can_manage_iam(principal),
    ):
        raise HTTPException(status_code=403, detail="无权重放其他用户或不存在归属记录的 SSE 流。")
    cursor = request.headers.get("last-event-id", "").strip() or last_event_id.strip() or "0-0"
    events = redis_layer.replay_sse_events(run_id, last_event_id=cursor)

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


def _persist_diagnosis_trace_and_memory(
    report: DiagnosisReport,
    session_id: str | None,
    *,
    principal: Principal | None = None,
) -> str:
    store = get_trace_store()
    tenant_id = principal.tenant_id if principal else "default"
    owner_user_id = principal.user_id if principal else "u_oncall"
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
        tenant_id=tenant_id,
        owner_user_id=owner_user_id,
    )
    if session_id:
        anchor = (
            f"场景={report.scenario_id}({report.scenario_title}) | "
            f"根因={report.diagnosis.root_device}/{report.diagnosis.root_category} | "
            f"结论={report.diagnosis.root_cause_summary} | "
            f"异常寄存器={json.dumps([r.get('anomalies', []) for r in report.decoded_registers], ensure_ascii=False)}"
        )
        store.append_turn(
            session_id,
            "system_context",
            anchor,
            tenant_id=tenant_id,
            owner_user_id=owner_user_id,
        )
    return trace_id


@app.post("/agent/diagnose", response_model=DiagnosisReport)
def agent_diagnose(req: AgentDiagnoseRequest, request: Request) -> DiagnosisReport:
    """触发 LangGraph 状态机执行端到端告警诊断（强制认证、Scope、配额、会话与租户归属校验）。"""
    principal = _resolve_principal(request)
    _require_scope(principal, "chat")
    _require_scope(principal, "tools:read")
    _require_scope(principal, "rag")
    _enforce_demo_rate_limit(request)
    if req.require_approval and principal.role in ("guest", "viewer"):
        raise HTTPException(status_code=403, detail=f"角色 '{principal.role}' 无权创建写操作审批工单。")
    eff_provider, eff_model = _enforce_llm_budget(principal, req.model, provider=req.provider)
    if req.scenario_id not in SCENARIOS:
        raise HTTPException(status_code=404, detail=f"Scenario '{req.scenario_id}' not found.")
    if req.session_id:
        _validate_session_ownership(req.session_id, principal, allow_admin=False)
    if req.thread_id:
        # 严格禁止复用任意已存在 thread_id（防同租户审批掉包、终态工单回滚与跨租户存在性预言机）
        existing_ticket = get_trace_store().get_approval_ticket(req.thread_id)
        if existing_ticket is not None:
            raise HTTPException(status_code=409, detail="该 thread_id 已存在或不可复用，请使用新的 thread_id 或留空由服务端自动生成。")
    acl = principal.to_acl_context()
    target_sid = req.session_id or f"diag_{principal.user_id}_{req.scenario_id}"
    with _acquire_llm_slot(), _reserve_llm_inflight(principal, 512):
        try:
            report = get_diagnosis_agent().diagnose(
                req.scenario_id,
                provider=eff_provider,
                model=eff_model,
                max_retries=req.max_retries,
                thread_id=req.thread_id,
                require_approval=req.require_approval,
                acl_context=acl,
            )
            get_quota_manager().record_usage(
                principal,
                model=report.model,
                input_tokens=380,
                output_tokens=max(120, len(report.diagnosis.root_cause_summary) // 2),
            )
            _persist_diagnosis_trace_and_memory(report, target_sid, principal=principal)
            return report
        except Exception as exc:
            logger.exception("Agent diagnosis failed")
            raise HTTPException(status_code=500, detail="单板诊断状态机执行失败。") from exc


@app.post("/agent/diagnose/{thread_id}/resume", response_model=DiagnosisReport)
def agent_diagnose_resume(
    thread_id: str,
    req: AgentApprovalResumeRequest,
    request: Request,
) -> DiagnosisReport:
    """从 PostgreSQL Checkpoint 恢复高危写修复流程（强制校验审批人角色、tools:write Scope 与租户归属）。"""
    principal = _resolve_principal(request)
    if principal.role not in ("oncall_admin", "platform_admin") or not has_scope(principal, "tools:write"):
        raise HTTPException(
            status_code=403,
            detail=f"角色 '{principal.role}' 或当前令牌缺少 tools:write 作用域，无权审批高危硬件写操作。",
        )
    _enforce_demo_rate_limit(request)
    try:
        report = get_diagnosis_agent().resume_approval(
            thread_id,
            approved=req.approved,
            approver=principal.username,
            approver_role=principal.role,
            tenant_id=principal.tenant_id,
            idempotency_key=req.idempotency_key,
            reason=req.reason,
        )
        _persist_diagnosis_trace_and_memory(report, f"diag_{principal.user_id}_{thread_id}", principal=principal)
        return report
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Approval resume failed")
        raise HTTPException(status_code=500, detail="审批恢复执行失败，请检查服务端日志。") from exc


@app.get("/agent/approvals")
def list_agent_approvals(request: Request, limit: int = 30) -> list[dict[str, Any]]:
    """查询持久化的人工审批工单列表（仅管理员可访问，按租户隔离）。"""
    principal = _require_admin(request)
    return get_trace_store().list_approval_tickets(
        limit=min(max(1, limit), 100),
        tenant_id=principal.tenant_id,
    )


@app.post("/agent/diagnose/stream")
def agent_diagnose_stream(req: AgentDiagnoseRequest, request: Request) -> StreamingResponse:
    """SSE 实时推送 LangGraph 诊断状态机进度（认证、Scope、配额、会话/thread_id 租户归属校验与前置并发槽位）。"""
    principal = _resolve_principal(request)
    _require_scope(principal, "chat")
    _require_scope(principal, "tools:read")
    _require_scope(principal, "rag")
    _enforce_demo_rate_limit(request)
    if req.require_approval and principal.role in ("guest", "viewer"):
        raise HTTPException(status_code=403, detail=f"角色 '{principal.role}' 无权创建写操作审批工单。")
    last_event_id = request.headers.get("last-event-id", "").strip()
    redis_layer = get_redis_layer()
    target_sid = req.session_id or f"diag_{principal.user_id}_{req.scenario_id}"

    is_replay = bool(last_event_id and req.run_id)
    if is_replay and req.run_id:
        if not redis_layer.verify_sse_owner(
            req.run_id,
            tenant_id=principal.tenant_id,
            user_id=principal.user_id,
            is_admin=can_manage_iam(principal),
        ):
            raise HTTPException(status_code=403, detail="无权续传其他用户的 SSE 流。")
        run_id = req.run_id
        eff_provider, eff_model = _resolve_effective_provider_model(req.provider, req.model)
    else:
        eff_provider, eff_model = _enforce_llm_budget(principal, req.model, provider=req.provider)
        if req.scenario_id not in SCENARIOS:
            raise HTTPException(status_code=404, detail=f"Scenario '{req.scenario_id}' not found.")
        if req.session_id:
            _validate_session_ownership(req.session_id, principal, allow_admin=False)
        if req.thread_id:
            existing_ticket = get_trace_store().get_approval_ticket(req.thread_id)
            if existing_ticket is not None:
                raise HTTPException(status_code=409, detail="该 thread_id 已存在或不可复用，请使用新的 thread_id 或留空由服务端自动生成。")
        run_id = f"run_{uuid.uuid4().hex[:12]}"
        redis_layer.register_sse_owner(run_id, tenant_id=principal.tenant_id, user_id=principal.user_id)
    acl = principal.to_acl_context()

    slot_lock = threading.Lock()
    slot_held = False
    cancel_token = None
    if not is_replay:
        _acquire_llm_slot_now()
        slot_held = True
        cancel_token = get_cancel_registry().create(
            run_id, tenant_id=principal.tenant_id, user_id=principal.user_id
        )

    def _release_slot() -> None:
        nonlocal slot_held
        with slot_lock:
            if slot_held:
                slot_held = False
                _LLM_SEMAPHORE.release()

    def _event_gen():
        nonlocal slot_held
        done_billed = False
        started_agent = False
        streamed_chars = 0
        reserve_day: str | None = None
        reserved_toks = 0
        try:
            if is_replay:
                replayed = redis_layer.replay_sse_events(run_id, last_event_id=last_event_id)
                for frame in replayed:
                    yield _format_sse(frame["event"], frame["data"], event_id=frame["id"])
                return

            try:
                reserve_day, reserved_toks = get_quota_manager().check_and_reserve_inflight(principal, 512)
            except QuotaExceededError as qerr:
                yield _format_sse("error", {"event": "error", "code": 429, "message": str(qerr)})
                return

            started_agent = True
            for item in get_diagnosis_agent().diagnose_stream(
                req.scenario_id,
                provider=eff_provider,
                model=eff_model,
                max_retries=req.max_retries,
                thread_id=req.thread_id,
                require_approval=req.require_approval,
                acl_context=acl,
                session_id=target_sid,
            ):
                if cancel_token is not None and cancel_token.is_cancelled():
                    break
                ev = item["event"]
                item["run_id"] = run_id
                if ev in ("token", "node", "step"):
                    streamed_chars += len(str(item.get("delta") or item.get("summary") or ""))
                if ev == "done":
                    report = DiagnosisReport.model_validate(item["report"])
                    get_quota_manager().record_usage(
                        principal,
                        model=report.model,
                        input_tokens=380,
                        output_tokens=max(120, len(report.diagnosis.root_cause_summary) // 2),
                    )
                    done_billed = True
                    tid = _persist_diagnosis_trace_and_memory(report, target_sid, principal=principal)
                    item["trace_id"] = tid
                ev_id = redis_layer.publish_sse_event(run_id, ev, item)
                yield _format_sse(ev, item, event_id=ev_id)
        except HTTPException as exc:
            yield _format_sse("error", {"event": "error", "code": exc.status_code, "message": exc.detail})
        except Exception:
            logger.exception("Diagnosis SSE stream failed (run_id=%s)", run_id)
            yield _format_sse("error", {"event": "error", "code": 500, "message": "流式诊断执行异常，请稍后重试。"})
        finally:
            if reserve_day is not None and reserved_toks > 0:
                get_quota_manager().release_inflight(principal, reserved_toks, day=reserve_day)
            if not done_billed and started_agent:
                try:
                    get_quota_manager().record_usage(
                        principal,
                        model=eff_model,
                        input_tokens=380,
                        output_tokens=max(32, streamed_chars // 3),
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.debug("Fallback diagnosis SSE billing skipped: %s", exc)
            if cancel_token is not None:
                get_cancel_registry().release(run_id)
            _release_slot()

    return _ManagedStreamingResponse(
        _event_gen(),
        on_close=_release_slot,
        on_disconnect=lambda: get_cancel_registry().cancel(
            run_id, tenant_id=principal.tenant_id, user_id=principal.user_id, is_admin=True
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "X-Run-Id": run_id,
        },
    )


@app.post("/agent/followup")
def agent_followup(req: AgentFollowupRequest, request: Request) -> dict[str, Any]:
    """基于持久化长短期记忆与滑动窗口裁剪的多轮故障排查追问接口（强制认证、Scope、配额、出云 DLP 与会话隔离）。"""
    principal = _resolve_principal(request)
    _require_scope(principal, "chat")
    _require_scope(principal, "tools:read")
    _require_scope(principal, "rag")
    _enforce_demo_rate_limit(request)
    eff_provider, eff_model = _enforce_llm_budget(principal, req.model, provider=req.provider)
    guard = run_input_guardrail(req.question, redact_for_cloud=(eff_provider == "gemini"))
    if guard.blocked:
        raise HTTPException(status_code=400, detail=guard.reason)
    safe_q = guard.redacted_text
    _validate_session_ownership(req.session_id, principal, allow_admin=False)
    acl = principal.to_acl_context()
    with _acquire_llm_slot(), _reserve_llm_inflight(principal, max(256, len(safe_q) // 3 + 128)):
        try:
            res = get_diagnosis_agent().followup(
                req.session_id,
                safe_q,
                get_trace_store(),
                provider=eff_provider,
                model=eff_model,
                acl_context=acl,
                owner_user_id=principal.user_id,
                role=principal.role,
            )
            get_quota_manager().record_usage(
                principal,
                model=str(res.get("model") or eff_model),
                input_tokens=max(64, len(safe_q) // 3),
                output_tokens=max(32, len(str(res.get("answer") or "")) // 3),
            )
            res["trace_id"] = get_trace_store().save_trace(
                endpoint="/agent/followup",
                provider=res["provider"],
                model=res["model"],
                latency_ms=res["latency_ms"],
                input_summary=f"[{req.session_id}] {safe_q}",
                output_summary=res["answer"],
                detail=res,
                tenant_id=principal.tenant_id,
                owner_user_id=principal.user_id,
            )
            return res
        except Exception as exc:
            logger.exception("Agent followup failed")
            raise HTTPException(status_code=500, detail="故障追问处理失败。") from exc


# ==================== 生产可观测性（Trace 审计 / 事故列表）与安全护栏调试接口 ====================


@app.get("/ops/traces", response_model=list[TraceRecord])
def list_ops_traces(request: Request, limit: int = 20) -> list[TraceRecord]:
    """查询持久化的最近请求审计 Trace 列表（仅管理员，按租户隔离）。"""
    principal = _require_admin(request)
    return get_trace_store().list_recent_traces(
        limit=min(max(1, limit), 100),
        tenant_id=principal.tenant_id,
    )


@app.get("/ops/traces/{trace_id}", response_model=TraceRecord)
def get_ops_trace_detail(trace_id: str, request: Request) -> TraceRecord:
    """按 trace_id 回溯完整推理与核验明细（仅管理员，按租户隔离）。"""
    principal = _require_admin(request)
    rec = get_trace_store().get_trace(trace_id, tenant_id=principal.tenant_id)
    if rec is None:
        raise HTTPException(status_code=404, detail=f"Trace '{trace_id}' not found.")
    return rec


@app.get("/ops/incidents")
def list_ops_incidents(request: Request, limit: int = 50) -> list[dict[str, Any]]:
    """查询 Kafka alarm-worker 实时聚合去噪并落盘的单板告警事故单（仅管理员，按租户隔离）。"""
    principal = _require_admin(request)
    return get_trace_store().list_incidents(
        limit=min(max(1, limit), 200),
        tenant_id=principal.tenant_id,
    )


@app.get("/ops/overview")
def get_ops_overview(request: Request) -> dict[str, Any]:
    """只读 Harness 全局可观测性聚合指标（无条件强制校验 admin 权限与 scope）。"""
    principal = _require_admin(request)
    _enforce_demo_rate_limit(request)
    settings = get_settings()
    redis_layer = get_redis_layer()
    store = get_trace_store()
    stats = store.get_ops_overview_stats(tenant_id=principal.tenant_id)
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
        "audit_sink": (
            get_audit_sink().get_stats()
            if is_system_operator(principal, system_tenant=settings.system_admin_tenant)
            else {"restricted": True}
        ),
        "sandbox_backend": _get_sandbox_executor().backend_name,
        "oidc_configured": get_auth_service().oidc_provider.configured,
        "runtime_mcp_servers": store.list_runtime_mcp_servers(
            tenant_id=principal.tenant_id,
            user_id=principal.user_id,
            include_all_tenant=can_manage_iam(principal),
        ),
        "tool_checkpoints": store.list_tool_checkpoints(limit=30, tenant_id=principal.tenant_id),
        "observability_links": {
            "grafana": settings.observability_grafana_url,
            "jaeger": settings.observability_jaeger_url,
            "prometheus": settings.observability_prometheus_url,
        },
    }


@app.get("/ops/tool-checkpoints")
def list_ops_tool_checkpoints(request: Request, limit: int = 40) -> list[dict[str, Any]]:
    """只读审计视图：查询跨插件通用高危工具审批历史（无条件强制校验 admin 权限与 scope）。"""
    principal = _require_admin(request)
    return get_trace_store().list_tool_checkpoints(
        limit=min(max(1, limit), 100),
        tenant_id=principal.tenant_id,
    )


# ==================== v4.0 企业级双模真鉴权（JWT / API Key）与静态 IAM 治理接口 ====================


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


def _auth_payload(principal: Principal, token: str | None = None) -> dict[str, Any]:
    settings = get_settings()
    pol = get_role_policy(principal.role)
    quota_snap = (
        get_quota_manager().get_principal_quota_snapshot(principal)
        if principal.role != "guest"
        else {"tenant_limit": settings.default_tenant_daily_tokens, "user_limit": settings.default_user_daily_tokens}
    )
    body: dict[str, Any] = {
        "auth_mode": settings.auth_mode,
        "oidc_configured": get_auth_service().oidc_provider.configured,
        "principal": principal.model_dump(),
        "policy": pol.model_dump(),
        "quota": quota_snap,
    }
    if token:
        body["token"] = token
    if settings.auth_mode == "demo_impersonate":
        body["demo_accounts"] = [
            {"username": "oncall_lead", "label": "🛡️ 值班专家 · L2 全插件 + 高危审批", "role": "oncall_admin"},
            {"username": "rf_eng", "label": "🔧 射频研发 · L2 本部门 + 个人沙箱", "role": "engineer"},
            {"username": "guest_user", "label": "👤 外部访客 · L0 公开只读", "role": "guest"},
        ]
    return body


@app.post("/auth/login")
def auth_login(req: AuthLoginRequest, request: Request, response: Response) -> dict[str, Any]:
    _enforce_login_rate_limit(request, req.username)
    if not _LOGIN_PBKDF2_SEMAPHORE.acquire(timeout=5.0):
        raise HTTPException(status_code=503, detail="认证服务繁忙，请稍后重试。", headers={"Retry-After": "2"})
    try:
        res = get_auth_service().login(req.username, req.password)
    finally:
        _LOGIN_PBKDF2_SEMAPHORE.release()
    if res is None:
        _record_login_failure(request, req.username)
        raise HTTPException(status_code=401, detail="用户名或密码错误，或账号已停用。")
    principal, token = res
    _set_auth_cookie(request, response, token)
    return _auth_payload(principal, token)


@app.post("/auth/oidc/exchange")
def auth_oidc_exchange(req: OidcExchangeRequest, request: Request, response: Response) -> dict[str, Any]:
    """企业 OIDC / SSO ID Token 验签并换签会话 JWT（按客户端 IP 限流，不共享全局账号桶避免单攻击者 DoS）。"""
    _enforce_login_rate_limit(request, "", check_account=False)
    svc = get_auth_service()
    if not svc.oidc_provider.configured:
        raise HTTPException(status_code=501, detail="OIDC_ISSUER_URL 未配置，当前未开启企业 SSO。")
    res = svc.oidc_exchange(req.id_token)
    if res is None:
        _record_login_failure(request, "", record_account=False)
        raise HTTPException(status_code=401, detail="OIDC ID Token 验签失败、已过期、重放、租户未放行或账号已禁用。")
    principal, token = res
    _set_auth_cookie(request, response, token)
    return _auth_payload(principal, token)


@app.post("/auth/logout")
def auth_logout(request: Request, response: Response) -> dict[str, bool]:
    _enforce_demo_rate_limit(request)
    auth_svc = get_auth_service()
    tok = _extract_bearer_token(request)
    if tok:
        auth_svc.revoke_jwt(tok)
    cookie_tok = (request.cookies.get("boardops_token") or "").strip()
    if cookie_tok and cookie_tok != tok:
        auth_svc.revoke_jwt(cookie_tok)
    response.delete_cookie(
        "boardops_token",
        httponly=True,
        secure=_is_https_request(request),
        samesite="lax",
    )
    return {"logged_out": True}


@app.post("/auth/demo-bootstrap")
@app.post("/auth/demo-switch")
def auth_demo_switch(req: DemoSwitchRequest, request: Request, response: Response) -> dict[str, Any]:
    if get_settings().auth_mode != "demo_impersonate":
        raise HTTPException(status_code=404, detail="Demo role switch is disabled when AUTH_MODE=required.")
    _enforce_login_rate_limit(request, req.username, check_account=False)
    res = get_auth_service().demo_switch(req.username)
    if res is None:
        raise HTTPException(status_code=400, detail=f"无效或禁止免密切换的演示账号：{req.username}")
    principal, token = res
    _set_auth_cookie(request, response, token)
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
    if principal.auth_method == "api_key" and not can_manage_iam(principal):
        raise HTTPException(status_code=403, detail="禁止使用非 iam:write API Key 枚举密钥列表，请使用交互会话登录。")
    return get_trace_store().list_api_keys(tenant_id=principal.tenant_id, user_id=principal.user_id)


@app.post("/auth/api-keys")
def create_my_api_key(req: ApiKeyCreateRequest, request: Request) -> dict[str, Any]:
    principal = _resolve_principal(request)
    _enforce_demo_rate_limit(request)
    if principal.role == "guest":
        raise HTTPException(status_code=403, detail="访客角色不允许签发 API Key。")
    if principal.auth_method == "api_key" and not can_manage_iam(principal):
        raise HTTPException(status_code=403, detail="禁止使用非 iam:write API Key 递归签发新 API Key，请使用交互会话登录。")
    try:
        return get_auth_service().create_user_api_key(principal, name=req.name, scopes=req.scopes)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/auth/api-keys/{key_id}")
def revoke_my_api_key(key_id: str, request: Request) -> dict[str, Any]:
    principal = _resolve_principal(request)
    _enforce_demo_rate_limit(request)
    if principal.auth_method == "api_key" and not can_manage_iam(principal):
        raise HTTPException(status_code=403, detail="禁止使用普通 API Key 吊销密钥，请使用交互会话或 iam:write 权限。")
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
    _enforce_demo_rate_limit(request)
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
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.warning("IAM create user failed: %s", exc)
        raise HTTPException(status_code=400, detail="创建用户失败（用户名可能已存在或参数非法）。") from exc


@app.patch("/iam/users/{user_id}")
def iam_update_user(user_id: str, req: IamUserUpdateRequest, request: Request) -> dict[str, Any]:
    admin = _require_platform_admin(request)
    _enforce_demo_rate_limit(request)
    try:
        updated = get_auth_service().update_user_by_admin(
            admin,
            user_id,
            role=req.role,
            dept=req.dept,
            security_clearance=req.security_clearance,
            quota_daily_tokens=req.quota_daily_tokens,
            is_active=req.is_active,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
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
    admin = _require_system_operator(request)
    _enforce_demo_rate_limit(request)
    t_row = get_trace_store().get_tenant(admin.tenant_id) or {"name": "Default Org", "allowed_models": ["*"]}
    updated = get_trace_store().upsert_tenant(
        tenant_id=admin.tenant_id,
        name=t_row["name"],
        quota_rpm=max(0, req.quota_rpm),
        quota_daily_tokens=max(0, req.quota_daily_tokens),
        allowed_models=t_row.get("allowed_models") if t_row.get("allowed_models") is not None else ["*"],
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
    name: str = Field(min_length=1, max_length=128)
    url: str = Field(min_length=1, max_length=2048)
    owner_scope: str = Field(default="user", max_length=16)  # "user" | "tenant"
    default_risk_level: str = Field(default="read", max_length=16)  # "read" | "write"
    auth_headers: dict[str, str] | None = None


@app.get("/plugins/mcp")
def list_runtime_mcp(request: Request) -> list[dict[str, Any]]:
    principal = _resolve_principal(request)
    pol = get_role_policy(principal.role)
    if not (pol.allow_external_mcp_user or pol.allow_external_mcp_tenant) or not (
        has_scope(principal, "tools:read") or has_scope(principal, "mcp:connect")
    ):
        return []
    return get_trace_store().list_runtime_mcp_servers(
        tenant_id=principal.tenant_id,
        user_id=principal.user_id,
        include_all_tenant=can_manage_iam(principal),
    )


@app.post("/plugins/mcp/connect")
def connect_runtime_mcp(req: RuntimeMCPConnectRequest, request: Request) -> dict[str, Any]:
    principal = _resolve_principal(request)
    _enforce_demo_rate_limit(request)
    scope = "tenant" if req.owner_scope == "tenant" else "user"
    if not can_connect_external_mcp(principal, scope):
        raise HTTPException(
            status_code=403,
            detail=f"角色 '{principal.role}' 无权接入作用域为 '{scope}' 的外部 MCP Server。",
        )
    if req.auth_headers is not None and (
        len(req.auth_headers) > 16 or sum(len(str(k)) + len(str(v)) for k, v in req.auth_headers.items()) > 4096
    ):
        raise HTTPException(status_code=400, detail="外部 MCP 自定义鉴权头不得超过 16 项或 4 KiB。")
    if req.default_risk_level not in ("read", "write"):
        raise HTTPException(status_code=400, detail="default_risk_level 仅支持 'read' 或 'write'。")
    try:
        # 接入态与运行态统一遵循显式 MCP_ALLOW_PRIVATE_HOSTS 白名单，禁止管理员绕过白名单探测内网集群
        return get_mcp_hub().connect_runtime_server(
            name=req.name,
            url=req.url,
            owner_scope=scope,
            tenant_id=principal.tenant_id,
            owner_user_id=principal.user_id,
            default_risk_level=req.default_risk_level,
            auth_headers=req.auth_headers,
            allow_private=False,
        )
    except ValueError as exc:
        get_audit_sink().emit(
            "ssrf_blocked",
            {
                "tenant_id": principal.tenant_id,
                "actor": principal.username,
                "url": sanitize_url_for_log(req.url),
                "reason": str(exc),
            },
            severity="high",
        )
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.warning("External MCP connect probe failed (%s): %s", sanitize_url_for_log(req.url), exc)
        raise HTTPException(status_code=502, detail="无法探测目标外部 MCP Server，请检查服务连通性与鉴权配置。") from exc


@app.delete("/plugins/mcp/{server_id}")
def delete_runtime_mcp(server_id: str, request: Request) -> dict[str, Any]:
    principal = _resolve_principal(request)
    _enforce_demo_rate_limit(request)
    if not (has_scope(principal, "mcp:connect") or has_scope(principal, "tools:write") or can_manage_iam(principal)):
        raise HTTPException(status_code=403, detail="当前令牌缺少 mcp:connect 或 tools:write 作用域。")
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
def get_selectable_models(request: Request) -> dict[str, Any]:
    """返回受鉴权且按租户 allowed_models 白名单过滤的可选模型目录，供对话台 Model Picker 使用。"""
    principal = _resolve_principal(request)
    catalog = list_available_models(get_settings())
    qm = get_quota_manager()
    filtered_models = [
        m for m in catalog.get("models", []) if qm.is_model_allowed(principal, str(m.get("id") or m.get("model") or ""))
    ]
    return {**catalog, "models": filtered_models}


class UserPluginSettingsUpdateRequest(BaseModel):
    default_enabled_plugins: list[str] | None = None
    disabled_tools: list[str] | None = None
    plugin_configs: dict[str, dict[str, Any]] | None = None
    expected_revision: int | None = Field(default=None, ge=0)


@app.get("/plugins/settings")
def get_user_plugin_settings_endpoint(request: Request) -> dict[str, Any]:
    """读取当前认证用户的持久化插件默认开关、细粒度禁用工具与参数配置（带 revision 版本号）。"""
    from boardops.harness.plugin_settings import BUILTIN_CONFIG_SCHEMAS, PLUGIN_CONFIG_SCHEMAS

    principal = _resolve_principal(request)
    store = get_trace_store()
    saved = store.get_user_plugin_settings(
        tenant_id=principal.tenant_id,
        owner_user_id=principal.user_id,
        role=principal.role,
    )
    return {
        **saved,
        "builtin_schemas": BUILTIN_CONFIG_SCHEMAS,
        "plugin_schemas": PLUGIN_CONFIG_SCHEMAS,
    }


@app.put("/plugins/settings")
def save_user_plugin_settings_endpoint(
    req: UserPluginSettingsUpdateRequest,
    request: Request,
) -> dict[str, Any]:
    """保存当前认证用户的持久化插件默认开关、细粒度禁用工具与参数配置（revision 乐观锁防并发覆盖）。"""
    principal = _resolve_principal(request)
    _require_scope(principal, "chat")
    reg = get_plugin_registry()
    raw_plugins = reg.list_public_metadata()
    permitted_set = {p["name"] for p in raw_plugins if can_use_plugin(principal, p["name"], p["access_mode"])}

    update_default = "default_enabled_plugins" in req.model_fields_set
    filtered_enabled: list[str] | None = None
    if update_default and req.default_enabled_plugins is not None:
        filtered_enabled = [p for p in req.default_enabled_plugins if p in permitted_set]

    store = get_trace_store()
    try:
        saved = store.save_user_plugin_settings(
            tenant_id=principal.tenant_id,
            owner_user_id=principal.user_id,
            role=principal.role,
            default_enabled_plugins=filtered_enabled,
            update_default_enabled=update_default,
            disabled_tools=req.disabled_tools if "disabled_tools" in req.model_fields_set else None,
            plugin_configs=req.plugin_configs if "plugin_configs" in req.model_fields_set else None,
            expected_revision=req.expected_revision,
        )
    except ValueError as exc:
        if str(exc).startswith("REVISION_CONFLICT"):
            raise HTTPException(
                status_code=409,
                detail="插件配置已被其他窗口修改，请刷新后重试。",
            ) from exc
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return saved


@app.get("/plugins")
def list_harness_plugins(request: Request) -> dict[str, Any]:
    """返回按当前认证主体 RBAC 标注可用性的标准插件目录、持久化用户配置、工具元数据与外部 Runtime MCP 列表。"""
    from boardops.harness.plugin_settings import (
        BUILTIN_CONFIG_SCHEMAS,
        PLUGIN_CONFIG_SCHEMAS,
        normalize_plugin_configs,
    )

    principal = _resolve_principal(request)
    reg = get_plugin_registry()
    store = get_trace_store()
    saved_settings = (
        store.get_user_plugin_settings(
            tenant_id=principal.tenant_id,
            owner_user_id=principal.user_id,
            role=principal.role,
        )
        if hasattr(store, "get_user_plugin_settings")
        else {
            "default_enabled_plugins": None,
            "disabled_tools": [],
            "plugin_configs": normalize_plugin_configs(None),
            "revision": 0,
            "updated_at": "",
        }
    )
    plugin_configs = normalize_plugin_configs(saved_settings.get("plugin_configs"))
    disabled_tools = list(saved_settings.get("disabled_tools") or [])

    # 提取 ToolHub 注册的细粒度工具元数据（只返回公开描述、风险等级与串并行特性）
    tool_meta_by_plugin: dict[str, list[dict[str, Any]]] = {}
    try:
        for desc in get_tool_hub().list_all_descriptors():
            if desc.plugin == "builtin":
                continue
            is_write = desc.risk_level != "read"
            tool_meta_by_plugin.setdefault(desc.plugin, []).append(
                {
                    "full_name": desc.full_name,
                    "short_name": desc.short_name,
                    "description": desc.description,
                    "risk_level": desc.risk_level,
                    "requires_approval": is_write,
                    "is_concurrency_safe": desc.is_concurrency_safe,
                    "timeout_sec": desc.timeout_sec,
                    "is_write": is_write,
                }
            )
    except Exception:  # noqa: BLE001
        tool_meta_by_plugin = {}

    raw_plugins = reg.list_public_metadata()
    enriched: list[dict[str, Any]] = []
    role_permitted: list[str] = []
    for p in raw_plugins:
        pname = p["name"]
        permitted = can_use_plugin(principal, pname, p["access_mode"])
        if permitted:
            role_permitted.append(pname)
        write_set = set(p.get("write_tools") or [])
        t_list = tool_meta_by_plugin.get(pname) or [
            {
                "full_name": f"{pname}__{tn}",
                "short_name": tn,
                "description": "",
                "risk_level": "write" if tn in write_set else "read",
                "requires_approval": tn in write_set,
                "is_concurrency_safe": tn not in write_set,
                "timeout_sec": 30.0,
                "is_write": tn in write_set,
            }
            for tn in [*(p.get("read_tools") or []), *(p.get("write_tools") or [])]
        ]
        enriched.append(
            {
                **p,
                "permitted": permitted,
                "config_schema": PLUGIN_CONFIG_SCHEMAS.get(pname, []),
                "config_values": plugin_configs.get(pname, {}),
                "tool_descriptors": t_list,
            }
        )

    saved_default = saved_settings.get("default_enabled_plugins")
    if isinstance(saved_default, list):
        default_enabled = [n for n in saved_default if n in role_permitted]
    else:
        default_enabled = list(role_permitted)

    builtin_configs = [
        {**sec, "values": plugin_configs.get(sec["id"], {})}
        for sec in BUILTIN_CONFIG_SCHEMAS
    ]

    pol = get_role_policy(principal.role)
    can_view_mcp = (pol.allow_external_mcp_user or pol.allow_external_mcp_tenant) and (
        has_scope(principal, "tools:read") or has_scope(principal, "mcp:connect")
    )
    runtime_mcps = (
        store.list_runtime_mcp_servers(
            tenant_id=principal.tenant_id,
            user_id=principal.user_id,
        )
        if can_view_mcp
        else []
    )
    return {
        "plugins": enriched,
        "builtin_configs": builtin_configs,
        "default_enabled": default_enabled,
        "saved_default_enabled": saved_default,
        "disabled_tools": disabled_tools,
        "plugin_configs": plugin_configs,
        "settings_revision": int(saved_settings.get("revision") or 0),
        "runtime_mcp_servers": runtime_mcps,
    }


class ChatSessionCreateRequest(BaseModel):
    title: str = Field(default="新对话", max_length=128)
    enabled_plugins: list[str] | None = None
    model_provider: ProviderName = "local"
    model_name: str = Field(default="", max_length=128)


class ChatStreamRequest(BaseModel):
    session_id: str | None = Field(default=None, max_length=128)
    message: str = Field(min_length=1, max_length=12000)
    enabled_plugins: list[str] | None = None
    provider: ProviderName | None = None
    model: str | None = None
    use_cache: bool = True
    scenario_id: str | None = Field(default=None, max_length=128)
    image_base64: str | None = Field(default=None, max_length=14_500_000)
    image_mime: str = Field(default="image/png", max_length=64)
    preset_diagram_id: str | None = Field(default=None, max_length=128)
    permission_preset: Literal["readonly_patrol", "guarded_standard", "lab_auto_review"] = "guarded_standard"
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


@app.get("/chat/sessions")
def list_chat_sessions(request: Request, limit: int = 50) -> list[dict[str, Any]]:
    """查询当前已认证用户本人的持久化多轮对话列表（严格按 tenant_id + owner_user_id / PG RLS 隔离）。"""
    principal = _resolve_principal(request)
    _require_scope(principal, "chat")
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
    _require_scope(principal, "chat")
    _enforce_demo_rate_limit(request)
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
        role=principal.role,
    )


@app.get("/chat/sessions/{session_id}/messages")
def get_chat_session_messages(session_id: str, request: Request) -> dict[str, Any]:
    """恢复指定多轮会话的历史消息与遥测（严格校验租户、归属权与 PG RLS，跨用户返回 404）。"""
    principal = _resolve_principal(request)
    _require_scope(principal, "chat")
    store = get_trace_store()
    session = store.get_chat_session(
        session_id,
        tenant_id=principal.tenant_id,
        owner_user_id=principal.user_id,
        role=principal.role,
    )
    if session is None:
        raise HTTPException(status_code=404, detail=f"Session '{session_id}' not found or forbidden.")
    messages = store.list_chat_messages(
        session_id,
        limit=120,
        tenant_id=principal.tenant_id,
        owner_user_id=principal.user_id,
        role=principal.role,
    )
    history = store.get_trimmed_history(
        session_id,
        max_chars=3600,
        max_recent_turns=10,
        tenant_id=principal.tenant_id,
        owner_user_id=principal.user_id,
        role=principal.role,
    )
    reg = get_plugin_registry()
    prefix, prefix_hash = reg.build_stable_kv_prefix(session.get("enabled_plugins"))
    last_in_toks = 0
    last_cached_toks = 0
    accum_skills: list[str] = []
    for m in messages:
        meta_obj = m.get("meta") if isinstance(m.get("meta"), dict) else {}
        mt = meta_obj.get("context_telemetry") if isinstance(meta_obj, dict) else None
        cand_skills: list[Any] = []
        if isinstance(mt, dict) and isinstance(mt.get("loaded_skills"), list):
            cand_skills.extend(mt["loaded_skills"])
        if isinstance(meta_obj.get("loaded_skills"), list):
            cand_skills.extend(meta_obj["loaded_skills"])
        for sk in cand_skills:
            s_str = str(sk).strip()
            if s_str and s_str not in accum_skills:
                accum_skills.append(s_str)
    for m in reversed(messages):
        mt = (m.get("meta") or {}).get("context_telemetry") if isinstance(m.get("meta"), dict) else None
        if isinstance(mt, dict):
            kv = mt.get("kv_cache") if isinstance(mt.get("kv_cache"), dict) else {}
            last_in_toks = int(kv.get("prompt_tokens") or 0)
            last_cached_toks = int(kv.get("cached_tokens") or 0)
            break
    ctx_tel = build_context_telemetry(
        stable_prefix=prefix,
        stable_prefix_hash=prefix_hash,
        history=history,
        loaded_skills=accum_skills,
        model=str(session.get("model_name") or ""),
        provider=str(session.get("model_provider") or ""),
        input_tokens=last_in_toks,
        cached_tokens=last_cached_toks,
    )
    pending_ckpts = (
        store.list_pending_session_checkpoints(
            session_id,
            tenant_id=principal.tenant_id,
            owner_user_id=principal.user_id,
            role=principal.role,
        )
        if hasattr(store, "list_pending_session_checkpoints")
        else []
    )
    return {
        "session": session,
        "messages": messages,
        "context_telemetry": ctx_tel,
        "pending_checkpoints": pending_ckpts,
    }


class ChatSessionRenameRequest(BaseModel):
    title: str | None = Field(default=None, max_length=128)
    pinned: bool | None = None


class ChatSessionForkRequest(BaseModel):
    title: str | None = Field(default=None, max_length=128)
    up_to_message_id: int | None = Field(default=None, ge=1)


@app.post("/chat/sessions/{session_id}/fork")
def fork_chat_session_endpoint(
    session_id: str,
    req: ChatSessionForkRequest,
    request: Request,
) -> dict[str, Any]:
    """从已有会话分叉创建新会话进行假设排障（克隆消息前缀与事件账本，严格按 tenant_id + owner_user_id 隔离）。"""
    principal = _resolve_principal(request)
    _require_scope(principal, "chat")
    _enforce_demo_rate_limit(request)
    store = get_trace_store()
    if not hasattr(store, "fork_chat_session"):
        raise HTTPException(status_code=501, detail="当前存储后端不支持会话分叉。")
    try:
        return store.fork_chat_session(
            session_id,
            new_title=req.title,
            up_to_message_id=req.up_to_message_id,
            tenant_id=principal.tenant_id,
            owner_user_id=principal.user_id,
            role=principal.role,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/chat/sessions/{session_id}/events")
def list_chat_session_events_endpoint(
    session_id: str,
    request: Request,
    limit: int = 200,
) -> dict[str, Any]:
    """查询当前会话的追加式事件账本（turn/start、tool/call、assistant/attempt、approval/* 等，严格归属隔离）。"""
    principal = _resolve_principal(request)
    _require_scope(principal, "chat")
    store = get_trace_store()
    sess = store.get_chat_session(
        session_id,
        tenant_id=principal.tenant_id,
        owner_user_id=principal.user_id,
        role=principal.role,
    )
    if sess is None:
        raise HTTPException(status_code=404, detail=f"Session '{session_id}' not found or forbidden.")
    safe_limit = max(1, min(500, int(limit)))
    events = (
        store.list_session_events(
            session_id,
            limit=safe_limit,
            tenant_id=principal.tenant_id,
            owner_user_id=principal.user_id,
            role=principal.role,
        )
        if hasattr(store, "list_session_events")
        else []
    )
    return {"session_id": session_id, "count": len(events), "events": events}


@app.patch("/chat/sessions/{session_id}")
def rename_chat_session(
    session_id: str,
    req: ChatSessionRenameRequest,
    request: Request,
) -> dict[str, Any]:
    """重命名当前用户自己的多轮对话标题（严格按 tenant_id + owner_user_id 隔离）。"""
    principal = _resolve_principal(request)
    _require_scope(principal, "chat")
    _enforce_demo_rate_limit(request)
    store = get_trace_store()
    sess = store.get_chat_session(
        session_id,
        tenant_id=principal.tenant_id,
        owner_user_id=principal.user_id,
        role=principal.role,
    )
    if sess is None:
        raise HTTPException(status_code=404, detail=f"Session '{session_id}' not found or forbidden.")
    clean_title: str | None = None
    if req.title is not None:
        clean_title = req.title.strip()
        if not clean_title:
            raise HTTPException(status_code=400, detail="会话标题不能为空。")
    if clean_title is None and req.pinned is None:
        raise HTTPException(status_code=400, detail="请至少提供 title 或 pinned 更新项。")
    if hasattr(store, "update_chat_session_meta"):
        updated = store.update_chat_session_meta(
            session_id,
            title=clean_title,
            pinned=req.pinned,
            tenant_id=principal.tenant_id,
            owner_user_id=principal.user_id,
            role=principal.role,
        )
    else:
        updated = (
            store.rename_chat_session(
                session_id,
                clean_title or sess["title"],
                tenant_id=principal.tenant_id,
                owner_user_id=principal.user_id,
                role=principal.role,
            )
            if clean_title is not None
            else sess
        )
    if updated is None:
        raise HTTPException(status_code=404, detail=f"Session '{session_id}' not found or forbidden.")
    return updated


def _resolve_principal_workspace_dir(
    principal: Principal,
    session_id: str,
    *,
    create: bool = True,
) -> Path:
    cfg = get_settings()
    base = Path(tempfile.gettempdir()) / "boardops_workspaces" if cfg.demo_mode else cfg.workspace_sandbox_dir
    clean_sid = (session_id or "default").strip() or "default"
    if len(clean_sid) > 128 or "\x00" in clean_sid:
        raise HTTPException(status_code=400, detail="非法 session_id。")
    owner_uid = principal.user_id
    if clean_sid != "default":
        # 严格限制在当前租户 RLS 作用域内查询（绝不走跨租户 _system_lookup_connection，消除跨租户存在性预言机）
        store = get_trace_store()
        same_tenant_sess = store.get_chat_session(
            clean_sid,
            tenant_id=principal.tenant_id,
            owner_user_id=principal.user_id,
            role="platform_admin",
        )
        if same_tenant_sess is not None:
            sess_owner = str(same_tenant_sess.get("owner_user_id") or "")
            if sess_owner and sess_owner != principal.user_id and principal.role != "platform_admin":
                raise HTTPException(status_code=404, detail="工作区会话不存在或无权访问。")
            owner_uid = sess_owner or principal.user_id
    return resolve_jailed_workspace_root(
        base,
        tenant_id=principal.tenant_id,
        user_id=owner_uid,
        session_id=clean_sid,
        create=create,
    )


def _has_symlink_component(root: Path, rel_path: str) -> bool:
    cur = root
    for part in Path(rel_path.strip()).parts:
        if part in ("", "."):
            continue
        cur = cur / part
        if cur.is_symlink():
            return True
    return False


@app.get("/workspace/files")
def list_workspace_files(request: Request, session_id: str = "default") -> dict[str, Any]:
    """列出当前已认证主体隔离工作区内的产物文件（仅读、不建目录、防符号链接逃逸与无界遍历）。"""
    principal = _resolve_principal(request)
    if principal.role == "guest":
        raise HTTPException(status_code=403, detail="访客角色无权访问隔离工作区文件。")
    _require_scope(principal, "tools:read")
    _enforce_demo_rate_limit(request)
    clean_sid = (session_id or "default").strip() or "default"
    root = _resolve_principal_workspace_dir(principal, clean_sid, create=False)
    files: list[dict[str, Any]] = []
    if root.exists() and root.is_dir() and not root.is_symlink():
        visited = 0
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            dirnames[:] = sorted(d for d in dirnames if not (Path(dirpath) / d).is_symlink())
            for fname in sorted(filenames):
                visited += 1
                if visited > 500 or len(files) >= 100:
                    break
                p = Path(dirpath) / fname
                if p.is_symlink() or not p.is_file():
                    continue
                try:
                    st = p.stat()
                except OSError:
                    continue
                files.append(
                    {
                        "path": str(p.relative_to(root)).replace("\\", "/"),
                        "size_bytes": st.st_size,
                        "modified_ts": int(st.st_mtime),
                    }
                )
            if visited > 500 or len(files) >= 100:
                break
    return {"session_id": clean_sid, "files": files}


@app.get("/workspace/files/{file_path:path}")
def read_workspace_file(
    file_path: str,
    request: Request,
    session_id: str = "default",
    download: bool = False,
) -> Response:
    """安全预览或下载当前隔离工作区文件（强制 text/plain + nosniff + 有界读取，杜绝路径穿越与存储型 XSS）。"""
    principal = _resolve_principal(request)
    if principal.role == "guest":
        raise HTTPException(status_code=403, detail="访客角色无权访问隔离工作区文件。")
    _require_scope(principal, "tools:read")
    _enforce_demo_rate_limit(request)
    root = _resolve_principal_workspace_dir(principal, session_id, create=False)
    if not root.exists() or root.is_symlink():
        raise HTTPException(status_code=404, detail="工作区文件不存在。")
    try:
        if _has_symlink_component(root, file_path):
            raise PermissionError("禁止通过符号链接读取工作区文件。")
        target = resolve_jailed_path(root, file_path)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not target.is_file():
        raise HTTPException(status_code=404, detail="工作区文件不存在。")
    max_bytes = 1 * 1024 * 1024
    try:
        with target.open("rb") as fh:
            content = fh.read(max_bytes + 1)
    except OSError as exc:
        raise HTTPException(status_code=404, detail="工作区文件无法读取。") from exc
    if len(content) > max_bytes:
        raise HTTPException(status_code=413, detail="文件超过 1 MiB 预览上限。")
    headers = {"X-Content-Type-Options": "nosniff"}
    if download:
        clean_name = re.sub(r'[\x00-\x1f\x7f"\\;]', "_", target.name).strip() or "download.txt"
        ascii_fallback = re.sub(r"[^A-Za-z0-9._ -]", "_", clean_name).strip() or "download.txt"
        encoded_utf8 = quote(target.name.replace("\r", "").replace("\n", ""), safe="")
        headers["Content-Disposition"] = f'attachment; filename="{ascii_fallback}"; filename*=UTF-8\'\'{encoded_utf8}'
    return Response(content=content, media_type="text/plain; charset=utf-8", headers=headers)


@app.delete("/chat/sessions/{session_id}")
def delete_chat_session(session_id: str, request: Request) -> dict[str, Any]:
    """删除当前用户自己的多轮对话及其历史消息与隔离工作区（跨用户删除返回 404）。"""
    principal = _resolve_principal(request)
    _require_scope(principal, "chat")
    _enforce_demo_rate_limit(request)
    sess = get_trace_store().get_chat_session(
        session_id,
        tenant_id=principal.tenant_id,
        owner_user_id=principal.user_id,
        role=principal.role,
    )
    deleted = get_trace_store().delete_chat_session(
        session_id,
        tenant_id=principal.tenant_id,
        owner_user_id=principal.user_id,
        role=principal.role,
    )
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Session '{session_id}' not found or forbidden.")
    if sess is not None:
        try:
            cfg = get_settings()
            base = Path(tempfile.gettempdir()) / "boardops_workspaces" if cfg.demo_mode else cfg.workspace_sandbox_dir
            ws_dir = resolve_jailed_workspace_root(
                base,
                tenant_id=principal.tenant_id,
                user_id=str(sess.get("owner_user_id") or principal.user_id),
                session_id=session_id,
                create=False,
            )
            if ws_dir.exists() and ws_dir.is_dir() and not ws_dir.is_symlink():
                shutil.rmtree(ws_dir, ignore_errors=True)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Workspace cleanup after session delete skipped: %s", exc)
    return {"deleted": True, "session_id": session_id}


@app.post("/chat/sessions/{session_id}/compact")
def compact_chat_session(
    session_id: str,
    request: Request,
    provider: ProviderName | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    """一键压缩当前用户多轮会话历史为浓缩锚点（受 Scope、限流、配额与并发信号量保护）。"""
    principal = _resolve_principal(request)
    _require_scope(principal, "chat")
    _enforce_demo_rate_limit(request)
    eff_provider, eff_model = _enforce_llm_budget(principal, model, provider=provider)
    sess = get_trace_store().get_chat_session(
        session_id,
        tenant_id=principal.tenant_id,
        owner_user_id=principal.user_id,
        role=principal.role,
    )
    if sess is None:
        raise HTTPException(status_code=404, detail=f"Session '{session_id}' not found or forbidden.")
    with _acquire_llm_slot(), _reserve_llm_inflight(principal, 384):
        try:
            res = get_universal_loop().compact_session(
                session_id,
                provider=eff_provider,
                model=eff_model,
                tenant_id=principal.tenant_id,
                owner_user_id=str(sess.get("owner_user_id") or principal.user_id),
                role=principal.role,
            )
            get_quota_manager().record_usage(
                principal,
                model=str(res.get("model") or eff_model),
                input_tokens=int(res.get("input_tokens") or 200),
                output_tokens=int(res.get("output_tokens") or max(48, int(res.get("summary_chars", 0)) // 3)),
                cached_tokens=int(res.get("cached_tokens") or 0),
            )
            return res
        except HTTPException:
            raise
        except Exception as exc:
            logger.exception("Compact session failed (session_id=%s)", session_id)
            raise HTTPException(status_code=502, detail="会话上下文压缩失败，请检查上游模型状态后重试。") from exc


@app.post("/chat/runs/{run_id}/cancel")
def cancel_active_chat_run(run_id: str, request: Request) -> dict[str, Any]:
    """跨副本级联停止生成：中断正在进行的 LLM 流、并发子代理与待执行工具队列。"""
    principal = _resolve_principal(request)
    _require_scope(principal, "chat")
    _enforce_demo_rate_limit(request)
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
    """记录对话回复的 👍/👎 质量反馈（校验会话归属，防止伪造他人会话反馈）。"""
    principal = _resolve_principal(request)
    _require_scope(principal, "chat")
    _enforce_demo_rate_limit(request)
    sess = get_trace_store().get_chat_session(
        req.session_id,
        tenant_id=principal.tenant_id,
        owner_user_id=principal.user_id,
        role=principal.role,
    )
    if sess is None:
        raise HTTPException(status_code=404, detail=f"Session '{req.session_id}' not found or forbidden.")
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
    """对话内通用 HITL 审批端点：兼容通用 `ckpt_*` 与 LangGraph `th_*` 检查点，强制校验角色、tools:write Scope 与会话归属。"""
    principal = _resolve_principal(request)
    _require_scope(principal, "tools:write")
    _enforce_demo_rate_limit(request)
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
                expected_session_id=session_id,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # 分支 2：v3.0/v3.1 LangGraph PostgresSaver 硬件写操作检查点（强制由服务端 Principal 判定权限、角色与租户）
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
            approver_role=principal.role,
            reason=req.reason,
            idempotency_key=req.idempotency_key,
            tenant_id=principal.tenant_id,
            owner_user_id=principal.user_id,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("In-chat approval failed")
        raise HTTPException(status_code=500, detail="对话内审批执行失败，请检查服务端日志。") from exc


@app.post("/chat/stream")
def unified_chat_stream(req: ChatStreamRequest, request: Request) -> StreamingResponse:
    """v4.0 通用微内核对话 SSE 流：JWT 真鉴权 + Scope + 五维 RBAC + 统一模型/RPM/FinOps 配额 + SSE 归属隔离 + 级联 Cancel。"""
    principal = _resolve_principal(request)
    _require_scope(principal, "chat")
    _enforce_demo_rate_limit(request)
    acl = principal.to_acl_context()
    last_event_id = request.headers.get("last-event-id", "").strip()
    redis_layer = get_redis_layer()

    is_replay = bool(last_event_id and req.run_id)
    if is_replay and req.run_id:
        if not redis_layer.verify_sse_owner(
            req.run_id,
            tenant_id=principal.tenant_id,
            user_id=principal.user_id,
            is_admin=can_manage_iam(principal),
        ):
            raise HTTPException(status_code=403, detail="无权续传其他用户的 SSE 流。")
        run_id = req.run_id
        eff_provider, eff_model = _resolve_effective_provider_model(req.provider, req.model)
        permitted_plugins: list[str] = []
        use_hw_fastpath = False
    else:
        eff_provider, eff_model = _enforce_llm_budget(principal, req.model, provider=req.provider)
        run_id = f"run_{uuid.uuid4().hex[:12]}"
        redis_layer.register_sse_owner(run_id, tenant_id=principal.tenant_id, user_id=principal.user_id)
        # 若携带了 session_id，严格禁止跨用户写入他人会话（含 platform_admin，避免 PG RLS 冲突或跨属主孤儿消息）
        if req.session_id:
            _validate_session_ownership(req.session_id, principal, allow_admin=False)
        permitted_plugins = _filter_permitted_plugins_with_mcp(principal, req.enabled_plugins)
        use_hw_fastpath = (
            req.permission_preset == "guarded_standard"
            and _should_use_hardware_fastpath(req, permitted_plugins)
        )

    slot_lock = threading.Lock()
    slot_held = False
    if not is_replay:
        _acquire_llm_slot_now()
        slot_held = True

    def _release_slot() -> None:
        nonlocal slot_held
        with slot_lock:
            if slot_held:
                slot_held = False
                _LLM_SEMAPHORE.release()

    def _event_gen():
        nonlocal slot_held
        done_billed = False
        hw_started = False
        hw_streamed_chars = 0
        seen_model = eff_model
        est_reserve = max(256, len(req.message) // 3 + 128)
        reserve_day: str | None = None
        reserved_toks = 0
        try:
            if is_replay:
                replayed = redis_layer.replay_sse_events(run_id, last_event_id=last_event_id)
                for frame in replayed:
                    yield _format_sse(frame["event"], frame["data"], event_id=frame["id"])
                return

            try:
                reserve_day, reserved_toks = get_quota_manager().check_and_reserve_inflight(principal, est_reserve)
            except QuotaExceededError as qerr:
                err_ev = {"event": "error", "code": 429, "message": str(qerr)}
                yield _format_sse("error", err_ev)
                return

            if use_hw_fastpath:
                hw_started = True
                stream_iter = get_chat_orchestrator().stream_chat(
                    session_id=req.session_id,
                    message=req.message,
                    enabled_plugins=permitted_plugins,
                    provider=eff_provider,
                    model=eff_model,
                    use_cache=req.use_cache,
                    acl_context=acl,
                    scenario_id=req.scenario_id,
                    image_base64=req.image_base64,
                    image_mime=req.image_mime,
                    preset_diagram_id=req.preset_diagram_id,
                    run_id=run_id,
                    tenant_id=principal.tenant_id,
                    owner_user_id=principal.user_id,
                )
            else:
                stream_iter = get_universal_loop().stream_chat(
                    session_id=req.session_id,
                    message=req.message,
                    principal=principal,
                    enabled_plugins=permitted_plugins,
                    provider=eff_provider,
                    model=eff_model,
                    use_cache=req.use_cache,
                    extra_payload={
                        "scenario_id": req.scenario_id,
                        "preset_diagram_id": req.preset_diagram_id,
                    },
                    run_id=run_id,
                    permission_preset=req.permission_preset,
                )

            for item in stream_iter:
                ev = item["event"]
                if item.get("model"):
                    seen_model = str(item["model"])
                if use_hw_fastpath and ev == "token":
                    hw_streamed_chars += len(str(item.get("delta") or ""))
                if ev == "session" and use_hw_fastpath:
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
                                role=principal.role,
                            )
                elif ev == "done" and use_hw_fastpath and "quota" not in item:
                    tel = item.get("context_telemetry") or {}
                    kv = tel.get("kv_cache") or {}
                    ans_text = str(item.get("answer") or item.get("reply") or "")
                    in_tok = int(kv.get("prompt_tokens") or tel.get("estimated_tokens") or 380)
                    out_tok = int(item.get("output_tokens") or max(64, len(ans_text) // 2))
                    cached_tok = int(kv.get("cached_tokens") or 0)
                    item["quota"] = get_quota_manager().record_usage(
                        principal,
                        model=str(item.get("model") or eff_model),
                        input_tokens=in_tok,
                        output_tokens=out_tok,
                        cached_tokens=cached_tok,
                    )
                    done_billed = True
                elif ev == "done":
                    done_billed = True
                ev_id = redis_layer.publish_sse_event(run_id, ev, item)
                yield _format_sse(ev, item, event_id=ev_id)
        except HTTPException as exc:
            yield _format_sse("error", {"event": "error", "code": exc.status_code, "message": exc.detail})
        except Exception:
            logger.exception("Unified chat SSE stream failed (run_id=%s)", run_id)
            yield _format_sse("error", {"event": "error", "code": 500, "message": "流式对话执行异常，请稍后重试。"})
        finally:
            if reserve_day is not None and reserved_toks > 0:
                get_quota_manager().release_inflight(principal, reserved_toks, day=reserve_day)
            if use_hw_fastpath and not done_billed and (hw_started or hw_streamed_chars > 0):
                try:
                    get_quota_manager().record_usage(
                        principal,
                        model=seen_model,
                        input_tokens=max(128, len(req.message) // 3),
                        output_tokens=max(16, hw_streamed_chars // 3) if hw_streamed_chars > 0 else 0,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.debug("Fallback chat SSE billing skipped: %s", exc)
            _release_slot()

    return _ManagedStreamingResponse(
        _event_gen(),
        on_close=_release_slot,
        on_disconnect=lambda: get_cancel_registry().cancel(
            run_id, tenant_id=principal.tenant_id, user_id=principal.user_id, is_admin=True
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "X-Run-Id": run_id,
        },
    )


class GuardrailTestRequest(BaseModel):
    text: str = Field(min_length=1, max_length=20000)
    redact_for_cloud: bool = True


@app.post("/ops/guardrail/check", response_model=GuardrailCheckResult)
def check_guardrail(req: GuardrailTestRequest, request: Request) -> GuardrailCheckResult:
    """在线测试提示词注入检测与上云前敏感 IP/MAC/SN/密钥自动脱敏（需认证）。"""
    _resolve_principal(request)
    _enforce_demo_rate_limit(request)
    return run_input_guardrail(req.text, redact_for_cloud=req.redact_for_cloud)


# ==================== 第 4 周：Stitch 前端控制台、多模态图纸分析与评测看板接口 ====================


@app.get("/", include_in_schema=False)
def serve_console_ui() -> FileResponse:
    """挂载基于 Stitch Bright Studio 设计规范构建的 v3.1 对话式 Agent Harness 工作台。"""
    if not UI_INDEX_PATH.exists():
        raise HTTPException(status_code=404, detail="UI file ui/index.html not found.")
    return FileResponse(
        UI_INDEX_PATH,
        media_type="text/html; charset=utf-8",
        headers={"Content-Security-Policy": _UI_CSP_HEADER},
    )


@app.get("/admin", include_in_schema=False)
def serve_admin_ui() -> FileResponse:
    """挂载基于 Stitch Bright Studio 设计规范构建的纯只读数据可视化 Harness 监控后台。"""
    if not UI_ADMIN_PATH.exists():
        raise HTTPException(status_code=404, detail="UI file ui/admin.html not found.")
    return FileResponse(
        UI_ADMIN_PATH,
        media_type="text/html; charset=utf-8",
        headers={"Content-Security-Policy": _UI_CSP_HEADER},
    )


@app.get("/eval/reports")
def get_eval_reports(request: Request) -> dict[str, Any]:
    """读取 eval/reports/ 下的全版本真实评测与混沌报告 JSON（需认证，线程安全 30 秒缓存）。"""
    _resolve_principal(request)
    global _EVAL_REPORTS_CACHE
    now = time.monotonic()
    with _EVAL_REPORTS_LOCK:
        if _EVAL_REPORTS_CACHE is not None and (now - _EVAL_REPORTS_CACHE[0]) < 30.0:
            return _EVAL_REPORTS_CACHE[1]
    files = {
        "rag_ablation": REPORTS_DIR / "rag_v1_vs_v2_report.json",
        "rag_v2_120q_base": REPORTS_DIR / "rag_v2_enterprise_120q_base.json",
        "rag_v2_120q": REPORTS_DIR / "rag_v2_enterprise_120q.json",
        "agent_v3": REPORTS_DIR / "agent_v3_report.json",
        "architecture_comparison": REPORTS_DIR / "architecture_comparison.json",
        "concurrency_bench": REPORTS_DIR / "concurrency_bench.json",
        "gemini_ultra": REPORTS_DIR / "gemini_ultra_eval.json",
        "sft_dataset_quality": PROJECT_ROOT / "data" / "finetune" / "dataset_quality_report.json",
        "dpo_dataset_quality": PROJECT_ROOT / "data" / "finetune" / "dpo_dataset_report.json",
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
    with _EVAL_REPORTS_LOCK:
        _EVAL_REPORTS_CACHE = (now, payload)
    return payload


@app.get("/eval/reports/qlora_loss_curve.png")
def get_qlora_loss_curve(request: Request) -> FileResponse:
    """返回 QLoRA 训练/验证 Loss 曲线图 PNG（需认证）。"""
    _resolve_principal(request)
    img_path = REPORTS_DIR / "qlora_loss_curve.png"
    if not img_path.exists():
        raise HTTPException(status_code=404, detail="qlora_loss_curve.png not found.")
    return FileResponse(img_path, media_type="image/png")


@app.get("/eval/reports/dpo_training_curve.png")
def get_dpo_training_curve(request: Request) -> FileResponse:
    """返回 Stage-2 DPO Loss 与 Chosen/Rejected Reward Margin 曲线图 PNG（需认证）。"""
    _resolve_principal(request)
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
    preset_id: str = Field(min_length=1, max_length=128)
    question: str | None = Field(default=None, max_length=4000)
    provider: ProviderName | None = None
    model: str | None = None


@app.post("/multimodal/analyze-preset", response_model=MultimodalAnalysisResult)
def analyze_multimodal_preset(req: MultimodalPresetRequest, request: Request) -> MultimodalAnalysisResult:
    """调用多模态模型深度解读内置芯片手册图表页（需认证、Scope、配额、出云 DLP 脱敏与并发信号量保护）。"""
    principal = _resolve_principal(request)
    _require_scope(principal, "chat")
    _enforce_demo_rate_limit(request)
    eff_provider, eff_model = _enforce_llm_budget(principal, req.model, provider=req.provider)
    safe_q = req.question
    if safe_q:
        guard = run_input_guardrail(safe_q, redact_for_cloud=(eff_provider == "gemini"))
        if guard.blocked:
            raise HTTPException(status_code=400, detail=guard.reason)
        safe_q = guard.redacted_text
    analyzer = MultimodalHardwareAnalyzer()
    with _acquire_llm_slot(), _reserve_llm_inflight(principal, 512):
        try:
            res, _ = analyzer.analyze_datasheet_preset(
                req.preset_id,
                question=safe_q,
                provider=eff_provider,
                model=eff_model,
            )
            get_quota_manager().record_usage(
                principal,
                model=res.model,
                input_tokens=max(256, res.total_tokens // 2) if res.total_tokens else 256,
                output_tokens=max(64, len(res.analysis_markdown) // 3),
            )
            return res
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            logger.exception("Multimodal preset analysis failed")
            raise HTTPException(status_code=502, detail="多模态图表分析失败，请检查后端日志。") from exc


@app.post("/multimodal/analyze-upload", response_model=MultimodalAnalysisResult)
async def analyze_multimodal_upload(
    request: Request,
    file: Annotated[UploadFile, File()],
    question: Annotated[str, Form()] = "请解读该示波器波形/硬件图纸中的关键信号特征、潜在异常和排查建议。",
    provider: Annotated[ProviderName | None, Form()] = None,
    model: Annotated[str | None, Form()] = None,
) -> MultimodalAnalysisResult:
    """上传示波器波形截图或原理图执行多模态分析（非阻塞认证/限流/配额 + 魔数校验 + 注入护栏）。"""
    principal = await anyio.to_thread.run_sync(_resolve_principal, request)
    _require_scope(principal, "chat")
    await anyio.to_thread.run_sync(_enforce_demo_rate_limit, request)
    eff_provider, eff_model = await anyio.to_thread.run_sync(
        lambda: _enforce_llm_budget(principal, model, provider=provider)
    )
    guard = run_input_guardrail(question[:4000], redact_for_cloud=(eff_provider == "gemini"))
    if guard.blocked:
        raise HTTPException(status_code=400, detail=guard.reason)
    safe_q = guard.redacted_text
    raw_bytes = await _read_upload_bounded(file, max_bytes=10 * 1024 * 1024)
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="上传文件为空。")
    mime = (file.content_type or "image/png").split(";", 1)[0].strip().lower()
    if mime not in ("image/png", "image/jpeg", "image/jpg", "image/gif", "image/webp"):
        raise HTTPException(status_code=400, detail="仅支持上传 PNG/JPEG/GIF/WEBP 位图格式（拒绝 SVG 等可执行格式）。")
    if not _validate_image_magic_bytes(raw_bytes, mime):
        raise HTTPException(status_code=400, detail="上传文件头魔数与声明图片格式不匹配，已拒绝解析。")

    def _run_analysis() -> MultimodalAnalysisResult:
        with _acquire_llm_slot(), _reserve_llm_inflight(principal, 512):
            res = MultimodalHardwareAnalyzer().analyze_image_bytes(
                raw_bytes,
                mime_type=mime,
                question=safe_q,
                provider=eff_provider,
                model=eff_model,
                source_label=Path(file.filename or "uploaded_image").name,
            )
            get_quota_manager().record_usage(
                principal,
                model=res.model,
                input_tokens=max(256, res.total_tokens // 2) if res.total_tokens else 256,
                output_tokens=max(64, len(res.analysis_markdown) // 3),
            )
            return res

    try:
        return await anyio.to_thread.run_sync(_run_analysis)
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Multimodal upload analysis failed")
        raise HTTPException(status_code=502, detail="多模态图片分析失败，请检查后端日志。") from exc
