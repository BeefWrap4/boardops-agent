"""OpenTelemetry 全链路分布式追踪 + Prometheus 核心业务与稳定性指标模块。

设计原则：
1. 优雅降级：未安装分布式依赖或未配置 OTLP Endpoint 时自动成为零开销空操作，不影响 Cloud Run 与离线单测；
2. 全链路观测：自动插桩 FastAPI / HTTPX / Redis，并提供上下文管理器 trace_span() 覆盖 LangGraph 节点、
   Qdrant 混合检索、MCP 远程工具调用与 LLM 推理；
3. 核心 SRE 指标：缓存命中率、Redis Fail-Open 降级计数、Verifier 重试次数、人工审批中断计数、
   告警吞吐量、DLQ 死信计数、LLM TTFT 直方图。
"""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from boardops.config import Settings, get_settings

logger = logging.getLogger(__name__)

try:
    from prometheus_client import Counter, Histogram

    _PROM_AVAILABLE = True
except ImportError:
    _PROM_AVAILABLE = False

try:
    from opentelemetry import trace as otel_trace
    from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    _OTEL_AVAILABLE = True
except ImportError:
    _OTEL_AVAILABLE = False

_TELEMETRY_LOCK = threading.Lock()
_TRACER_INITIALIZED = False
_METRICS_SERVERS_STARTED: set[int] = set()
_KNOWN_METRIC_DEPTS: frozenset[str] = frozenset(
    {"public", "guest", "rf_hw", "baseband", "oncall", "ops", "hw_qa", "sso", "admin", "general"}
)
_KNOWN_BOARDS: set[str] = set()
_KNOWN_MODELS: set[str] = set()
_BOUNDED_LABEL_POOLS: dict[str, set[str]] = {}
_MAX_BOARD_CARDINALITY = 32
_MAX_MODEL_CARDINALITY = 64


def _bound_label(
    pool_name: str, raw: str, *, max_unique: int = 64, max_len: int = 64, fallback: str = "other"
) -> str:
    """统一高基数收敛器：防止外部 MCP、动态设备名或租户数无限增长引发 Prometheus 内存爆炸。"""
    clean = (raw or "").strip()[:max_len] or "unknown"
    with _TELEMETRY_LOCK:
        pool = _BOUNDED_LABEL_POOLS.setdefault(pool_name, set())
        if clean in pool:
            return clean
        if len(pool) < max_unique:
            pool.add(clean)
            return clean
    return fallback


def _bound_dept_label(dept: str) -> str:
    clean = (dept or "").strip().lower()
    return clean if clean in _KNOWN_METRIC_DEPTS else "other"


def _bound_board_label(board_id: str) -> str:
    clean = (board_id or "").strip()[:32] or "unknown"
    with _TELEMETRY_LOCK:
        if clean in _KNOWN_BOARDS:
            return clean
        if len(_KNOWN_BOARDS) < _MAX_BOARD_CARDINALITY:
            _KNOWN_BOARDS.add(clean)
            return clean
    return "other_board"


def _bound_model_label(model: str) -> str:
    clean = (model or "").strip()[:64] or "unknown"
    with _TELEMETRY_LOCK:
        if clean in _KNOWN_MODELS:
            return clean
        if len(_KNOWN_MODELS) < _MAX_MODEL_CARDINALITY:
            _KNOWN_MODELS.add(clean)
            return clean
    return "other_model"


def start_internal_metrics_server(port: int, *, addr: str | None = None) -> bool:
    """在容器内网独立端口启动只读 Prometheus 指标端点（支持 METRICS_BIND_HOST 限制监听网卡，供内网抓取）。"""
    if port <= 0 or not _PROM_AVAILABLE:
        return False
    bind_addr = (
        addr if addr is not None else os.getenv("METRICS_BIND_HOST", "0.0.0.0")
    ).strip() or "0.0.0.0"
    with _TELEMETRY_LOCK:
        if port in _METRICS_SERVERS_STARTED:
            return True
        try:
            from prometheus_client import start_http_server

            start_http_server(port, addr=bind_addr)
            _METRICS_SERVERS_STARTED.add(port)
            logger.info("Internal Prometheus metrics server started on %s:%d", bind_addr, port)
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Failed to start internal metrics server on %s:%d: %s", bind_addr, port, exc
            )
            return False


