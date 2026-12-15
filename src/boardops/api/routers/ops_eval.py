"""只读观测（Trace/事故/Overview/审批审计）、前端双工作台挂载、评测报告与多模态读图路由。"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Annotated, Any, Literal

import anyio
from fastapi import APIRouter, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse

from boardops.api import main as _api
from boardops.api.schemas import GuardrailTestRequest, MultimodalPresetRequest
from boardops.auth import can_manage_iam, is_system_operator
from boardops.llm.client import ProviderName, is_cloud_provider
from boardops.ops.audit_sink import get_audit_sink
from boardops.ops.guardrails import GuardrailCheckResult, run_input_guardrail
from boardops.ops.trace_store import TraceRecord
from boardops.rag.multimodal import (
    DATASHEET_DIAGRAM_PRESETS,
    MultimodalAnalysisResult,
    MultimodalHardwareAnalyzer,
    load_preset_png_bytes,
)

logger = logging.getLogger(__name__)
router = APIRouter(tags=["ops-eval-multimodal"])


@router.get("/ops/traces", response_model=list[TraceRecord])
def list_ops_traces(request: Request, limit: int = 20) -> list[TraceRecord]:
    """查询持久化的最近请求审计 Trace 列表（仅管理员，按租户隔离）。"""
    principal = _api._require_admin(request)
    return _api.get_trace_store().list_recent_traces(
        limit=min(max(1, limit), 100),
        tenant_id=principal.tenant_id,
    )


@router.get("/ops/traces/{trace_id}", response_model=TraceRecord)
def get_ops_trace_detail(trace_id: str, request: Request) -> TraceRecord:
    """按 trace_id 回溯完整推理与核验明细（仅管理员，按租户隔离）。"""
    principal = _api._require_admin(request)
    rec = _api.get_trace_store().get_trace(trace_id, tenant_id=principal.tenant_id)
    if rec is None:
        raise HTTPException(status_code=404, detail=f"Trace '{trace_id}' not found.")
    return rec


@router.get("/ops/incidents")
def list_ops_incidents(request: Request, limit: int = 50) -> list[dict[str, Any]]:
    """查询 Kafka alarm-worker 实时聚合去噪并落盘的单板告警事故单（仅管理员，按租户隔离）。"""
    principal = _api._require_admin(request)
    return _api.get_trace_store().list_incidents(
        limit=min(max(1, limit), 200),
        tenant_id=principal.tenant_id,
    )


@router.get("/ops/overview")
def get_ops_overview(request: Request) -> dict[str, Any]:
    """只读 Harness 全局可观测性聚合指标（无条件强制校验 admin 权限与 scope）。"""
    principal = _api._require_admin(request)
    _api._enforce_demo_rate_limit(request)
    settings = _api.get_settings()
    redis_layer = _api.get_redis_layer()
    store = _api.get_trace_store()
    stats = store.get_ops_overview_stats(tenant_id=principal.tenant_id)
    plugins = _api.get_plugin_registry().list_public_metadata()
    rag_collection = (
        settings.es_index_name
        if settings.rag_backend == "elasticsearch"
        else (
            settings.qdrant_collection_v3
            if settings.use_qdrant_native_hybrid
            else settings.qdrant_collection_v2
        )
    )
    return {
        "read_only_mode": True,
        "auth_mode": settings.auth_mode,
        "instance_id": settings.instance_id,
        "demo_mode": settings.demo_mode,
        "pg_enabled": bool(settings.pg_dsn.strip()),
        "pg_rls_enabled": bool(getattr(store, "rls_enabled", False)),
        "redis_enabled": redis_layer.enabled,
        "redis_ok": redis_layer.ping() if redis_layer.enabled else False,
        "rag_backend": settings.rag_backend,
        "rag_collection": rag_collection,
        "native_hybrid": settings.use_qdrant_native_hybrid
        or settings.rag_backend == "elasticsearch",
        "mcp_remote": bool(settings.mcp_tools_url.strip()),
        "kafka_enabled": bool(settings.kafka_bootstrap_servers.strip()),
        "kb_version": redis_layer.get_kb_version() if redis_layer.enabled else 1,
        "plugin_count": len(plugins),
        "plugins": plugins,
        "stats": stats,
        "quota": _api.get_quota_manager().get_tenant_snapshot(principal.tenant_id),
        "audit_sink": (
            get_audit_sink().get_stats()
            if is_system_operator(principal, system_tenant=settings.system_admin_tenant)
            else {"restricted": True}
        ),
        "sandbox_backend": _api._get_sandbox_executor().backend_name,
        "oidc_configured": _api.get_auth_service().oidc_provider.configured,
        "dynamic_provider_count": len(
            store.list_llm_providers(tenant_id=principal.tenant_id, enabled_only=True)
        )
        if hasattr(store, "list_llm_providers")
        else 0,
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


@router.get("/ops/metrics/timeseries")
def get_ops_metrics_timeseries(
    request: Request,
    window_hours: int = 24,
    bucket: Literal["hour", "day"] = "hour",
) -> dict[str, Any]:
    """实时运营态时序观测接口：基于真实 traces / session_events / tool_checkpoints / ingest_jobs 聚合（严禁混入静态离线评测数据）。"""
    principal = _api._require_admin(request)
    _api._enforce_demo_rate_limit(request)
    eff_hours = max(1, min(int(window_hours), 24 * 90))
    return _api.get_trace_store().get_ops_timeseries(
        tenant_id=principal.tenant_id,
        window_hours=eff_hours,
        bucket=bucket,
    )


@router.get("/ops/tool-checkpoints")
def list_ops_tool_checkpoints(request: Request, limit: int = 40) -> list[dict[str, Any]]:
    """只读审计视图：查询跨插件通用高危工具审批历史（无条件强制校验 admin 权限与 scope）。"""
    principal = _api._require_admin(request)
    return _api.get_trace_store().list_tool_checkpoints(
        limit=min(max(1, limit), 100),
        tenant_id=principal.tenant_id,
    )


@router.post("/ops/guardrail/check", response_model=GuardrailCheckResult)
def check_guardrail(req: GuardrailTestRequest, request: Request) -> GuardrailCheckResult:
    """在线测试提示词注入检测与上云前敏感 IP/MAC/SN/密钥自动脱敏（需认证）。"""
    _api._resolve_principal(request)
    _api._enforce_demo_rate_limit(request)
    return run_input_guardrail(req.text, redact_for_cloud=req.redact_for_cloud)


@router.get("/", include_in_schema=False)
def serve_console_ui() -> FileResponse:
    """挂载 DSH 级对话式 Agent Harness 工作台（零外链零 inline 严格 CSP）。"""
    if not _api.UI_INDEX_PATH.exists():
        raise HTTPException(status_code=404, detail="UI file ui/index.html not found.")
    return FileResponse(
        _api.UI_INDEX_PATH,
        media_type="text/html; charset=utf-8",
        headers={"Content-Security-Policy": _api._UI_CSP_HEADER},
    )


@router.get("/admin", include_in_schema=False)
def serve_admin_ui() -> FileResponse:
    """挂载严格只读数据可视化监控与静态 IAM 后台（零代审批按钮 + 严格 CSP）。"""
    if not _api.UI_ADMIN_PATH.exists():
        raise HTTPException(status_code=404, detail="UI file ui/admin.html not found.")
    return FileResponse(
        _api.UI_ADMIN_PATH,
        media_type="text/html; charset=utf-8",
        headers={"Content-Security-Policy": _api._UI_CSP_HEADER},
    )


@router.get("/studio", include_in_schema=False)
@router.get("/setup", include_in_schema=False)
def serve_studio_ui() -> FileResponse:
    """挂载 React + TypeScript 工程工作台与零配置首启向导（零内联严格 CSP）。"""
    if not _api.UI_STUDIO_PATH.exists():
        raise HTTPException(
            status_code=404,
            detail="UI bundle ui/static/studio/index.html not found. Run `npm run build` in web/.",
        )
    return FileResponse(
        _api.UI_STUDIO_PATH,
        media_type="text/html; charset=utf-8",
        headers={
            "Content-Security-Policy": _api._UI_CSP_HEADER,
            "Cache-Control": "no-cache",
        },
    )


@router.get("/eval/reports")
def get_eval_reports(request: Request) -> dict[str, Any]:
    """读取 eval/reports/ 下的全版本真实评测与混沌报告 JSON（需认证，线程安全 30 秒缓存）。"""
    _api._resolve_principal(request)
    now = time.monotonic()
    with _api._EVAL_REPORTS_LOCK:
        if _api._EVAL_REPORTS_CACHE is not None and (now - _api._EVAL_REPORTS_CACHE[0]) < 30.0:
            return _api._EVAL_REPORTS_CACHE[1]
    reports_dir = _api.REPORTS_DIR
    project_root = _api.PROJECT_ROOT
    files = {
        "rag_ablation": reports_dir / "rag_v1_vs_v2_report.json",
        "rag_v2_120q_base": reports_dir / "rag_v2_enterprise_120q_base.json",
        "rag_v2_120q": reports_dir / "rag_v2_enterprise_120q.json",
        "agent_v3": reports_dir / "agent_v3_report.json",
        "architecture_comparison": reports_dir / "architecture_comparison.json",
        "concurrency_bench": reports_dir / "concurrency_bench.json",
        "gemini_ultra": reports_dir / "gemini_ultra_eval.json",
        "sft_dataset_quality": project_root / "data" / "finetune" / "dataset_quality_report.json",
        "dpo_dataset_quality": project_root / "data" / "finetune" / "dpo_dataset_report.json",
        "qlora_metrics": reports_dir / "qlora_training_metrics.json",
        "dpo_metrics": reports_dir / "dpo_training_metrics.json",
        "vllm_benchmark": reports_dir / "vllm_benchmark_report.json",
        "gpu_rerank": reports_dir / "gpu_rerank_report.json",
        "finetune_ablation": reports_dir / "finetune_ablation_report.json",
        "raw_sft_gain": reports_dir / "raw_sft_gain_probe.json",
        "distributed_v3": reports_dir / "distributed_v3_report.json",
        "harness_v4": reports_dir / "harness_v4_eval_report.json",
        "security_redteam": reports_dir / "security_redteam_report.json",
        "feedback_flywheel": reports_dir / "feedback_flywheel_report.json",
        "rag_v3_300q_ablation": reports_dir / "rag_v3_300q_ablation_report.json",
        "bench_120k_es_vs_qdrant": reports_dir / "bench_120k_es_vs_qdrant.json",
        "agent_v2_90q_pass3": reports_dir / "agent_v2_90q_pass3_report.json",
        "ingest_120k_summary": reports_dir / "ingest_120k_summary.json",
        "minimax_autonomy_live": reports_dir / "minimax_autonomy_live_report.json",
    }
    payload: dict[str, Any] = {}
    for key, path in files.items():
        if path.exists():
            payload[key] = json.loads(path.read_text(encoding="utf-8"))
        else:
            payload[key] = None
    payload["has_qlora_loss_curve"] = (reports_dir / "qlora_loss_curve.png").exists()
    payload["has_dpo_curve"] = (reports_dir / "dpo_training_curve.png").exists()
    with _api._EVAL_REPORTS_LOCK:
        _api._EVAL_REPORTS_CACHE = (now, payload)
    return payload


@router.get("/eval/reports/qlora_loss_curve.png")
def get_qlora_loss_curve(request: Request) -> FileResponse:
    """返回 QLoRA 训练/验证 Loss 曲线图 PNG（需认证）。"""
    _api._resolve_principal(request)
    img_path = _api.REPORTS_DIR / "qlora_loss_curve.png"
    if not img_path.exists():
        raise HTTPException(status_code=404, detail="qlora_loss_curve.png not found.")
    return FileResponse(img_path, media_type="image/png")


@router.get("/eval/reports/dpo_training_curve.png")
def get_dpo_training_curve(request: Request) -> FileResponse:
    """返回 Stage-2 DPO Loss 与 Chosen/Rejected Reward Margin 曲线图 PNG（需认证）。"""
    _api._resolve_principal(request)
    img_path = _api.REPORTS_DIR / "dpo_training_curve.png"
    if not img_path.exists():
        raise HTTPException(status_code=404, detail="dpo_training_curve.png not found.")
    return FileResponse(img_path, media_type="image/png")


@router.get("/multimodal/presets")
def get_multimodal_presets(request: Request) -> list[dict[str, Any]]:
    """列出内置的 4 张公开芯片手册经典图表页（需认证与限流保护）。"""
    _api._resolve_principal(request)
    _api._enforce_demo_rate_limit(request)
    return [p.model_dump() for p in DATASHEET_DIAGRAM_PRESETS]


@router.get("/multimodal/presets/{preset_id}/image")
def get_multimodal_preset_image(preset_id: str, request: Request) -> Response:
    """返回预渲染或实时渲染的公开芯片手册图表 PNG 图片（需认证与限流防未授权 PDF 渲染 DoS）。"""
    _api._resolve_principal(request)
    _api._enforce_demo_rate_limit(request)
    preset = next((p for p in DATASHEET_DIAGRAM_PRESETS if p.preset_id == preset_id), None)
    if preset is None:
        raise HTTPException(status_code=404, detail=f"Preset '{preset_id}' not found.")
    try:
        png_bytes = load_preset_png_bytes(preset, _api.get_settings(), dpi=140)
    except (FileNotFoundError, ValueError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return Response(content=png_bytes, media_type="image/png")


@router.post("/multimodal/analyze-preset", response_model=MultimodalAnalysisResult)
def analyze_multimodal_preset(
    req: MultimodalPresetRequest, request: Request
) -> MultimodalAnalysisResult:
    """调用多模态模型深度解读内置芯片手册图表页（需认证、Scope、配额、出云 DLP 脱敏与并发信号量保护）。"""
    principal = _api._resolve_principal(request)
    _api._require_scope(principal, "chat")
    _api._enforce_demo_rate_limit(request)
    eff_provider, eff_model = _api._enforce_llm_budget(principal, req.model, provider=req.provider)
    safe_q = req.question
    if safe_q:
        guard = run_input_guardrail(safe_q, redact_for_cloud=is_cloud_provider(eff_provider))
        if guard.blocked:
            raise HTTPException(status_code=400, detail=guard.reason)
        safe_q = guard.redacted_text
    analyzer = MultimodalHardwareAnalyzer()
    vision_model = req.model if (eff_provider == "local" and not req.model) else eff_model
    with _api._acquire_llm_slot(), _api._reserve_llm_inflight(principal, 512):
        try:
            res, _ = analyzer.analyze_datasheet_preset(
                req.preset_id,
                question=safe_q,
                provider=eff_provider,
                model=vision_model,
            )
            _api.get_quota_manager().record_usage(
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
            raise HTTPException(
                status_code=502, detail="多模态图表分析失败，请检查后端日志。"
            ) from exc


@router.post("/multimodal/analyze-upload", response_model=MultimodalAnalysisResult)
async def analyze_multimodal_upload(
    request: Request,
    file: Annotated[UploadFile, File()],
    question: Annotated[
        str, Form()
    ] = "请解读该示波器波形/硬件图纸中的关键信号特征、潜在异常和排查建议。",
    provider: Annotated[ProviderName | None, Form()] = None,
    model: Annotated[str | None, Form()] = None,
) -> MultimodalAnalysisResult:
    """上传示波器波形截图或原理图执行多模态分析（非阻塞认证/限流/配额 + 魔数校验 + 注入护栏）。"""
    principal = await anyio.to_thread.run_sync(_api._resolve_principal, request)
    _api._require_scope(principal, "chat")
    await anyio.to_thread.run_sync(_api._enforce_demo_rate_limit, request)
    eff_provider, eff_model = await anyio.to_thread.run_sync(
        lambda: _api._enforce_llm_budget(principal, model, provider=provider)
    )
    guard = run_input_guardrail(question[:4000], redact_for_cloud=is_cloud_provider(eff_provider))
    if guard.blocked:
        raise HTTPException(status_code=400, detail=guard.reason)
    safe_q = guard.redacted_text
    raw_bytes = await _api._read_upload_bounded(file, max_bytes=10 * 1024 * 1024)
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="上传文件为空。")
    mime = (file.content_type or "image/png").split(";", 1)[0].strip().lower()
    if mime not in ("image/png", "image/jpeg", "image/jpg", "image/gif", "image/webp"):
        raise HTTPException(
            status_code=400,
            detail="仅支持上传 PNG/JPEG/GIF/WEBP 位图格式（拒绝 SVG 等可执行格式）。",
        )
    if not _api._validate_image_magic_bytes(raw_bytes, mime):
        raise HTTPException(
            status_code=400, detail="上传文件头魔数与声明图片格式不匹配，已拒绝解析。"
        )
    vision_model = model if (eff_provider == "local" and not model) else eff_model

    def _run_analysis() -> MultimodalAnalysisResult:
        with _api._acquire_llm_slot(), _api._reserve_llm_inflight(principal, 512):
            res = MultimodalHardwareAnalyzer().analyze_image_bytes(
                raw_bytes,
                mime_type=mime,
                question=safe_q,
                provider=eff_provider,
                model=vision_model,
                source_label=Path(file.filename or "uploaded_image").name,
            )
            _api.get_quota_manager().record_usage(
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
