"""LangGraph 7 节点确定性单板告警诊断状态机、HITL 审批恢复与多轮追问路由。"""

from __future__ import annotations

import logging
import threading
import uuid
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse

from boardops.agent.state import DiagnosisReport
from boardops.api import main as _api
from boardops.api.schemas import (
    AgentApprovalResumeRequest,
    AgentDiagnoseRequest,
    AgentFollowupRequest,
)
from boardops.auth import can_manage_iam, has_scope
from boardops.llm.client import is_cloud_provider
from boardops.ops.guardrails import run_input_guardrail
from boardops.ops.quota import QuotaExceededError

logger = logging.getLogger(__name__)
router = APIRouter(tags=["agent"])


@router.post("/agent/diagnose", response_model=DiagnosisReport)
def agent_diagnose(req: AgentDiagnoseRequest, request: Request) -> DiagnosisReport:
    """触发 LangGraph 状态机执行端到端告警诊断（强制认证、Scope、配额、会话与租户归属校验）。"""
    principal = _api._resolve_principal(request)
    _api._require_scope(principal, "chat")
    _api._require_scope(principal, "tools:read")
    _api._require_scope(principal, "rag")
    _api._enforce_demo_rate_limit(request)
    if req.require_approval and principal.role in ("guest", "viewer"):
        raise HTTPException(
            status_code=403, detail=f"角色 '{principal.role}' 无权创建写操作审批工单。"
        )
    eff_provider, eff_model = _api._enforce_llm_budget(principal, req.model, provider=req.provider)
    if req.scenario_id not in _api.SCENARIOS:
        raise HTTPException(status_code=404, detail=f"Scenario '{req.scenario_id}' not found.")
    if req.session_id:
        _api._validate_session_ownership(req.session_id, principal, allow_admin=False)
    if req.thread_id:
        existing_ticket = _api.get_trace_store().get_approval_ticket(req.thread_id)
        if existing_ticket is not None:
            raise HTTPException(
                status_code=409,
                detail="该 thread_id 已存在或不可复用，请使用新的 thread_id 或留空由服务端自动生成。",
            )
    acl = principal.to_acl_context()
    target_sid = req.session_id or f"diag_{principal.user_id}_{req.scenario_id}"
    with _api._acquire_llm_slot(), _api._reserve_llm_inflight(principal, 512):
        try:
            report = _api.get_diagnosis_agent().diagnose(
                req.scenario_id,
                provider=eff_provider,
                model=eff_model,
                max_retries=req.max_retries,
                thread_id=req.thread_id,
                require_approval=req.require_approval,
                acl_context=acl,
            )
            _api.get_quota_manager().record_usage(
                principal,
                model=report.model,
                input_tokens=380,
                output_tokens=max(120, len(report.diagnosis.root_cause_summary) // 2),
            )
            _api._persist_diagnosis_trace_and_memory(report, target_sid, principal=principal)
            return report
        except Exception as exc:
            logger.exception("Agent diagnosis failed")
            raise HTTPException(status_code=500, detail="单板诊断状态机执行失败。") from exc


@router.post("/agent/diagnose/{thread_id}/resume", response_model=DiagnosisReport)
def agent_diagnose_resume(
    thread_id: str,
    req: AgentApprovalResumeRequest,
    request: Request,
) -> DiagnosisReport:
    """从 PostgreSQL Checkpoint 恢复高危写修复流程（强制校验审批人角色、tools:write Scope 与租户归属）。"""
    principal = _api._resolve_principal(request)
    if principal.role not in ("oncall_admin", "platform_admin") or not has_scope(
        principal, "tools:write"
    ):
        raise HTTPException(
            status_code=403,
            detail=f"角色 '{principal.role}' 或当前令牌缺少 tools:write 作用域，无权审批高危硬件写操作。",
        )
    _api._enforce_demo_rate_limit(request)
    try:
        report = _api.get_diagnosis_agent().resume_approval(
            thread_id,
            approved=req.approved,
            approver=principal.username,
            approver_role=principal.role,
            tenant_id=principal.tenant_id,
            idempotency_key=req.idempotency_key,
            reason=req.reason,
        )
        _api._persist_diagnosis_trace_and_memory(
            report, f"diag_{principal.user_id}_{thread_id}", principal=principal
        )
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


@router.get("/agent/approvals")
def list_agent_approvals(request: Request, limit: int = 30) -> list[dict[str, Any]]:
    """查询持久化的人工审批工单列表（仅管理员可访问，按租户隔离）。"""
    principal = _api._require_admin(request)
    return _api.get_trace_store().list_approval_tickets(
        limit=min(max(1, limit), 100),
        tenant_id=principal.tenant_id,
    )


@router.post("/agent/diagnose/stream")
def agent_diagnose_stream(req: AgentDiagnoseRequest, request: Request) -> StreamingResponse:
    """SSE 实时推送 LangGraph 诊断状态机进度（认证、Scope、配额、会话/thread_id 租户归属校验与前置并发槽位）。"""
    principal = _api._resolve_principal(request)
    _api._require_scope(principal, "chat")
    _api._require_scope(principal, "tools:read")
    _api._require_scope(principal, "rag")
    _api._enforce_demo_rate_limit(request)
    if req.require_approval and principal.role in ("guest", "viewer"):
        raise HTTPException(
            status_code=403, detail=f"角色 '{principal.role}' 无权创建写操作审批工单。"
        )
    last_event_id = request.headers.get("last-event-id", "").strip()
    redis_layer = _api.get_redis_layer()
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
        eff_provider, eff_model = _api._resolve_effective_provider_model(req.provider, req.model)
    else:
        eff_provider, eff_model = _api._enforce_llm_budget(
            principal, req.model, provider=req.provider
        )
        if req.scenario_id not in _api.SCENARIOS:
            raise HTTPException(status_code=404, detail=f"Scenario '{req.scenario_id}' not found.")
        if req.session_id:
            _api._validate_session_ownership(req.session_id, principal, allow_admin=False)
        if req.thread_id:
            existing_ticket = _api.get_trace_store().get_approval_ticket(req.thread_id)
            if existing_ticket is not None:
                raise HTTPException(
                    status_code=409,
                    detail="该 thread_id 已存在或不可复用，请使用新的 thread_id 或留空由服务端自动生成。",
                )
        run_id = f"run_{uuid.uuid4().hex[:12]}"
        redis_layer.register_sse_owner(
            run_id, tenant_id=principal.tenant_id, user_id=principal.user_id
        )
    acl = principal.to_acl_context()

    slot_lock = threading.Lock()
    slot_held = False
    cancel_token = None
    if not is_replay:
        _api._acquire_llm_slot_now()
        slot_held = True
        cancel_token = _api.get_cancel_registry().create(
            run_id, tenant_id=principal.tenant_id, user_id=principal.user_id
        )

    def _release_slot() -> None:
        nonlocal slot_held
        with slot_lock:
            if slot_held:
                slot_held = False
                _api._LLM_SEMAPHORE.release()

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
                    yield _api._format_sse(frame["event"], frame["data"], event_id=frame["id"])
                return

            try:
                reserve_day, reserved_toks = _api.get_quota_manager().check_and_reserve_inflight(
                    principal, 512
                )
            except QuotaExceededError as qerr:
                yield _api._format_sse(
                    "error", {"event": "error", "code": 429, "message": str(qerr)}
                )
                return

            started_agent = True
            for item in _api.get_diagnosis_agent().diagnose_stream(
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
                    _api.get_quota_manager().record_usage(
                        principal,
                        model=report.model,
                        input_tokens=380,
                        output_tokens=max(120, len(report.diagnosis.root_cause_summary) // 2),
                    )
                    done_billed = True
                    tid = _api._persist_diagnosis_trace_and_memory(
                        report, target_sid, principal=principal
                    )
                    item["trace_id"] = tid
                ev_id = redis_layer.publish_sse_event(run_id, ev, item)
                yield _api._format_sse(ev, item, event_id=ev_id)
        except HTTPException as exc:
            yield _api._format_sse(
                "error", {"event": "error", "code": exc.status_code, "message": exc.detail}
            )
        except Exception:
            logger.exception("Diagnosis SSE stream failed (run_id=%s)", run_id)
            yield _api._format_sse(
                "error",
                {"event": "error", "code": 500, "message": "流式诊断执行异常，请稍后重试。"},
            )
        finally:
            if reserve_day is not None and reserved_toks > 0:
                _api.get_quota_manager().release_inflight(principal, reserved_toks, day=reserve_day)
            if not done_billed and started_agent:
                try:
                    _api.get_quota_manager().record_usage(
                        principal,
                        model=eff_model,
                        input_tokens=380,
                        output_tokens=max(32, streamed_chars // 3),
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.debug("Fallback diagnosis SSE billing skipped: %s", exc)
            if cancel_token is not None:
                _api.get_cancel_registry().release(run_id)
            _release_slot()

    return _api._ManagedStreamingResponse(
        _event_gen(),
        on_close=_release_slot,
        on_disconnect=(
            None
            if is_replay
            else lambda: _api.get_cancel_registry().cancel(
                run_id, tenant_id=principal.tenant_id, user_id=principal.user_id, is_admin=True
            )
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "X-Run-Id": run_id,
        },
    )


@router.post("/agent/followup")
def agent_followup(req: AgentFollowupRequest, request: Request) -> dict[str, Any]:
    """基于持久化长短期记忆与滑动窗口裁剪的多轮故障排查追问接口（强制认证、Scope、配额、出云 DLP 与会话隔离）。"""
    principal = _api._resolve_principal(request)
    _api._require_scope(principal, "chat")
    _api._require_scope(principal, "tools:read")
    _api._require_scope(principal, "rag")
    _api._enforce_demo_rate_limit(request)
    eff_provider, eff_model = _api._enforce_llm_budget(principal, req.model, provider=req.provider)
    guard = run_input_guardrail(req.question, redact_for_cloud=is_cloud_provider(eff_provider))
    if guard.blocked:
        raise HTTPException(status_code=400, detail=guard.reason)
    safe_q = guard.redacted_text
    _api._validate_session_ownership(req.session_id, principal, allow_admin=False)
    acl = principal.to_acl_context()
    with (
        _api._acquire_llm_slot(),
        _api._reserve_llm_inflight(principal, max(256, len(safe_q) // 3 + 128)),
    ):
        try:
            res = _api.get_diagnosis_agent().followup(
                req.session_id,
                safe_q,
                _api.get_trace_store(),
                provider=eff_provider,
                model=eff_model,
                acl_context=acl,
                owner_user_id=principal.user_id,
                role=principal.role,
            )
            _api.get_quota_manager().record_usage(
                principal,
                model=str(res.get("model") or eff_model),
                input_tokens=max(64, len(safe_q) // 3),
                output_tokens=max(32, len(str(res.get("answer") or "")) // 3),
            )
            res["trace_id"] = _api.get_trace_store().save_trace(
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
