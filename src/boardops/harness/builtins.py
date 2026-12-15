"""微内核零插件内置通用原语（5 大内置元工具：load_skill / search_tools / spawn_subagent / memory_* / update_plan）。"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from typing import Any

from boardops.auth.models import Principal
from boardops.auth.rbac import attenuate_principal_for_subagent, get_role_policy
from boardops.harness.cancellation import CancellationToken
from boardops.harness.registry import PluginRegistry
from boardops.harness.tool_hub import ToolDescriptor, ToolHub
from boardops.ops.guardrails import redact_sensitive_info
from boardops.ops.telemetry import record_multi_agent_fanout


def register_builtin_primitives(tool_hub: ToolHub, registry: PluginRegistry) -> None:
    """将 5 大零插件内置通用原语注册到 ToolHub（完全领域无关）。"""

    # 1) 真·渐进披露：按需读取任意已启用插件的完整 SKILL.md
    def _handle_load_skill(args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
        plugin = str(args.get("plugin") or "").strip()
        skill_name = str(args.get("skill_name") or "").strip()
        enabled: set[str] = set(ctx.get("enabled_plugins") or [])
        if plugin not in enabled:
            return {"ok": False, "error": f"插件 '{plugin}' 未在当前会话启用或无权访问。"}
        sk = registry.get_skill(plugin, skill_name)
        if sk is None:
            return {"ok": False, "error": f"未找到技能 '{plugin}/{skill_name}'。"}
        state_lock = ctx.get("state_lock") or nullcontext()
        tag = f"{plugin}/{skill_name}"
        with state_lock:
            loaded = ctx.setdefault("loaded_skills", [])
            if tag not in loaded:
                loaded.append(tag)
        return {"ok": True, "plugin": plugin, "skill": skill_name, "instructions": sk.body}

    tool_hub.register(
        ToolDescriptor(
            full_name="builtin__load_skill",
            plugin="builtin",
            short_name="load_skill",
            description="按需读取当前会话已启用插件的指定 Skill 完整操作指南（SKILL.md），实现渐进式披露且不破坏 Layer 0 KV Cache。",
            input_schema={
                "type": "object",
                "properties": {
                    "plugin": {
                        "type": "string",
                        "description": "插件名称（如 plugins 目录下的插件名）",
                    },
                    "skill_name": {"type": "string", "description": "技能名称"},
                },
                "required": ["plugin", "skill_name"],
            },
            risk_level="read",
            source_kind="builtin",
        ),
        _handle_load_skill,
    )

    # 2) 工具延迟激活：当接入大量插件/MCP 工具时按关键词激活被延迟隐藏的工具 Schema
    def _handle_search_tools(args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
        query = str(args.get("query") or "").strip().lower()
        tokens = [t for t in query.split() if t]
        deferred: list[ToolDescriptor] = list(ctx.get("deferred_tools") or [])
        state_lock = ctx.get("state_lock") or nullcontext()
        matched: list[dict[str, Any]] = []
        with state_lock:
            activated: set[str] = ctx.setdefault("activated_deferred", set())
            for desc in deferred:
                hay = f"{desc.full_name} {desc.plugin} {desc.description}".lower()
                if not tokens or any(tok in hay for tok in tokens):
                    activated.add(desc.full_name)
                    matched.append(
                        {
                            "full_name": desc.full_name,
                            "plugin": desc.plugin,
                            "risk_level": desc.risk_level,
                            "description": desc.description,
                        }
                    )
        return {"ok": True, "activated_count": len(matched), "tools": matched[:10]}

    tool_hub.register(
        ToolDescriptor(
            full_name="builtin__search_tools",
            plugin="builtin",
            short_name="search_tools",
            description="按关键词检索并激活当前已启用插件或外部 MCP 中被延迟加载的工具，激活后下一轮即可直接调用。",
            input_schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "工具能力或领域关键词"},
                },
                "required": ["query"],
            },
            risk_level="read",
            source_kind="builtin",
        ),
        _handle_search_tools,
    )

    # 3) 跨会话长期记忆：严格按 (tenant_id, owner_user_id) + PG RLS 隔离
    def _handle_memory_search(args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
        store = ctx.get("store")
        principal: Principal = ctx["principal"]
        if store is None:
            return {"ok": True, "memories": []}
        hits = store.search_user_memories(
            tenant_id=principal.tenant_id,
            owner_user_id=principal.user_id,
            query=str(args.get("query") or ""),
            limit=max(1, min(int(args.get("limit") or 6), 12)),
        )
        return {"ok": True, "count": len(hits), "memories": hits}

    tool_hub.register(
        ToolDescriptor(
            full_name="builtin__memory_search",
            plugin="builtin",
            short_name="memory_search",
            description="检索当前用户本人的跨会话长期记忆（偏好、历史排查结论、项目背景），严格按租户与用户隔离。",
            input_schema={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "记忆检索关键词（留空返回最近记忆）",
                    },
                    "limit": {"type": "integer", "description": "最多返回条数（1-12）"},
                },
            },
            risk_level="read",
            source_kind="builtin",
        ),
        _handle_memory_search,
    )

    def _handle_memory_save(args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
        store = ctx.get("store")
        if store is None:
            return {"ok": False, "error": "持久化记忆存储未初始化，无法保存长期记忆。"}
        principal: Principal = ctx["principal"]
        if not get_role_policy(principal.role).allow_memory_write:
            return {
                "ok": False,
                "error": f"当前角色 '{principal.role}' 仅限只读，不允许写入跨会话长期记忆。",
            }
        if ctx.get("tainted_by_external"):
            return {
                "ok": False,
                "error": "本轮接触过外部不可信输入，禁止自动写入长期记忆以防记忆投毒。",
            }
        content = str(args.get("content") or "").strip()
        if not content:
            return {"ok": False, "error": "记忆内容不能为空。"}
        if len(content) > 2000:
            return {"ok": False, "error": "记忆内容超出 2000 字符上限。"}
        tags = [str(t).strip()[:32] for t in (args.get("tags") or []) if str(t).strip()][:10]
        rec = store.save_user_memory(
            tenant_id=principal.tenant_id,
            owner_user_id=principal.user_id,
            content=content,
            tags=tags,
            source_session_id=str(ctx.get("session_id") or ""),
        )
        return {"ok": True, "memory": rec}

    tool_hub.register(
        ToolDescriptor(
            full_name="builtin__memory_save",
            plugin="builtin",
            short_name="memory_save",
            description="将有价值的长期偏好、项目规范或关键工程结论沉淀到当前用户的跨会话长期记忆库中（受控写入）。",
            input_schema={
                "type": "object",
                "properties": {
                    "content": {
                        "type": "string",
                        "description": "要持久化的精炼事实或偏好（2000字以内）",
                    },
                    "tags": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "分类标签列表",
                    },
                },
                "required": ["content"],
            },
            risk_level="write",
            source_kind="builtin",
        ),
        _handle_memory_save,
    )

    # 4) 通用并行子代理派生（强制权限衰减 + 共享取消令牌 + 独立上下文）
    def _handle_spawn_subagent(args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
        tasks = list(args.get("tasks") or [])[:3]
        if not tasks:
            return {"ok": False, "error": "tasks 列表不能为空（最多并发 3 个子代理）。"}
        sub_runner = ctx.get("subagent_runner")
        if sub_runner is None:
            return {"ok": False, "error": "当前运行时未挂载子代理执行器。"}
        parent_principal: Principal = ctx["principal"]
        parent_enabled: set[str] = set(ctx.get("enabled_plugins") or [])
        emit_event = ctx.get("emit_event")
        record_multi_agent_fanout(f"generic_subagent_{len(tasks)}")

        def _exec_one(t_spec: dict[str, Any], child_tok: CancellationToken) -> dict[str, Any]:
            role_label = str(t_spec.get("role") or "research-subagent")[:40]
            goal = str(t_spec.get("goal") or "").strip()
            # 安全铁律：子代理始终强制只读衰减，禁止通过 read_only=false 绕过主循环 HITL 写审批
            read_only = True
            req_plugs = t_spec.get("allowed_plugins")
            eff_plugs = (
                sorted(parent_enabled.intersection(set(req_plugs)))
                if isinstance(req_plugs, list) and req_plugs
                else sorted(parent_enabled)
            )
            child_principal = attenuate_principal_for_subagent(
                parent_principal, read_only=read_only
            )
            if emit_event:
                emit_event(
                    {
                        "event": "subagent_update",
                        "subagent": role_label,
                        "plugin": ",".join(eff_plugs) or "builtin",
                        "status": "running",
                        "summary": f"隔离上下文子代理启动（只读={read_only}）：{goal[:80]}",
                    }
                )
            try:
                try:
                    res = sub_runner(
                        role=role_label,
                        goal=goal,
                        principal=child_principal,
                        enabled_plugins=eff_plugs,
                        child_cancel_token=child_tok,
                    )
                except TypeError:
                    res = sub_runner(
                        role=role_label,
                        goal=goal,
                        principal=child_principal,
                        enabled_plugins=eff_plugs,
                    )
            except Exception as exc:  # noqa: BLE001
                res = {
                    "role": role_label,
                    "error": str(exc),
                    "summary": f"子代理执行异常：{exc}",
                    "latency_ms": 0.0,
                    "tainted": False,
                }
                if emit_event:
                    emit_event(
                        {
                            "event": "subagent_update",
                            "subagent": role_label,
                            "plugin": ",".join(eff_plugs) or "builtin",
                            "status": "error",
                            "summary": str(exc)[:160],
                        }
                    )
                return res
            if emit_event:
                emit_event(
                    {
                        "event": "subagent_update",
                        "subagent": role_label,
                        "plugin": ",".join(eff_plugs) or "builtin",
                        "status": "done",
                        "latency_ms": res.get("latency_ms", 0.0),
                        "summary": str(res.get("summary") or "")[:160],
                    }
                )
            return res

        pool = ThreadPoolExecutor(max_workers=min(3, len(tasks)))
        results: list[dict[str, Any]] = []
        child_tokens = [CancellationToken(run_id=f"sub_{i}") for i in range(len(tasks))]
        try:
            futs = [
                (t_spec, tok, pool.submit(_exec_one, t_spec, tok))
                for t_spec, tok in zip(tasks, child_tokens, strict=True)
            ]
            deadline = time.monotonic() + 25.0
            for t_spec, tok, fut in futs:
                remaining = max(0.05, deadline - time.monotonic())
                role_label = str(t_spec.get("role") or "research-subagent")[:40]
                try:
                    results.append(fut.result(timeout=remaining))
                except TimeoutError:
                    tok.cancel()
                    results.append(
                        {
                            "role": role_label,
                            "error": "timeout",
                            "summary": "子代理执行超过 25s 超时已终止",
                            "latency_ms": 25000.0,
                            "tainted": False,
                        }
                    )
                except Exception as exc:  # noqa: BLE001
                    tok.cancel()
                    results.append(
                        {
                            "role": role_label,
                            "error": str(exc),
                            "summary": f"子代理执行异常：{exc}",
                            "latency_ms": 0.0,
                            "tainted": False,
                        }
                    )
        finally:
            for tok in child_tokens:
                tok.cancel()
            pool.shutdown(wait=False, cancel_futures=True)
        any_tainted = any(isinstance(r, dict) and bool(r.get("tainted")) for r in results)
        return {"ok": True, "tainted": any_tainted, "subagent_results": results}

    tool_hub.register(
        ToolDescriptor(
            full_name="builtin__spawn_subagent",
            plugin="builtin",
            short_name="spawn_subagent",
            description="在独立隔离上下文中并发派生 1~3 个子代理协同调研/分析（强制继承父级身份且权限只降不升），汇总浓缩结论而不污染主对话窗口。",
            input_schema={
                "type": "object",
                "properties": {
                    "tasks": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "role": {"type": "string", "description": "子代理角色名"},
                                "goal": {"type": "string", "description": "清晰独立的子任务目标"},
                                "allowed_plugins": {"type": "array", "items": {"type": "string"}},
                                "read_only": {"type": "boolean", "default": True},
                            },
                            "required": ["role", "goal"],
                        },
                    }
                },
                "required": ["tasks"],
            },
            risk_level="read",
            source_kind="builtin",
        ),
        _handle_spawn_subagent,
    )

    # 5) 结构化任务规划清单（通用任务进度可视化，严格校验类型、长度与敏感信息脱敏）
    _VALID_PLAN_STATUSES = {"pending", "in_progress", "done", "completed", "skipped", "failed"}

    def _handle_update_plan(args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
        raw_steps = args.get("steps")
        steps: list[dict[str, str]] = []
        if isinstance(raw_steps, list):
            for item in raw_steps[:12]:
                if not isinstance(item, dict):
                    continue
                raw_title = str(item.get("title") or "").strip()[:240]
                if not raw_title:
                    continue
                safe_title, _ = redact_sensitive_info(raw_title)
                raw_status = str(item.get("status") or "pending").strip().lower()
                norm_status = raw_status if raw_status in _VALID_PLAN_STATUSES else "pending"
                steps.append({"title": safe_title, "status": norm_status})
        emit_event = ctx.get("emit_event")
        if emit_event and steps:
            emit_event({"event": "plan_update", "steps": steps})
        ctx["latest_plan"] = steps
        return {"ok": True, "steps_count": len(steps)}

    tool_hub.register(
        ToolDescriptor(
            full_name="builtin__update_plan",
            plugin="builtin",
            short_name="update_plan",
            description="更新当前复杂任务的执行步骤清单并实时推送到前端展示进度。",
            input_schema={
                "type": "object",
                "properties": {
                    "steps": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "title": {"type": "string"},
                                "status": {
                                    "type": "string",
                                    "enum": ["pending", "in_progress", "done", "skipped"],
                                },
                            },
                            "required": ["title", "status"],
                        },
                    }
                },
                "required": ["steps"],
            },
            risk_level="read",
            source_kind="builtin",
        ),
        _handle_update_plan,
    )
