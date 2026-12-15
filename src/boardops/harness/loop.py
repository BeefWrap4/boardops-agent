"""BoardOps-Agent v4.0 领域无关通用微内核执行循环（UniversalAgentLoop）。

设计约束（微内核红线）：
- 本模块严禁硬编码任何具体业务插件名或领域实体名；
- 直接对话由大模型自主判断是否调用工具；支持 `/use <plugin>` 与插件声明的 `/cmd` 显式指派；
- 统一集成：五维 RBAC、FinOps 多级配额与循环熔断、跨副本级联 Cancel、防间接注入隔离、
  以及适用于任意插件任意写工具的通用对话内审批检查点（`tool_approval_checkpoints`）。
"""

from __future__ import annotations

import json
import logging
import re
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from boardops.auth.models import Principal
from boardops.auth.rbac import can_approve_tool, can_use_plugin, evaluate_tool_risk
from boardops.config import Settings, get_settings
from boardops.harness.cancellation import CancellationRegistry, CancellationToken
from boardops.harness.compaction import (
    auto_compact_messages,
    is_context_overflow_error,
)
from boardops.harness.context import (
    CONTEXT_BUDGET_CHARS,
    build_context_telemetry,
    build_runtime_context_snapshot,
    get_model_context_window,
)
from boardops.harness.hooks import PermissionPreset, PolicyHookEngine
from boardops.harness.registry import PluginRegistry
from boardops.harness.sandbox import resolve_jailed_workspace_root
from boardops.harness.tool_hub import ToolDescriptor, ToolHub
from boardops.llm.client import LLMGateway, ProviderName, ToolCallChunk, is_cloud_provider
from boardops.ops.guardrails import redact_sensitive_info
from boardops.ops.quota import FinOpsQuotaManager, QuotaExceededError
from boardops.ops.security import mint_approval_token
from boardops.ops.telemetry import record_approval_interrupt, record_plugin_execution

SlashCommandFastHandler = Callable[[dict[str, Any]], Iterator[dict[str, Any]] | None]
FastPathMatcherFn = Callable[[dict[str, Any]], bool]
FastPathStreamFn = Callable[[dict[str, Any]], Iterator[dict[str, Any]]]
ApprovalMatcherFn = Callable[[str], bool]
ApprovalDelegatorFn = Callable[[dict[str, Any]], dict[str, Any]]
logger = logging.getLogger(__name__)


def _partition_tool_batches(
    calls: list[tuple[ToolCallChunk, ToolDescriptor]],
) -> list[tuple[bool, list[tuple[ToolCallChunk, ToolDescriptor]]]]:
    """按工具 `is_concurrency_safe` 将同轮工具切分为「可并行组」与「串行屏障」，防止状态/会话槽位竞态。"""
    batches: list[tuple[bool, list[tuple[ToolCallChunk, ToolDescriptor]]]] = []
    for item in calls:
        is_safe = bool(getattr(item[1], "is_concurrency_safe", True))
        if is_safe and batches and batches[-1][0]:
            batches[-1][1].append(item)
        else:
            batches.append((is_safe, [item]))
    return batches


