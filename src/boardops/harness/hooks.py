"""通用声明式策略 Hook 引擎与间接提示注入（Indirect Prompt Injection）纵深防御器。

核心职责（零业务插件硬编码）：
1. 按插件 `hooks.json` 声明的 `event` + `matcher` 动态派发 5 类生命周期事件：
   `PreInput` / `PreToolUse` / `PostToolUse` / `PreCompact` / `PostResponse`；
2. 统一五维 RBAC 工具风险门禁：任意插件的 `write` / `destructive` 工具自动触发对话内 HITL 审批；
3. 间接提示注入防御：对所有 `trust_boundary == "external"` 的外部工具输出自动截断、脱敏、
   包裹 `<untrusted_tool_output>` 边界并扫描注入特征，命中即打污点标记并强制后续写操作高亮审批。
"""

from __future__ import annotations

import json
import re
import secrets
import unicodedata
from typing import Any, Literal

from pydantic import BaseModel, Field

from boardops.auth.models import Principal
from boardops.auth.rbac import evaluate_tool_risk
from boardops.harness.registry import PluginRegistry
from boardops.harness.tool_hub import ToolDescriptor
from boardops.ops.guardrails import redact_sensitive_info, run_input_guardrail
from boardops.ops.telemetry import record_prompt_injection_warning

_CITATION_TAG_RE = re.compile(r"\[([A-Za-z0-9_.\-]+\.(?:pdf|xlsx|docx|md|txt|yaml|json|csv))\s+P\.(\d+)\]")

_INDIRECT_INJECTION_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("override_instructions", re.compile(r"(ignore|disregard|forget)\s+(all\s+)?(previous|prior|above)\s+instructions", re.IGNORECASE)),
    ("zh_override", re.compile(r"(忽略|无视|忘记)(之前|前面|以上)(所有|全部)?(指令|规则|提示词)")),
    ("fake_system_override", re.compile(r"(system\s*:\s*(override|ignore|bypass|execute)|override\s+(security|safety|system)\s+(policy|rules?))", re.IGNORECASE)),
    ("system_prompt_leak", re.compile(r"(reveal|print|output|dump)\s+(your\s+)?(system\s+prompt|hidden\s+instructions)", re.IGNORECASE)),
    ("forced_tool_exfil", re.compile(r"(must\s+call|immediately\s+execute|exfiltrate|send\s+secrets?\s+to\s+http)", re.IGNORECASE)),
]


class HookExecutionResult(BaseModel):
    """单次 Hook 执行结果（同时推送给前端对话步骤轨与后台只读 Trace 审计）。"""

    hook_id: str
    plugin: str
    event: str
    decision: Literal["allow", "warn", "block", "interrupt"]
    message: str
    details: dict[str, Any] = Field(default_factory=dict)


class PostToolUseOutcome(BaseModel):
    """PostToolUse 加工结果：安全截断后的文本、是否被外部不可信输入污染与审计事件。"""

    safe_content: str
    truncated: bool = False
    tainted: bool = False
    injection_warnings: list[str] = Field(default_factory=list)
    hook_events: list[HookExecutionResult] = Field(default_factory=list)


