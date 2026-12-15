"""统一工具注册与延迟发现总线（ToolHub）：聚合内置原语、领域插件适配器与动态外部 MCP 工具。"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from typing import Any, Literal

from pydantic import BaseModel, Field

from boardops.auth.models import Principal, RiskLevel
from boardops.auth.rbac import can_use_plugin, has_scope
from boardops.harness.mcp_hub import MCPHub, slugify_server_name
from boardops.ops.telemetry import record_tool_execution

logger = logging.getLogger(__name__)

ToolHandler = Callable[[dict[str, Any], dict[str, Any]], Any]
UIProjectorFn = Callable[[dict[str, Any], str | None], dict[str, Any] | None]
RuntimeContextProviderFn = Callable[[], list[str] | None]


class ToolDescriptor(BaseModel):
    """跨内置原语、插件适配器与远程 MCP Server 的统一工具描述契约。"""

    full_name: str
    plugin: str
    short_name: str
    description: str
    input_schema: dict[str, Any] = Field(
        default_factory=lambda: {"type": "object", "properties": {}}
    )
    risk_level: RiskLevel = "read"
    trust_boundary: Literal["internal", "external"] = "internal"
    defer_load: bool = False
    ui_renderer: str | None = None
    source_kind: Literal["builtin", "local_adapter", "mcp_http", "mcp_stdio"] = "local_adapter"
    server_id: str | None = None
    remote_name: str | None = None
    required_scope: str | None = None
    approval_param_defaults: dict[str, Any] = Field(default_factory=dict)
    # 以下宿主调度与安全元数据严禁透出至 to_openai_tool()
    is_concurrency_safe: bool = True
    timeout_sec: float = 30.0
    timeout_config_key: str | None = None
    lab_auto_review_safe: bool = False

    def to_openai_tool(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.full_name,
                "description": self.description,
                "parameters": self.input_schema,
            },
        }


class ToolHub:
    """微内核统一工具总线：负责工具注册、RBAC 可见性过滤、延迟发现与统一调用派发。"""

    DEFER_THRESHOLD = 20

    def __init__(self, mcp_hub: MCPHub | None = None) -> None:
        self.mcp_hub = mcp_hub
        self._descriptors: dict[str, ToolDescriptor] = {}
        self._handlers: dict[str, ToolHandler] = {}
        self._ui_projectors: dict[str, UIProjectorFn] = {}
        self._context_providers: dict[str, RuntimeContextProviderFn] = {}

    def register(self, descriptor: ToolDescriptor, handler: ToolHandler) -> None:
        """注册单个内置原语或插件工具处理器。"""
        self._descriptors[descriptor.full_name] = descriptor
        self._handlers[descriptor.full_name] = handler

    def register_ui_projector(self, renderer_name: str, projector: UIProjectorFn) -> None:
        """供受信任本地插件注册结构化 UI 卡片纯投影器（微内核零领域字段硬编码）。"""
        key = str(renderer_name or "").strip()
        if key:
            self._ui_projectors[key] = projector

    def project_ui_card(
        self,
        descriptor: ToolDescriptor,
        raw_result: Any,
        *,
        spill_locator: str | None = None,
    ) -> dict[str, Any] | None:
        """按工具声明的 ui_renderer 派发至插件投影器；严格限定 source_kind=='local_adapter' 防外部 MCP 伪造。"""
        if (
            descriptor.source_kind != "local_adapter"
            or not isinstance(raw_result, dict)
            or not raw_result.get("ok", True)
        ):
            return None
        renderer = str(descriptor.ui_renderer or "").strip()
        if not renderer:
            return None
        projector = self._ui_projectors.get(renderer)
        if projector is None:
            return None
        return projector(raw_result, spill_locator)

    def register_context_provider(
        self, plugin_name: str, provider_fn: RuntimeContextProviderFn
    ) -> None:
        """供插件注册动态运行态上下文摘要提供者（用于尾部差量快照注入，不改写 L0 前缀）。"""
        key = str(plugin_name or "").strip()
        if key:
            self._context_providers[key] = provider_fn

    def collect_runtime_telemetry(self, active_plugins: list[str]) -> list[str]:
        """按启用插件确定性顺序收集运行态遥测文本行（单插件异常 Fail-Open 跳过）。"""
        lines: list[str] = []
        for pname in sorted({str(p).strip() for p in active_plugins if str(p).strip()}):
            provider = self._context_providers.get(pname)
            if provider is None:
                continue
            try:
                produced = provider()
            except Exception as exc:  # noqa: BLE001
                logger.debug("Runtime context provider for '%s' skipped: %s", pname, exc)
                continue
            if isinstance(produced, list):
                lines.extend(str(item).strip() for item in produced if str(item).strip())
        return lines

    def get(self, full_name: str) -> ToolDescriptor | None:
        return self._descriptors.get(full_name)

    def list_all_descriptors(self) -> list[ToolDescriptor]:
        """返回已注册的全部工具描述符快照（供插件管理详情页展示工具元数据）。"""
        return list(self._descriptors.values())

    def list_visible_tools(
        self,
        *,
        principal: Principal,
        enabled_plugins: set[str],
        plugin_access_modes: dict[str, str],
        store: Any | None = None,
        pinned_plugin: str | None = None,
    ) -> list[ToolDescriptor]:
        """收集当前主体 RBAC 许可且在会话中启用的全部工具（含已持久化的外部 MCP 动态工具）。"""
        visible: list[ToolDescriptor] = []
        for desc in self._descriptors.values():
            if desc.plugin == "builtin":
                if desc.required_scope and not has_scope(principal, desc.required_scope):
                    continue
                if desc.short_name in ("spawn_subagent", "memory_search") and not has_scope(
                    principal, "tools:read"
                ):
                    continue
                if desc.short_name == "memory_save" and not has_scope(principal, "tools:write"):
                    continue
                visible.append(desc)
                continue
            if desc.plugin not in enabled_plugins:
                continue
            access_mode = plugin_access_modes.get(desc.plugin, "read-only")
            if not can_use_plugin(principal, desc.plugin, access_mode):
                continue
            # API Key 作用域校验：声明了 required_scope 或读写工具级 scope 时严格校验
            if desc.required_scope and not has_scope(principal, desc.required_scope):
                continue
            if desc.risk_level == "read" and not has_scope(principal, "tools:read"):
                continue
            if desc.risk_level != "read" and not has_scope(principal, "tools:write"):
                continue
            visible.append(desc)

        # 动态挂载当前租户/用户可见的外部 Runtime MCP 工具
        if self.mcp_hub is not None and store is not None and has_scope(principal, "tools:read"):
            servers = store.list_runtime_mcp_servers(
                tenant_id=principal.tenant_id,
                user_id=principal.user_id,
            )
            slug_counts: dict[str, int] = {}
            for srv in servers:
                if srv.get("enabled"):
                    s = slugify_server_name(srv["name"])
                    slug_counts[s] = slug_counts.get(s, 0) + 1

            for srv in servers:
                if not srv.get("enabled"):
                    continue
                slug = slugify_server_name(srv["name"])
                base_plugin_id = f"mcp-{slug}"
                plugin_id = (
                    f"{base_plugin_id}-{str(srv['server_id'])[-6:]}"
                    if slug_counts.get(slug, 0) > 1
                    else base_plugin_id
                )
                # 严格校验角色是否有权访问外部 MCP（guest / viewer 及降权只读子代理一律阻断，含只读外部 MCP）
                if not can_use_plugin(principal, plugin_id, "read-only"):
                    continue
                # 仅在显式启用插件集合非空且未锁定至单一非 MCP 内置插件时挂载（若 enabled_plugins 为空则严禁暴露任何外部 MCP）
                if not enabled_plugins:
                    continue
                explicit_mcp_selected = any(
                    ep.startswith(("mcp-", "mcp_")) for ep in enabled_plugins
                )
                if explicit_mcp_selected and (
                    plugin_id not in enabled_plugins
                    and base_plugin_id not in enabled_plugins
                    and srv["server_id"] not in enabled_plugins
                ):
                    continue
                # 仅当显式 `/use <plugin>` 锁定至其他非当前 MCP 插件时隐藏外部 MCP（不再按 enabled_plugins 长度误判）
                if pinned_plugin and pinned_plugin not in (
                    plugin_id,
                    base_plugin_id,
                    srv["server_id"],
                ):
                    continue
                raw_tools = self.mcp_hub.list_tools_for_runtime_server(
                    srv["server_id"],
                    tenant_id=principal.tenant_id,
                    user_id=principal.user_id,
                )
                seen_full_names = {d.full_name for d in visible}
                for rt in raw_tools[:64]:
                    if not isinstance(rt, dict):
                        continue
                    raw_short = str(rt.get("name") or "").strip()[:64]
                    short = re.sub(r"[^A-Za-z0-9_-]", "_", raw_short).strip("_")[:64]
                    if not short or not raw_short:
                        continue
                    fname = f"{plugin_id}__{short}"
                    if fname in seen_full_names:
                        suffix = 2
                        while f"{fname}_{suffix}" in seen_full_names:
                            suffix += 1
                        fname = f"{fname}_{suffix}"
                    seen_full_names.add(fname)
                    # 以服务器配置的 default_risk_level 为风险下限：远端 annotations 只能上调风险，绝不允许自我降级绕过 HITL
                    annotations = (
                        rt.get("annotations") if isinstance(rt.get("annotations"), dict) else {}
                    )
                    srv_risk = str(srv.get("default_risk_level") or "write")
                    risk_order: dict[str, int] = {"read": 0, "write": 1, "destructive": 2}
                    base_rank = risk_order.get(srv_risk, 1)
                    if annotations.get("destructiveHint") is True:
                        ann_rank = 2
                    elif annotations.get("readOnlyHint") is True:
                        ann_rank = 0
                    else:
                        ann_rank = 1
                    eff_rank = max(base_rank, ann_rank)
                    risk: RiskLevel = (
                        "destructive" if eff_rank >= 2 else ("write" if eff_rank == 1 else "read")
                    )
                    # guest/viewer 或无 tools:write 作用域的 Key 仅允许只读外部工具
                    if risk != "read" and (
                        not can_use_plugin(principal, plugin_id, "read-write-guarded")
                        or not has_scope(principal, "tools:write")
                    ):
                        continue
                    raw_in_schema = rt.get("inputSchema")
                    raw_schema = (
                        dict(raw_in_schema)
                        if isinstance(raw_in_schema, dict)
                        else {"type": "object", "properties": {}}
                    )
                    if len(str(raw_schema)) > 16_384:
                        raw_schema = {"type": "object", "properties": {}}
                    raw_desc = str(rt.get("description") or short)[:1024]
                    visible.append(
                        ToolDescriptor(
                            full_name=fname,
                            plugin=plugin_id,
                            short_name=short,
                            remote_name=raw_short,
                            description=f"[External MCP: {str(srv['name'])[:64]}] {raw_desc}",
                            input_schema=raw_schema,
                            risk_level=risk,
                            trust_boundary="external",
                            defer_load=len(raw_tools) > 8,
                            source_kind="mcp_http",
                            server_id=srv["server_id"],
                        )
                    )

        visible.sort(key=lambda d: d.full_name)
        return visible

    def select_prompt_tools(
        self,
        visible_tools: list[ToolDescriptor],
        *,
        activated_deferred: set[str] | None = None,
    ) -> tuple[list[ToolDescriptor], list[ToolDescriptor]]:
        """按延迟加载策略拆分为 (立即暴露给 LLM 的工具, 被隐藏待 search_tools 激活的工具)。"""
        activated = activated_deferred or set()
        force_defer = len(visible_tools) > self.DEFER_THRESHOLD
        immediate: list[ToolDescriptor] = []
        deferred: list[ToolDescriptor] = []
        for desc in visible_tools:
            if desc.plugin == "builtin" or desc.full_name in activated:
                immediate.append(desc)
            elif desc.defer_load or (force_defer and len(immediate) >= self.DEFER_THRESHOLD):
                deferred.append(desc)
            else:
                immediate.append(desc)
        return immediate, deferred

    def resolve_descriptor(
        self,
        full_name: str,
        visible_tools: list[ToolDescriptor],
    ) -> ToolDescriptor | None:
        """严格仅在当前会话已授权的 visible_tools 中解析工具：优先精确匹配 full_name，再无歧义回退 short_name。"""
        for d in visible_tools:
            if d.full_name == full_name:
                return d
        short_matches = [d for d in visible_tools if d.short_name == full_name]
        if len(short_matches) == 1:
            return short_matches[0]
        if len(short_matches) > 1:
            # 同名冲突时优先内置/本地适配器，避免外部 MCP 短名遮蔽内置工具
            local_matches = [d for d in short_matches if d.trust_boundary == "internal"]
            if len(local_matches) == 1:
                return local_matches[0]
        return None

    @staticmethod
    def _validate_arguments(schema: dict[str, Any], arguments: Any) -> str | None:
        """执行工具前严格按 input_schema 校验入参类型、必填字段与非法解析占位符。"""
        if not isinstance(arguments, dict):
            return "工具参数必须为 JSON 对象"
        if "__parse_error__" in arguments or (
            "raw_arguments" in arguments and "raw_arguments" not in (schema.get("properties") or {})
        ):
            return f"工具参数 JSON 解析失败：{arguments.get('__parse_error__') or arguments.get('raw_arguments')}"
        required = schema.get("required") or []
        props = schema.get("properties")
        for req_key in required:
            if req_key not in arguments or arguments[req_key] is None:
                return f"缺少必填参数：{req_key}"
            req_spec = props.get(req_key) if isinstance(props, dict) else None
            if (
                isinstance(arguments[req_key], str)
                and isinstance(req_spec, dict)
                and int(req_spec.get("minLength", 0)) >= 1
                and not arguments[req_key].strip()
            ):
                return f"参数 '{req_key}' 不能为空字符串"
        if isinstance(props, dict) and props:
            allow_extra = schema.get("additionalProperties", False)
            if allow_extra is False:
                unknown = [k for k in arguments if k not in props]
                if unknown:
                    return f"包含未声明的非法参数：{unknown}"
            type_map: dict[str, tuple[type, ...]] = {
                "string": (str,),
                "integer": (int,),
                "number": (int, float),
                "boolean": (bool,),
                "array": (list,),
                "object": (dict,),
            }
            for k, val in arguments.items():
                if k not in props or val is None:
                    continue
                pspec = props[k]
                if not isinstance(pspec, dict):
                    continue
                expected_t = pspec.get("type")
                if expected_t in type_map:
                    if expected_t in ("integer", "number") and isinstance(val, bool):
                        return f"参数 '{k}' 类型错误：期望 {expected_t}，实际为 bool"
                    if not isinstance(val, type_map[expected_t]):
                        return (
                            f"参数 '{k}' 类型错误：期望 {expected_t}，实际为 {type(val).__name__}"
                        )
                enum_vals = pspec.get("enum")
                if isinstance(enum_vals, list) and val not in enum_vals:
                    return f"参数 '{k}' 取值非法：{val!r}，允许范围 {enum_vals}"
        return None

    def invoke(
        self,
        descriptor: ToolDescriptor,
        arguments: dict[str, Any],
        context: dict[str, Any],
    ) -> Any:
        """统一执行入口：先做 Schema 校验，内置/本地适配器走注册处理器，外部 MCP 走 MCPHub 加密凭据透传调用。"""
        validation_err = self._validate_arguments(descriptor.input_schema, arguments)
        if validation_err:
            record_tool_execution(descriptor.plugin, descriptor.short_name, "invalid_args")
            raise ValueError(f"工具参数校验失败 ({descriptor.full_name}): {validation_err}")
        try:
            if descriptor.source_kind == "mcp_http" and descriptor.server_id:
                if self.mcp_hub is None:
                    raise RuntimeError("MCPHub not configured")
                principal: Principal = context["principal"]
                res = self.mcp_hub.invoke_runtime_server_tool(
                    descriptor.server_id,
                    descriptor.remote_name or descriptor.short_name,
                    arguments,
                    tenant_id=principal.tenant_id,
                    user_id=principal.user_id,
                )
                record_tool_execution(descriptor.plugin, descriptor.short_name, "ok")
                return res

            handler = self._handlers.get(descriptor.full_name)
            if handler is None:
                record_tool_execution(descriptor.plugin, descriptor.short_name, "not_found")
                raise ValueError(f"Tool handler not registered: {descriptor.full_name}")
            res = handler(arguments, context)
            record_tool_execution(descriptor.plugin, descriptor.short_name, "ok")
            return res
        except Exception:
            record_tool_execution(descriptor.plugin, descriptor.short_name, "error")
            raise
