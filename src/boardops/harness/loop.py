"""BoardOps-Agent v4.0 领域无关通用微内核执行循环（UniversalAgentLoop）。

设计约束（微内核红线）：
- 本模块严禁硬编码任何具体业务插件名或领域实体名；
- 直接对话由大模型自主判断是否调用工具；支持 `/use <plugin>` 与插件声明的 `/cmd` 显式指派；
- 统一集成：五维 RBAC、FinOps 多级配额与循环熔断、跨副本级联 Cancel、防间接注入隔离、
  以及适用于任意插件任意写工具的通用对话内审批检查点（`tool_approval_checkpoints`）。
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from boardops.auth.models import Principal
from boardops.auth.rbac import can_approve_tool, can_use_plugin
from boardops.config import Settings, get_settings
from boardops.harness.cancellation import CancellationRegistry, CancellationToken
from boardops.harness.context import build_context_telemetry
from boardops.harness.hooks import PolicyHookEngine
from boardops.harness.registry import PluginRegistry
from boardops.harness.tool_hub import ToolDescriptor, ToolHub
from boardops.llm.client import LLMGateway, ProviderName, ToolCallChunk
from boardops.ops.quota import FinOpsQuotaManager, QuotaExceededError
from boardops.ops.security import mint_approval_token
from boardops.ops.telemetry import record_approval_interrupt, record_plugin_execution

SlashCommandFastHandler = Callable[[dict[str, Any]], Iterator[dict[str, Any]] | None]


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

    def register_slash_handler(self, command: str, handler: SlashCommandFastHandler) -> None:
        """供插件可选注册确定性斜杠快捷处理器（微内核仅按插件声明动态派发）。"""
        self._slash_handlers[command.strip().lower()] = handler

    def _resolve_provider_model(
        self,
        provider: ProviderName | None,
        model: str | None,
    ) -> tuple[ProviderName, str]:
        p: ProviderName = provider or self.settings.default_llm_provider
        m = model or (self.settings.gemini_model if p == "gemini" else self.settings.local_llm_model)
        return p, m

    def compact_session(
        self,
        session_id: str,
        *,
        provider: ProviderName | None = None,
        model: str | None = None,
    ) -> dict[str, Any]:
        history = self.store.get_trimmed_history(session_id, max_chars=8000, max_recent_turns=24)
        if not history:
            return {
                "session_id": session_id,
                "compacted_turns_removed": 0,
                "summary_chars": 0,
                "summary_text": "当前会话尚无历史轮次，无需压缩。",
            }
        raw_blob = "\n".join(f"[{t.role.upper()}] {t.content[:400]}" for t in history)
        summary = ""
        try:
            active_provider, active_model = self._resolve_provider_model(provider, model)
            resp = self.llm.generate(
                f"请将以下多轮对话浓缩为 250 字以内的结构化上下文锚点（完整保留关键实体、参数、文件路径、结论与待办动作）：\n\n{raw_blob}",
                system_instruction="你是精准的技术会话摘要器，只保留客观事实锚点。",
                provider=active_provider,
                model=active_model,
                temperature=0.05,
                max_tokens=400,
                disable_thinking=True,
            )
            summary = resp.text.strip()
        except Exception:  # noqa: BLE001
            summary = " | ".join(f"{t.role}: {t.content[:120]}" for t in history[-4:])[:600]
        return self.store.compact_chat_session(session_id, summary)

    def _filter_permitted_plugins(
        self,
        principal: Principal,
        requested_plugins: list[str] | None,
    ) -> tuple[list[str], dict[str, str]]:
        """按五维 RBAC 过滤当前主体有权启用的插件集合。"""
        specs = self.registry.resolve_enabled(requested_plugins)
        allowed_names: list[str] = []
        access_modes: dict[str, str] = {}
        for sp in specs:
            access_modes[sp.name] = sp.access_mode
            if can_use_plugin(principal, sp.name, sp.access_mode):
                allowed_names.append(sp.name)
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
    ) -> dict[str, Any]:
        """在独立隔离上下文中运行轻量只读子代理，防止调研细节污染主窗口。"""
        t0 = time.perf_counter()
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
            if t.risk_level == "read" and t.full_name not in ("builtin__spawn_subagent", "builtin__memory_save")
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
        for _step in range(3):
            if cancel_token.is_cancelled():
                return {
                    "role": role,
                    "summary": "[子代理已随主任务取消]",
                    "latency_ms": round((time.perf_counter() - t0) * 1000, 2),
                    "input_tokens": sub_in_toks,
                    "output_tokens": sub_out_toks,
                    "cached_tokens": sub_cached_toks,
                }
            step_text: list[str] = []
            calls: list[ToolCallChunk] = []
            for ev in self.llm.generate_agent_turn_stream(
                sub_msgs,
                tools=[t.to_openai_tool() for t in sub_tools[:12]],
                provider=provider,
                model=model,
                temperature=0.1,
                max_tokens=768,
                disable_thinking=True,
                cancel_check=cancel_token.is_cancelled,
            ):
                if ev["type"] == "token":
                    step_text.append(ev["delta"])
                elif ev["type"] == "tool_call":
                    calls.append(ev["call"])
                elif ev["type"] == "usage":
                    sub_in_toks += int(ev.get("input_tokens") or 0)
                    sub_out_toks += int(ev.get("output_tokens") or 0)
                    sub_cached_toks += int(ev.get("cached_tokens") or 0)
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
                            "function": {"name": c.name, "arguments": json.dumps(c.arguments, ensure_ascii=False)},
                        }
                        for c in bounded_calls
                    ],
                }
            )
            for c in bounded_calls:
                desc = self.tool_hub.resolve_descriptor(c.name, sub_tools)
                if desc is None or desc.risk_level != "read":
                    res_str = json.dumps(
                        {"blocked": True, "error": f"Tool '{c.name}' unavailable or non-read-only in subagent"},
                        ensure_ascii=False,
                    )
                else:
                    gate = self.hooks.run_pre_tool_use(
                        desc,
                        c.arguments,
                        principal=principal,
                        enabled_plugins=enabled_plugins,
                        tainted_by_external=False,
                    )
                    if gate.decision != "allow":
                        res_str = json.dumps({"blocked": True, "reason": gate.message}, ensure_ascii=False)
                    else:
                        try:
                            raw = self.tool_hub.invoke(
                                desc,
                                c.arguments,
                                {
                                    "principal": principal,
                                    "enabled_plugins": set(enabled_plugins),
                                    "store": self.store,
                                    "acl": principal.to_acl_context(),
                                },
                            )
                            post = self.hooks.run_post_tool_use(desc, raw, enabled_plugins)
                            res_str = post.safe_content
                        except Exception as exc:  # noqa: BLE001
                            res_str = json.dumps({"error": str(exc)}, ensure_ascii=False)
                sub_msgs.append({"role": "tool", "tool_call_id": c.call_id, "name": c.name, "content": res_str})
        return {
            "role": role,
            "summary": final_text or "子代理已完成信息采集。",
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "input_tokens": sub_in_toks,
            "output_tokens": sub_out_toks,
            "cached_tokens": sub_cached_toks,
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
            yield {"event": "done", "session_id": sid, "answer": f"⚠️ 配额已达上限：{qerr}", "quota_exceeded": True}
            return

        active_plugins, access_modes = self._filter_permitted_plugins(principal, enabled_plugins)
        cancel_token = self.cancel_registry.create(rid, tenant_id=principal.tenant_id, user_id=principal.user_id)

        try:
            # 1. 初始化/更新持久化会话（绑定 tenant_id + owner_user_id）
            auto_title = message.strip().splitlines()[0][:36] if message.strip() else "新对话"
            self.store.upsert_chat_session(
                session_id=sid,
                title=auto_title,
                enabled_plugins=active_plugins,
                model_provider=active_provider,
                model_name=active_model,
                acl=acl.model_dump(),
                tenant_id=principal.tenant_id,
                owner_user_id=principal.user_id,
            )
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
                "loaded_skills": [],
                "quota": quota_info,
            }

            # 3. PreInput 安全护栏 Hook
            blocked, safe_message, pre_hooks = self.hooks.run_pre_input(
                message,
                active_plugins,
                redact_for_cloud=(active_provider == "gemini"),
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
                comp = self.compact_session(sid, provider=active_provider, model=active_model)
                ans = (
                    f"已完成会话上下文压缩（清理 `{comp['compacted_turns_removed']}` 条历史轮次，"
                    f"生成 `{comp['summary_chars']}` 字符精炼锚点）：\n\n> {comp['summary_text']}"
                )
                ctx_tel = build_context_telemetry(
                    stable_prefix=stable_prefix,
                    stable_prefix_hash=prefix_hash,
                    history=self.store.get_trimmed_history(sid, max_chars=3600, max_recent_turns=10),
                    loaded_skills=[],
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
                yield {"event": "done", "session_id": sid, "answer": ans, "context_telemetry": ctx_tel}
                return

            # 5. 解析显式 `/use <plugin>` 或插件自带 `/cmd`
            pinned_plugin, matched_cmd, cmd_rest = self.registry.match_slash_command(safe_message, active_plugins)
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
            history = self.store.get_trimmed_history(sid, max_chars=3600, max_recent_turns=10)
            messages: list[dict[str, Any]] = [{"role": "system", "content": stable_prefix}]
            for turn in history:
                role_mapped = "user" if turn.role == "system_context" else turn.role
                content = f"[历史压缩锚点] {turn.content}" if turn.role == "system_context" else turn.content
                messages.append({"role": role_mapped, "content": content})

            user_prompt = safe_message
            if pinned_plugin:
                user_prompt = (
                    f"[用户显式指派插件: {pinned_plugin}] 请优先利用 `{pinned_plugin}` 的工具与 Skill 处理以下请求：\n"
                    f"{cmd_rest or safe_message}"
                )
            messages.append({"role": "user", "content": user_prompt})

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
            )
        finally:
            self.cancel_registry.release(rid)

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
    ) -> Iterator[dict[str, Any]]:
        visible_tools = self.tool_hub.list_visible_tools(
            principal=principal,
            enabled_plugins=set(active_plugins),
            plugin_access_modes=access_modes,
            store=self.store,
        )
        if pinned_plugin:
            visible_tools = [t for t in visible_tools if t.plugin in ("builtin", pinned_plugin)]

        activated_deferred: set[str] = set()
        loaded_skills: list[str] = []
        steps_log: list[dict[str, Any]] = []
        ui_blocks: list[dict[str, Any]] = []
        all_citations: list[dict[str, Any]] = []
        tainted_by_external = False
        total_in_toks = 0
        total_out_toks = 0
        total_cached_toks = 0
        total_tool_calls = 0
        final_parts: list[str] = []
        active_model_used = model
        active_provider_used = provider
        completed_naturally = False
        subagent_usage_records: list[tuple[int, int, int]] = []

        max_steps = max(1, self.settings.agent_max_steps)
        for _step_idx in range(max_steps):
            if cancel_token.is_cancelled():
                completed_naturally = True
                break

            immediate_tools, deferred_tools = self.tool_hub.select_prompt_tools(
                visible_tools,
                activated_deferred=activated_deferred,
            )
            step_tokens: list[str] = []
            step_calls: list[ToolCallChunk] = []
            cancelled_mid = False

            for ev in self.llm.generate_agent_turn_stream(
                messages,
                tools=[t.to_openai_tool() for t in immediate_tools],
                provider=active_provider_used,
                model=active_model_used,
                temperature=0.1,
                max_tokens=1536,
                disable_thinking=True,
                cancel_check=cancel_token.is_cancelled,
            ):
                etype = ev.get("type")
                if etype == "model_fallback":
                    yield {"event": "model_fallback", **ev}
                elif etype == "token":
                    delta = str(ev["delta"])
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

            if cancelled_mid or cancel_token.is_cancelled():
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
                            "function": {"name": c.name, "arguments": json.dumps(c.arguments, ensure_ascii=False)},
                        }
                        for c in step_calls
                    ],
                }
            )

            # 单次循环工具调用数与 Token 硬熔断
            total_tool_calls += len(step_calls)
            if (
                total_tool_calls > self.settings.agent_max_tool_calls
                or (total_in_toks + total_out_toks) > self.settings.agent_max_turn_tokens
            ):
                note = "\n\n⚠️ 已触发 FinOps 单轮最大工具步数/Token 熔断保护，直接汇总当前已收集证据。"
                final_parts.append(note)
                yield {"event": "token", "delta": note}
                break

            # 先做 PreToolUse 门禁分流：allow 只读可并发；block 直接回写；interrupt 立即挂起弹对话审批卡
            runnable_calls: list[tuple[ToolCallChunk, ToolDescriptor]] = []
            pending_events_buffer: list[dict[str, Any]] = []

            for call in step_calls:
                desc = self.tool_hub.resolve_descriptor(call.name, visible_tools)
                if desc is None:
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call.call_id,
                            "name": call.name,
                            "content": json.dumps({"error": f"工具 '{call.name}' 不存在或当前会话未启用。"}, ensure_ascii=False),
                        }
                    )
                    continue

                gate = self.hooks.run_pre_tool_use(
                    desc,
                    call.arguments,
                    principal=principal,
                    enabled_plugins=active_plugins,
                    tainted_by_external=tainted_by_external,
                )
                yield {"event": "hook", **gate.model_dump()}

                if gate.decision == "block":
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call.call_id,
                            "name": desc.full_name,
                            "content": json.dumps({"blocked": True, "reason": gate.message}, ensure_ascii=False),
                        }
                    )
                    continue

                if gate.decision == "interrupt":
                    ckpt_id = f"ckpt_{uuid.uuid4().hex[:10]}"
                    idem_key = f"idem_{ckpt_id}_{desc.short_name}"
                    self.store.create_tool_checkpoint(
                        checkpoint_id=ckpt_id,
                        session_id=session_id,
                        tenant_id=principal.tenant_id,
                        owner_user_id=principal.user_id,
                        plugin=desc.plugin,
                        tool_name=desc.full_name,
                        arguments=call.arguments,
                        risk_level=desc.risk_level,
                        tainted=tainted_by_external,
                        idempotency_key=idem_key,
                        loop_messages=messages,
                        pending_call_id=call.call_id,
                        acl=principal.to_acl_context().model_dump(),
                    )
                    record_approval_interrupt(desc.full_name, "pending")
                    approval_payload = {
                        "checkpoint_id": ckpt_id,
                        "thread_id": ckpt_id,
                        "session_id": session_id,
                        "plugin": desc.plugin,
                        "action_name": desc.full_name,
                        "tool_name": desc.full_name,
                        "target_device": str(call.arguments.get("target_device") or call.arguments.get("path") or desc.plugin),
                        "arguments": call.arguments,
                        "risk_level": desc.risk_level,
                        "tainted": tainted_by_external,
                        "reason": gate.message,
                    }
                    pause_md = (
                        f"> 🛡️ 高危写操作等待你的审批：插件 **`{desc.plugin}`** 请求执行 `{desc.short_name}`"
                        f"（风险等级：`{desc.risk_level}`）。请在下方审批卡片核对参数并确认。"
                    )
                    if tainted_by_external:
                        pause_md += "\n\n> ⚠️ **间接提示注入警示**：本轮曾读取外部不可信内容，请格外核对写入目标与参数！"
                    yield {"event": "token", "delta": pause_md}
                    yield {"event": "approval_required", **approval_payload}
                    ui_blocks.append({"type": "approval_card", **approval_payload})
                    self.store.append_chat_message(
                        session_id,
                        "assistant",
                        pause_md,
                        blocks=ui_blocks,
                        meta={"checkpoint_id": ckpt_id, "provider": active_provider_used, "model": active_model_used},
                        tenant_id=principal.tenant_id,
                        owner_user_id=principal.user_id,
                    )
                    ctx_tel = build_context_telemetry(
                        stable_prefix=stable_prefix,
                        stable_prefix_hash=prefix_hash,
                        history=self.store.get_trimmed_history(session_id, max_chars=3600, max_recent_turns=10),
                        loaded_skills=loaded_skills,
                        cached_tokens=total_cached_toks,
                        input_tokens=total_in_toks,
                    )
                    yield {"event": "context_telemetry", "telemetry": ctx_tel}
                    yield {
                        "event": "done",
                        "session_id": session_id,
                        "run_id": run_id,
                        "status": "awaiting_approval",
                        "checkpoint_id": ckpt_id,
                        "answer": pause_md,
                        "context_telemetry": ctx_tel,
                    }
                    return

                runnable_calls.append((call, desc))

            # 并发执行所有已放行的只读工具
            def _invoke_one(
                pair: tuple[ToolCallChunk, ToolDescriptor],
                *,
                _deferred: list[ToolDescriptor] = deferred_tools,
                _events_buf: list[dict[str, Any]] = pending_events_buffer,
                _prov: ProviderName = active_provider_used,
                _mod: str = active_model_used,
                _tainted: bool = tainted_by_external,
            ) -> tuple[ToolCallChunk, ToolDescriptor, Any, float, str | None]:
                c, d = pair
                t_c = time.perf_counter()
                if d.plugin != "builtin":
                    record_plugin_execution(d.plugin, d.short_name)
                if cancel_token.is_cancelled():
                    return c, d, {"cancelled": True}, 0.0, "cancelled"
                try:
                    def _tracked_subagent(**kw: Any) -> dict[str, Any]:
                        sub_out = self._run_isolated_subagent(
                            provider=_prov,
                            model=_mod,
                            cancel_token=cancel_token,
                            **kw,
                        )
                        subagent_usage_records.append(
                            (
                                int(sub_out.get("input_tokens") or 0),
                                int(sub_out.get("output_tokens") or 0),
                                int(sub_out.get("cached_tokens") or 0),
                            )
                        )
                        return sub_out

                    ctx_obj: dict[str, Any] = {
                        "principal": principal,
                        "acl": principal.to_acl_context(),
                        "session_id": session_id,
                        "run_id": run_id,
                        "enabled_plugins": set(active_plugins),
                        "store": self.store,
                        "deferred_tools": _deferred,
                        "activated_deferred": activated_deferred,
                        "loaded_skills": loaded_skills,
                        "extra_payload": extra_payload,
                        "tainted_by_external": _tainted,
                        "emit_event": _events_buf.append,
                        "subagent_runner": _tracked_subagent,
                    }
                    res = self.tool_hub.invoke(d, c.arguments, ctx_obj)
                    return c, d, res, round((time.perf_counter() - t_c) * 1000.0, 2), None
                except Exception as exc:  # noqa: BLE001
                    return c, d, {"error": str(exc)}, round((time.perf_counter() - t_c) * 1000.0, 2), str(exc)

            if runnable_calls:
                with ThreadPoolExecutor(max_workers=min(4, len(runnable_calls))) as pool:
                    futs = [(pair, pool.submit(_invoke_one, pair)) for pair in runnable_calls]
                    executed = []
                    for (c_item, d_item), fut in futs:
                        try:
                            executed.append(fut.result(timeout=30.0))
                        except TimeoutError:
                            executed.append((c_item, d_item, {"error": "工具执行超过 30s 超时已终止"}, 30000.0, "timeout"))
            else:
                executed = []

            if subagent_usage_records:
                for s_in, s_out, s_cached in subagent_usage_records:
                    total_in_toks += s_in
                    total_out_toks += s_out
                    total_cached_toks += s_cached
                subagent_usage_records.clear()

            yield from pending_events_buffer

            for call, desc, raw_res, lat_ms, err_msg in executed:
                step_item = {
                    "plugin": desc.plugin,
                    "tool": desc.short_name,
                    "status": "error" if err_msg else "ok",
                    "latency_ms": lat_ms,
                    "summary": (
                        f"调用 {desc.plugin}/{desc.short_name} 失败：{err_msg}"
                        if err_msg
                        else f"调用 {desc.plugin}/{desc.short_name} 完成（{lat_ms}ms）"
                    ),
                }
                steps_log.append(step_item)
                yield {"event": "step", **step_item}

                # 提取通用结构化 UI 渲染块（如工具返回了 _ui_blocks / citations / registers）
                if isinstance(raw_res, dict):
                    if isinstance(raw_res.get("citations"), list) and raw_res["citations"]:
                        all_citations.extend(raw_res["citations"])
                        yield {"event": "citations", "citations": raw_res["citations"]}
                    if isinstance(raw_res.get("registers"), list) and raw_res["registers"]:
                        yield {"event": "register_table", "registers": raw_res["registers"]}
                        ui_blocks.append({"type": "register_table", "registers": raw_res["registers"]})

                post = self.hooks.run_post_tool_use(desc, raw_res, active_plugins)
                if post.tainted:
                    tainted_by_external = True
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

        # 8. 终态收尾：FinOps 记账、持久化消息、上下文遥测
        if not completed_naturally and not final_parts:
            final_parts.append(
                f"⚠️ 已达到单轮最大推理步数上限（{max_steps} 步），执行已提前终止；请缩小任务范围后继续。"
            )
        answer = "".join(final_parts).strip() or "已完成处理。"
        if all_citations:
            post_cite = self.hooks.run_post_rag_citations(answer, all_citations, active_plugins)
            yield {"event": "hook", **post_cite.model_dump()}

        quota_after = self.quota.record_usage(
            principal,
            model=active_model_used,
            input_tokens=total_in_toks,
            output_tokens=total_out_toks,
            cached_tokens=total_cached_toks,
        )
        if user_message_for_memory:
            self.store.append_turn(session_id, "user", user_message_for_memory)
        self.store.append_turn(session_id, "assistant", answer[:2000])

        if steps_log:
            ui_blocks.insert(0, {"type": "steps", "items": steps_log})
        if all_citations:
            ui_blocks.append({"type": "citations", "items": all_citations})

        ctx_tel = build_context_telemetry(
            stable_prefix=stable_prefix,
            stable_prefix_hash=prefix_hash,
            history=self.store.get_trimmed_history(session_id, max_chars=3600, max_recent_turns=10),
            loaded_skills=loaded_skills,
            cached_tokens=total_cached_toks,
            input_tokens=total_in_toks,
        )
        elapsed_ms = round((time.perf_counter() - t_start) * 1000.0, 2)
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
            "quota": quota_after,
            "answer": answer,
            "citations": all_citations,
            "context_telemetry": ctx_tel,
        }

    def _reconstruct_requester_principal(self, ckpt: dict[str, Any], fallback: Principal) -> Principal:
        """恢复执行时重建原发起人主体，避免以审批人（如管理员）身份越权访问审批人个人沙箱或 MCP 凭据。"""
        owner_uid = str(ckpt.get("owner_user_id") or "")
        if owner_uid and owner_uid != fallback.user_id and hasattr(self.store, "get_user_by_id"):
            u_row = self.store.get_user_by_id(owner_uid)
            if u_row and u_row.get("tenant_id") == ckpt.get("tenant_id"):
                return Principal(
                    user_id=str(u_row["user_id"]),
                    tenant_id=str(u_row["tenant_id"]),
                    username=str(u_row["username"]),
                    display_name=str(u_row["display_name"]),
                    role=u_row["role"],
                    dept=str(u_row["dept"]),
                    security_clearance=int(u_row["security_clearance"]),
                    auth_method="jwt",
                    scopes=["chat", "rag", "tools:read", "tools:write"],
                    quota_daily_tokens=u_row.get("quota_daily_tokens"),
                )
        return fallback

    def resume_tool_checkpoint(
        self,
        checkpoint_id: str,
        *,
        principal: Principal,
        approved: bool,
        comment: str = "",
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
        if ckpt["status"] != "pending":
            return {
                "checkpoint_id": checkpoint_id,
                "status": ckpt["status"],
                "reviewer": ckpt["reviewer"],
                "result": ckpt["result"],
                "message": f"该审批单已处理（当前状态：{ckpt['status']}）。",
            }
        if not can_approve_tool(principal, ckpt["risk_level"], ckpt["plugin"]):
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
                )
                if hasattr(self.store, "claim_tool_checkpoint")
                else True
            )
            if not claimed:
                latest = self.store.get_tool_checkpoint(
                    checkpoint_id,
                    tenant_id=principal.tenant_id,
                    owner_user_id=principal.user_id,
                    role=principal.role,
                ) or ckpt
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
                )
            record_approval_interrupt(ckpt["tool_name"], "rejected")
            msg = f"已由 **`{principal.username}`** 拒绝执行 `{ckpt['tool_name']}`（备注：{comment or '无'}），未产生任何写入变更。"
            self.store.append_chat_message(
                sid,
                "assistant",
                msg,
                blocks=[{"type": "approval_receipt", "checkpoint_id": checkpoint_id, "status": "rejected", "reviewer": principal.username}],
                tenant_id=ckpt["tenant_id"],
                owner_user_id=ckpt["owner_user_id"],
            )
            return {"checkpoint_id": checkpoint_id, "status": "rejected", "reviewer": principal.username, "message": msg}

        # 原子状态跃迁 pending -> executing：彻底消除双击或跨副本并发导致高危写工具双重执行
        if hasattr(self.store, "claim_tool_checkpoint"):
            claimed = self.store.claim_tool_checkpoint(
                checkpoint_id,
                new_status="executing",
                reviewer=principal.user_id,
                decision_comment=comment or "approved",
            )
            if not claimed:
                latest = self.store.get_tool_checkpoint(
                    checkpoint_id,
                    tenant_id=principal.tenant_id,
                    owner_user_id=principal.user_id,
                    role=principal.role,
                ) or ckpt
                return {
                    "checkpoint_id": checkpoint_id,
                    "status": latest["status"],
                    "reviewer": latest["reviewer"],
                    "result": latest["result"],
                    "message": f"该审批单已处理或正在执行（当前状态：{latest['status']}）。",
                }

        requester_principal = self._reconstruct_requester_principal(ckpt, principal)
        idem_key = ckpt["idempotency_key"]
        cached_res = self.store.get_idempotency_result(idem_key)
        if cached_res is not None:
            tool_res = cached_res
        else:
            desc = self.tool_hub.get(ckpt["tool_name"])
            if desc is None:
                _, modes = self._filter_permitted_plugins(requester_principal, None)
                vis = self.tool_hub.list_visible_tools(
                    principal=requester_principal,
                    enabled_plugins=set(modes.keys()),
                    plugin_access_modes=modes,
                    store=self.store,
                )
                desc = self.tool_hub.resolve_descriptor(ckpt["tool_name"], vis)
            if desc is None:
                self.store.update_tool_checkpoint(
                    checkpoint_id,
                    status="failed",
                    reviewer=principal.user_id,
                    decision_comment=f"Tool '{ckpt['tool_name']}' is no longer available",
                    result={"ok": False, "error": f"Tool '{ckpt['tool_name']}' is no longer available"},
                )
                raise ValueError(f"Tool '{ckpt['tool_name']}' is no longer available")
            # 审批令牌仅在服务端核验审批人身份后由此处唯一签发，严禁工具适配器自签
            target_dev = str((ckpt.get("arguments") or {}).get("target_device") or desc.plugin)
            approval_tok = mint_approval_token(
                self.settings.mcp_approval_secret,
                thread_id=checkpoint_id,
                action_name=desc.short_name,
                target_device=target_dev,
                approver=principal.username,
                idempotency_key=idem_key,
            )
            try:
                tool_res = self.tool_hub.invoke(
                    desc,
                    ckpt["arguments"],
                    {
                        "principal": requester_principal,
                        "acl": requester_principal.to_acl_context(),
                        "session_id": sid,
                        "store": self.store,
                        "approved_by": principal.username,
                        "approver_user_id": principal.user_id,
                        "approver_role": principal.role,
                        "approval_thread_id": checkpoint_id,
                        "approval_token": approval_tok,
                        "idempotency_key": idem_key,
                    },
                )
            except Exception as exc:
                self.store.update_tool_checkpoint(
                    checkpoint_id,
                    status="failed",
                    reviewer=principal.user_id,
                    decision_comment=str(exc)[:300],
                    result={"ok": False, "error": str(exc)},
                )
                raise
            self.store.save_idempotency_result(
                idempotency_key=idem_key,
                action_name=ckpt["tool_name"],
                thread_id=checkpoint_id,
                target_device=ckpt["plugin"],
                result=tool_res if isinstance(tool_res, dict) else {"value": tool_res},
            )

        self.store.update_tool_checkpoint(
            checkpoint_id,
            status="completed",
            reviewer=principal.user_id,
            decision_comment=comment or "approved",
            result=tool_res if isinstance(tool_res, dict) else {"value": tool_res},
        )
        record_approval_interrupt(ckpt["tool_name"], "approved")
        res_preview = json.dumps(tool_res, ensure_ascii=False)[:600]
        msg = (
            f"✅ 已由 **`{principal.username}`** 批准并完成执行 `{ckpt['tool_name']}`"
            f"（幂等键 `{idem_key}`）。\n\n**执行回执**：`{res_preview}`"
        )
        self.store.append_chat_message(
            sid,
            "assistant",
            msg,
            blocks=[
                {
                    "type": "approval_receipt",
                    "checkpoint_id": checkpoint_id,
                    "status": "completed",
                    "reviewer": principal.username,
                    "result": tool_res,
                }
            ],
            tenant_id=ckpt["tenant_id"],
            owner_user_id=ckpt["owner_user_id"],
        )
        return {
            "checkpoint_id": checkpoint_id,
            "status": "completed",
            "reviewer": principal.username,
            "result": tool_res,
            "message": msg,
        }
