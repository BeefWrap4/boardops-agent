"""两阶段自动上下文压缩与溢出自愈引擎（ToolResultPruner → Summarizer + 工具配对不变式）。

参考 DeepSeek Harness `dsh-compaction` / `dsh-compaction-tool-result-pruner` 设计：
1. 阶段一（零 LLM 成本）：`ToolResultPruner` 对早期超大 `role="tool"` 消息执行确定性头尾剪枝，保留 `SpillLocator`；
2. 阶段二（压力/溢出摘要）：若剪枝后仍高于水位或触发 `context_overflow`，寻找满足 `tool_call/tool_result` 配对不变式的安全切分点，保留 L0 System 头节点不变，将中间段浓缩为结构化检查点锚点；
3. 溢出自愈判定：`is_context_overflow_error()` 识别主流云端与本地 vLLM/Ollama 的超窗错误，供 Agent 循环在当前步骤原地剪枝重试。
"""

from __future__ import annotations

import copy
import re
from typing import Any, Literal

from pydantic import BaseModel, Field

from boardops.config import get_settings
from boardops.llm.client import is_cloud_provider

_SPILL_LOCATOR_RE = re.compile(r"SpillLocator=([^\s\]]+)")
_OVERFLOW_PATTERNS = (
    re.compile(r"context[_\s-]*length[_\s-]*exceeded", re.IGNORECASE),
    re.compile(r"maximum\s+context\s+length", re.IGNORECASE),
    re.compile(r"context\s+window\s+(?:exceeded|limit|full)", re.IGNORECASE),
    re.compile(r"prompt\s+is\s+too\s+long", re.IGNORECASE),
    re.compile(r"too\s+many\s+tokens", re.IGNORECASE),
    re.compile(r"exceeds\s+the\s+maximum\s+number\s+of\s+tokens", re.IGNORECASE),
    re.compile(r"token\s+limit\s+exceeded", re.IGNORECASE),
)


class PrunedEntry(BaseModel):
    msg_index: int
    tool_call_id: str = ""
    tool_name: str = ""
    chars_before: int
    chars_after: int


class PruneResult(BaseModel):
    pruned: list[PrunedEntry] = Field(default_factory=list)
    chars_removed: int = 0


class CompactionOutcome(BaseModel):
    triggered: bool = False
    trigger: Literal["pressure", "context_overflow", "manual"] = "pressure"
    stage: Literal["none", "pruned_only", "pruned_and_summarized", "summarized_only"] = "none"
    chars_before: int = 0
    chars_after: int = 0
    pruned_entries: int = 0
    summarized_messages: int = 0
    summary_text: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0


def estimate_messages_chars(messages: list[dict[str, Any]]) -> int:
    """估算当前模型消息栈的总字符体量（含 tool_calls 序列化参数）。"""
    total = 0
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, str):
            total += len(content)
        elif content is not None:
            total += len(str(content))
        tcs = msg.get("tool_calls")
        if isinstance(tcs, list):
            for tc in tcs:
                fn = tc.get("function") if isinstance(tc, dict) else None
                if isinstance(fn, dict):
                    total += len(str(fn.get("name") or "")) + len(str(fn.get("arguments") or ""))
    return total


def is_context_overflow_error(exc: BaseException | str) -> bool:
    """识别模型或推理网关返回的规范上下文溢出异常（用于原地压缩重试）。"""
    text = str(exc or "")
    if not text:
        return False
    return any(pat.search(text) for pat in _OVERFLOW_PATTERNS)


def is_tool_pairing_balanced(messages: list[dict[str, Any]], split_index: int) -> bool:
    """校验在 `split_index` 处切分是否严格保持 `assistant(tool_calls)` 与 `tool(tool_call_id)` 完整配对。"""
    if split_index <= 0 or split_index >= len(messages):
        return False
    if messages[split_index].get("role") == "tool":
        return False

    open_call_ids: set[str] = set()
    for msg in messages[:split_index]:
        role = msg.get("role")
        if role == "assistant" and isinstance(msg.get("tool_calls"), list):
            for tc in msg["tool_calls"]:
                if isinstance(tc, dict) and tc.get("id"):
                    open_call_ids.add(str(tc["id"]))
        elif role == "tool" and msg.get("tool_call_id"):
            open_call_ids.discard(str(msg["tool_call_id"]))
    return len(open_call_ids) == 0


