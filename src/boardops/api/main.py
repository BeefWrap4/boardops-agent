"""BoardOps-Agent FastAPI 后端核心装配入口：应用生命周期、安全中间件、单例工厂与领域 APIRouter 挂载。"""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import threading
import time
from collections import defaultdict, deque
from collections.abc import Callable
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, Request, Response, UploadFile
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from boardops.agent.graph import BoardDiagnosisAgent
from boardops.agent.state import DiagnosisReport
from boardops.api.schemas import ChatStreamRequest
from boardops.auth import (
    AuthService,
    Principal,
    can_access_admin,
    can_use_plugin,
    get_role_policy,
    has_scope,
    is_system_operator,
)
from boardops.config import get_settings
from boardops.harness.builtins import register_builtin_primitives
from boardops.harness.cancellation import CancellationRegistry
from boardops.harness.hooks import HarnessHookRunner, PolicyHookEngine
from boardops.harness.loop import UniversalAgentLoop
from boardops.harness.mcp_hub import MCPHub
from boardops.harness.orchestrator import UnifiedChatOrchestrator
from boardops.harness.registry import PluginRegistry
from boardops.harness.sandbox import create_sandbox_executor
from boardops.harness.tool_hub import ToolHub
from boardops.llm.client import LLMGateway, ProviderName
from boardops.ops.audit_sink import get_audit_sink
from boardops.ops.instance_secrets import ensure_instance_secrets
from boardops.ops.pg_store import (
    PostgresTraceStore,
    create_langgraph_checkpointer,
    create_trace_store,
)
from boardops.ops.quota import FinOpsQuotaManager, QuotaExceededError
from boardops.ops.redis_layer import RedisDistributedLayer
from boardops.ops.telemetry import init_telemetry, shutdown_telemetry, start_internal_metrics_server
from boardops.ops.trace_store import TraceAndMemoryStore
from boardops.plugins_builtin import register_all_builtin_plugin_adapters
from boardops.rag.baseline import BaselineRAG, create_qdrant_client
from boardops.rag.hybrid_v2 import HybridRAGv2
from boardops.rag.multimodal import validate_image_magic_bytes
from boardops.simulator.board_sim import build_builtin_scenarios
from boardops.tools.mcp_client import MCPHardwareToolClient
from boardops.tools.mcp_server import set_audit_store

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
    ensure_instance_secrets(cfg)
    cfg.validate_production_security()
    if cfg.metrics_port > 0:
        start_internal_metrics_server(cfg.metrics_port)
    # 生产/本地服务启动时在后台预热本地 GPU Embedder 与 Reranker，消除首问冷启动 10s+ 抖动
    if (
        cfg.embed_provider == "local_hf"
        and not cfg.demo_mode
        and not os.getenv("PYTEST_CURRENT_TEST")
    ):

        def _bg_warmup() -> None:
            try:
                rag = get_rag_v2_engine()
                if hasattr(rag.embedder, "embed_batch"):
                    rag.embedder.embed_batch(["warmup"], batch_size=1)
                if hasattr(rag.reranker, "rerank"):
                    rag.reranker.rerank("warmup", [{"child_text": "warmup"}], top_k=1)
                logger.info(
                    "RAG warm-up complete (backend=%s, collection=%s)",
                    getattr(rag, "rag_backend", "unknown"),
                    getattr(rag, "collection", ""),
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("RAG background warm-up skipped: %s", exc)

        threading.Thread(target=_bg_warmup, name="boardops-rag-warmup", daemon=True).start()
    yield
    _shutdown_singletons()


# 初始化 FastAPI 应用实例，启动期强制执行生产安全红线校验
app = FastAPI(
    title="BoardOps-Agent API",
    version="5.3.0",
    description="DSH 级微内核插件化 Agent Harness + 电信/嵌入式离线日志巡检与受控主备区 OAM + 企业级 IAM/RBAC/PG 18表 FORCE RLS 分布式平台",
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
            return JSONResponse(
                status_code=403, content={"detail": "跨站或跨子域写请求被 CSRF 防护策略拒绝。"}
            )
        if origin:
            if origin.lower() == "null":
                return JSONResponse(
                    status_code=403,
                    content={"detail": "Origin=null 沙箱来源写请求被 CSRF 防护策略拒绝。"},
                )
            parsed_origin = urlparse(origin)
            origin_auth = _normalize_origin_authority(
                parsed_origin.scheme or "", parsed_origin.netloc or ""
            )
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
                return JSONResponse(
                    status_code=403,
                    content={"detail": "Origin 协议或 Host 与当前服务不一致，已拦截跨源写请求。"},
                )
        elif not sec_fetch_site and request.url.path not in ("/auth/login", "/auth/oidc/exchange"):
            return JSONResponse(
                status_code=403,
                content={
                    "detail": "Cookie 鉴权写请求缺少 Origin 或 Sec-Fetch-Site 防护头，已拒绝。"
                },
            )

    response = await call_next(request)
    response.headers["X-Upstream-Instance"] = get_settings().instance_id
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    if _is_https_request(request):
        response.headers.setdefault(
            "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
        )
    if request.url.path.startswith("/static/studio/assets/"):
        # Vite 内容哈希打包产物可长期强缓存（每次构建自动换哈希）
        response.headers.setdefault("Cache-Control", "public, max-age=31536000, immutable")
    elif request.url.path.startswith("/static/"):
        # 未带内容哈希的前端静态资源强制走 ETag/304 协商，防滚动部署后浏览器启发式磁盘缓存命中旧样式/脚本
        response.headers.setdefault("Cache-Control", "no-cache")
    return response


PROJECT_ROOT = Path(__file__).resolve().parents[3]
UI_STUDIO_PATH = PROJECT_ROOT / "ui" / "static" / "studio" / "index.html"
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


def _enforce_login_rate_limit(
    request: Request, username: str, *, check_account: bool = True
) -> None:
    """登录与 OIDC 接口防暴力破解及 PBKDF2 CPU 耗尽门控（分布式 Redis 失败锁定 + 分层 IP/账号限流）。"""
    client_ip = _extract_client_ip(request)
    uname = username.strip().lower()[:64]
    user_key = f"u:{client_ip}:{uname}"
    ip_key = f"ip:{client_ip}"
    acct_key = f"acct:{uname}"

    redis_layer = get_redis_layer()
    if redis_layer.enabled:
        allowed_ip, _, degraded_ip = redis_layer.check_rate_limit(
            f"login:attempt:{ip_key}", limit=30, window_sec=60
        )
        if not degraded_ip and not allowed_ip:
            raise HTTPException(status_code=429, detail="当前 IP 登录尝试过于频繁，请稍后再试。")
        ip_fails, degraded_ipf = redis_layer.get_rate_limit_count(
            f"login:fail:{ip_key}", window_sec=60
        )
        if not degraded_ipf and ip_fails >= 25:
            raise HTTPException(
                status_code=429, detail="当前 IP 登录失败次数过多，请 1 分钟后再试。"
            )
        if check_account and uname:
            u_fails, degraded_uf = redis_layer.get_rate_limit_count(
                f"login:fail:{user_key}", window_sec=60
            )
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
                raise HTTPException(
                    status_code=429, detail="目标账号登录尝试过于频繁，请稍后再试。"
                )

    if not _check_local_sliding_window(
        _LOGIN_ATTEMPT_BUCKETS, ip_key, limit=30, window_sec=60.0, record=True
    ):
        raise HTTPException(status_code=429, detail="当前 IP 登录尝试过于频繁，请稍后再试。")
    if not _check_local_sliding_window(
        _LOGIN_FAIL_BUCKETS, ip_key, limit=25, window_sec=60.0, record=False
    ):
        raise HTTPException(status_code=429, detail="当前 IP 登录失败次数过多，请稍后再试。")
    if check_account and uname:
        if not _check_local_sliding_window(
            _LOGIN_ATTEMPT_BUCKETS, user_key, limit=15, window_sec=60.0, record=True
        ):
            raise HTTPException(status_code=429, detail="该账号登录尝试过于频繁，请稍后再试。")
        if not _check_local_sliding_window(
            _LOGIN_ATTEMPT_BUCKETS, acct_key, limit=120, window_sec=60.0, record=True
        ):
            raise HTTPException(status_code=429, detail="目标账号登录尝试过于频繁，请稍后再试。")
        if not _check_local_sliding_window(
            _LOGIN_FAIL_BUCKETS, user_key, limit=10, window_sec=60.0, record=False
        ):
            raise HTTPException(status_code=429, detail="登录失败次数过多，请 1 分钟后再试。")


def _record_login_failure(request: Request, username: str, *, record_account: bool = True) -> None:
    client_ip = _extract_client_ip(request)
    uname = username.strip().lower()[:64]
    redis_layer = get_redis_layer()
    if redis_layer.enabled:
        redis_layer.check_rate_limit(f"login:fail:ip:{client_ip}", limit=100, window_sec=60)
        if record_account and uname:
            redis_layer.check_rate_limit(
                f"login:fail:u:{client_ip}:{uname}", limit=100, window_sec=60
            )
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
    """获取进程内唯一共享 LLMGateway 单例，统一复用连接池、动态模型供应商注册表与跨端点熔断器状态。"""
    global _LLM_GATEWAY
    if _LLM_GATEWAY is None:
        with _SINGLETON_LOCK:
            if _LLM_GATEWAY is None:
                _LLM_GATEWAY = LLMGateway(get_settings(), store=get_trace_store())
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
    """获取进程内单例 V2/V3 HybridRAGv2 引擎（支持 ES 8.x 主库 / Qdrant 原生混合、持久化 kb_version 与多维缓存）。"""
    global _RAG_V2_ENGINE
    if _RAG_V2_ENGINE is None:
        with _SINGLETON_LOCK:
            if _RAG_V2_ENGINE is None:
                cfg = get_settings()
                if cfg.rag_backend == "elasticsearch":
                    client, mode = None, f"elasticsearch:{cfg.es_url}"
                else:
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
    """获取进程内三大核心领域插件注册表（boardops-rag / boardops-diagnostics / boardops-oam-ops）。"""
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
                _QUOTA_MANAGER = FinOpsQuotaManager(
                    get_trace_store(), get_redis_layer(), get_settings()
                )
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
                    hook_engine=get_hook_runner(),
                )
                _TOOL_HUB = hub
    return _TOOL_HUB


def _register_chat_orchestrator_delegators(loop: UniversalAgentLoop) -> None:
    """将硬件确定性快路径与 LangGraph 线程审批收敛注册至 UniversalAgentLoop 统一扩展槽位。"""

    def _hw_fastpath_matcher(ctx: dict[str, Any]) -> bool:
        extra = ctx.get("extra_payload") or {}
        req_like = ChatStreamRequest(
            session_id=ctx.get("session_id"),
            message=str(ctx.get("message") or ""),
            scenario_id=extra.get("scenario_id"),
            preset_diagram_id=extra.get("preset_diagram_id"),
            image_base64=extra.get("image_base64"),
            image_mime=str(extra.get("image_mime") or "image/png"),
        )
        return _should_use_hardware_fastpath(req_like, list(ctx.get("enabled_plugins") or []))

    def _hw_fastpath_streamer(ctx: dict[str, Any]):
        principal: Principal = ctx["principal"]
        extra = ctx.get("extra_payload") or {}
        return get_chat_orchestrator().stream_chat(
            session_id=ctx.get("session_id"),
            message=str(ctx.get("message") or ""),
            enabled_plugins=list(ctx.get("enabled_plugins") or []),
            provider=ctx.get("provider"),
            model=ctx.get("model"),
            use_cache=bool(ctx.get("use_cache", True)),
            acl_context=ctx.get("acl"),
            scenario_id=extra.get("scenario_id"),
            image_base64=extra.get("image_base64"),
            image_mime=str(extra.get("image_mime") or "image/png"),
            preset_diagram_id=extra.get("preset_diagram_id"),
            run_id=ctx.get("run_id"),
            tenant_id=principal.tenant_id,
            owner_user_id=principal.user_id,
        )

    def _langgraph_approval_handler(ctx: dict[str, Any]) -> dict[str, Any]:
        principal: Principal = ctx["principal"]
        if principal.role not in ("oncall_admin", "platform_admin"):
            raise PermissionError(
                f"当前已认证身份角色为 '{principal.role}'，无权审批高危硬件写操作；仅 oncall_admin/platform_admin 可审批。"
            )
        return get_chat_orchestrator().handle_in_chat_approval(
            session_id=str(ctx["session_id"]),
            thread_id=str(ctx["target_id"]),
            approved=bool(ctx["approved"]),
            approver=principal.username,
            approver_role=principal.role,
            reason=str(ctx.get("comment") or ""),
            idempotency_key=ctx.get("idempotency_key"),
            tenant_id=principal.tenant_id,
            owner_user_id=principal.user_id,
        )

    loop.register_fastpath_delegator(
        "hardware_fastpath", _hw_fastpath_matcher, _hw_fastpath_streamer
    )
    loop.register_approval_delegator(
        "langgraph_thread_approval",
        lambda tid: not tid.startswith("ckpt_"),
        _langgraph_approval_handler,
    )


def get_universal_loop() -> UniversalAgentLoop:
    global _UNIVERSAL_LOOP
    if _UNIVERSAL_LOOP is None:
        with _SINGLETON_LOCK:
            if _UNIVERSAL_LOOP is None:
                loop = UniversalAgentLoop(
                    registry=get_plugin_registry(),
                    tool_hub=get_tool_hub(),
                    hook_engine=get_hook_runner(),
                    llm_gateway=get_llm_gateway(),
                    store=get_trace_store(),
                    quota_manager=get_quota_manager(),
                    cancel_registry=get_cancel_registry(),
                    settings=get_settings(),
                )
                _register_chat_orchestrator_delegators(loop)
                _UNIVERSAL_LOOP = loop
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
        raise HTTPException(
            status_code=401, detail="无效的 Authorization 请求头格式（仅支持非空 Bearer Token）。"
        )
    if tok:
        principal = auth_svc.authenticate_token(tok)
        if principal is None:
            raise HTTPException(status_code=401, detail="无效或已过期的认证令牌（JWT / API Key）。")
        return principal

    if settings.auth_mode == "required" or require_explicit:
        raise HTTPException(
            status_code=401, detail="未认证请求：请先通过 /auth/login 登录或携带有效 Bearer Token。"
        )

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
    *,
    tenant_id: str = "default",
) -> tuple[ProviderName, str]:
    settings = get_settings()
    gateway = get_llm_gateway()
    if provider is not None:
        eff_provider: ProviderName = provider
        dyn_match = gateway._resolve_dynamic_provider(eff_provider, model=model, tenant_id=tenant_id)
        eff_model = (
            (model or "").strip()
            or (str(dyn_match.get("default_model") or "").strip() if dyn_match else "")
            or settings.resolve_default_model(eff_provider)
        )
        return eff_provider, eff_model

    dyn_def = gateway.resolve_dynamic_default(tenant_id=tenant_id)
    if dyn_def is not None:
        eff_provider, dyn_default_model = dyn_def
        eff_model = (model or "").strip() or dyn_default_model
        return eff_provider, eff_model

    if (
        settings.demo_mode
        and settings.default_llm_provider == "local"
        and settings.gemini_api_key.strip()
    ):
        eff_provider = "gemini"
    else:
        eff_provider = settings.default_llm_provider
    eff_model = (model or "").strip() or settings.resolve_default_model(eff_provider)
    return eff_provider, eff_model


