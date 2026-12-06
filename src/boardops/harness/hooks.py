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
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from boardops.auth.models import Principal
from boardops.auth.rbac import evaluate_tool_risk
from boardops.harness.registry import PluginRegistry
from boardops.harness.spill import SpillRef, SpillStore, best_effort_spill_text
from boardops.harness.tool_hub import ToolDescriptor
from boardops.ops.guardrails import redact_sensitive_info, run_input_guardrail
from boardops.ops.telemetry import record_prompt_injection_warning

PermissionPreset = Literal["readonly_patrol", "guarded_standard", "lab_auto_review"]
MonotonicGuardFn = Callable[[ToolDescriptor, dict[str, Any], Principal, bool], str | None]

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
    """PostToolUse 加工结果：安全头尾预览/落盘定位、是否被外部不可信输入污染与审计事件。"""

    safe_content: str
    truncated: bool = False
    tainted: bool = False
    spill_ref: SpillRef | None = None
    injection_warnings: list[str] = Field(default_factory=list)
    hook_events: list[HookExecutionResult] = Field(default_factory=list)


def _guard_forbid_active_bank_write(
    descriptor: ToolDescriptor,
    arguments: dict[str, Any],
    principal: Principal,
    tainted_by_external: bool,
) -> str | None:
    """单调不可绕过守卫 1：严禁对运行主区（Active Bank）直接刷写固件。"""
    _ = (principal, tainted_by_external)
    if descriptor.short_name != "oam_upgrade_standby_and_switch":
        return None
    target_bank = str(arguments.get("target_bank") or "standby").strip().lower()
    if target_bank != "standby":
        return (
            f"单调安全守卫拦截：严禁直接覆盖运行主区（target_bank='{target_bank}'），"
            "只允许先写入备区（standby）完成校验后再受控倒换。"
        )
    return None


def _guard_forbid_unverified_prod_firmware(
    descriptor: ToolDescriptor,
    arguments: dict[str, Any],
    principal: Principal,
    tainted_by_external: bool,
) -> str | None:
    """单调不可绕过守卫 2：严禁将开发者未签名自打包版本刷入生产网元。"""
    _ = (principal, tainted_by_external)
    if descriptor.short_name != "oam_upgrade_standby_and_switch":
        return None
    src_type = str(arguments.get("source_type") or "artifact_portal").strip().lower()
    target_env = str(arguments.get("target_env") or "lab").strip().lower()
    if src_type == "developer_bundle" and target_env not in ("lab", "staging"):
        return (
            f"单调安全守卫拦截：开发者自打包未签名固件（developer_bundle）仅允许在 lab/staging 台架验证，"
            f"严禁刷入 '{target_env}' 环境。"
        )
    return None


def _guard_forbid_tainted_memory_write(
    descriptor: ToolDescriptor,
    arguments: dict[str, Any],
    principal: Principal,
    tainted_by_external: bool,
) -> str | None:
    """单调不可绕过守卫 3：受外部不可信输出污染的会话严禁写入跨会话长期记忆。"""
    _ = (arguments, principal)
    if tainted_by_external and descriptor.short_name == "memory_save":
        return "单调安全守卫拦截：当前会话处于外部污点态，严禁写入跨会话长期记忆（防止记忆投毒）。"
    return None