if _PROM_AVAILABLE:
    CACHE_HITS_TOTAL = Counter(
        "boardops_cache_hits_total",
        "Total cache lookups by layer (exact/semantic) and result (hit/miss)",
        ["layer", "result"],
    )
    REDIS_FAIL_OPEN_TOTAL = Counter(
        "boardops_redis_fail_open_total",
        "Total Redis Fail-Open degradations when Redis is unavailable or timed out",
        ["operation"],
    )
    VERIFIER_RETRIES_TOTAL = Counter(
        "boardops_verifier_retries_total",
        "Total LangGraph Verifier check outcomes",
        ["outcome"],
    )
    APPROVAL_INTERRUPTS_TOTAL = Counter(
        "boardops_approval_interrupts_total",
        "Total high-risk remediation HITL approval interrupts and decisions",
        ["action_name", "decision"],
    )
    ACL_FILTERED_REQUESTS_TOTAL = Counter(
        "boardops_acl_filtered_requests_total",
        "Total RAG retrieval requests executed with chunk-level ACL prefiltering",
        ["user_dept", "clearance"],
    )
    ALARM_EVENTS_PROCESSED_TOTAL = Counter(
        "boardops_alarm_events_processed_total",
        "Total raw alarm events processed by the Redpanda alarm-worker",
        ["board_id"],
    )
    INCIDENTS_CREATED_TOTAL = Counter(
        "boardops_incidents_created_total",
        "Total deduplicated incidents emitted by alarm-worker",
        ["primary_device"],
    )
    DLQ_MESSAGES_TOTAL = Counter(
        "boardops_dlq_messages_total",
        "Total poison messages routed to dead-letter queues",
        ["topic"],
    )
    MCP_TOOL_CALLS_TOTAL = Counter(
        "boardops_mcp_tool_calls_total",
        "Total MCP tool invocations by tool name, mode (remote/local), and status",
        ["tool_name", "mode", "status"],
    )
    LLM_TTFT_SECONDS = Histogram(
        "boardops_llm_ttft_seconds",
        "Time to first token (seconds) for streaming RAG/Agent responses",
        buckets=(0.02, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0),
    )
    KV_CACHE_TOKENS_TOTAL = Counter(
        "boardops_kv_cache_tokens_total",
        "Total prompt vs KV-cache-reused tokens observed across LLM requests",
        ["kind"],
    )
    HARNESS_PLUGIN_EXECUTIONS_TOTAL = Counter(
        "boardops_harness_plugin_executions_total",
        "Total executions routed through BoardOps Harness plugins",
        ["plugin", "skill"],
    )
    MULTI_AGENT_FANOUTS_TOTAL = Counter(
        "boardops_multi_agent_fanouts_total",
        "Total parallel multi-agent fan-out orchestrations triggered",
        ["mode"],
    )
    LLM_FALLBACK_TOTAL = Counter(
        "boardops_llm_fallback_total",
        "Total automatic LLM fallback transitions on primary provider errors",
        ["from_model", "to_model"],
    )
    FINOPS_TOKENS_TOTAL = Counter(
        "boardops_finops_tokens_total",
        "Total tokens accounted per tenant and model for FinOps quota monitoring",
        ["tenant_id", "model", "direction"],
    )
    PROMPT_INJECTION_WARNINGS_TOTAL = Counter(
        "boardops_prompt_injection_warnings_total",
        "Total indirect prompt injection signatures flagged on external tool outputs",
        ["source"],
    )
    TOOL_EXECUTIONS_TOTAL = Counter(
        "boardops_tool_executions_total",
        "Total universal harness tool executions by plugin, tool, and status",
        ["plugin", "tool", "status"],
    )


