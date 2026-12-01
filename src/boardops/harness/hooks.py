"""BoardOps Harness 确定性 Hook 执行引擎（软引导之外的硬拦网）。

将原本分散在代码里的三类确定性防线统一抽象为插件声明式 Hook：
1. PreInput Hook (`rag_input_guardrail`)：Prompt 注入拦截 + 外发云端前敏感 IP/MAC/SN/密钥脱敏；
2. PreToolUse Hook (`hitl_write_approval_gate`)：拦截所有 sim_* 高危写工具并强制要求对话内人工审批；
3. PostResponse Hook (`rag_citation_grounding_check`)：校验 RAG 回答中的页码引用是否存在越权编造。
"""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, Field

from boardops.harness.registry import PluginRegistry
from boardops.ops.guardrails import run_input_guardrail

PDF_CITATION_RE = re.compile(r"\[([^\[\]]+?\.pdf)\s+P\.(\d+)\]")


class HookExecutionResult(BaseModel):
    """单次 Hook 执行结果（供 SSE 事件流与右侧 Harness 检视器展示）。"""

    hook_id: str
    plugin: str
    event: str
    decision: str  # "allow" | "block" | "interrupt" | "warn"
    message: str
    details: dict[str, Any] = Field(default_factory=dict)


class HarnessHookRunner:
    """根据当前会话已启用插件，确定性执行声明的 PreInput / PreToolUse / PostResponse Hooks。"""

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
        active_names = {p.name for p in self.registry.resolve_enabled(enabled_plugins)}
        owner = "boardops-rag" if "boardops-rag" in active_names else "harness-core"

        if guard.blocked:
            events.append(
                HookExecutionResult(
                    hook_id="rag_input_guardrail",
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
                hook_id="rag_input_guardrail",
                plugin=owner,
                event="PreInput",
                decision="allow",
                message=msg,
                details={"redaction_tags": guard.redaction_tags},
            )
        )
        return False, guard.redacted_text, events

    def run_pre_tool_write_gate(
        self,
        tool_name: str,
        enabled_plugins: list[str] | None,
        *,
        user_role: str = "viewer",
    ) -> HookExecutionResult:
        """高危硬件写操作强制拦截 Hook：未开诊断插件直接阻断；开启时强制 interrupt() 弹对话审批卡。"""
        allowed = self.registry.get_allowed_tools(enabled_plugins)
        if tool_name not in allowed["write"]:
            return HookExecutionResult(
                hook_id="hitl_write_approval_gate",
                plugin="boardops-diagnostics",
                event="PreToolUse",
                decision="block",
                message=f"当前会话未启用包含写工具 '{tool_name}' 的插件，已拒绝执行。",
            )
        if user_role != "oncall_admin":
            return HookExecutionResult(
                hook_id="hitl_write_approval_gate",
                plugin="boardops-diagnostics",
                event="PreToolUse",
                decision="block",
                message=(
                    f"当前身份角色为 '{user_role}'（只读），无法发起高危硬件写审批。"
                    "请在顶栏切换至 'oncall_admin' 身份后再执行修复。"
                ),
            )
        return HookExecutionResult(
            hook_id="hitl_write_approval_gate",
            plugin="boardops-diagnostics",
            event="PreToolUse",
            decision="interrupt",
            message=f"已拦截高危写工具 '{tool_name}'，挂起等待使用者在对话内确认审批。",
        )

    def run_post_rag_citations(
        self,
        answer_text: str,
        retrieved_hits: list[dict[str, Any]],
        enabled_plugins: list[str] | None,
    ) -> HookExecutionResult:
        """核验 RAG 输出中的 [*.pdf P.N] 引用是否全部来自本轮真实召回，防范参数记忆幻觉。"""
        del enabled_plugins
        allowed_pairs = {
            (str(h.get("source_file", "")), int(h.get("page", 0))) for h in retrieved_hits
        }
        invalid: list[str] = []
        for fname, page_s in PDF_CITATION_RE.findall(answer_text):
            pair = (fname.strip(), int(page_s))
            if pair not in allowed_pairs:
                invalid.append(f"[{pair[0]} P.{pair[1]}]")

        if invalid:
            return HookExecutionResult(
                hook_id="rag_citation_grounding_check",
                plugin="boardops-rag",
                event="PostResponse",
                decision="warn",
                message=f"检测到未命中本轮检索的越权页码引用: {', '.join(sorted(set(invalid)))}",
                details={"invalid_citations": sorted(set(invalid))},
            )
        return HookExecutionResult(
            hook_id="rag_citation_grounding_check",
            plugin="boardops-rag",
            event="PostResponse",
            decision="allow",
            message="全部手册引用均通过本轮检索溯源核验",
        )