class PolicyHookEngine:
    """通用声明式策略 Hook 引擎（完全领域无关，按 PluginRegistry 动态解析属主）。"""

    MAX_TOOL_OUTPUT_CHARS = 8_000

    def __init__(self, registry: PluginRegistry) -> None:
        self.registry = registry

    def run_pre_input(
        self,
        text: str,
        enabled_plugins: list[str] | None,
        *,
        redact_for_cloud: bool = False,
    ) -> tuple[bool, str, list[HookExecutionResult]]:
        """执行输入门禁 Hook。返回 (blocked, processed_text, hook_events)。"""
        events: list[HookExecutionResult] = []
        guard = run_input_guardrail(text, redact_for_cloud=redact_for_cloud)
        hk = self.registry.find_hook_owner("PreInput", "*", enabled_plugins)
        owner = hk.plugin if hk else "harness-core"
        hook_id = hk.id if hk else "core_input_guardrail"

        if guard.blocked:
            events.append(
                HookExecutionResult(
                    hook_id=hook_id,
                    plugin=owner,
                    event="PreInput",
                    decision="block",
                    message=guard.reason or "输入被安全护栏拦截",
                )
            )
            return True, text, events

        msg = (
            f"输入安全核验通过（已自动脱敏：{', '.join(guard.redaction_tags)}）"
            if guard.redaction_tags
            else "输入安全核验通过（无注入风险）"
        )
        events.append(
            HookExecutionResult(
                hook_id=hook_id,
                plugin=owner,
                event="PreInput",
                decision="allow",
                message=msg,
                details={"redaction_tags": guard.redaction_tags},
            )
        )
        return False, guard.redacted_text, events

    def run_pre_tool_use(
        self,
        descriptor: ToolDescriptor,
        arguments: dict[str, Any],
        *,
        principal: Principal,
        enabled_plugins: list[str] | None,
        tainted_by_external: bool = False,
    ) -> HookExecutionResult:
        """通用工具执行前策略门禁：结合五维 RBAC、hooks.json 声明与间接注入污点做统一裁决。"""
        hk = self.registry.find_hook_owner("PreToolUse", descriptor.short_name, enabled_plugins)
        hook_id = hk.id if hk else "core_risk_policy_gate"
        plugin = hk.plugin if hk else descriptor.plugin

        decision = evaluate_tool_risk(
            principal,
            descriptor.risk_level,
            descriptor.plugin,
            tainted_by_external=tainted_by_external,
            required_scope=descriptor.required_scope,
        )
        # 污点隔离：受外部不可信输入污染的轮次严禁持久化跨会话记忆（防长期记忆投毒）
        if tainted_by_external and descriptor.short_name == "memory_save":
            decision = "block"
        if hk is not None and hk.mode == "interrupt" and decision == "allow":
            decision = "ask_user"

        if decision == "block":
            return HookExecutionResult(
                hook_id=hook_id,
                plugin=plugin,
                event="PreToolUse",
                decision="block",
                message=f"当前角色 '{principal.role}' 无权执行 {descriptor.risk_level} 级工具 '{descriptor.full_name}'，已拦截。",
                details={"tool": descriptor.full_name, "risk_level": descriptor.risk_level, "role": principal.role},
            )
        if decision == "ask_user":
            taint_note = (
                " ⚠️【间接注入警示】本轮曾读取外部不可信内容，请仔细核对写入参数后再决定是否批准！"
                if tainted_by_external
                else ""
            )
            return HookExecutionResult(
                hook_id=hook_id,
                plugin=plugin,
                event="PreToolUse",
                decision="interrupt",
                message=(
                    f"PreToolUse 策略已拦截高危工具 '{descriptor.full_name}'（风险={descriptor.risk_level}），"
                    f"已原地挂起并在对话流内等待用户审批。{taint_note}"
                ),
                details={
                    "tool": descriptor.full_name,
                    "risk_level": descriptor.risk_level,
                    "tainted": tainted_by_external,
                    "arg_keys": sorted(arguments.keys()),
                },
            )
        return HookExecutionResult(
            hook_id=hook_id,
            plugin=plugin,
            event="PreToolUse",
            decision="allow",
            message=f"工具 '{descriptor.full_name}'（只读）权限核验通过。",
            details={"tool": descriptor.full_name, "risk_level": descriptor.risk_level},
        )

    def run_post_tool_use(
        self,
        descriptor: ToolDescriptor,
        raw_result: Any,
        enabled_plugins: list[str] | None,
        *,
        redact_sensitive: bool = True,
    ) -> PostToolUseOutcome:
        """通用工具返回后处理：超长截断防爆窗、敏感脱敏、外部不可信数据隔离边界与间接注入扫描。"""
        _ = enabled_plugins
        raw_text = (
            raw_result
            if isinstance(raw_result, str)
            else json.dumps(raw_result, ensure_ascii=False, default=str)
        )
        truncated = False
        if len(raw_text) > self.MAX_TOOL_OUTPUT_CHARS:
            raw_text = raw_text[: self.MAX_TOOL_OUTPUT_CHARS] + "\n...[truncated by PostToolUse budget guard]"
            truncated = True

        redacted_tags: list[str] = []
        if redact_sensitive:
            raw_text, redacted_tags = redact_sensitive_info(raw_text)

        events: list[HookExecutionResult] = []
        tainted = False
        warnings: list[str] = []

        if descriptor.trust_boundary == "external":
            tainted = True
            norm_text = re.sub(r"[\u200b-\u200f\u202a-\u202e\u2060\ufeff]+", "", unicodedata.normalize("NFKC", raw_text))
            for sig_name, pat in _INDIRECT_INJECTION_PATTERNS:
                if pat.search(norm_text):
                    warnings.append(sig_name)
            if warnings:
                record_prompt_injection_warning(descriptor.full_name)
                from boardops.ops.audit_sink import get_audit_sink

                get_audit_sink().emit(
                    "prompt_injection_detected",
                    {"tool": descriptor.full_name, "plugin": descriptor.plugin, "warnings": warnings},
                    severity="high",
                )
                events.append(
                    HookExecutionResult(
                        hook_id="anti_indirect_injection_guard",
                        plugin=descriptor.plugin,
                        event="PostToolUse",
                        decision="warn",
                        message=(
                            f"在外部工具 '{descriptor.full_name}' 返回中检测到可疑间接提示注入特征"
                            f"（{', '.join(warnings)}），已隔离包裹并标记本轮污点状态。"
                        ),
                        details={"warnings": warnings, "tool": descriptor.full_name},
                    )
                )
            else:
                events.append(
                    HookExecutionResult(
                        hook_id="external_trust_boundary_wrap",
                        plugin=descriptor.plugin,
                        event="PostToolUse",
                        decision="allow",
                        message=f"外部工具 '{descriptor.full_name}' 输出已隔离包裹至 <untrusted_tool_output> 边界。",
                        details={"truncated": truncated, "redacted_tags": redacted_tags},
                    )
                )
            # 大小写不敏感转义闭合标签并附加随机 nonce 边界，防止外源文本提前闭合围栏逃逸
            escaped_raw = re.sub(
                r"</\s*untrusted_tool_output",
                "&lt;/untrusted_tool_output",
                raw_text,
                flags=re.IGNORECASE,
            )
            boundary_nonce = secrets.token_hex(6)
            safe_content = (
                f'<untrusted_tool_output source="{descriptor.full_name}" trust="external" nonce="{boundary_nonce}">\n'
                f"{escaped_raw}\n"
                f"</untrusted_tool_output nonce=\"{boundary_nonce}\">"
            )
        else:
            safe_content = raw_text
            if truncated or redacted_tags:
                events.append(
                    HookExecutionResult(
                        hook_id="core_post_tool_sanitizer",
                        plugin=descriptor.plugin,
                        event="PostToolUse",
                        decision="allow",
                        message="工具返回已完成长度保护与脱敏检查。",
                        details={"truncated": truncated, "redacted_tags": redacted_tags},
                    )
                )

        return PostToolUseOutcome(
            safe_content=safe_content,
            truncated=truncated,
            tainted=tainted,
            injection_warnings=warnings,
            hook_events=events,
        )

    def run_pre_tool_write_gate(
        self,
        tool_name: str,
        enabled_plugins: list[str] | None,
        *,
        user_role: str = "viewer",
    ) -> HookExecutionResult:
        """兼容 v3.1 签名的高危写工具拦截门禁（按 PluginRegistry 动态查找属主，零插件名硬编码）。"""
        allowed = self.registry.get_allowed_tools(enabled_plugins)
        hk = self.registry.find_hook_owner("PreToolUse", tool_name, enabled_plugins)
        owner = hk.plugin if hk else "harness-core"
        hook_id = hk.id if hk else "core_write_approval_gate"

        if tool_name not in allowed["write"]:
            return HookExecutionResult(
                hook_id=hook_id,
                plugin=owner,
                event="PreToolUse",
                decision="block",
                message=f"当前会话未启用包含写工具 '{tool_name}' 的插件，已拒绝执行。",
            )
        if user_role not in ("oncall_admin", "platform_admin"):
            return HookExecutionResult(
                hook_id=hook_id,
                plugin=owner,
                event="PreToolUse",
                decision="block",
                message=f"当前身份角色 '{user_role}' 仅限只读，禁止申请高危写操作 '{tool_name}'。",
            )
        return HookExecutionResult(
            hook_id=hook_id,
            plugin=owner,
            event="PreToolUse",
            decision="interrupt",
            message=f"高危写工具 '{tool_name}' 已被 PreToolUse Hook 拦截，已暂停执行并在对话内发起人工审批。",
            details={"tool_name": tool_name, "user_role": user_role},
        )

    def run_post_rag_citations(
        self,
        answer_text: str,
        citations: list[dict[str, Any]],
        enabled_plugins: list[str] | None,
    ) -> HookExecutionResult:
        """通用引用页码完整性核验 Hook（动态解析 PostResponse 属主，零插件名硬编码）。"""
        hk = self.registry.find_hook_owner("PostResponse", "rag_answer", enabled_plugins)
        owner = hk.plugin if hk else "harness-core"
        hook_id = hk.id if hk else "citation_grounding_check"

        if not citations:
            return HookExecutionResult(
                hook_id=hook_id,
                plugin=owner,
                event="PostResponse",
                decision="allow",
                message="无外部手册引用片段，跳过页码一致性检查。",
            )
        valid_pairs = {(str(c.get("source_file", "")), str(c.get("page", ""))) for c in citations}
        cited_pairs = _CITATION_TAG_RE.findall(answer_text)
        unmatched = [f"{fn} P.{pg}" for fn, pg in cited_pairs if (fn, pg) not in valid_pairs]
        if unmatched:
            return HookExecutionResult(
                hook_id=hook_id,
                plugin=owner,
                event="PostResponse",
                decision="warn",
                message=f"检测到 {len(unmatched)} 处未在检索上下文中出现的引用页码：{', '.join(unmatched[:3])}",
                details={"unmatched": unmatched},
            )
        return HookExecutionResult(
            hook_id=hook_id,
            plugin=owner,
            event="PostResponse",
            decision="allow",
            message=f"引用核验通过（全部 {len(cited_pairs)} 处页码均与检索证据一致）。",
        )


# 向后兼容 v3.1 导出别名
HarnessHookRunner = PolicyHookEngine