def find_safe_compaction_cut(
    messages: list[dict[str, Any]],
    *,
    keep_tail_messages: int = 4,
    aggressive: bool = False,
) -> int | None:
    """寻找最大的安全压缩切分点（绝不触碰索引 0 的 L0 System 头节点，且严格满足工具配对不变式）。"""
    n = len(messages)
    min_tail = 2 if aggressive else max(2, keep_tail_messages)
    if n <= min_tail + 2:
        return None
    upper = n - min_tail
    for cut in range(upper, 1, -1):
        if is_tool_pairing_balanced(messages, cut):
            return cut
    return None


class ToolResultPruner:
    """确定性工具结果剪枝器（阶段一）：零 LLM 成本收缩早期超大工具返回，保留首尾与 Spill 定位符。"""

    def __init__(
        self,
        *,
        max_tool_chars: int = 900,
        aggressive_max_tool_chars: int = 420,
        protect_tail_messages: int = 2,
    ) -> None:
        self.max_tool_chars = max(240, int(max_tool_chars))
        self.aggressive_max_tool_chars = max(160, int(aggressive_max_tool_chars))
        self.protect_tail_messages = max(0, int(protect_tail_messages))

    def prune_messages(
        self,
        messages: list[dict[str, Any]],
        *,
        aggressive: bool = False,
    ) -> tuple[list[dict[str, Any]], PruneResult]:
        """返回剪枝后的新消息列表及节省统计（绝不修改原列表引用）。"""
        cloned = copy.deepcopy(messages)
        limit = self.aggressive_max_tool_chars if aggressive else self.max_tool_chars
        protected_start = max(1, len(cloned) - (1 if aggressive else self.protect_tail_messages))

        entries: list[PrunedEntry] = []
        removed_total = 0

        for idx in range(1, protected_start):
            msg = cloned[idx]
            if msg.get("role") != "tool":
                continue
            raw = msg.get("content")
            if not isinstance(raw, str) or len(raw) <= limit:
                continue

            spill_match = _SPILL_LOCATOR_RE.search(raw)
            locator_note = f" | SpillLocator={spill_match.group(1)}" if spill_match else ""
            # 保护外源隔离标签语义：若原内容包含不可信围栏，剪枝后仍保持标记提示
            is_untrusted = "<untrusted_tool_output" in raw
            head_len = max(80, int((limit - 110) * 0.5))
            tail_len = max(60, (limit - 110) - head_len)
            omitted = max(0, len(raw) - head_len - tail_len)
            head = raw[:head_len].rstrip()
            tail = raw[-tail_len:].lstrip()
            tag = "untrusted_pruned" if is_untrusted else "pruned"
            pruned_text = f"{head}\n... [ToolResultPruner({tag}): 已折叠 {omitted} 字符{locator_note}] ...\n{tail}"
            saved = max(0, len(raw) - len(pruned_text))
            if saved <= 0:
                continue
            msg["content"] = pruned_text
            removed_total += saved
            entries.append(
                PrunedEntry(
                    msg_index=idx,
                    tool_call_id=str(msg.get("tool_call_id") or ""),
                    tool_name=str(msg.get("name") or ""),
                    chars_before=len(raw),
                    chars_after=len(pruned_text),
                )
            )

        return cloned, PruneResult(pruned=entries, chars_removed=removed_total)