def init_telemetry(
    app: Any | None = None,
    *,
    service_name: str | None = None,
    settings: Settings | None = None,
    expose_metrics: bool = False,
) -> bool:
    """初始化 OpenTelemetry OTLP 追踪与 Prometheus FastAPI 指标采集（默认不匿名裸露 /metrics）。"""
    global _TRACER_INITIALIZED
    cfg = settings or get_settings()
    svc_name = service_name or cfg.otel_service_name

    if app is not None and _PROM_AVAILABLE:
        try:
            from prometheus_fastapi_instrumentator import Instrumentator

            inst = Instrumentator(
                should_group_status_codes=False,
                excluded_handlers=["/metrics"],
            ).instrument(app)
            if expose_metrics:
                inst.expose(app, endpoint="/metrics", include_in_schema=False)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Prometheus FastAPI instrumentation skipped: %s", exc)

    if not cfg.otel_exporter_otlp_endpoint or not _OTEL_AVAILABLE:
        return False

    with _TELEMETRY_LOCK:
        if not _TRACER_INITIALIZED:
            resource = Resource.create(
                {
                    "service.name": svc_name,
                    "service.instance.id": cfg.instance_id,
                    "deployment.environment": "distributed-v3",
                }
            )
            provider = TracerProvider(resource=resource)
            exporter = OTLPSpanExporter(
                endpoint=cfg.otel_exporter_otlp_endpoint,
                insecure=cfg.otel_exporter_otlp_insecure,
            )
            provider.add_span_processor(BatchSpanProcessor(exporter))
            otel_trace.set_tracer_provider(provider)
            _TRACER_INITIALIZED = True

            try:
                from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor

                HTTPXClientInstrumentor().instrument()
            except Exception as exc:  # noqa: BLE001
                logger.debug("HTTPX OTel instrumentation skipped: %s", exc)

            try:
                from opentelemetry.instrumentation.redis import RedisInstrumentor

                RedisInstrumentor().instrument()
            except Exception as exc:  # noqa: BLE001
                logger.debug("Redis OTel instrumentation skipped: %s", exc)

    if app is not None:
        try:
            from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

            FastAPIInstrumentor.instrument_app(app)
        except Exception as exc:  # noqa: BLE001
            logger.debug("FastAPI OTel instrumentation skipped: %s", exc)

    return True


@contextmanager
def trace_span(name: str, attributes: dict[str, Any] | None = None) -> Iterator[Any]:
    """创建可嵌套的 OpenTelemetry Span；未启用 OTel 时零开销退化为空上下文。"""
    if not _OTEL_AVAILABLE:
        yield None
        return
    tracer = otel_trace.get_tracer("boardops.distributed")
    with tracer.start_as_current_span(name) as span:
        if attributes:
            for k, v in attributes.items():
                if v is not None:
                    span.set_attribute(k, str(v) if not isinstance(v, (bool, int, float)) else v)
        yield span


def start_detached_span(name: str, attributes: dict[str, Any] | None = None) -> Any:
    """创建不绑定线程 ContextVar 的独立 Span（供跨线程池 yield 的 SSE 同步生成器安全使用，调用方在 finally 中 span.end()）。"""
    if not _OTEL_AVAILABLE:
        return None
    tracer = otel_trace.get_tracer("boardops.distributed")
    span = tracer.start_span(name)
    if attributes:
        for k, v in attributes.items():
            if v is not None:
                span.set_attribute(k, str(v) if not isinstance(v, (bool, int, float)) else v)
    return span


def shutdown_telemetry() -> None:
    """进程停机时刷出并关闭 BatchSpanProcessor，防止缓冲中的末尾 Span 丢失。"""
    if not _OTEL_AVAILABLE:
        return
    try:
        provider = otel_trace.get_tracer_provider()
        if hasattr(provider, "shutdown"):
            provider.shutdown()
    except Exception as exc:  # noqa: BLE001
        logger.debug("Telemetry provider shutdown skipped: %s", exc)


def record_cache_lookup(layer: str, *, hit: bool) -> None:
    if _PROM_AVAILABLE:
        CACHE_HITS_TOTAL.labels(layer=layer, result="hit" if hit else "miss").inc()


def record_redis_fail_open(operation: str) -> None:
    if _PROM_AVAILABLE:
        REDIS_FAIL_OPEN_TOTAL.labels(operation=operation).inc()


def record_verifier_outcome(outcome: str) -> None:
    if _PROM_AVAILABLE:
        VERIFIER_RETRIES_TOTAL.labels(outcome=outcome).inc()


def record_approval_interrupt(action_name: str, decision: str) -> None:
    if _PROM_AVAILABLE:
        APPROVAL_INTERRUPTS_TOTAL.labels(
            action_name=_bound_label(
                "approval_action", action_name, max_unique=48, fallback="other_action"
            ),
            decision=decision,
        ).inc()