class PolicyHookEngine:
    """通用声明式策略 Hook 引擎（含单调拒绝守卫、会话权限预设与 Spill 落盘保护）。"""

    MAX_TOOL_OUTPUT_CHARS = 8_000

    def __init__(self, registry: PluginRegistry, *, spill_store: SpillStore | None = None) -> None:
        self.registry = registry
        self.spill_store = spill_store or SpillStore()
        self._monotonic_guards: list[tuple[str, MonotonicGuardFn]] = [
            ("monotonic_forbid_active_bank_write", _guard_forbid_active_bank_write),
            ("monotonic_forbid_unverified_prod_firmware", _guard_forbid_unverified_prod_firmware),
            ("monotonic_forbid_tainted_memory_write", _guard_forbid_tainted_memory_write),
        ]

    def register_monotonic_guard(self, guard_id: str, guard_fn: MonotonicGuardFn) -> None:
        """注册单调守卫（仅允许返回拒绝理由字符串或 None 弃权，绝不可放行被拦截动作）。"""
        self._monotonic_guards.append((guard_id, guard_fn))

    def run_monotonic_guards(
        self,
        descriptor: ToolDescriptor,
        arguments: dict[str, Any],
        *,
        principal: Principal,
        tainted_by_external: bool = False,
    ) -> HookExecutionResult | None:
        """在所有中间件及人工审批之后执行的单调拒绝守卫链（任意一条拒绝即终裁拦截）。"""
        for guard_id, fn in self._monotonic_guards:
            try:
                reason = fn(descriptor, arguments, principal, tainted_by_external)
            except Exception as exc:  # noqa: BLE001
                reason = f"单调守卫 '{guard_id}' 内部异常（fail-closed）：{exc}"
            if reason:
                return HookExecutionResult(
                    hook_id=guard_id,
                    plugin=descriptor.plugin,
                    event="MonotonicGuard",
                    decision="block",
                    message=reason,
                    details={
                        "tool": descriptor.full_name,
                        "guard_id": guard_id,
                        "risk_level": descriptor.risk_level,
                    },
                )
        return None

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
        permission_preset: PermissionPreset = "guarded_standard",
        auto_review_fn: Callable[[ToolDescriptor, dict[str, Any], bool], tuple[str, str]] | None = None,
    ) -> HookExecutionResult:
        """通用工具执行前策略门禁：单调硬红线 -> 会话权限预设 -> 五维 RBAC -> hooks.json -> 实验室自动审查。"""
        # 1. 单调硬守卫优先与兜底（永不可被任何插件、模式或审批绕过）
        mono_block = self.run_monotonic_guards(
            descriptor,
            arguments,
            principal=principal,
            tainted_by_external=tainted_by_external,
        )
        if mono_block is not None:
            return mono_block

        hk = self.registry.find_hook_owner("PreToolUse", descriptor.short_name, enabled_plugins)
        hook_id = hk.id if hk else "core_risk_policy_gate"
        plugin = hk.plugin if hk else descriptor.plugin

        # 2. 会话级只读巡检模式（对应 DSH approvalPolicy='never'）：所有写/破坏性操作确定性拒绝，不弹审批
        if permission_preset == "readonly_patrol" and descriptor.risk_level in ("write", "destructive"):
            return HookExecutionResult(
                hook_id="permission_preset_readonly_patrol",
                plugin=plugin,
                event="PreToolUse",
                decision="block",
                message=(
                    f"当前会话处于「只读巡检模式（readonly_patrol）」，已确定性拦截写工具 "
                    f"'{descriptor.full_name}'。如需执行受控变更，请先切换为「受控运维模式」。"
                ),
                details={
                    "tool": descriptor.full_name,
                    "risk_level": descriptor.risk_level,
                    "permission_preset": permission_preset,
                },
            )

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

        # 3. 实验室台架自动审查模式（仅对非污点、非破坏性且目标为 lab 的受控写操作生效；高危升级/污点仍强制人工确认或拒绝）
        if decision == "ask_user" and permission_preset == "lab_auto_review" and descriptor.risk_level == "write":
            review_risk = "medium"
            review_reason = "默认升级人工确认"
            if tainted_by_external:
                review_risk, review_reason = "high", "本轮受外部不可信输出污染，禁止自动审查放行"
            elif auto_review_fn is not None:
                try:
                    review_risk, review_reason = auto_review_fn(descriptor, arguments, tainted_by_external)
                except Exception as exc:  # noqa: BLE001
                    review_risk, review_reason = "medium", f"Auto-Review 降级转人工审批：{exc}"
            else:
                # 确定性实验室低危规则：仅允许会话隔离工作区写报告（write_workspace_file）；设备刷机仍须人工确认
                if descriptor.short_name == "write_workspace_file":
                    review_risk, review_reason = "low", "实验室隔离工作区报告写入，无现网设备副作用"
                else:
                    review_risk, review_reason = "medium", "涉及设备控制面状态变更，自动审查要求人工二次确认"

            if review_risk == "low" and not tainted_by_external:
                return HookExecutionResult(
                    hook_id="lab_auto_review_gate",
                    plugin=plugin,
                    event="PreToolUse",
                    decision="allow",
                    message=f"实验室自动审查放行（LOW RISK）：'{descriptor.full_name}' — {review_reason}",
                    details={
                        "tool": descriptor.full_name,
                        "permission_preset": permission_preset,
                        "review_risk": "low",
                        "review_reason": review_reason,
                    },
                )
            if review_risk == "high":
                return HookExecutionResult(
                    hook_id="lab_auto_review_gate",
                    plugin=plugin,
                    event="PreToolUse",
                    decision="block",
                    message=f"实验室自动审查拒绝（HIGH RISK）：'{descriptor.full_name}' — {review_reason}",
                    details={
                        "tool": descriptor.full_name,
                        "permission_preset": permission_preset,
                        "review_risk": "high",
                        "review_reason": review_reason,
                    },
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
                    "permission_preset": permission_preset,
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
        workspace_root: Path | None = None,
        call_id: str = "",
        max_inline_chars: int | None = None,
    ) -> PostToolUseOutcome:
        """通用工具返回后处理：脱敏 -> 超长 Spill 落盘（保留头尾异常）-> 外源不可信围栏与间接注入扫描。"""
        _ = enabled_plugins
        raw_text = (
            raw_result
            if isinstance(raw_result, str)
            else json.dumps(raw_result, ensure_ascii=False, default=str)
        )

        # 先做全量敏感信息脱敏，避免凭据/密钥进入 Spill 落盘文件或模型上下文
        redacted_tags: list[str] = []
        if redact_sensitive:
            raw_text, redacted_tags = redact_sensitive_info(raw_text)

        eff_inline_limit = max(1000, int(max_inline_chars)) if max_inline_chars is not None else self.MAX_TOOL_OUTPUT_CHARS
        truncated = False
        spill_ref: SpillRef | None = None
        if len(raw_text) > eff_inline_limit:
            raw_text, spill_ref = best_effort_spill_text(
                workspace_root,
                tool_name=descriptor.short_name,
                call_id=call_id or "tool",
                content=raw_text,
                max_inline_chars=eff_inline_limit,
                store=self.spill_store,
            )
            truncated = True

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
            if truncated or redacted_tags or spill_ref is not None:
                spill_msg = f"完整输出已落盘至 `{spill_ref.locator}`（保留头尾预览）。" if spill_ref is not None else "已完成长度保护与脱敏检查。"
                events.append(
                    HookExecutionResult(
                        hook_id="core_post_tool_sanitizer",
                        plugin=descriptor.plugin,
                        event="PostToolUse",
                        decision="allow",
                        message=f"工具 '{descriptor.short_name}' {spill_msg}",
                        details={
                            "truncated": truncated,
                            "redacted_tags": redacted_tags,
                            "spill_locator": spill_ref.locator if spill_ref is not None else None,
                        },
                    )
                )

        return PostToolUseOutcome(
            safe_content=safe_content,
            truncated=truncated,
            tainted=tainted,
            spill_ref=spill_ref,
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