def _fallback_extractive_summary(span: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for m in span[-6:]:
        role = str(m.get("role") or "msg").upper()
        name = f"({m['name']})" if m.get("name") else ""
        snippet = str(m.get("content") or "").strip().replace("\n", " ")[:180]
        if snippet:
            parts.append(f"- [{role}{name}] {snippet}")
    return "\n".join(parts)[:1000] or "前序排障步骤已折叠为摘要检查点。"


def auto_compact_messages(
    messages: list[dict[str, Any]],
    *,
    budget_chars: int,
    trigger: Literal["pressure", "context_overflow"] = "pressure",
    pressure_ratio: float = 0.82,
    llm: Any | None = None,
    provider: Any | None = None,
    model: str | None = None,
    pruner: ToolResultPruner | None = None,
    security_level: int = 0,
) -> tuple[list[dict[str, Any]], CompactionOutcome]:
    """两阶段自动压缩：先确定性剪枝旧工具输出，必要时再做配对安全摘要（绝不改写 index 0 的 L0 前缀）。"""
    chars_before = estimate_messages_chars(messages)
    threshold = int(max(1200, budget_chars) * pressure_ratio)
    if trigger == "pressure" and chars_before < threshold:
        return messages, CompactionOutcome(
            triggered=False,
            trigger=trigger,
            stage="none",
            chars_before=chars_before,
            chars_after=chars_before,
        )

    aggressive = trigger == "context_overflow"
    active_pruner = pruner or ToolResultPruner()
    working, prune_res = active_pruner.prune_messages(messages, aggressive=aggressive)
    chars_after_prune = estimate_messages_chars(working)

    if trigger == "pressure" and chars_after_prune < threshold and prune_res.chars_removed > 0:
        return working, CompactionOutcome(
            triggered=True,
            trigger=trigger,
            stage="pruned_only",
            chars_before=chars_before,
            chars_after=chars_after_prune,
            pruned_entries=len(prune_res.pruned),
        )

    # 阶段二：寻找满足 tool_call/tool_result 配对不变式的安全切分点执行摘要
    cut = find_safe_compaction_cut(working, keep_tail_messages=4, aggressive=aggressive)
    if cut is None:
        if prune_res.chars_removed > 0:
            return working, CompactionOutcome(
                triggered=True,
                trigger=trigger,
                stage="pruned_only",
                chars_before=chars_before,
                chars_after=chars_after_prune,
                pruned_entries=len(prune_res.pruned),
            )
        return messages, CompactionOutcome(
            triggered=False,
            trigger=trigger,
            stage="none",
            chars_before=chars_before,
            chars_after=chars_before,
        )

    span = working[1:cut]
    raw_blob = "\n".join(
        f"[{str(m.get('role') or '').upper()}{' ' + str(m['name']) if m.get('name') else ''}] "
        f"{str(m.get('content') or '')[:360]}"
        for m in span
    )[:4500]
    summary_text = ""
    in_tok = 0
    out_tok = 0
    cached_tok = 0

    if llm is not None and provider is not None and model:
        eff_prov, eff_mod = provider, model
        if security_level >= 2:
            if hasattr(llm, "route_for_security_level"):
                eff_prov, eff_mod, _ = llm.route_for_security_level(
                    provider, model, security_level=security_level
                )
            elif is_cloud_provider(eff_prov):
                cfg = get_settings()
                if not cfg.allow_cloud_fallback_for_confidential:
                    eff_prov = "local"
                    eff_mod = cfg.local_llm_model
        try:
            gen_kwargs: dict[str, Any] = {
                "system_instruction": "你是精准的通信设备排障上下文压缩器，只保留可验证事实与文件路径。",
                "provider": eff_prov,
                "model": eff_mod,
                "temperature": 0.05,
                "max_tokens": 360,
                "disable_thinking": True,
            }
            try:
                resp = llm.generate(
                    (
                        "请将以下历史诊断轮次浓缩为 260 字以内的客观事实锚点"
                        "（保留设备/模块名、告警码、寄存器值、版本号、SpillLocator 路径与已确认根因）：\n\n"
                        f"{raw_blob}"
                    ),
                    security_level=security_level,
                    **gen_kwargs,
                )
            except TypeError:
                resp = llm.generate(
                    (
                        "请将以下历史诊断轮次浓缩为 260 字以内的客观事实锚点"
                        "（保留设备/模块名、告警码、寄存器值、版本号、SpillLocator 路径与已确认根因）：\n\n"
                        f"{raw_blob}"
                    ),
                    **gen_kwargs,
                )
            summary_text = str(resp.text or "").strip()
            in_tok = int(resp.input_tokens or max(64, len(raw_blob) // 3))
            out_tok = int(resp.output_tokens or max(32, len(summary_text) // 3))
            cached_tok = int(resp.cached_tokens or 0)
        except Exception:  # noqa: BLE001
            summary_text = ""

    if not summary_text:
        summary_text = _fallback_extractive_summary(span)

    checkpoint_msg = {
        "role": "user",
        "content": (
            f"[自动上下文压缩检查点 | trigger={trigger} | 折叠 {len(span)} 条历史消息]\n"
            f"{summary_text}"
        ),
    }
    compacted = [working[0], checkpoint_msg, *working[cut:]]
    chars_after = estimate_messages_chars(compacted)
    stage: Literal["pruned_and_summarized", "summarized_only"] = (
        "pruned_and_summarized" if prune_res.chars_removed > 0 else "summarized_only"
    )
    return compacted, CompactionOutcome(
        triggered=True,
        trigger=trigger,
        stage=stage,
        chars_before=chars_before,
        chars_after=chars_after,
        pruned_entries=len(prune_res.pruned),
        summarized_messages=len(span),
        summary_text=summary_text,
        input_tokens=in_tok,
        output_tokens=out_tok,
        cached_tokens=cached_tok,
    )