def _enforce_llm_budget(
    principal: Principal,
    model: str | None = None,
    *,
    provider: ProviderName | None = None,
) -> tuple[ProviderName, str]:
    """跨全站所有 LLM 端点统一解析实际模型并执行租户模型白名单、租户 RPM 与日 Token 预算检查。"""
    eff_provider, eff_model = _resolve_effective_provider_model(
        provider, model, tenant_id=principal.tenant_id
    )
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


def _filter_permitted_plugins_with_mcp(
    principal: Principal, requested: list[str] | None
) -> list[str]:
    """过滤受权插件并保留显式指定的外部 MCP 白名单（`mcp-*`/`mcp_*`），杜绝静默剥离导致 Fail-Open。"""
    reg = get_plugin_registry()
    permitted = [
        p.name
        for p in reg.resolve_enabled(requested)
        if can_use_plugin(principal, p.name, p.access_mode)
    ]
    if requested:
        pol = get_role_policy(principal.role)
        can_mcp = (pol.allow_external_mcp_user or pol.allow_external_mcp_tenant) and (
            has_scope(principal, "tools:read") or has_scope(principal, "mcp:connect")
        )
        if can_mcp:
            for raw_ep in requested:
                ep = str(raw_ep or "").strip()
                if (
                    ep.startswith(("mcp-", "mcp_"))
                    and ep not in permitted
                    and can_use_plugin(principal, ep, "read-only")
                ):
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
    if low.startswith(
        (
            "/use ",
            "/plugin ",
            "/inspect",
            "/triage",
            "/oam",
            "/upgrade",
            "/code",
            "/bringup",
            "/debugpatch",
        )
    ):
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


# 挂载按业务域拆分的 7 个 FastAPI APIRouter，并保留历史内部辅助函数兼容导出
from boardops.api.routers import ALL_ROUTERS
from boardops.api.routers.chat import _resolve_principal_workspace_dir  # noqa: F401

for _router in ALL_ROUTERS:
    app.include_router(_router)