class UniversalAgentLoop:
    """领域无关微内核：驱动原生 Function Calling 多步循环、子代理扇出与通用 HITL 检查点续跑。"""

    def __init__(
        self,
        *,
        registry: PluginRegistry,
        tool_hub: ToolHub,
        hook_engine: PolicyHookEngine,
        llm_gateway: LLMGateway,
        store: Any,
        quota_manager: FinOpsQuotaManager | None = None,
        cancel_registry: CancellationRegistry | None = None,
        settings: Settings | None = None,
    ) -> None:
        self.registry = registry
        self.tool_hub = tool_hub
        self.hooks = hook_engine
        self.llm = llm_gateway
        self.store = store
        self.quota = quota_manager or FinOpsQuotaManager(store=store, settings=settings)
        self.cancel_registry = cancel_registry or CancellationRegistry()
        self.settings = settings or get_settings()
        self._slash_handlers: dict[str, SlashCommandFastHandler] = {}
        self._fastpath_delegators: list[tuple[str, FastPathMatcherFn, FastPathStreamFn]] = []
        self._approval_delegators: list[tuple[str, ApprovalMatcherFn, ApprovalDelegatorFn]] = []

    def register_slash_handler(self, command: str, handler: SlashCommandFastHandler) -> None:
        """供插件可选注册确定性斜杠快捷处理器（微内核仅按插件声明动态派发）。"""
        self._slash_handlers[command.strip().lower()] = handler

    def register_fastpath_delegator(
        self,
        name: str,
        matcher: FastPathMatcherFn,
        streamer: FastPathStreamFn,
    ) -> None:
        """幂等注册可插拔确定性快路径流式委托器（将外部专用编排器收敛至统一对话入口）。"""
        key = str(name or "").strip()
        if not key:
            return
        for idx, (existing, _, _) in enumerate(self._fastpath_delegators):
            if existing == key:
                self._fastpath_delegators[idx] = (key, matcher, streamer)
                return
        self._fastpath_delegators.append((key, matcher, streamer))

    def register_approval_delegator(
        self,
        name: str,
        matcher: ApprovalMatcherFn,
        handler: ApprovalDelegatorFn,
    ) -> None:
        """幂等注册非微内核检查点（如外部工作流线程）的对话内统一审批委托器。"""
        key = str(name or "").strip()
        if not key:
            return
        for idx, (existing, _, _) in enumerate(self._approval_delegators):
            if existing == key:
                self._approval_delegators[idx] = (key, matcher, handler)
                return
        self._approval_delegators.append((key, matcher, handler))

    def _run_delegated_fastpath(
        self,
        streamer: FastPathStreamFn,
        ctx: dict[str, Any],
    ) -> Iterator[dict[str, Any]]:
        """执行已注册的快路径委托流，统一接管会话属主同步、FinOps 计费与断流兜底计费。"""
        principal: Principal = ctx["principal"]
        acl = ctx["acl"]
        permitted_plugins: list[str] = list(ctx.get("enabled_plugins") or [])
        eff_provider = str(ctx.get("provider") or "local")
        eff_model = str(ctx.get("model") or "")
        message = str(ctx.get("message") or "")
        req_run_id = str(ctx.get("run_id") or "")
        done_billed = False
        started = False
        streamed_chars = 0
        seen_model = eff_model
        try:
            started = True
            delegated_sid = str(ctx.get("session_id") or "")
            delegated_steps: list[dict[str, Any]] = []
            t_del = time.perf_counter()
            for item in streamer(ctx):
                ev = item["event"]
                if item.get("model"):
                    seen_model = str(item["model"])
                if ev == "token":
                    streamed_chars += len(str(item.get("delta") or ""))
                elif ev == "step":
                    delegated_steps.append(dict(item))
                elif ev == "session":
                    sid_created = item.get("session_id")
                    if sid_created:
                        delegated_sid = str(sid_created)
                        sess_now = self.store.get_chat_session(sid_created)
                        if sess_now is not None:
                            self.store.upsert_chat_session(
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
                elif ev == "done" and "quota" not in item:
                    is_free_fastpath = bool(
                        item.get("cache_hit")
                        or item.get("blocked")
                        or str(item.get("provider") or "") in ("deterministic-mcp", "deterministic")
                    )
                    if is_free_fastpath:
                        item["quota"] = self.quota.get_principal_quota_snapshot(principal)
                    else:
                        tel = item.get("context_telemetry") or {}
                        kv = tel.get("kv_cache") or {}
                        ans_text = str(item.get("answer") or item.get("reply") or "")
                        in_tok = int(kv.get("prompt_tokens") or tel.get("estimated_tokens") or 380)
                        out_tok = int(item.get("output_tokens") or max(64, len(ans_text) // 2))
                        cached_tok = int(kv.get("cached_tokens") or 0)
                        item["quota"] = self.quota.record_usage(
                            principal,
                            model=str(item.get("model") or eff_model),
                            input_tokens=in_tok,
                            output_tokens=out_tok,
                            cached_tokens=cached_tok,
                        )
                    done_billed = True
                    eff_sid = str(item.get("session_id") or delegated_sid or "")
                    if eff_sid:
                        self._record_session_event(
                            eff_sid,
                            "turn/start",
                            {
                                "run_id": req_run_id,
                                "provider": str(item.get("provider") or eff_provider),
                                "model": str(item.get("model") or eff_model),
                                "fastpath": True,
                            },
                            principal=principal,
                        )
                        for st in delegated_steps:
                            self._record_session_event(
                                eff_sid,
                                "tool/result",
                                {
                                    "tool": f"{st.get('plugin', 'fastpath')}__{st.get('tool', 'action')}",
                                    "status": str(st.get("status") or "ok"),
                                    "latency_ms": float(st.get("latency_ms") or 0.0),
                                    "summary": str(st.get("summary") or "")[:240],
                                },
                                principal=principal,
                            )
                        self._record_session_event(
                            eff_sid,
                            "turn/end",
                            {
                                "run_id": req_run_id,
                                "step_count": len(delegated_steps),
                                "cache_hit": bool(item.get("cache_hit")),
                                "fastpath": True,
                            },
                            principal=principal,
                        )
                    if hasattr(self.store, "save_trace"):
                        try:
                            self.store.save_trace(
                                endpoint="/chat/stream",
                                provider=str(item.get("provider") or eff_provider),
                                model=str(item.get("model") or eff_model),
                                latency_ms=float(
                                    item.get("latency_ms")
                                    or round((time.perf_counter() - t_del) * 1000.0, 2)
                                ),
                                input_summary=str(message or "")[:240],
                                output_summary=str(item.get("answer") or item.get("reply") or "")[
                                    :320
                                ],
                                total_tokens=0
                                if is_free_fastpath
                                else int(item.get("total_tokens") or 0),
                                cache_hit=bool(item.get("cache_hit")),
                                verified=not bool(item.get("blocked")),
                                retry_count=0,
                                detail={
                                    "session_id": eff_sid,
                                    "run_id": req_run_id,
                                    "fastpath": True,
                                    "tools": [
                                        f"{s.get('plugin')}/{s.get('tool')}"
                                        for s in delegated_steps[:12]
                                    ],
                                },
                                tenant_id=principal.tenant_id,
                                owner_user_id=principal.user_id,
                            )
                        except Exception as tr_exc:  # noqa: BLE001
                            logger.debug("Delegated fastpath trace skipped: %s", tr_exc)
                elif ev == "done":
                    done_billed = True
                yield item
        finally:
            if not done_billed and (started or streamed_chars > 0):
                try:
                    self.quota.record_usage(
                        principal,
                        model=seen_model,
                        input_tokens=max(128, len(message) // 3),
                        output_tokens=max(16, streamed_chars // 3) if streamed_chars > 0 else 0,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.debug("Fallback delegated stream billing skipped: %s", exc)

    def resume_in_chat_approval(
        self,
        target_id: str,
        *,
        session_id: str,
        principal: Principal,
        approved: bool,
        comment: str = "",
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """对话内统一 HITL 审批恢复入口：微内核 ckpt_* 直走内置检查点，其余派发至已注册审批委托器。"""
        clean_id = (target_id or "").strip()
        if not clean_id:
            raise ValueError("Missing checkpoint_id or thread_id.")
        if clean_id.startswith("ckpt_"):
            return self.resume_tool_checkpoint(
                clean_id,
                principal=principal,
                approved=approved,
                comment=comment,
                expected_session_id=session_id,
            )
        ctx = {
            "target_id": clean_id,
            "session_id": session_id,
            "principal": principal,
            "approved": approved,
            "comment": comment,
            "idempotency_key": idempotency_key,
        }
        for _name, matcher, handler in self._approval_delegators:
            if matcher(clean_id):
                return handler(ctx)
        raise KeyError(f"Approval checkpoint or thread '{clean_id}' not found.")

    def _resolve_workspace_root(self, principal: Principal, session_id: str) -> Path | None:
        try:
            base = (
                Path(tempfile.gettempdir()) / "boardops_workspaces"
                if self.settings.demo_mode
                else Path(self.settings.workspace_sandbox_dir)
            )
            base.mkdir(parents=True, exist_ok=True)
            return resolve_jailed_workspace_root(
                base,
                tenant_id=principal.tenant_id,
                user_id=principal.user_id,
                session_id=session_id or "default",
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("Resolve workspace root skipped: %s", exc)
            return None

    def _record_session_event(
        self,
        session_id: str,
        event_type: str,
        payload: dict[str, Any] | None,
        *,
        principal: Principal,
        owner_user_id: str | None = None,
    ) -> None:
        if not hasattr(self.store, "append_session_event"):
            return
        try:
            self.store.append_session_event(
                session_id,
                event_type,
                payload or {},
                tenant_id=principal.tenant_id,
                owner_user_id=owner_user_id or principal.user_id,
                role=principal.role,
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("append_session_event(%s) skipped: %s", event_type, exc)

    @staticmethod
    def _extract_result_security_level(raw_res: Any) -> int:
        """从工具返回结果中提取最高文档密级（L0/L1/L2），用于全链路数据主权强制落本地路由。"""
        if not isinstance(raw_res, dict):
            return 0
        lvl = int(raw_res.get("max_security_level") or raw_res.get("security_level") or 0)
        for key in ("citations", "hits", "subagent_results"):
            items = raw_res.get(key)
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, dict):
                        lvl = max(
                            lvl,
                            int(item.get("max_security_level") or item.get("security_level") or 0),
                        )
        return lvl

    def _last_runtime_context_hash(self, session_id: str, principal: Principal) -> str:
        if not hasattr(self.store, "list_session_events"):
            return ""
        try:
            evs = self.store.list_session_events(
                session_id,
                limit=80,
                tenant_id=principal.tenant_id,
                owner_user_id=principal.user_id,
                role=principal.role,
            )
            for ev in reversed(evs):
                if ev.get("event_type") == "runtime_context/snapshot":
                    return str((ev.get("payload") or {}).get("hash") or "")
        except Exception:  # noqa: BLE001
            return ""
        return ""

    def _collect_runtime_telemetry_lines(self, active_plugins: list[str]) -> list[str]:
        return self.tool_hub.collect_runtime_telemetry(active_plugins)

    def _load_project_context(
        self, project_id: str, principal: Principal
    ) -> dict[str, Any]:
        """解析租户隔离的项目工作区上下文（绑定的代码仓、关联知识库集合、自定义 SVD/YAML 寄存器、自定义问题单与南向连接）。"""
        pid = (project_id or "").strip()
        if not pid or not hasattr(self.store, "get_project"):
            return {}
        try:
            proj = self.store.get_project(pid, tenant_id=principal.tenant_id)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Project lookup skipped for %s: %s", pid, exc)
            return {}
        if not isinstance(proj, dict):
            return {}

        reg_defs: list[dict[str, Any]] = []
        tickets: list[dict[str, Any]] = []
        connections: list[dict[str, Any]] = []
        if hasattr(self.store, "list_project_register_defs"):
            try:
                reg_defs = self.store.list_project_register_defs(
                    tenant_id=principal.tenant_id, project_id=pid
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug("Project register defs lookup skipped: %s", exc)
        if hasattr(self.store, "list_project_tickets"):
            try:
                tickets = self.store.list_project_tickets(
                    tenant_id=principal.tenant_id, project_id=pid, limit=50
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug("Project tickets lookup skipped: %s", exc)
        if hasattr(self.store, "list_southbound_connections"):
            try:
                connections = self.store.list_southbound_connections(
                    tenant_id=principal.tenant_id, project_id=pid
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug("Project southbound connections lookup skipped: %s", exc)

        repo_path = str(proj.get("repo_path") or "").strip()
        kb_ids = [str(x) for x in (proj.get("kb_collection_ids") or []) if str(x).strip()]
        return {
            "project_id": pid,
            "project": proj,
            "rd_repo_root": repo_path if repo_path and Path(repo_path).exists() else "",
            "project_kb_collection_ids": kb_ids,
            "project_register_defs": reg_defs,
            "project_tickets": tickets,
            "project_connections": connections,
        }

    def _resolve_provider_model(
        self,
        provider: ProviderName | None,
        model: str | None,
    ) -> tuple[ProviderName, str]:
        p: ProviderName = provider or (
            "gemini"
            if (self.settings.demo_mode and self.settings.gemini_api_key)
            else self.settings.default_llm_provider
        )
        m = model or self.settings.resolve_default_model(p)
        return p, m

    def compact_session(
        self,
        session_id: str,
        *,
        provider: ProviderName | None = None,
        model: str | None = None,
        tenant_id: str | None = None,
        owner_user_id: str | None = None,
        role: str | None = None,
    ) -> dict[str, Any]:
        history = self.store.get_trimmed_history(
            session_id,
            max_chars=8000,
            max_recent_turns=24,
            tenant_id=tenant_id,
            owner_user_id=owner_user_id,
            role=role,
        )
        if not history:
            return {
                "session_id": session_id,
                "compacted_turns_removed": 0,
                "summary_chars": 0,
                "summary_text": "当前会话尚无历史轮次，无需压缩。",
            }
        raw_blob = "\n".join(f"[{t.role.upper()}] {t.content[:400]}" for t in history)
        summary = ""
        in_tok = 0
        out_tok = 0
        cached_tok = 0
        used_model = model or ""
        try:
            active_provider, active_model = self._resolve_provider_model(provider, model)
            sess_max_sec = 0
            if hasattr(self.store, "list_chat_messages"):
                try:
                    msgs_meta = self.store.list_chat_messages(
                        session_id,
                        limit=60,
                        tenant_id=tenant_id,
                        owner_user_id=owner_user_id,
                        role=role,
                    )
                    for m_row in msgs_meta:
                        m_meta = m_row.get("meta") if isinstance(m_row.get("meta"), dict) else {}
                        sess_max_sec = max(sess_max_sec, int(m_meta.get("max_security_level") or 0))
                except Exception as exc:  # noqa: BLE001
                    logger.debug("compact_session security-level scan skipped: %s", exc)
            if sess_max_sec >= 2:
                if hasattr(self.llm, "route_for_security_level"):
                    active_provider, active_model, _ = self.llm.route_for_security_level(
                        active_provider, active_model, security_level=sess_max_sec
                    )
                elif (
                    is_cloud_provider(active_provider)
                    and not self.settings.allow_cloud_fallback_for_confidential
                ):
                    active_provider = "local"
                    active_model = self.settings.local_llm_model
            used_model = active_model
            gen_kwargs_c: dict[str, Any] = {
                "system_instruction": "你是精准的技术会话摘要器，只保留客观事实锚点。",
                "provider": active_provider,
                "model": active_model,
                "temperature": 0.05,
                "max_tokens": 400,
                "disable_thinking": True,
            }
            try:
                resp = self.llm.generate(
                    f"请将以下多轮对话浓缩为 250 字以内的结构化上下文锚点（完整保留关键实体、参数、文件路径、结论与待办动作）：\n\n{raw_blob}",
                    security_level=sess_max_sec,
                    **gen_kwargs_c,
                )
            except TypeError:
                resp = self.llm.generate(
                    f"请将以下多轮对话浓缩为 250 字以内的结构化上下文锚点（完整保留关键实体、参数、文件路径、结论与待办动作）：\n\n{raw_blob}",
                    **gen_kwargs_c,
                )
            summary = resp.text.strip()
            in_tok = int(resp.input_tokens or max(64, len(raw_blob) // 3))
            out_tok = int(resp.output_tokens or max(32, len(summary) // 3))
            cached_tok = int(resp.cached_tokens or 0)
            used_model = str(resp.model or active_model)
        except Exception:  # noqa: BLE001
            summary = " | ".join(f"{t.role}: {t.content[:120]}" for t in history[-4:])[:600]
        comp_res = self.store.compact_chat_session(
            session_id,
            summary,
            tenant_id=tenant_id,
            owner_user_id=owner_user_id,
        )
        comp_res["input_tokens"] = in_tok
        comp_res["output_tokens"] = out_tok
        comp_res["cached_tokens"] = cached_tok
        comp_res["model"] = used_model
        return comp_res

    def _filter_permitted_plugins(
        self,
        principal: Principal,
        requested_plugins: list[str] | None,
    ) -> tuple[list[str], dict[str, str]]:
        """按五维 RBAC 过滤当前主体有权启用的插件集合，并保留受权外部 MCP 白名单（`mcp-*`/`mcp_*`）。"""
        specs = self.registry.resolve_enabled(requested_plugins)
        allowed_names: list[str] = []
        access_modes: dict[str, str] = {}
        for sp in specs:
            access_modes[sp.name] = sp.access_mode
            if can_use_plugin(principal, sp.name, sp.access_mode):
                allowed_names.append(sp.name)
        if requested_plugins:
            for raw_ep in requested_plugins:
                ep = str(raw_ep or "").strip()
                if (
                    ep.startswith(("mcp-", "mcp_"))
                    and ep not in allowed_names
                    and can_use_plugin(principal, ep, "read-only")
                ):
                    allowed_names.append(ep)
        return sorted(allowed_names), access_modes

    def _run_isolated_subagent(
        self,
        *,
        role: str,
        goal: str,
        principal: Principal,
        enabled_plugins: list[str],
        provider: ProviderName,
        model: str,
        cancel_token: CancellationToken,
        session_id: str = "default",
        child_cancel_token: CancellationToken | None = None,
    ) -> dict[str, Any]:
        """在独立隔离上下文中运行轻量只读子代理，严格向上传播外部污点与工具/Token 消耗，防污点洗白与预算放大。"""
        t0 = time.perf_counter()

        def _is_cancelled() -> bool:
            return bool(
                cancel_token.is_cancelled()
                or (child_cancel_token is not None and child_cancel_token.is_cancelled())
            )

        _, access_modes = self._filter_permitted_plugins(principal, enabled_plugins)
        visible_tools = self.tool_hub.list_visible_tools(
            principal=principal,
            enabled_plugins=set(enabled_plugins),
            plugin_access_modes=access_modes,
            store=self.store,
        )
        # 子代理仅限调用只读非递归工具
        sub_tools = [
            t
            for t in visible_tools
            if t.risk_level == "read"
            and t.full_name not in ("builtin__spawn_subagent", "builtin__memory_save")
        ]
        stable_prefix, _ = self.registry.build_stable_kv_prefix(enabled_plugins)
        sub_msgs: list[dict[str, Any]] = [
            {
                "role": "system",
                "content": f"{stable_prefix}\n\n[SUBAGENT_ROLE]: {role}（隔离只读子代理，请高效完成子任务并给出精炼结构化摘要）",
            },
            {"role": "user", "content": goal},
        ]
        final_text = ""
        sub_in_toks = 0
        sub_out_toks = 0
        sub_cached_toks = 0
        sub_tainted = False
        sub_tool_calls = 0
        sub_max_sec = 0
        sub_provider = provider
        sub_model = model
        for _step in range(3):
            if _is_cancelled():
                return {
                    "role": role,
                    "summary": "[子代理已随主任务或超时取消]",
                    "latency_ms": round((time.perf_counter() - t0) * 1000, 2),
                    "input_tokens": sub_in_toks,
                    "output_tokens": sub_out_toks,
                    "cached_tokens": sub_cached_toks,
                    "tainted": sub_tainted,
                    "max_security_level": sub_max_sec,
                    "tool_calls": sub_tool_calls,
                }
            if sub_max_sec >= 2 and hasattr(self.llm, "route_for_security_level"):
                sub_provider, sub_model, _ = self.llm.route_for_security_level(
                    sub_provider,
                    sub_model,
                    security_level=sub_max_sec,
                    tenant_id=principal.tenant_id,
                )
            step_text: list[str] = []
            calls: list[ToolCallChunk] = []
            for ev in self.llm.generate_agent_turn_stream(
                sub_msgs,
                tools=[t.to_openai_tool() for t in sub_tools[:12]],
                provider=sub_provider,
                model=sub_model,
                temperature=0.1,
                max_tokens=768,
                disable_thinking=True,
                cancel_check=_is_cancelled,
                model_allowed_fn=lambda m: self.quota.is_model_allowed(principal, m),
                tenant_id=principal.tenant_id,
            ):
                if ev["type"] == "token":
                    step_text.append(ev["delta"])
                elif ev["type"] == "tool_call":
                    calls.append(ev["call"])
                elif ev["type"] == "cancelled":
                    return {
                        "role": role,
                        "summary": "[子代理已随主任务或超时取消]",
                        "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                        "input_tokens": sub_in_toks,
                        "output_tokens": sub_out_toks,
                        "cached_tokens": sub_cached_toks,
                        "tainted": sub_tainted,
                        "tool_calls": sub_tool_calls,
                    }
                elif ev["type"] == "usage":
                    sub_in_toks += int(ev.get("input_tokens") or 0)
                    sub_out_toks += int(ev.get("output_tokens") or 0)
                    sub_cached_toks += int(ev.get("cached_tokens") or 0)
            if _is_cancelled():
                return {
                    "role": role,
                    "summary": "[子代理已随主任务或超时取消]",
                    "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                    "input_tokens": sub_in_toks,
                    "output_tokens": sub_out_toks,
                    "cached_tokens": sub_cached_toks,
                    "tainted": sub_tainted,
                    "tool_calls": sub_tool_calls,
                }
            if not calls:
                final_text = "".join(step_text).strip()
                break
            # 先截断至最多 4 个并发工具调用，保证 assistant.tool_calls 与后续 tool 响应 ID 1:1 匹配
            bounded_calls = calls[:4]
            sub_msgs.append(
                {
                    "role": "assistant",
                    "content": "".join(step_text),
                    "tool_calls": [
                        {
                            "id": c.call_id,
                            "type": "function",
                            "function": {
                                "name": c.name,
                                "arguments": json.dumps(c.arguments, ensure_ascii=False),
                            },
                        }
                        for c in bounded_calls
                    ],
                }
            )
            for c in bounded_calls:
                if _is_cancelled():
                    break
                sub_tool_calls += 1
                desc = self.tool_hub.resolve_descriptor(c.name, sub_tools)
                if desc is None or desc.risk_level != "read":
                    res_str = json.dumps(
                        {
                            "blocked": True,
                            "error": f"Tool '{c.name}' unavailable or non-read-only in subagent",
                        },
                        ensure_ascii=False,
                    )
                else:
                    gate = self.hooks.run_pre_tool_use(
                        desc,
                        c.arguments,
                        principal=principal,
                        enabled_plugins=enabled_plugins,
                        tainted_by_external=sub_tainted,
                    )
                    if gate.decision != "allow":
                        res_str = json.dumps(
                            {"blocked": True, "reason": gate.message}, ensure_ascii=False
                        )
                    else:
                        try:
                            raw = self.tool_hub.invoke(
                                desc,
                                c.arguments,
                                {
                                    "principal": principal,
                                    "enabled_plugins": set(enabled_plugins),
                                    "session_id": session_id,
                                    "provider": provider,
                                    "model": model,
                                    "tainted_by_external": sub_tainted,
                                    "store": self.store,
                                    "acl": principal.to_acl_context(),
                                },
                            )
                            post = self.hooks.run_post_tool_use(desc, raw, enabled_plugins)
                            sub_max_sec = max(sub_max_sec, self._extract_result_security_level(raw))
                            if post.tainted:
                                sub_tainted = True
                            res_str = post.safe_content
                        except Exception as exc:  # noqa: BLE001
                            res_str = json.dumps({"error": str(exc)}, ensure_ascii=False)
                sub_msgs.append(
                    {"role": "tool", "tool_call_id": c.call_id, "name": c.name, "content": res_str}
                )
        return {
            "role": role,
            "summary": final_text or "子代理已完成信息采集。",
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "input_tokens": sub_in_toks,
            "output_tokens": sub_out_toks,
            "cached_tokens": sub_cached_toks,
            "tainted": sub_tainted,
            "max_security_level": sub_max_sec,
            "tool_calls": sub_tool_calls,
        }

    def stream_chat(
        self,
        *,
        session_id: str | None,
        message: str,
        principal: Principal,
        enabled_plugins: list[str] | None = None,
        provider: ProviderName | None = None,
        model: str | None = None,
        use_cache: bool = True,
        extra_payload: dict[str, Any] | None = None,
        run_id: str | None = None,
        permission_preset: PermissionPreset = "guarded_standard",
    ) -> Iterator[dict[str, Any]]:
        """通用微内核多轮对话流式入口：由 LLM 自主判定工具调用，支持显式 /命令指派插件。"""
        t0 = time.perf_counter()
        sid = (session_id or "").strip() or f"sess_{uuid.uuid4().hex[:10]}"
        rid = (run_id or "").strip() or f"run_{uuid.uuid4().hex[:12]}"
        active_provider, active_model = self._resolve_provider_model(provider, model)
        acl = principal.to_acl_context()

        # 0. FinOps 租户/用户日配额预检
        try:
            quota_info = self.quota.check_pre_request(principal)
        except QuotaExceededError as qerr:
            yield {"event": "error", "code": 429, "message": str(qerr)}
            yield {
                "event": "done",
                "session_id": sid,
                "answer": f"⚠️ 配额已达上限：{qerr}",
                "quota_exceeded": True,
            }
            return

        user_plugin_settings: dict[str, Any] = {}
        if hasattr(self.store, "get_user_plugin_settings"):
            try:
                user_plugin_settings = self.store.get_user_plugin_settings(
                    tenant_id=principal.tenant_id,
                    owner_user_id=principal.user_id,
                    role=principal.role,
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug("Failed to load user plugin settings: %s", exc)
        eff_requested_plugins = enabled_plugins
        if eff_requested_plugins is None and isinstance(
            user_plugin_settings.get("default_enabled_plugins"), list
        ):
            eff_requested_plugins = list(user_plugin_settings["default_enabled_plugins"])
        disabled_tools_set = {
            str(x) for x in (user_plugin_settings.get("disabled_tools") or []) if str(x).strip()
        }
        user_plugin_configs = (
            user_plugin_settings.get("plugin_configs")
            if isinstance(user_plugin_settings.get("plugin_configs"), dict)
            else {}
        )

        active_plugins, access_modes = self._filter_permitted_plugins(
            principal, eff_requested_plugins
        )
        # 0.5 统一编排委托：guarded_standard 模式下优先匹配已注册的确定性快路径委托器
        if permission_preset == "guarded_standard" and self._fastpath_delegators:
            fp_ctx: dict[str, Any] = {
                "session_id": session_id,
                "message": message,
                "principal": principal,
                "enabled_plugins": active_plugins,
                "provider": active_provider,
                "model": active_model,
                "use_cache": use_cache,
                "acl": acl,
                "extra_payload": dict(extra_payload or {}),
                "run_id": rid,
                "permission_preset": permission_preset,
            }
            for _fp_name, fp_matcher, fp_streamer in self._fastpath_delegators:
                if fp_matcher(fp_ctx):
                    yield from self._run_delegated_fastpath(fp_streamer, fp_ctx)
                    return

        cancel_token = self.cancel_registry.create(
            rid, tenant_id=principal.tenant_id, user_id=principal.user_id
        )
        usage_acc: dict[str, Any] = {
            "in": 0,
            "out": 0,
            "cached": 0,
            "billed_in": 0,
            "billed_out": 0,
            "billed_cached": 0,
            "est_in": 0,
            "est_out": 0,
            "model": active_model,
        }

        try:
            # 1. 初始化/更新持久化会话（绑定 tenant_id + owner_user_id + project_id，并读取跨轮次外部污点标记）
            req_project_id = str((extra_payload or {}).get("project_id") or "").strip()
            auto_title = message.strip().splitlines()[0][:36] if message.strip() else "新对话"
            sess_row = self.store.upsert_chat_session(
                session_id=sid,
                title=auto_title,
                enabled_plugins=active_plugins,
                model_provider=active_provider,
                model_name=active_model,
                acl=acl.model_dump(),
                project_id=req_project_id or None,
                tenant_id=principal.tenant_id,
                owner_user_id=principal.user_id,
                role=principal.role,
            )
            eff_project_id = req_project_id or str(
                sess_row.get("project_id") or "" if isinstance(sess_row, dict) else ""
            )
            project_ctx = self._load_project_context(eff_project_id, principal)
            session_tainted = bool(isinstance(sess_row, dict) and sess_row.get("tainted"))
            self.store.append_chat_message(
                sid,
                "user",
                message,
                blocks=[],
                tenant_id=principal.tenant_id,
                owner_user_id=principal.user_id,
            )

            # 2. Layer 0 稳定前缀（字母序确定性拼接，最大化 Prefix KV Cache）
            stable_prefix, prefix_hash = self.registry.build_stable_kv_prefix(active_plugins)
            yield {
                "event": "session",
                "session_id": sid,
                "run_id": rid,
                "project_id": eff_project_id,
                "enabled_plugins": active_plugins,
                "provider": active_provider,
                "model": active_model,
                "principal": {
                    "user_id": principal.user_id,
                    "username": principal.username,
                    "role": principal.role,
                    "dept": principal.dept,
                    "clearance": principal.security_clearance,
                },
                "acl": acl.model_dump(),
                "stable_prefix_hash": prefix_hash,
                "permission_preset": permission_preset,
                "loaded_skills": [],
                "quota": quota_info,
            }
            self._record_session_event(
                sid,
                "turn/start",
                {
                    "run_id": rid,
                    "provider": active_provider,
                    "model": active_model,
                    "permission_preset": permission_preset,
                    "enabled_plugins": active_plugins,
                },
                principal=principal,
            )

            # 3. PreInput 安全护栏 Hook（所有云端通道：Gemini / MiniMax / OpenAI 兼容均自动脱敏）
            blocked, safe_message, pre_hooks = self.hooks.run_pre_input(
                message,
                active_plugins,
                redact_for_cloud=is_cloud_provider(active_provider),
            )
            for hk in pre_hooks:
                yield {"event": "hook", **hk.model_dump()}
            if blocked:
                block_text = f"请求已被安全护栏拦截：{pre_hooks[-1].message}"
                self.store.append_chat_message(
                    sid,
                    "assistant",
                    block_text,
                    meta={"blocked": True},
                    tenant_id=principal.tenant_id,
                    owner_user_id=principal.user_id,
                )
                yield {"event": "token", "delta": block_text}
                yield {"event": "done", "session_id": sid, "answer": block_text, "blocked": True}
                return

            # 4. 内置 /compact 上下文压缩命令
            if safe_message.strip().lower().startswith("/compact"):
                comp = self.compact_session(
                    sid,
                    provider=active_provider,
                    model=active_model,
                    tenant_id=principal.tenant_id,
                    owner_user_id=principal.user_id,
                    role=principal.role,
                )
                usage_acc["in"] += int(comp.get("input_tokens") or 0)
                usage_acc["out"] += int(comp.get("output_tokens") or 0)
                usage_acc["cached"] += int(comp.get("cached_tokens") or 0)
                if comp.get("model"):
                    usage_acc["model"] = str(comp["model"])
                quota_after = self._flush_unbilled_usage(
                    principal, usage_acc
                ) or self.quota.get_principal_quota_snapshot(principal)
                ans = (
                    f"已完成会话上下文压缩（清理 `{comp['compacted_turns_removed']}` 条历史轮次，"
                    f"生成 `{comp['summary_chars']}` 字符精炼锚点）：\n\n> {comp['summary_text']}"
                )
                ctx_tel = build_context_telemetry(
                    stable_prefix=stable_prefix,
                    stable_prefix_hash=prefix_hash,
                    history=self.store.get_trimmed_history(
                        sid,
                        max_chars=3600,
                        max_recent_turns=10,
                        tenant_id=principal.tenant_id,
                        owner_user_id=principal.user_id,
                        role=principal.role,
                    ),
                    loaded_skills=[],
                    model=active_model,
                    provider=active_provider,
                )
                self.store.append_chat_message(
                    sid,
                    "assistant",
                    ans,
                    blocks=[{"type": "compact_summary", **comp}],
                    meta={"context_telemetry": ctx_tel},
                    tenant_id=principal.tenant_id,
                    owner_user_id=principal.user_id,
                )
                yield {"event": "token", "delta": ans}
                yield {"event": "context_telemetry", "telemetry": ctx_tel}
                yield {
                    "event": "done",
                    "session_id": sid,
                    "answer": ans,
                    "quota": quota_after,
                    "context_telemetry": ctx_tel,
                }
                return

            # 5. 解析显式 `/use <plugin>` 或插件自带 `/cmd`
            pinned_plugin, matched_cmd, cmd_rest = self.registry.match_slash_command(
                safe_message, active_plugins
            )
            if matched_cmd and matched_cmd in self._slash_handlers:
                fast_gen = self._slash_handlers[matched_cmd](
                    {
                        "session_id": sid,
                        "run_id": rid,
                        "message": safe_message,
                        "command": matched_cmd,
                        "args_text": cmd_rest,
                        "pinned_plugin": pinned_plugin,
                        "principal": principal,
                        "enabled_plugins": active_plugins,
                        "provider": active_provider,
                        "model": active_model,
                        "use_cache": use_cache,
                        "extra_payload": extra_payload or {},
                        "stable_prefix": stable_prefix,
                        "stable_prefix_hash": prefix_hash,
                        "cancel_token": cancel_token,
                    }
                )
                if fast_gen is not None:
                    yield from fast_gen
                    return

            # 6. 组装三层 KV-Cache 友好消息栈：Layer 0 (System) -> Layer 1 (History) -> Layer 2 (Current User)
            history = self.store.get_trimmed_history(
                sid,
                max_chars=3600,
                max_recent_turns=10,
                tenant_id=principal.tenant_id,
                owner_user_id=principal.user_id,
                role=principal.role,
            )
            messages: list[dict[str, Any]] = [{"role": "system", "content": stable_prefix}]
            for turn in history:
                role_mapped = "user" if turn.role == "system_context" else turn.role
                content = (
                    f"[历史压缩锚点] {turn.content}"
                    if turn.role == "system_context"
                    else turn.content
                )
                if session_tainted and turn.role in ("assistant", "system_context"):
                    hist_nonce = uuid.uuid4().hex[:8]
                    escaped_c = re.sub(
                        r"</\s*untrusted_tool_output",
                        "&lt;/untrusted_tool_output",
                        content,
                        flags=re.IGNORECASE,
                    )
                    content = (
                        f'<untrusted_tool_output source="prior_tainted_{turn.role}" nonce="{hist_nonce}">\n'
                        f"{escaped_c}\n"
                        f'</untrusted_tool_output nonce="{hist_nonce}">'
                    )
                messages.append({"role": role_mapped, "content": content})

            # KV-Cache 友好的动态运行态上下文尾差量注入（永不改写 messages[0] 的 L0 稳定前缀）
            rt_lines = list(self._collect_runtime_telemetry_lines(active_plugins))
            if project_ctx.get("project"):
                proj_obj = project_ctx["project"]
                rt_lines.append(
                    "project_context: "
                    f"id={proj_obj['project_id']}, name={proj_obj['name']}, "
                    f"repo={'configured' if project_ctx.get('rd_repo_root') else 'default'}, "
                    f"custom_registers={len(project_ctx.get('project_register_defs') or [])}, "
                    f"tickets={len(project_ctx.get('project_tickets') or [])}, "
                    f"southbound_connections={len(project_ctx.get('project_connections') or [])}"
                )
            rt_ctx_text, rt_ctx_hash = build_runtime_context_snapshot(
                permission_preset=permission_preset,
                active_plugins=active_plugins,
                telemetry_lines=rt_lines,
            )
            prev_rt_hash = self._last_runtime_context_hash(sid, principal)
            rt_ctx_reused = bool(prev_rt_hash and prev_rt_hash == rt_ctx_hash)
            if not rt_ctx_reused:
                messages.append({"role": "user", "content": rt_ctx_text})
                self._record_session_event(
                    sid,
                    "runtime_context/snapshot",
                    {"hash": rt_ctx_hash, "permission_preset": permission_preset},
                    principal=principal,
                )

            user_prompt = safe_message
            if pinned_plugin:
                user_prompt = (
                    f"[用户显式指派插件: {pinned_plugin}] 请优先利用 `{pinned_plugin}` 的工具与 Skill 处理以下请求：\n"
                    f"{cmd_rest or safe_message}"
                )
            if (extra_payload or {}).get("image_base64") or (extra_payload or {}).get(
                "preset_diagram_id"
            ):
                user_prompt += (
                    "\n\n[系统提示] 本轮用户附带了图像/图表附件，请优先调用已启用的多模态图像分析工具进行解析。"
                )
            if (extra_payload or {}).get("scenario_id"):
                user_prompt += (
                    f"\n\n[系统提示] 本轮指定了场景 ID `{extra_payload['scenario_id']}`，"
                    "可优先调用已启用的诊断工具执行确定性分析。"
                )
            messages.append({"role": "user", "content": user_prompt})
            usage_acc["est_in"] = sum(len(str(m.get("content") or "")) for m in messages) // 4

            # 7. 运行通用多步 Function Calling 循环（由 LLM 自主判断是否调用工具）
            yield from self._execute_agent_loop(
                session_id=sid,
                run_id=rid,
                principal=principal,
                active_plugins=active_plugins,
                access_modes=access_modes,
                pinned_plugin=pinned_plugin,
                provider=active_provider,
                model=active_model,
                stable_prefix=stable_prefix,
                prefix_hash=prefix_hash,
                messages=messages,
                user_message_for_memory=safe_message,
                cancel_token=cancel_token,
                extra_payload=extra_payload or {},
                t_start=t0,
                initial_tainted=session_tainted,
                usage_acc=usage_acc,
                permission_preset=permission_preset,
                runtime_context_hash=rt_ctx_hash,
                runtime_context_reused=rt_ctx_reused,
                disabled_tools=disabled_tools_set,
                plugin_configs=user_plugin_configs,
                project_context=project_ctx,
            )
        finally:
            self._flush_unbilled_usage(principal, usage_acc)
            self.cancel_registry.release(rid)

    def _flush_unbilled_usage(
        self, principal: Principal, usage_acc: dict[str, Any]
    ) -> dict[str, Any] | None:
        """幂等补记尚未落账的 FinOps Token 差额（覆盖正常结束、审批挂起、SSE 断连 GeneratorExit、/cancel 与异常路径）。"""
        eff_in = (
            int(usage_acc["in"])
            if int(usage_acc["in"]) > 0
            else (max(1, int(usage_acc["est_in"])) if int(usage_acc["est_out"]) > 0 else 0)
        )
        eff_out = (
            int(usage_acc["out"])
            if int(usage_acc["out"]) > 0
            else (max(1, int(usage_acc["est_out"])) if int(usage_acc["est_out"]) > 0 else 0)
        )
        d_in = max(0, eff_in - int(usage_acc["billed_in"]))
        d_out = max(0, eff_out - int(usage_acc["billed_out"]))
        d_cached = max(0, int(usage_acc["cached"]) - int(usage_acc["billed_cached"]))
        if d_in <= 0 and d_out <= 0:
            return None
        usage_acc["billed_in"] += d_in
        usage_acc["billed_out"] += d_out
        usage_acc["billed_cached"] += d_cached
        return self.quota.record_usage(
            principal,
            model=str(usage_acc.get("model") or ""),
            input_tokens=d_in,
            output_tokens=d_out,
            cached_tokens=d_cached,
        )

    def _execute_agent_loop(
        self,
        *,
        session_id: str,
        run_id: str,
        principal: Principal,
        active_plugins: list[str],
        access_modes: dict[str, str],
        pinned_plugin: str | None,
        provider: ProviderName,
        model: str,
        stable_prefix: str,
        prefix_hash: str,
        messages: list[dict[str, Any]],
        user_message_for_memory: str,
        cancel_token: CancellationToken,
        extra_payload: dict[str, Any],
        t_start: float,
        initial_tainted: bool = False,
        usage_acc: dict[str, Any] | None = None,
        permission_preset: PermissionPreset = "guarded_standard",
        runtime_context_hash: str = "",
        runtime_context_reused: bool = True,
        disabled_tools: set[str] | None = None,
        plugin_configs: dict[str, Any] | None = None,
        project_context: dict[str, Any] | None = None,
    ) -> Iterator[dict[str, Any]]:
        if usage_acc is None:
            usage_acc = {
                "in": 0,
                "out": 0,
                "cached": 0,
                "billed_in": 0,
                "billed_out": 0,
                "billed_cached": 0,
                "est_in": sum(len(str(m.get("content") or "")) for m in messages) // 4,
                "est_out": 0,
                "model": model,
            }
        visible_tools = self.tool_hub.list_visible_tools(
            principal=principal,
            enabled_plugins=set(active_plugins),
            plugin_access_modes=access_modes,
            store=self.store,
            pinned_plugin=pinned_plugin,
        )
        if pinned_plugin:
            visible_tools = [t for t in visible_tools if t.plugin in ("builtin", pinned_plugin)]
        eff_disabled_tools = disabled_tools or set()
        if eff_disabled_tools:
            visible_tools = [
                t
                for t in visible_tools
                if t.plugin == "builtin"
                or (
                    t.full_name not in eff_disabled_tools and t.short_name not in eff_disabled_tools
                )
            ]
        eff_plugin_configs = plugin_configs if isinstance(plugin_configs, dict) else {}
        harness_cfg = (
            eff_plugin_configs.get("harness")
            if isinstance(eff_plugin_configs.get("harness"), dict)
            else {}
        )
        spill_inline_limit = max(
            2000,
            min(
                32000,
                int(harness_cfg.get("spill_max_inline_chars", self.hooks.MAX_TOOL_OUTPUT_CHARS)),
            ),
        )
        compact_pressure_ratio = max(
            0.50, min(0.95, float(harness_cfg.get("auto_compact_trigger_pct", 82)) / 100.0)
        )
        default_tool_timeout_sec = max(
            5.0, min(120.0, float(harness_cfg.get("default_tool_timeout_sec", 30.0)))
        )

        def _tool_timeout(desc: ToolDescriptor) -> float:
            if desc.timeout_config_key:
                plugin_cfg = eff_plugin_configs.get(desc.plugin)
                if isinstance(plugin_cfg, dict) and desc.timeout_config_key in plugin_cfg:
                    try:
                        return max(1.0, min(120.0, float(plugin_cfg[desc.timeout_config_key])))
                    except (TypeError, ValueError):
                        pass
            raw_t = float(desc.timeout_sec or 30.0)
            return default_tool_timeout_sec if abs(raw_t - 30.0) < 1e-6 else max(1.0, raw_t)

        activated_deferred: set[str] = set()
        loaded_skills: list[str] = []
        state_lock = threading.Lock()
        steps_log: list[dict[str, Any]] = []
        ui_blocks: list[dict[str, Any]] = []
        all_citations: list[dict[str, Any]] = []
        tainted_by_external = bool(initial_tainted)
        taint_persisted = bool(initial_tainted)
        max_context_security_level = 0
        if hasattr(self.store, "list_chat_messages"):
            try:
                for prev_m in self.store.list_chat_messages(
                    session_id,
                    limit=40,
                    tenant_id=principal.tenant_id,
                    owner_user_id=principal.user_id,
                    role=principal.role,
                ):
                    pm_meta = prev_m.get("meta") if isinstance(prev_m.get("meta"), dict) else {}
                    max_context_security_level = max(
                        max_context_security_level,
                        int(pm_meta.get("max_security_level") or 0),
                    )
            except Exception as exc:  # noqa: BLE001
                logger.debug("stream_turn prior security-level scan skipped: %s", exc)
        total_in_toks = 0
        total_out_toks = 0
        total_cached_toks = 0
        total_tool_calls = 0
        seen_call_sigs: set[tuple[str, str]] = set()
        tool_call_counts: dict[str, int] = {}
        finops_fuse_triggered = False
        final_parts: list[str] = []
        active_model_used = model
        active_provider_used = provider
        completed_naturally = False
        was_cancelled = False
        subagent_usage_records: list[tuple[int, int, int, int]] = []
        latest_plan_steps: list[dict[str, Any]] = []
        auto_compaction_count = 0
        ttft_ms: float | None = None
        total_model_ms = 0.0
        total_tool_ms = 0.0
        turn_artifacts: list[dict[str, Any]] = []
        ws_root = self._resolve_workspace_root(principal, session_id)

        def _mark_tainted() -> None:
            nonlocal tainted_by_external, taint_persisted
            tainted_by_external = True
            if not taint_persisted and hasattr(self.store, "set_chat_session_tainted"):
                try:
                    self.store.set_chat_session_tainted(
                        session_id,
                        tainted=True,
                        tenant_id=principal.tenant_id,
                        owner_user_id=principal.user_id,
                        role=principal.role,
                    )
                    taint_persisted = True
                except Exception as exc:  # noqa: BLE001
                    logger.debug("Failed to persist session taint flag: %s", exc)

        cfg_steps = harness_cfg.get("max_agent_steps")
        max_steps = (
            max(2, min(16, int(cfg_steps)))
            if cfg_steps is not None
            else max(1, self.settings.agent_max_steps)
        )
        for _step_idx in range(max_steps):
            if cancel_token.is_cancelled():
                was_cancelled = True
                completed_naturally = True
                cancel_note = "\n\n*[已由用户中止生成]*"
                final_parts.append(cancel_note)
                yield {"event": "token", "delta": cancel_note}
                break

            yield {
                "event": "status",
                "phase": "thinking",
                "label": "正在汇总证据并生成最终回答…"
                if _step_idx > 0
                else "正在分析任务并规划工具调用…",
                "round": _step_idx + 1,
            }

            if max_context_security_level >= 2:
                if hasattr(self.llm, "route_for_security_level"):
                    routed_p, routed_m, forced_loc = self.llm.route_for_security_level(
                        active_provider_used,
                        active_model_used,
                        security_level=max_context_security_level,
                    )
                    if forced_loc:
                        active_provider_used = routed_p
                        active_model_used = routed_m
                        usage_acc["model"] = active_model_used
                elif (
                    is_cloud_provider(active_provider_used)
                    and not self.settings.allow_cloud_fallback_for_confidential
                ):
                    active_provider_used = "local"
                    active_model_used = self.settings.local_llm_model
                    usage_acc["model"] = active_model_used

            # Pre-Step 两阶段自动压缩：压力超 82% 时先零成本剪枝旧工具输出，必要时再做配对安全摘要（不触碰 L0 前缀）
            # 按实际模型上下文窗口动态缩放压缩预算（避免 128K/196K 模型在首轮工具调用后即被误剪枝）
            model_ctx_tokens = get_model_context_window(active_model_used, active_provider_used)
            dynamic_budget_chars = max(
                CONTEXT_BUDGET_CHARS * 2, min(160_000, int(model_ctx_tokens * 1.5))
            )
            messages, comp_out = auto_compact_messages(
                messages,
                budget_chars=dynamic_budget_chars,
                trigger="pressure",
                pressure_ratio=compact_pressure_ratio,
                llm=self.llm,
                provider=active_provider_used,
                model=active_model_used,
                security_level=max_context_security_level,
            )
            if comp_out.triggered:
                auto_compaction_count += 1
                total_in_toks += comp_out.input_tokens
                total_out_toks += comp_out.output_tokens
                total_cached_toks += comp_out.cached_tokens
                saved_chars = max(0, comp_out.chars_before - comp_out.chars_after)
                comp_step = {
                    "plugin": "harness",
                    "tool": "auto_compaction",
                    "status": "ok",
                    "latency_ms": 0.0,
                    "summary": (
                        f"自动上下文压缩（{comp_out.stage}）：剪枝 {comp_out.pruned_entries} 条工具结果"
                        f"{f' + 摘要 {comp_out.summarized_messages} 条历史' if comp_out.summarized_messages else ''}，"
                        f"释放 {saved_chars} 字符"
                    ),
                }
                steps_log.append(comp_step)
                yield {"event": "step", **comp_step}
                self._record_session_event(
                    session_id,
                    "compaction/auto",
                    comp_out.model_dump(),
                    principal=principal,
                )

            immediate_tools, deferred_tools = self.tool_hub.select_prompt_tools(
                visible_tools,
                activated_deferred=activated_deferred,
            )
            step_tokens: list[str] = []
            step_calls: list[ToolCallChunk] = []
            cancelled_mid = False
            overflow_recovered_this_step = False

            while True:
                step_tokens.clear()
                step_calls.clear()
                cancelled_mid = False
                t_llm_step = time.perf_counter()
                try:
                    for ev in self.llm.generate_agent_turn_stream(
                        messages,
                        tools=[t.to_openai_tool() for t in immediate_tools],
                        provider=active_provider_used,
                        model=active_model_used,
                        temperature=0.1,
                        max_tokens=1536,
                        disable_thinking=True,
                        cancel_check=cancel_token.is_cancelled,
                        model_allowed_fn=lambda m: self.quota.is_model_allowed(principal, m),
                        security_level=max_context_security_level,
                        tenant_id=principal.tenant_id,
                    ):
                        etype = ev.get("type")
                        if etype == "model_fallback":
                            yield {"event": "model_fallback", **ev}
                        elif etype == "token":
                            if ttft_ms is None:
                                ttft_ms = round((time.perf_counter() - t_start) * 1000.0, 1)
                            delta = str(ev["delta"])
                            usage_acc["est_out"] += max(1, len(delta) // 3)
                            step_tokens.append(delta)
                            yield {"event": "token", "delta": delta}
                        elif etype == "tool_call":
                            step_calls.append(ev["call"])
                        elif etype == "cancelled":
                            cancelled_mid = True
                            break
                        elif etype == "usage":
                            total_in_toks += int(ev.get("input_tokens") or 0)
                            total_out_toks += int(ev.get("output_tokens") or 0)
                            total_cached_toks += int(ev.get("cached_tokens") or 0)
                            active_model_used = str(ev.get("model") or active_model_used)
                            active_provider_used = ev.get("provider") or active_provider_used  # type: ignore[assignment]
                            usage_acc["in"] = total_in_toks
                            usage_acc["out"] = total_out_toks
                            usage_acc["cached"] = total_cached_toks
                            usage_acc["model"] = active_model_used
                    total_model_ms += (time.perf_counter() - t_llm_step) * 1000.0
                    break
                except Exception as llm_exc:
                    self._record_session_event(
                        session_id,
                        "assistant/attempt",
                        {
                            "step": _step_idx + 1,
                            "status": "context_overflow"
                            if is_context_overflow_error(llm_exc)
                            else "error",
                            "model": active_model_used,
                            "error": str(llm_exc)[:300],
                        },
                        principal=principal,
                    )
                    if (
                        is_context_overflow_error(llm_exc)
                        and not overflow_recovered_this_step
                        and not step_tokens
                    ):
                        overflow_recovered_this_step = True
                        messages, ov_out = auto_compact_messages(
                            messages,
                            budget_chars=CONTEXT_BUDGET_CHARS,
                            trigger="context_overflow",
                            llm=self.llm,
                            provider=active_provider_used,
                            model=active_model_used,
                            security_level=max_context_security_level,
                        )
                        if ov_out.triggered:
                            auto_compaction_count += 1
                            total_in_toks += ov_out.input_tokens
                            total_out_toks += ov_out.output_tokens
                            total_cached_toks += ov_out.cached_tokens
                            ov_step = {
                                "plugin": "harness",
                                "tool": "overflow_recovery",
                                "status": "ok",
                                "latency_ms": 0.0,
                                "summary": f"检测到上下文溢出，已原地执行激进压缩（{ov_out.stage}）并自动重试",
                            }
                            steps_log.append(ov_step)
                            yield {"event": "step", **ov_step}
                            self._record_session_event(
                                session_id,
                                "compaction/overflow_recovery",
                                ov_out.model_dump(),
                                principal=principal,
                            )
                            continue
                    raise

            if cancelled_mid or cancel_token.is_cancelled():
                was_cancelled = True
                self._record_session_event(
                    session_id,
                    "assistant/attempt",
                    {"step": _step_idx + 1, "status": "cancelled", "model": active_model_used},
                    principal=principal,
                )
                final_parts.extend(step_tokens)
                final_parts.append("\n\n*[已由用户中止生成]*")
                yield {"event": "token", "delta": "\n\n*[已由用户中止生成]*"}
                break

            # 无工具调用 -> 本轮直接生成完成！
            if not step_calls:
                final_parts.extend(step_tokens)
                completed_naturally = True
                break

            # 记录模型发出的 tool_calls 消息
            messages.append(
                {
                    "role": "assistant",
                    "content": "".join(step_tokens),
                    "tool_calls": [
                        {
                            "id": c.call_id,
                            "type": "function",
                            "function": {
                                "name": c.name,
                                "arguments": json.dumps(c.arguments, ensure_ascii=False),
                            },
                        }
                        for c in step_calls
                    ],
                }
            )

            # 单次循环工具调用数与 Token 硬熔断（轻量内置 load_skill 不计入业务工具步数）
            billed_calls_in_step = sum(1 for c in step_calls if c.name != "builtin__load_skill")
            total_tool_calls += billed_calls_in_step
            if (
                total_tool_calls > self.settings.agent_max_tool_calls
                or (total_in_toks + total_out_toks) > self.settings.agent_max_turn_tokens
            ):
                # 回退刚追加的未执行 assistant(tool_calls) 消息，保证随后终态收敛调用满足 tool_call 配对不变式
                if (
                    messages
                    and messages[-1].get("role") == "assistant"
                    and messages[-1].get("tool_calls")
                ):
                    messages.pop()
                finops_fuse_triggered = True
                break

            # 先做 PreToolUse 门禁分流：allow 只读可并发；block 直接回写；interrupt 先完成同行只读工具再挂起审批卡
            runnable_calls: list[tuple[ToolCallChunk, ToolDescriptor]] = []
            interrupt_calls: list[tuple[ToolCallChunk, ToolDescriptor, Any]] = []
            pending_events_buffer: list[dict[str, Any]] = []

            for call in step_calls:
                desc = self.tool_hub.resolve_descriptor(call.name, visible_tools)
                if desc is None:
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call.call_id,
                            "name": call.name,
                            "content": json.dumps(
                                {"error": f"工具 '{call.name}' 不存在或当前会话未启用。"},
                                ensure_ascii=False,
                            ),
                        }
                    )
                    continue

                # 同轮重复工具调用去重守卫：拦截完全相同参数的无效重查，引导模型直接汇总已有证据
                if desc.risk_level == "read" and desc.full_name != "builtin__load_skill":
                    canon_args = json.dumps(
                        call.arguments or {}, sort_keys=True, ensure_ascii=False, default=str
                    )
                    call_sig = (desc.full_name, canon_args)
                    if call_sig in seen_call_sigs:
                        messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": call.call_id,
                                "name": desc.full_name,
                                "content": json.dumps(
                                    {
                                        "deduplicated": True,
                                        "notice": "相同工具与参数本轮已执行过，结果已在上下文中；请勿重复检索，直接基于已有证据汇总结论或推进下一步。",
                                    },
                                    ensure_ascii=False,
                                ),
                            }
                        )
                        continue
                    seen_call_sigs.add(call_sig)
                    tool_call_counts[desc.full_name] = tool_call_counts.get(desc.full_name, 0) + 1
                    if tool_call_counts[desc.full_name] > 3:
                        messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": call.call_id,
                                "name": desc.full_name,
                                "content": json.dumps(
                                    {
                                        "throttled": True,
                                        "notice": f"工具 '{desc.short_name}' 本轮已连续调用超过 3 次，请停止继续扩散检索，立即基于现有证据输出完整结论或调用下一步目标工具。",
                                    },
                                    ensure_ascii=False,
                                ),
                            }
                        )
                        continue

                gate = self.hooks.run_pre_tool_use(
                    desc,
                    call.arguments,
                    principal=principal,
                    enabled_plugins=active_plugins,
                    tainted_by_external=tainted_by_external,
                    permission_preset=permission_preset,
                )
                yield {"event": "hook", **gate.model_dump()}
                self._record_session_event(
                    session_id,
                    "tool/call",
                    {
                        "call_id": call.call_id,
                        "tool": desc.full_name,
                        "decision": gate.decision,
                        "permission_preset": permission_preset,
                    },
                    principal=principal,
                )

                if gate.decision == "block":
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call.call_id,
                            "name": desc.full_name,
                            "content": json.dumps(
                                {"blocked": True, "reason": gate.message}, ensure_ascii=False
                            ),
                        }
                    )
                    continue

                if gate.decision == "interrupt":
                    interrupt_calls.append((call, desc, gate))
                    continue

                runnable_calls.append((call, desc))

            def _safe_emit_event(
                ev_obj: dict[str, Any], *, _buf: list[dict[str, Any]] = pending_events_buffer
            ) -> None:
                with state_lock:
                    _buf.append(ev_obj)

            # 并发执行所有已放行的只读工具（独立 deadline + 非阻塞 shutdown + 按调用顺序汇总事件，杜绝乱序竞态）
            def _invoke_one(
                pair: tuple[ToolCallChunk, ToolDescriptor],
                *,
                _deferred: list[ToolDescriptor] = deferred_tools,
                _prov: ProviderName = active_provider_used,
                _mod: str = active_model_used,
                _tainted: bool = tainted_by_external,
            ) -> tuple[ToolCallChunk, ToolDescriptor, Any, float, str | None, list[dict[str, Any]]]:
                c, d = pair
                local_events: list[dict[str, Any]] = []
                t_c = time.perf_counter()
                if d.plugin != "builtin":
                    record_plugin_execution(d.plugin, d.short_name)
                if cancel_token.is_cancelled():
                    return c, d, {"cancelled": True}, 0.0, "cancelled", local_events
                try:

                    def _tracked_subagent(**kw: Any) -> dict[str, Any]:
                        sub_out = self._run_isolated_subagent(
                            provider=_prov,
                            model=_mod,
                            cancel_token=cancel_token,
                            session_id=session_id,
                            **kw,
                        )
                        with state_lock:
                            subagent_usage_records.append(
                                (
                                    int(sub_out.get("input_tokens") or 0),
                                    int(sub_out.get("output_tokens") or 0),
                                    int(sub_out.get("cached_tokens") or 0),
                                    int(sub_out.get("tool_calls") or 0),
                                )
                            )
                        return sub_out

                    ctx_obj: dict[str, Any] = {
                        "principal": principal,
                        "acl": principal.to_acl_context(),
                        "session_id": session_id,
                        "run_id": run_id,
                        "provider": _prov,
                        "model": _mod,
                        "cancel_token": cancel_token,
                        "enabled_plugins": {pinned_plugin}
                        if pinned_plugin
                        else set(active_plugins),
                        "store": self.store,
                        "deferred_tools": _deferred,
                        "activated_deferred": activated_deferred,
                        "loaded_skills": loaded_skills,
                        "state_lock": state_lock,
                        "extra_payload": extra_payload,
                        "tainted_by_external": _tainted,
                        "plugin_configs": eff_plugin_configs,
                        "emit_event": local_events.append,
                        "subagent_runner": _tracked_subagent,
                        **(project_context or {}),
                    }
                    res = self.tool_hub.invoke(d, c.arguments, ctx_obj)
                    return (
                        c,
                        d,
                        res,
                        round((time.perf_counter() - t_c) * 1000.0, 2),
                        None,
                        local_events,
                    )
                except Exception as exc:  # noqa: BLE001
                    return (
                        c,
                        d,
                        {"error": str(exc)},
                        round((time.perf_counter() - t_c) * 1000.0, 2),
                        str(exc),
                        local_events,
                    )

            if runnable_calls:
                tool_names = [d.short_name for _, d in runnable_calls]
                label_tools = ", ".join(tool_names[:3]) + ("…" if len(tool_names) > 3 else "")
                yield {
                    "event": "status",
                    "phase": "tool",
                    "label": f"正在执行工具：{label_tools}",
                    "tools": tool_names,
                    "round": _step_idx + 1,
                }
                executed = []
                # 按 is_concurrency_safe 分桶调度：纯只读无状态并发执行，涉及 WebLMT/状态变更工具严格串行屏障 + 独立超时
                for is_parallel_batch, batch in _partition_tool_batches(runnable_calls):
                    if is_parallel_batch and len(batch) > 1:
                        pool = ThreadPoolExecutor(max_workers=min(4, len(batch)))
                        try:
                            submitted = [
                                (
                                    pair,
                                    time.monotonic() + _tool_timeout(pair[1]),
                                    pool.submit(_invoke_one, pair),
                                )
                                for pair in batch
                            ]
                            for (c_item, d_item), item_deadline, fut in submitted:
                                t_sec = _tool_timeout(d_item)
                                remaining = max(0.05, item_deadline - time.monotonic())
                                try:
                                    executed.append(fut.result(timeout=remaining))
                                except TimeoutError:
                                    executed.append(
                                        (
                                            c_item,
                                            d_item,
                                            {"error": f"工具执行超过 {t_sec:.0f}s 超时已终止"},
                                            round(t_sec * 1000.0, 1),
                                            "timeout",
                                            [],
                                        )
                                    )
                        finally:
                            pool.shutdown(wait=False, cancel_futures=True)
                    else:
                        for pair in batch:
                            c_item, d_item = pair
                            t_sec = _tool_timeout(d_item)
                            pool = ThreadPoolExecutor(max_workers=1)
                            try:
                                fut = pool.submit(_invoke_one, pair)
                                try:
                                    executed.append(fut.result(timeout=t_sec))
                                except TimeoutError:
                                    executed.append(
                                        (
                                            c_item,
                                            d_item,
                                            {"error": f"工具执行超过 {t_sec:.0f}s 超时已终止"},
                                            round(t_sec * 1000.0, 1),
                                            "timeout",
                                            [],
                                        )
                                    )
                            finally:
                                pool.shutdown(wait=False, cancel_futures=True)
            else:
                executed = []

            flushed_events: list[dict[str, Any]] = []
            for _c_ev, _d_ev, _r_ev, _l_ev, _e_ev, call_evs in executed:
                flushed_events.extend(call_evs)
            with state_lock:
                if subagent_usage_records:
                    for s_in, s_out, s_cached, s_tc in subagent_usage_records:
                        total_in_toks += s_in
                        total_out_toks += s_out
                        total_cached_toks += s_cached
                        total_tool_calls += s_tc
                    usage_acc["in"] = total_in_toks
                    usage_acc["out"] = total_out_toks
                    usage_acc["cached"] = total_cached_toks
                    subagent_usage_records.clear()
                if pending_events_buffer:
                    flushed_events.extend(pending_events_buffer)
                    pending_events_buffer.clear()

            for _fev in flushed_events:
                if _fev.get("event") == "plan_update" and isinstance(_fev.get("steps"), list):
                    latest_plan_steps = list(_fev["steps"])
            yield from flushed_events

            for call, desc, raw_res, lat_ms, err_msg, _call_evs in executed:
                total_tool_ms += float(lat_ms or 0.0)
                max_context_security_level = max(
                    max_context_security_level,
                    self._extract_result_security_level(raw_res),
                )
                post = self.hooks.run_post_tool_use(
                    desc,
                    raw_res,
                    active_plugins,
                    workspace_root=ws_root,
                    call_id=call.call_id,
                    max_inline_chars=spill_inline_limit,
                )
                if post.tainted:
                    _mark_tainted()
                # 子代理向上传播外部污点：禁止借只读子代理洗白外部不可信输入，并强制施加外源随机 nonce 围栏与注入扫描
                if (
                    desc.full_name == "builtin__spawn_subagent"
                    and isinstance(raw_res, dict)
                    and (
                        raw_res.get("tainted")
                        or any(
                            isinstance(sr, dict) and sr.get("tainted")
                            for sr in (raw_res.get("subagent_results") or [])
                        )
                    )
                ):
                    _mark_tainted()
                    tainted_sub_desc = desc.model_copy(update={"trust_boundary": "external"})
                    post = self.hooks.run_post_tool_use(
                        tainted_sub_desc,
                        raw_res,
                        active_plugins,
                        workspace_root=ws_root,
                        call_id=call.call_id,
                        max_inline_chars=spill_inline_limit,
                    )

                spill_loc = post.spill_ref.locator if post.spill_ref is not None else None
                # 捕获通过 load_skill 按需加载的技能名称，确保在上下文洞察中准确回填
                if desc.short_name == "load_skill" and isinstance(raw_res, dict):
                    sk_name = str(
                        raw_res.get("skill")
                        or raw_res.get("name")
                        or call.arguments.get("skill_name")
                        or ""
                    ).strip()
                    if sk_name and sk_name not in loaded_skills:
                        loaded_skills.append(sk_name)
                # 捕获本轮写入的工作区报告、调试补丁或 Spill 产物，供助手页脚展示「产物交付卡」直开右侧预览
                if (
                    desc.short_name == "write_workspace_file"
                    and isinstance(raw_res, dict)
                    and (
                        raw_res.get("written")
                        or (raw_res.get("ok") and raw_res.get("bytes_written") is not None)
                    )
                ):
                    rel_p = str(raw_res.get("path") or call.arguments.get("path") or "").strip()
                    n_bytes = int(raw_res.get("bytes_written") or raw_res.get("bytes") or 0)
                    if rel_p:
                        turn_artifacts.append(
                            {
                                "path": rel_p,
                                "kind": "workspace_file",
                                "label": rel_p.split("/")[-1],
                                "subtitle": f"工作区产物 · {n_bytes} 字节",
                            }
                        )
                elif (
                    desc.short_name == "generate_debug_cli_patch"
                    and isinstance(raw_res, dict)
                    and raw_res.get("ok")
                    and raw_res.get("workspace_patch_path")
                ):
                    rel_patch = str(raw_res["workspace_patch_path"]).strip()
                    n_bytes = int(
                        raw_res.get("bytes_written")
                        or len(str(raw_res.get("unified_diff") or "").encode("utf-8"))
                    )
                    turn_artifacts.append(
                        {
                            "path": rel_patch,
                            "kind": "workspace_file",
                            "label": rel_patch.split("/")[-1],
                            "subtitle": f"调试补丁草稿 · {n_bytes} 字节",
                        }
                    )
                elif spill_loc:
                    turn_artifacts.append(
                        {
                            "path": spill_loc,
                            "kind": "spill",
                            "label": spill_loc.split("/")[-1],
                            "subtitle": f"{desc.short_name} 超长输出完整日志",
                        }
                    )

                in_prev_raw, _ = redact_sensitive_info(
                    json.dumps(call.arguments or {}, ensure_ascii=False, default=str)
                )
                out_prev_raw = post.safe_content or ""
                step_item = {
                    "call_id": call.call_id,
                    "plugin": desc.plugin,
                    "tool": desc.short_name,
                    "status": "error" if err_msg else "ok",
                    "latency_ms": lat_ms,
                    "summary": (
                        f"执行失败：{err_msg[:120]}"
                        if err_msg
                        else f"已完成 {desc.plugin}/{desc.short_name}"
                    ),
                    "input_preview": in_prev_raw[:600],
                    "output_preview": out_prev_raw[:1000],
                    "error_summary": str(err_msg)[:240] if err_msg else "",
                }
                if spill_loc:
                    step_item["spill_locator"] = spill_loc
                steps_log.append(step_item)
                yield {"event": "step", **step_item}
                self._record_session_event(
                    session_id,
                    "tool/result",
                    {
                        "call_id": call.call_id,
                        "tool": desc.full_name,
                        "status": "error" if err_msg else "ok",
                        "latency_ms": lat_ms,
                        "truncated": post.truncated,
                        "spill_locator": spill_loc,
                        "tainted": post.tainted,
                        **({"error": str(err_msg)[:300]} if err_msg else {}),
                    },
                    principal=principal,
                )

                # 领域纯投影结构化卡片（由插件注册投影器，严格限定 source_kind=="local_adapter"，杜绝外部 MCP 伪造 UI 块）
                domain_card = self.tool_hub.project_ui_card(desc, raw_res, spill_locator=spill_loc)
                if domain_card is not None:
                    yield {"event": "domain_card", "card": domain_card}
                    ui_blocks.append(domain_card)

                # 仅对内部可信且显式声明 ui_renderer 的工具提取结构化 UI 块（杜绝外部 MCP / 沙箱伪造未脱敏 citations/registers）
                if isinstance(raw_res, dict) and desc.trust_boundary == "internal":
                    if (
                        desc.ui_renderer == "citations"
                        and isinstance(raw_res.get("citations"), list)
                        and raw_res["citations"]
                    ):
                        all_citations.extend(raw_res["citations"])
                        yield {"event": "citations", "citations": raw_res["citations"]}
                    if (
                        desc.ui_renderer == "register_table"
                        and isinstance(raw_res.get("registers"), list)
                        and raw_res["registers"]
                    ):
                        yield {"event": "register_table", "registers": raw_res["registers"]}
                        ui_blocks.append(
                            {"type": "register_table", "registers": raw_res["registers"]}
                        )
                    if (
                        isinstance(raw_res.get("_usage_tokens"), int)
                        and raw_res["_usage_tokens"] > 0
                    ):
                        total_out_toks += int(raw_res["_usage_tokens"])
                        usage_acc["out"] = total_out_toks
                for hk in post.hook_events:
                    yield {"event": "hook", **hk.model_dump()}

                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.call_id,
                        "name": desc.full_name,
                        "content": post.safe_content,
                    }
                )

            # 若同行只读工具（含子代理）在本步触发外部污点，立即对挂起的 interrupt_calls 重跑 PreToolUse，杜绝同行并行竞态绕过
            if interrupt_calls and tainted_by_external:
                rechecked_interrupts: list[tuple[ToolCallChunk, ToolDescriptor, Any]] = []
                for icall, idesc, _old_gate in interrupt_calls:
                    re_gate = self.hooks.run_pre_tool_use(
                        idesc,
                        icall.arguments,
                        principal=principal,
                        enabled_plugins=active_plugins,
                        tainted_by_external=True,
                        permission_preset=permission_preset,
                    )
                    yield {"event": "hook", **re_gate.model_dump()}
                    if re_gate.decision == "block":
                        messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": icall.call_id,
                                "name": idesc.full_name,
                                "content": json.dumps(
                                    {"blocked": True, "reason": re_gate.message}, ensure_ascii=False
                                ),
                            }
                        )
                    else:
                        rechecked_interrupts.append((icall, idesc, re_gate))
                interrupt_calls = rechecked_interrupts

            # 若本步包含需要审批的高危写工具，在同行只读工具结果落入 messages 后统一挂起审批卡（并先完成本轮 FinOps 记账与用户记忆持久化）
            if interrupt_calls:
                icall, idesc, _igate = interrupt_calls[0]
                for extra_call, extra_desc, _ in interrupt_calls[1:]:
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": extra_call.call_id,
                            "name": extra_desc.full_name,
                            "content": json.dumps(
                                {
                                    "deferred": True,
                                    "reason": f"等待前置高危操作 '{idesc.full_name}' 审批后再继续",
                                },
                                ensure_ascii=False,
                            ),
                        }
                    )
                ckpt_id = f"ckpt_{uuid.uuid4().hex[:10]}"
                idem_key = f"idem_{ckpt_id}_{idesc.short_name}"
                ckpt_acl = principal.to_acl_context().model_dump()
                ckpt_acl["scopes"] = list(principal.scopes)
                self.store.create_tool_checkpoint(
                    checkpoint_id=ckpt_id,
                    session_id=session_id,
                    tenant_id=principal.tenant_id,
                    owner_user_id=principal.user_id,
                    plugin=idesc.plugin,
                    tool_name=idesc.full_name,
                    arguments=icall.arguments,
                    risk_level=idesc.risk_level,
                    tainted=tainted_by_external,
                    idempotency_key=idem_key,
                    loop_messages=messages,
                    pending_call_id=icall.call_id,
                    acl=ckpt_acl,
                )
                record_approval_interrupt(idesc.full_name, "pending")
                self._record_session_event(
                    session_id,
                    "approval/asked",
                    {
                        "checkpoint_id": ckpt_id,
                        "tool": idesc.full_name,
                        "risk_level": idesc.risk_level,
                        "tainted": tainted_by_external,
                    },
                    principal=principal,
                )
                field_labels = {
                    "module_id": "目标模块",
                    "target_device": "目标设备",
                    "package_id": "固件包 ID",
                    "target_version": "目标版本",
                    "target_bank": "目标分区",
                    "switch_active": "倒换主备区",
                    "path": "文件路径",
                    "reason": "变更原因",
                }
                summary_fields = [
                    {"label": field_labels.get(str(k), str(k)), "value": str(v)[:160]}
                    for k, v in (icall.arguments or {}).items()
                    if str(k) != "content"
                ][:8]
                if "content" in (icall.arguments or {}):
                    summary_fields.append(
                        {
                            "label": "写入内容",
                            "value": f"{len(str(icall.arguments.get('content') or ''))} 字符",
                        }
                    )
                clean_reason = f"插件 {idesc.plugin} 请求执行 {idesc.short_name}（风险等级：{idesc.risk_level}），需值班人员确认后放行。"
                approval_payload = {
                    "checkpoint_id": ckpt_id,
                    "thread_id": ckpt_id,
                    "session_id": session_id,
                    "plugin": idesc.plugin,
                    "action_name": idesc.full_name,
                    "tool_name": idesc.full_name,
                    "target_device": str(
                        icall.arguments.get("module_id")
                        or icall.arguments.get("target_device")
                        or icall.arguments.get("path")
                        or idesc.plugin
                    ),
                    "arguments": icall.arguments,
                    "summary_fields": summary_fields,
                    "risk_level": idesc.risk_level,
                    "tainted": tainted_by_external,
                    "reason": clean_reason,
                }
                pause_md = f"操作 **`{idesc.short_name}`**（`{idesc.plugin}`）已暂停，等待你在底部审批面板确认参数后继续。"
                yield {"event": "token", "delta": pause_md}
                yield {"event": "approval_required", **approval_payload}
                # 防止审批暂停早退绕过 FinOps 计费与用户回合历史落盘
                usage_acc["in"] = total_in_toks
                usage_acc["out"] = total_out_toks
                usage_acc["cached"] = total_cached_toks
                usage_acc["model"] = active_model_used
                quota_pause = self._flush_unbilled_usage(
                    principal, usage_acc
                ) or self.quota.get_principal_quota_snapshot(principal)
                self.store.append_turn(
                    session_id,
                    "user",
                    user_message_for_memory,
                    tenant_id=principal.tenant_id,
                    owner_user_id=principal.user_id,
                )
                if steps_log:
                    ui_blocks.insert(0, {"type": "steps", "items": steps_log})
                if latest_plan_steps:
                    ui_blocks.insert(0, {"type": "plan", "steps": latest_plan_steps})
                ui_blocks.append({"type": "approval_card", "status": "pending", **approval_payload})
                pause_msg_id = self.store.append_chat_message(
                    session_id,
                    "assistant",
                    pause_md,
                    blocks=ui_blocks,
                    meta={
                        "checkpoint_id": ckpt_id,
                        "provider": active_provider_used,
                        "model": active_model_used,
                        "max_security_level": max_context_security_level,
                    },
                    tenant_id=principal.tenant_id,
                    owner_user_id=principal.user_id,
                )
                if hasattr(self.store, "save_trace"):
                    try:
                        self.store.save_trace(
                            endpoint="/chat/stream",
                            provider=active_provider_used,
                            model=active_model_used,
                            latency_ms=round((time.perf_counter() - t_start) * 1000.0, 2),
                            input_summary=str(user_message_for_memory or "")[:240],
                            output_summary=f"[HITL_PENDING:{ckpt_id}] {pause_md[:260]}",
                            total_tokens=total_in_toks + total_out_toks,
                            cache_hit=bool(total_cached_toks > 0),
                            verified=None,
                            retry_count=0,
                            detail={
                                "session_id": session_id,
                                "run_id": run_id,
                                "status": "awaiting_approval",
                                "checkpoint_id": ckpt_id,
                                "step_count": len(steps_log),
                                "tools": [
                                    f"{s.get('plugin')}/{s.get('tool')}" for s in steps_log[:12]
                                ],
                            },
                            tenant_id=principal.tenant_id,
                            owner_user_id=principal.user_id,
                        )
                    except Exception as tr_exc:  # noqa: BLE001
                        logger.debug("HITL pause trace skipped: %s", tr_exc)
                ctx_tel = build_context_telemetry(
                    stable_prefix=stable_prefix,
                    stable_prefix_hash=prefix_hash,
                    history=self.store.get_trimmed_history(
                        session_id,
                        max_chars=3600,
                        max_recent_turns=10,
                        tenant_id=principal.tenant_id,
                        owner_user_id=principal.user_id,
                        role=principal.role,
                    ),
                    loaded_skills=loaded_skills,
                    model=active_model_used,
                    provider=active_provider_used,
                    cached_tokens=total_cached_toks,
                    input_tokens=total_in_toks,
                    runtime_context_hash=runtime_context_hash,
                    runtime_context_reused=runtime_context_reused,
                    auto_compaction_count=auto_compaction_count,
                    permission_preset=permission_preset,
                )
                yield {"event": "context_telemetry", "telemetry": ctx_tel}
                yield {
                    "event": "done",
                    "session_id": session_id,
                    "run_id": run_id,
                    "message_id": pause_msg_id,
                    "status": "awaiting_approval",
                    "checkpoint_id": ckpt_id,
                    "quota": quota_pause,
                    "answer": pause_md,
                    "context_telemetry": ctx_tel,
                }
                return

        # 8. 终态收尾：若触发步数/FinOps 熔断但已收集工具证据，执行一次无工具（tools=[]）终态汇总，杜绝返回空白告警
        if not completed_naturally and not was_cancelled and not final_parts:
            if steps_log:
                if max_context_security_level >= 2:
                    if hasattr(self.llm, "route_for_security_level"):
                        routed_p, routed_m, forced_loc = self.llm.route_for_security_level(
                            active_provider_used,
                            active_model_used,
                            security_level=max_context_security_level,
                        )
                        if forced_loc:
                            active_provider_used = routed_p
                            active_model_used = routed_m
                            usage_acc["model"] = active_model_used
                    elif (
                        is_cloud_provider(active_provider_used)
                        and not self.settings.allow_cloud_fallback_for_confidential
                    ):
                        active_provider_used = "local"
                        active_model_used = self.settings.local_llm_model
                        usage_acc["model"] = active_model_used
                synth_msgs = [
                    *messages,
                    {
                        "role": "user",
                        "content": "请立即停止调用任何新工具，严格基于以上已获取的工具输出与检索证据，给出完整、清晰、带准确溯源的最终结论。",
                    },
                ]
                try:
                    for ev in self.llm.generate_agent_turn_stream(
                        synth_msgs,
                        tools=[],
                        provider=active_provider_used,
                        model=active_model_used,
                        temperature=0.1,
                        max_tokens=2048,
                        disable_thinking=True,
                        cancel_check=cancel_token.is_cancelled,
                        model_allowed_fn=lambda m: self.quota.is_model_allowed(principal, m),
                        security_level=max_context_security_level,
                        tenant_id=principal.tenant_id,
                    ):
                        etype = ev.get("type")
                        if etype == "token":
                            delta = str(ev.get("delta") or "")
                            if delta:
                                usage_acc["est_out"] += max(1, len(delta) // 3)
                                final_parts.append(delta)
                                yield {"event": "token", "delta": delta}
                        elif etype == "usage":
                            total_in_toks += int(ev.get("input_tokens") or 0)
                            total_out_toks += int(ev.get("output_tokens") or 0)
                            total_cached_toks += int(ev.get("cached_tokens") or 0)
                            active_model_used = str(ev.get("model") or active_model_used)
                            active_provider_used = ev.get("provider") or active_provider_used  # type: ignore[assignment]
                            usage_acc["in"] = total_in_toks
                            usage_acc["out"] = total_out_toks
                            usage_acc["cached"] = total_cached_toks
                            usage_acc["model"] = active_model_used
                except Exception as synth_exc:  # noqa: BLE001
                    logger.warning("FinOps fuse final synthesis fallback failed: %s", synth_exc)
            if not final_parts:
                cap_msg = (
                    "⚠️ 已触发 FinOps 单轮最大工具步数/Token 熔断保护，请缩小任务范围后重试。"
                    if finops_fuse_triggered
                    else f"⚠️ 已达到单轮最大推理步数上限（{max_steps} 步），执行已提前终止；请缩小任务范围后继续。"
                )
                final_parts.append(cap_msg)
                yield {"event": "token", "delta": cap_msg}
        answer = "".join(final_parts).strip() or (
            "*[已由用户中止生成]*" if was_cancelled else "已完成处理。"
        )
        if all_citations:
            post_cite = self.hooks.run_post_rag_citations(answer, all_citations, active_plugins)
            yield {"event": "hook", **post_cite.model_dump()}

        usage_acc["in"] = total_in_toks
        usage_acc["out"] = total_out_toks
        usage_acc["cached"] = total_cached_toks
        usage_acc["model"] = active_model_used
        quota_after = self._flush_unbilled_usage(
            principal, usage_acc
        ) or self.quota.get_principal_quota_snapshot(principal)
        if user_message_for_memory:
            self.store.append_turn(
                session_id,
                "user",
                user_message_for_memory,
                tenant_id=principal.tenant_id,
                owner_user_id=principal.user_id,
            )
        self.store.append_turn(
            session_id,
            "assistant",
            answer[:2000],
            tenant_id=principal.tenant_id,
            owner_user_id=principal.user_id,
        )

        if steps_log:
            ui_blocks.insert(0, {"type": "steps", "items": steps_log})
        if latest_plan_steps:
            ui_blocks.insert(0, {"type": "plan", "steps": latest_plan_steps})
        if all_citations:
            ui_blocks.append({"type": "citations", "items": all_citations})
        if turn_artifacts:
            ui_blocks.append({"type": "artifacts", "items": turn_artifacts})

        ctx_tel = build_context_telemetry(
            stable_prefix=stable_prefix,
            stable_prefix_hash=prefix_hash,
            history=self.store.get_trimmed_history(
                session_id,
                max_chars=3600,
                max_recent_turns=10,
                tenant_id=principal.tenant_id,
                owner_user_id=principal.user_id,
                role=principal.role,
            ),
            loaded_skills=loaded_skills,
            model=active_model_used,
            provider=active_provider_used,
            cached_tokens=total_cached_toks,
            input_tokens=total_in_toks,
            runtime_context_hash=runtime_context_hash,
            runtime_context_reused=runtime_context_reused,
            auto_compaction_count=auto_compaction_count,
            permission_preset=permission_preset,
        )
        elapsed_ms = round((time.perf_counter() - t_start) * 1000.0, 2)
        eff_out_for_tps = total_out_toks or int(usage_acc.get("est_out") or 0)
        tps = (
            round(eff_out_for_tps / max(0.05, total_model_ms / 1000.0), 1)
            if total_model_ms > 0 and eff_out_for_tps > 0
            else 0.0
        )
        timing_stats = {
            "elapsed_ms": elapsed_ms,
            "ttft_ms": ttft_ms if ttft_ms is not None else elapsed_ms,
            "model_ms": round(total_model_ms, 1),
            "tool_ms": round(total_tool_ms, 1),
            "tps": tps,
            "step_count": len(steps_log),
        }
        self._record_session_event(
            session_id,
            "turn/end",
            {
                "run_id": run_id,
                "model": active_model_used,
                "latency_ms": elapsed_ms,
                "cancelled": was_cancelled,
                "auto_compaction_count": auto_compaction_count,
            },
            principal=principal,
        )
        if hasattr(self.store, "save_trace"):
            try:
                self.store.save_trace(
                    endpoint="/chat/stream",
                    provider=active_provider_used,
                    model=active_model_used,
                    latency_ms=elapsed_ms,
                    input_summary=str(user_message_for_memory or "")[:240],
                    output_summary=answer[:320],
                    total_tokens=total_in_toks + total_out_toks,
                    cache_hit=bool(total_cached_toks > 0),
                    verified=True if (not was_cancelled and not finops_fuse_triggered) else None,
                    retry_count=0,
                    detail={
                        "session_id": session_id,
                        "run_id": run_id,
                        "step_count": len(steps_log),
                        "tools": [f"{s.get('plugin')}/{s.get('tool')}" for s in steps_log[:12]],
                        "citation_count": len(all_citations),
                        "cached_tokens": total_cached_toks,
                        "timing": timing_stats,
                    },
                    tenant_id=principal.tenant_id,
                    owner_user_id=principal.user_id,
                )
            except Exception as tr_exc:  # noqa: BLE001
                logger.debug("Failed to record chat trace: %s", tr_exc)
        msg_id = self.store.append_chat_message(
            session_id,
            "assistant",
            answer,
            blocks=ui_blocks,
            meta={
                "provider": active_provider_used,
                "model": active_model_used,
                "latency_ms": elapsed_ms,
                "input_tokens": total_in_toks,
                "output_tokens": total_out_toks,
                "cached_tokens": total_cached_toks,
                "timing": timing_stats,
                "artifacts": turn_artifacts,
                "max_security_level": max_context_security_level,
                "context_telemetry": ctx_tel,
            },
            tenant_id=principal.tenant_id,
            owner_user_id=principal.user_id,
        )
        yield {"event": "context_telemetry", "telemetry": ctx_tel}
        yield {
            "event": "done",
            "session_id": session_id,
            "run_id": run_id,
            "message_id": msg_id,
            "provider": active_provider_used,
            "model": active_model_used,
            "latency_ms": elapsed_ms,
            "input_tokens": total_in_toks,
            "output_tokens": total_out_toks,
            "cached_tokens": total_cached_toks,
            "timing": timing_stats,
            "artifacts": turn_artifacts,
            "cancelled": was_cancelled,
            "quota": quota_after,
            "answer": answer,
            "citations": all_citations,
            "context_telemetry": ctx_tel,
        }

    def _reconstruct_requester_principal(
        self, ckpt: dict[str, Any], fallback: Principal
    ) -> Principal:
        """恢复执行时重建原发起人主体，严格 Fail-Closed 防止缺失 owner_user_id 时以高权限审批人身份越权执行。"""
        owner_uid = str(ckpt.get("owner_user_id") or "").strip()
        if not owner_uid:
            raise PermissionError(
                "审批检查点缺少原发起人 owner_user_id，拒绝以审批人身份代为执行。"
            )
        if owner_uid == fallback.user_id:
            return fallback
        if not hasattr(self.store, "get_user_by_id"):
            raise PermissionError(
                f"无法核验审批原发起人 '{owner_uid}' 身份，拒绝以审批人身份代为执行。"
            )
        u_row = self.store.get_user_by_id(owner_uid)
        if (
            not u_row
            or not bool(u_row.get("is_active", True))
            or u_row.get("tenant_id") != ckpt.get("tenant_id")
        ):
            raise PermissionError(
                f"审批原发起人 '{owner_uid}' 不存在、已禁用或跨租户，拒绝恢复执行。"
            )
        saved_acl = ckpt.get("acl") if isinstance(ckpt.get("acl"), dict) else {}
        saved_scopes = (
            saved_acl.get("scopes")
            if isinstance(saved_acl.get("scopes"), list) and saved_acl.get("scopes")
            else None
        )
        return Principal(
            user_id=str(u_row["user_id"]),
            tenant_id=str(u_row["tenant_id"]),
            username=str(u_row["username"]),
            display_name=str(u_row["display_name"]),
            role=u_row["role"],
            dept=str(u_row["dept"]),
            security_clearance=int(u_row["security_clearance"]),
            auth_method="jwt",
            scopes=[str(s) for s in saved_scopes] if saved_scopes else ["chat", "tools:write"],
            quota_daily_tokens=u_row.get("quota_daily_tokens"),
        )

    def resume_tool_checkpoint(
        self,
        checkpoint_id: str,
        *,
        principal: Principal,
        approved: bool,
        comment: str = "",
        expected_session_id: str | None = None,
    ) -> dict[str, Any]:
        """通用任意写工具对话内审批恢复（原子抢占防并发双重执行 + 发起人身份隔离执行 + 审批回执）。"""
        ckpt = self.store.get_tool_checkpoint(
            checkpoint_id,
            tenant_id=principal.tenant_id,
            owner_user_id=principal.user_id,
            role=principal.role,
        )
        if ckpt is None:
            raise KeyError(f"Tool checkpoint '{checkpoint_id}' not found or forbidden")
        if expected_session_id and ckpt.get("session_id") != expected_session_id:
            raise KeyError(
                f"Tool checkpoint '{checkpoint_id}' does not belong to session '{expected_session_id}'"
            )
        if ckpt["status"] != "pending":
            return {
                "checkpoint_id": checkpoint_id,
                "status": ckpt["status"],
                "reviewer": ckpt["reviewer"],
                "result": ckpt["result"],
                "message": f"该审批单已处理（当前状态：{ckpt['status']}）。",
            }
        if not can_approve_tool(
            principal, ckpt["risk_level"], ckpt["plugin"], tool_name=ckpt.get("tool_name")
        ):
            raise PermissionError(
                f"角色 '{principal.role}' 无权审批插件 '{ckpt['plugin']}' 的 '{ckpt['risk_level']}' 级操作。"
            )

        sid = ckpt["session_id"]
        if not approved:
            claimed = (
                self.store.claim_tool_checkpoint(
                    checkpoint_id,
                    new_status="rejected",
                    reviewer=principal.user_id,
                    decision_comment=comment or "用户拒绝执行",
                    result={"rejected": True},
                    tenant_id=principal.tenant_id,
                    role=principal.role,
                )
                if hasattr(self.store, "claim_tool_checkpoint")
                else True
            )
            if not claimed:
                latest = (
                    self.store.get_tool_checkpoint(
                        checkpoint_id,
                        tenant_id=principal.tenant_id,
                        owner_user_id=principal.user_id,
                        role=principal.role,
                    )
                    or ckpt
                )
                return {
                    "checkpoint_id": checkpoint_id,
                    "status": latest["status"],
                    "reviewer": latest["reviewer"],
                    "result": latest["result"],
                    "message": f"该审批单已由其他请求处理（当前状态：{latest['status']}）。",
                }
            if not hasattr(self.store, "claim_tool_checkpoint"):
                self.store.update_tool_checkpoint(
                    checkpoint_id,
                    status="rejected",
                    reviewer=principal.user_id,
                    decision_comment=comment or "用户拒绝执行",
                    result={"rejected": True},
                    tenant_id=principal.tenant_id,
                    role=principal.role,
                )
            record_approval_interrupt(ckpt["tool_name"], "rejected")
            self._record_session_event(
                sid,
                "approval/decided",
                {
                    "checkpoint_id": checkpoint_id,
                    "tool": ckpt["tool_name"],
                    "approved": False,
                    "outcome": "rejected",
                    "reviewer": principal.username,
                    "reason": comment or "",
                },
                principal=principal,
                owner_user_id=str(ckpt["owner_user_id"]),
            )
            msg = f"已由 **`{principal.username}`** 拒绝执行 `{ckpt['tool_name']}`（备注：{comment or '无'}），未产生任何写入变更。"
            self.store.append_turn(
                sid,
                "assistant",
                msg[:1200],
                tenant_id=ckpt["tenant_id"],
                owner_user_id=ckpt["owner_user_id"],
            )
            self.store.append_chat_message(
                sid,
                "assistant",
                msg,
                blocks=[
                    {
                        "type": "approval_receipt",
                        "checkpoint_id": checkpoint_id,
                        "status": "rejected",
                        "reviewer": principal.username,
                    }
                ],
                tenant_id=ckpt["tenant_id"],
                owner_user_id=ckpt["owner_user_id"],
            )
            return {
                "checkpoint_id": checkpoint_id,
                "status": "rejected",
                "reviewer": principal.username,
                "message": msg,
            }

        # 先校验原发起人仍有效、未被降权且符合当前污点策略，避免抢占后再失败把工单卡在 executing
        requester_principal = self._reconstruct_requester_principal(ckpt, principal)
        ckpt_tainted = bool(ckpt.get("tainted", False))
        if ckpt_tainted and (
            ckpt["tool_name"] == "builtin__memory_save" or ckpt["risk_level"] == "destructive"
        ):
            raise PermissionError(
                "该检查点处于外部污点态且属于禁止执行的记忆写入或破坏性操作，已拒绝恢复。"
            )
        pre_desc = self.tool_hub.get(ckpt["tool_name"])
        # 审批恢复执行前强制重跑单调不可绕过安全守卫（即使人工点批准也绝不放行主区直写或生产未签名包）
        if pre_desc is not None:
            mono_post_approval = self.hooks.run_monotonic_guards(
                pre_desc,
                ckpt.get("arguments") or {},
                principal=requester_principal,
                tainted_by_external=ckpt_tainted,
            )
            if mono_post_approval is not None:
                raise PermissionError(mono_post_approval.message)
        req_risk_decision = evaluate_tool_risk(
            requester_principal,
            ckpt["risk_level"],
            ckpt["plugin"],
            tainted_by_external=ckpt_tainted,
            required_scope=pre_desc.required_scope if pre_desc is not None else None,
        )
        if req_risk_decision == "block":
            raise PermissionError(
                f"原发起人 '{requester_principal.username}' 当前角色 '{requester_principal.role}' 已无权执行 '{ckpt['tool_name']}'。"
            )

        # 原子状态跃迁 pending -> executing：彻底消除双击或跨副本并发导致高危写工具双重执行
        if hasattr(self.store, "claim_tool_checkpoint"):
            claimed = self.store.claim_tool_checkpoint(
                checkpoint_id,
                new_status="executing",
                reviewer=principal.user_id,
                decision_comment=comment or "approved",
                tenant_id=principal.tenant_id,
                role=principal.role,
            )
            if not claimed:
                latest = (
                    self.store.get_tool_checkpoint(
                        checkpoint_id,
                        tenant_id=principal.tenant_id,
                        owner_user_id=principal.user_id,
                        role=principal.role,
                    )
                    or ckpt
                )
                return {
                    "checkpoint_id": checkpoint_id,
                    "status": latest["status"],
                    "reviewer": latest["reviewer"],
                    "result": latest["result"],
                    "message": f"该审批单已处理或正在执行（当前状态：{latest['status']}）。",
                }

        idem_key = ckpt["idempotency_key"]
        desc: ToolDescriptor | None = None
        try:
            try:
                cached_res = self.store.get_idempotency_result(
                    idem_key, tenant_id=ckpt["tenant_id"]
                )
            except TypeError:
                cached_res = self.store.get_idempotency_result(idem_key)
            if cached_res is not None:
                tool_res = cached_res
                desc = self.tool_hub.get(ckpt["tool_name"])
            else:
                desc = self.tool_hub.get(ckpt["tool_name"])
                if desc is None:
                    _, modes = self._filter_permitted_plugins(requester_principal, None)
                    enabled_set = set(modes.keys())
                    if ckpt.get("plugin"):
                        enabled_set.add(str(ckpt["plugin"]))
                    vis = self.tool_hub.list_visible_tools(
                        principal=requester_principal,
                        enabled_plugins=enabled_set,
                        plugin_access_modes=modes,
                        store=self.store,
                    )
                    desc = self.tool_hub.resolve_descriptor(ckpt["tool_name"], vis)
                if desc is None:
                    raise ValueError(f"Tool '{ckpt['tool_name']}' is no longer available")
                ckpt_args = ckpt.get("arguments") or {}
                raw_dev = str(ckpt_args.get("target_device") or "").strip()
                target_dev = raw_dev or desc.plugin
                extra_params: dict[str, Any] = {}
                for p_key, p_default in (desc.approval_param_defaults or {}).items():
                    val = ckpt_args.get(p_key)
                    if val is not None and val != p_default:
                        extra_params[p_key] = (
                            int(val)
                            if isinstance(p_default, int) and not isinstance(p_default, bool)
                            else str(val)
                        )
                approval_tok = mint_approval_token(
                    self.settings.mcp_approval_secret,
                    thread_id=checkpoint_id,
                    action_name=desc.short_name,
                    target_device=target_dev,
                    approver=principal.username,
                    idempotency_key=idem_key,
                    tenant_id=ckpt["tenant_id"],
                    extra_params=extra_params or None,
                )
                resumed_plugin_cfgs: dict[str, Any] = {}
                if hasattr(self.store, "get_user_plugin_settings"):
                    try:
                        saved_ps = self.store.get_user_plugin_settings(
                            tenant_id=ckpt["tenant_id"],
                            owner_user_id=ckpt["owner_user_id"],
                        )
                        if isinstance(saved_ps, dict) and isinstance(
                            saved_ps.get("plugin_configs"), dict
                        ):
                            resumed_plugin_cfgs = saved_ps["plugin_configs"]
                    except Exception:  # noqa: BLE001
                        resumed_plugin_cfgs = {}
                resumed_proj_ctx: dict[str, Any] = {}
                if hasattr(self.store, "get_chat_session"):
                    try:
                        sess_for_proj = self.store.get_chat_session(
                            sid,
                            tenant_id=ckpt["tenant_id"],
                            owner_user_id=ckpt["owner_user_id"],
                            role=requester_principal.role,
                        )
                        if isinstance(sess_for_proj, dict) and sess_for_proj.get("project_id"):
                            resumed_proj_ctx = self._load_project_context(
                                str(sess_for_proj["project_id"]), requester_principal
                            )
                    except Exception:  # noqa: BLE001
                        resumed_proj_ctx = {}
                tool_res = self.tool_hub.invoke(
                    desc,
                    ckpt_args,
                    {
                        "principal": requester_principal,
                        "acl": requester_principal.to_acl_context(),
                        "session_id": sid,
                        "store": self.store,
                        "plugin_configs": resumed_plugin_cfgs,
                        "tainted_by_external": ckpt_tainted,
                        "approved_by": principal.username,
                        "approver_user_id": principal.user_id,
                        "approver_role": principal.role,
                        "approval_thread_id": checkpoint_id,
                        "approval_token": approval_tok,
                        "idempotency_key": idem_key,
                        **resumed_proj_ctx,
                    },
                )
        except Exception as exc:
            self.store.update_tool_checkpoint(
                checkpoint_id,
                status="failed",
                reviewer=principal.user_id,
                decision_comment=str(exc)[:300],
                result={"ok": False, "error": str(exc)},
                tenant_id=principal.tenant_id,
                role=principal.role,
            )
            raise

        # 审批恢复执行后同样必须经过 PostToolUse（敏感信息脱敏、间接提示词注入扫描与外源污点持久化）
        post_desc = desc or ToolDescriptor(
            full_name=str(ckpt["tool_name"]),
            plugin=str(ckpt["plugin"]),
            short_name=str(ckpt["tool_name"]).split("__")[-1],
            description="",
            risk_level=ckpt["risk_level"],
            trust_boundary="external"
            if str(ckpt["plugin"]).startswith(("mcp-", "mcp_"))
            else "internal",
        )
        post = self.hooks.run_post_tool_use(post_desc, tool_res, [str(ckpt["plugin"])])
        if (post.tainted or post_desc.trust_boundary == "external") and hasattr(
            self.store, "set_chat_session_tainted"
        ):
            self.store.set_chat_session_tainted(
                sid,
                tainted=True,
                tenant_id=ckpt["tenant_id"],
                owner_user_id=ckpt["owner_user_id"],
                role=principal.role,
            )
        has_redactions = any(
            bool(ev.details.get("redacted_tags"))
            for ev in post.hook_events
            if isinstance(ev.details, dict)
        )

        def _sanitize_leaves(obj: Any, *, depth: int = 0) -> Any:
            from boardops.ops.guardrails import redact_sensitive_info

            if depth > 6:
                return "[truncated]"
            if isinstance(obj, str):
                redacted, _ = redact_sensitive_info(obj[:4000])
                return redacted
            if isinstance(obj, dict):
                return {
                    str(k): _sanitize_leaves(v, depth=depth + 1) for k, v in list(obj.items())[:64]
                }
            if isinstance(obj, list):
                return [_sanitize_leaves(v, depth=depth + 1) for v in obj[:64]]
            return obj

        if post.tainted:
            safe_result_obj: Any = {"redacted_preview": post.safe_content[:2000], "tainted": True}
        elif post.truncated or has_redactions:
            base_obj = tool_res if isinstance(tool_res, dict) else {"value": tool_res}
            safe_result_obj = _sanitize_leaves(base_obj)
            if isinstance(safe_result_obj, dict):
                safe_result_obj["_sanitized"] = True
        else:
            safe_result_obj = tool_res if isinstance(tool_res, dict) else {"value": tool_res}

        exec_failed = isinstance(tool_res, dict) and (
            tool_res.get("ok") is False
            or tool_res.get("executed") is False
            or tool_res.get("authorized") is False
        )
        if exec_failed:
            self.store.update_tool_checkpoint(
                checkpoint_id,
                status="failed",
                reviewer=principal.user_id,
                decision_comment=str(tool_res.get("error") or "tool execution failed")[:300],
                result=safe_result_obj,
                tenant_id=principal.tenant_id,
                role=principal.role,
            )
            record_approval_interrupt(ckpt["tool_name"], "failed")
            err_txt = str(tool_res.get("error") or "下游执行返回失败")[:300]
            msg = f"⚠️ 审批人 **`{principal.username}`** 已批准执行 `{ckpt['tool_name']}`，但执行失败：`{err_txt}`"
            self.store.append_turn(
                sid,
                "assistant",
                msg[:1200],
                tenant_id=ckpt["tenant_id"],
                owner_user_id=ckpt["owner_user_id"],
            )
            self.store.append_chat_message(
                sid,
                "assistant",
                msg,
                blocks=[
                    {
                        "type": "approval_receipt",
                        "checkpoint_id": checkpoint_id,
                        "status": "failed",
                        "reviewer": principal.username,
                        "result": safe_result_obj,
                    }
                ],
                tenant_id=ckpt["tenant_id"],
                owner_user_id=ckpt["owner_user_id"],
            )
            return {
                "checkpoint_id": checkpoint_id,
                "status": "failed",
                "reviewer": principal.username,
                "result": safe_result_obj,
                "message": msg,
            }
        if cached_res is None:
            try:
                self.store.save_idempotency_result(
                    idempotency_key=idem_key,
                    action_name=ckpt["tool_name"],
                    thread_id=checkpoint_id,
                    target_device=ckpt["plugin"],
                    result=safe_result_obj,
                    tenant_id=ckpt["tenant_id"],
                )
            except TypeError:
                self.store.save_idempotency_result(
                    idempotency_key=idem_key,
                    action_name=ckpt["tool_name"],
                    thread_id=checkpoint_id,
                    target_device=ckpt["plugin"],
                    result=safe_result_obj,
                )

        self.store.update_tool_checkpoint(
            checkpoint_id,
            status="completed",
            reviewer=principal.user_id,
            decision_comment=comment or "approved",
            result=safe_result_obj,
            tenant_id=principal.tenant_id,
            role=principal.role,
        )
        record_approval_interrupt(ckpt["tool_name"], "approved")
        self._record_session_event(
            sid,
            "approval/decided",
            {
                "checkpoint_id": checkpoint_id,
                "tool": ckpt["tool_name"],
                "approved": True,
                "outcome": "approved",
                "reviewer": principal.username,
                "reason": comment or "",
            },
            principal=principal,
            owner_user_id=str(ckpt["owner_user_id"]),
        )
        raw_receipt = (
            post.safe_content
            if post.tainted
            else json.dumps(safe_result_obj, ensure_ascii=False, indent=2)
        )
        res_preview = raw_receipt[:2400] + (
            "\n... (已截断，完整产物请查看右侧工作区文件)" if len(raw_receipt) > 2400 else ""
        )
        msg = (
            f"✅ 已由 **`{principal.username}`** 批准并完成执行 `{ckpt['tool_name']}`"
            f"（幂等键 `{idem_key}`）。\n\n**执行回执**：\n```json\n{res_preview}\n```"
        )
        self.store.append_turn(
            sid,
            "assistant",
            msg[:1200],
            tenant_id=ckpt["tenant_id"],
            owner_user_id=ckpt["owner_user_id"],
        )
        receipt_blocks: list[dict[str, Any]] = [
            {
                "type": "approval_receipt",
                "checkpoint_id": checkpoint_id,
                "status": "completed",
                "reviewer": principal.username,
                "result": safe_result_obj,
            }
        ]
        if desc is not None:
            resumed_card = self.tool_hub.project_ui_card(desc, safe_result_obj)
            if resumed_card is not None:
                receipt_blocks.append(resumed_card)
        self.store.append_chat_message(
            sid,
            "assistant",
            msg,
            blocks=receipt_blocks,
            tenant_id=ckpt["tenant_id"],
            owner_user_id=ckpt["owner_user_id"],
        )
        return {
            "checkpoint_id": checkpoint_id,
            "status": "completed",
            "reviewer": principal.username,
            "result": safe_result_obj,
            "message": msg,
        }
