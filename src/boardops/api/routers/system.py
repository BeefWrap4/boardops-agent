"""系统健康检查、指标、OAM 只读查询、寄存器解码、仿真预处理与模型连通性路由。"""

from __future__ import annotations

import logging
from typing import Any

import anyio
from fastapi import APIRouter, HTTPException, Request, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from boardops.api import main as _api
from boardops.api.schemas import (
    LLMPingRequest,
    RegisterParseRequest,
    ScenarioPreprocessResponse,
)
from boardops.llm.client import LLMResponse, is_cloud_provider
from boardops.ops.guardrails import run_input_guardrail
from boardops.simulator.board_sim import aggregate_alarm_storm
from boardops.tools.issue_triage import list_issue_tickets
from boardops.tools.log_inspector import list_offline_log_bundles
from boardops.tools.oam_gateway import get_station_oam_gateway
from boardops.tools.register_tools import (
    RegisterParseResult,
    list_register_schemas,
    parse_register_hex,
)

logger = logging.getLogger(__name__)
router = APIRouter(tags=["system"])


@router.get("/health")
async def health() -> dict[str, Any]:
    """非阻塞健康检查接口：避免同步 Redis ping 阻塞事件循环。"""
    settings = _api.get_settings()
    redis_layer = _api.get_redis_layer()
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


@router.get("/metrics", include_in_schema=False)
def prometheus_metrics(request: Request) -> Response:
    """公网入口默认关闭 /metrics（仅内网 METRICS_PORT 采集）；显式开启时仅限主控租户系统运维访问。"""
    _api._require_system_operator(request)
    if not _api.get_settings().public_metrics_enabled:
        raise HTTPException(
            status_code=403,
            detail="公网入口已关闭 /metrics 端点，请通过内网 METRICS_PORT 采集 Prometheus 指标。",
        )
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)


@router.get("/oam/topology")
def get_oam_topology(request: Request) -> dict[str, Any]:
    """查询站级 BBU-HUB-RRU 三级拓扑与 WebLMT 并发维护会话池状态（要求已认证主体）。"""
    principal = _api._resolve_principal(request)
    _api._require_scope(principal, "tools:read")
    topo = get_station_oam_gateway().query_station_oam("DSP TOPO", owner=principal.username)
    topo["session_pool"] = get_station_oam_gateway().get_session_pool_status()
    return topo


@router.get("/oam/logs/bundles")
def get_oam_log_bundles(request: Request) -> list[dict[str, Any]]:
    """列出内置脱敏现网四类离线日志巡检包。"""
    principal = _api._resolve_principal(request)
    _api._require_scope(principal, "tools:read")
    return list_offline_log_bundles()


@router.get("/oam/tickets")
def get_oam_issue_tickets(request: Request) -> list[dict[str, Any]]:
    """列出内置脱敏测试与现网反馈问题单。"""
    principal = _api._resolve_principal(request)
    _api._require_scope(principal, "tools:read")
    return list_issue_tickets()


@router.get("/tools/register-schemas")
def get_register_schemas(request: Request) -> list[dict[str, str | int]]:
    """查询系统已支持的芯片寄存器位域模板列表（需认证与限流保护）。"""
    _api._resolve_principal(request)
    _api._enforce_demo_rate_limit(request)
    return list_register_schemas()


@router.post("/tools/parse-register", response_model=RegisterParseResult)
def api_parse_register(req: RegisterParseRequest, request: Request) -> RegisterParseResult:
    """精确解析十六进制寄存器值，输出每个位域含义及异常清单（需认证与限流保护）。"""
    _api._resolve_principal(request)
    _api._enforce_demo_rate_limit(request)
    try:
        return parse_register_hex(req.schema_id, req.hex_value)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/sim/scenarios")
def list_scenarios(request: Request) -> list[dict[str, str | int]]:
    """列出所有内置单板故障仿真场景（需认证与限流保护）。"""
    _api._resolve_principal(request)
    _api._enforce_demo_rate_limit(request)
    return [
        {
            "scenario_id": s.scenario_id,
            "title": s.title,
            "description": s.description,
            "raw_event_count": len(s.events),
        }
        for s in _api.SCENARIOS.values()
    ]


@router.get("/sim/scenarios/{scenario_id}/preprocess", response_model=ScenarioPreprocessResponse)
def preprocess_scenario(scenario_id: str, request: Request) -> ScenarioPreprocessResponse:
    """对指定故障场景执行确定性预处理（需认证与限流保护）。"""
    _api._resolve_principal(request)
    _api._enforce_demo_rate_limit(request)
    scenario = _api.SCENARIOS.get(scenario_id)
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


@router.post("/llm/ping", response_model=LLMResponse)
def llm_ping(req: LLMPingRequest, request: Request) -> LLMResponse:
    """测试本地 Ollama/vLLM 或云端 Gemini 模型网关是否连通（需登录、Scope、配额、限流与出云 DLP 脱敏）。"""
    principal = _api._resolve_principal(request)
    if principal.role == "guest":
        raise HTTPException(status_code=403, detail="访客角色不允许调用模型网关探测接口。")
    _api._require_scope(principal, "chat")
    _api._enforce_demo_rate_limit(request)
    eff_provider, eff_model = _api._enforce_llm_budget(principal, req.model, provider=req.provider)
    guard = run_input_guardrail(req.prompt, redact_for_cloud=is_cloud_provider(eff_provider))
    if guard.blocked:
        raise HTTPException(status_code=400, detail=guard.reason)
    gateway = _api.get_llm_gateway()
    with (
        _api._acquire_llm_slot(),
        _api._reserve_llm_inflight(principal, max(64, len(guard.redacted_text) // 3 + 128)),
    ):
        try:
            resp = gateway.generate(guard.redacted_text, provider=eff_provider, model=eff_model)
            _api.get_quota_manager().record_usage(
                principal,
                model=resp.model,
                input_tokens=resp.input_tokens or max(16, len(guard.redacted_text) // 3),
                output_tokens=resp.output_tokens or max(16, len(resp.text) // 3),
                cached_tokens=resp.cached_tokens,
            )
            return resp
        except Exception as exc:
            logger.exception("LLM ping failed")
            raise HTTPException(
                status_code=502, detail="模型网关探测失败，请检查后端日志。"
            ) from exc