def record_acl_request(user_dept: str, clearance: int) -> None:
    if _PROM_AVAILABLE:
        ACL_FILTERED_REQUESTS_TOTAL.labels(
            user_dept=_bound_dept_label(user_dept), clearance=str(clearance)
        ).inc()


def record_alarm_events(board_id: str, count: int) -> None:
    if _PROM_AVAILABLE:
        ALARM_EVENTS_PROCESSED_TOTAL.labels(board_id=_bound_board_label(board_id)).inc(count)


def record_incident_created(primary_device: str) -> None:
    if _PROM_AVAILABLE:
        INCIDENTS_CREATED_TOTAL.labels(
            primary_device=_bound_label(
                "primary_device", primary_device, max_unique=64, fallback="other_device"
            )
        ).inc()


def record_dlq_message(topic: str) -> None:
    if _PROM_AVAILABLE:
        DLQ_MESSAGES_TOTAL.labels(
            topic=_bound_label("dlq_topic", topic, max_unique=16, fallback="other_topic")
        ).inc()


def record_mcp_tool_call(tool_name: str, mode: str, status: str) -> None:
    if _PROM_AVAILABLE:
        MCP_TOOL_CALLS_TOTAL.labels(
            tool_name=_bound_label(
                "mcp_tool", tool_name, max_unique=64, fallback="external_mcp_tool"
            ),
            mode=mode,
            status=status,
        ).inc()


def observe_llm_ttft(seconds: float) -> None:
    if _PROM_AVAILABLE and seconds >= 0:
        LLM_TTFT_SECONDS.observe(seconds)


def observe_kv_cache_tokens(prompt_tokens: int, cached_tokens: int) -> None:
    if _PROM_AVAILABLE:
        if prompt_tokens > 0:
            KV_CACHE_TOKENS_TOTAL.labels(kind="prompt").inc(prompt_tokens)
        if cached_tokens > 0:
            KV_CACHE_TOKENS_TOTAL.labels(kind="cached").inc(cached_tokens)


def record_plugin_execution(plugin: str, skill: str = "default") -> None:
    if _PROM_AVAILABLE:
        HARNESS_PLUGIN_EXECUTIONS_TOTAL.labels(
            plugin=_bound_label("plugin", plugin, max_unique=32, fallback="external_mcp"),
            skill=_bound_label("skill", skill, max_unique=48, fallback="other_skill"),
        ).inc()


def record_multi_agent_fanout(mode: str) -> None:
    if _PROM_AVAILABLE:
        MULTI_AGENT_FANOUTS_TOTAL.labels(mode=mode).inc()


def record_llm_fallback(from_model: str, to_model: str) -> None:
    if _PROM_AVAILABLE:
        LLM_FALLBACK_TOTAL.labels(
            from_model=_bound_model_label(from_model),
            to_model=_bound_model_label(to_model),
        ).inc()


def record_finops_tokens(tenant_id: str, model: str, input_tokens: int, output_tokens: int) -> None:
    if _PROM_AVAILABLE:
        safe_model = _bound_model_label(model)
        safe_tenant = _bound_label("tenant_id", tenant_id, max_unique=128, fallback="other_tenant")
        if input_tokens > 0:
            FINOPS_TOKENS_TOTAL.labels(
                tenant_id=safe_tenant, model=safe_model, direction="input"
            ).inc(input_tokens)
        if output_tokens > 0:
            FINOPS_TOKENS_TOTAL.labels(
                tenant_id=safe_tenant, model=safe_model, direction="output"
            ).inc(output_tokens)


def record_prompt_injection_warning(source: str) -> None:
    if _PROM_AVAILABLE:
        PROMPT_INJECTION_WARNINGS_TOTAL.labels(
            source=_bound_label("inj_source", source, max_unique=48, fallback="external_source")
        ).inc()


def record_tool_execution(plugin: str, tool: str, status: str) -> None:
    if _PROM_AVAILABLE:
        TOOL_EXECUTIONS_TOTAL.labels(
            plugin=_bound_label("tool_plugin", plugin, max_unique=32, fallback="external_mcp"),
            tool=_bound_label("tool_name", tool, max_unique=64, fallback="external_tool"),
            status=status,
        ).inc()
