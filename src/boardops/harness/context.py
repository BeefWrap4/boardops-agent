"""对话上下文窗口预算管理、三层 KV Cache 前缀观测与多轮指代防缓存串台判定模块。"""

from __future__ import annotations

import re
from typing import Any

from boardops.ops.trace_store import MemoryTurn

CONTEXT_BUDGET_CHARS = 6400

# 短指代 / 承接上文的追问特征：命中且存在历史轮次时自动旁路单轮 Exact/Semantic 缓存，避免答非所问
_FOLLOWUP_COREF_RE = re.compile(
    r"(?:它|这个|那个|上面|刚才|继续|进一步|那如果|如果读|怎么修|帮我解锁|帮我复位|执行修复|下一步|为什么会这样|展开说说|再详细)",
    re.IGNORECASE,
)


def is_context_dependent_query(message: str, *, history_turns_count: int) -> bool:
    """判断当前用户输入是否依赖上文多轮语境（用于多轮安全缓存旁路与对话路由）。"""
    if history_turns_count <= 0:
        return False
    stripped = message.strip()
    if len(stripped) <= 28 and _FOLLOWUP_COREF_RE.search(stripped):
        return True
    return bool(_FOLLOWUP_COREF_RE.search(stripped) and "0x" not in stripped.lower())


def build_context_telemetry(
    *,
    stable_prefix: str,
    stable_prefix_hash: str,
    history: list[MemoryTurn],
    loaded_skills: list[str],
    dynamic_chars: int = 0,
    budget_chars: int = CONTEXT_BUDGET_CHARS,
    cached_tokens: int = 0,
    input_tokens: int = 0,
) -> dict[str, Any]:
    """计算供右侧 Harness 实时检视器展示的三层上下文构成与 KV Cache 复用遥测。"""
    layer0_chars = len(stable_prefix)
    anchor_chars = sum(len(t.content) for t in history if t.role == "system_context")
    dialog_chars = sum(len(t.content) for t in history if t.role != "system_context")
    used_chars = layer0_chars + anchor_chars + dialog_chars + dynamic_chars
    utilization_pct = min(100.0, round(used_chars / max(1, budget_chars) * 100.0, 1))
    est_tokens = max(1, round(used_chars / 2.6))
    kv_hit_ratio = (
        round(cached_tokens / input_tokens * 100.0, 1)
        if input_tokens > 0 and cached_tokens > 0
        else 0.0
    )
    return {
        "layer0_stable_prefix_chars": layer0_chars,
        "layer1_anchor_chars": anchor_chars,
        "layer1_history_chars": dialog_chars,
        "layer2_dynamic_chars": dynamic_chars,
        "total_chars": used_chars,
        "budget_chars": budget_chars,
        "utilization_pct": utilization_pct,
        "estimated_tokens": est_tokens,
        "history_turns_count": len(history),
        "stable_prefix_hash": stable_prefix_hash,
        "loaded_skills": loaded_skills,
        "kv_cache": {
            "prompt_tokens": input_tokens,
            "cached_tokens": cached_tokens,
            "hit_ratio_pct": kv_hit_ratio,
            "prefix_stable": True,
        },
    }
