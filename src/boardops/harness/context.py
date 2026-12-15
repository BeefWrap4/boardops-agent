"""对话上下文窗口预算管理、三层 KV Cache 前缀观测与多轮指代防缓存串台判定模块。"""

from __future__ import annotations

import hashlib
import re
from typing import Any

from boardops.ops.trace_store import MemoryTurn

CONTEXT_BUDGET_CHARS = 6400


def get_model_context_window(model: str = "", provider: str = "") -> int:
    """根据推理模型与 Provider 返回实际上下文窗口估算值（tokens），避免用固定小字符分母误报新对话占用率。"""
    low_m = (model or "").strip().lower()
    low_p = (provider or "").strip().lower()
    if "gemini" in low_m or low_p == "gemini":
        return 128_000
    if "minimax-m4" in low_m or (low_p == "minimax" and "m4" in low_m):
        return 1_000_000
    if "minimax" in low_m or low_p == "minimax":
        return 196_608
    if any(k in low_m for k in ("qwen3", "qwen2.5", "boardops", "deepseek", "llama-3")):
        return 32_768
    return 32_768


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


def build_runtime_context_snapshot(
    *,
    permission_preset: str = "guarded_standard",
    active_plugins: list[str] | None = None,
    site_summary: dict[str, Any] | None = None,
    telemetry_lines: list[str] | None = None,
) -> tuple[str, str]:
    """构建 KV-Cache 友好的动态运行态快照（作为尾部 user 差量块注入，永不篡改 L0 stable_prefix）。"""
    preset_desc = {
        "readonly_patrol": "只读巡检模式（禁止任何写操作与设备变更，写工具直接拦截）",
        "guarded_standard": "受控运维模式（只读直通，写操作强制对话内 HITL 人工审批）",
        "lab_auto_review": "实验室台架自动审查模式（隔离工作区报告写入低危放行，设备写操作仍需人工确认）",
    }.get(permission_preset, permission_preset)
    plugins_sorted = sorted({str(p) for p in (active_plugins or []) if str(p).strip()})
    lines = [
        "[RuntimeContext 快照 · 仅在变化时尾部追加，保持 L0 系统前缀 KV-Cache 不可变]",
        f"- permission_preset: {permission_preset} ({preset_desc})",
        f"- enabled_plugins: {', '.join(plugins_sorted) if plugins_sorted else 'none'}",
    ]
    if isinstance(site_summary, dict) and site_summary:
        site_id = str(site_summary.get("site_id") or "SITE-CD-LAB-01")
        degraded = [str(m) for m in (site_summary.get("degraded_modules") or [])]
        warning = [str(m) for m in (site_summary.get("warning_modules") or [])]
        pool_active = int(site_summary.get("pool_active") or 0)
        pool_max = int(site_summary.get("pool_max") or 3)
        lines.append(
            f"- site_telemetry: site={site_id}, weblmt_slots={pool_active}/{pool_max}, "
            f"degraded={','.join(degraded) or 'none'}, warning={','.join(warning) or 'none'}"
        )
    for tline in telemetry_lines or []:
        clean = str(tline).strip()
        if clean:
            lines.append(clean if clean.startswith("- ") else f"- {clean}")
    text = "\n".join(lines)
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
    return text, digest


def build_context_telemetry(
    *,
    stable_prefix: str,
    stable_prefix_hash: str,
    history: list[MemoryTurn],
    loaded_skills: list[str],
    dynamic_chars: int = 0,
    budget_chars: int | None = None,
    model: str = "",
    provider: str = "",
    context_window_tokens: int | None = None,
    cached_tokens: int = 0,
    input_tokens: int = 0,
    runtime_context_hash: str = "",
    runtime_context_reused: bool = True,
    auto_compaction_count: int = 0,
    permission_preset: str = "guarded_standard",
) -> dict[str, Any]:
    """计算供上下文洞察与输入区展示的三层上下文构成、真实模型窗口占用率与 KV Cache 复用遥测。"""
    layer0_chars = len(stable_prefix)
    anchor_chars = sum(len(t.content) for t in history if t.role == "system_context")
    dialog_chars = sum(len(t.content) for t in history if t.role != "system_context")
    used_chars = layer0_chars + anchor_chars + dialog_chars + dynamic_chars
    est_tokens = max(1, round(used_chars / 2.6)) if used_chars > 0 else 0
    if budget_chars is not None:
        eff_budget_chars = max(1, int(budget_chars))
        eff_window_tokens = int(context_window_tokens or max(1, round(eff_budget_chars / 2.6)))
        effective_tokens = max(est_tokens, int(input_tokens)) if input_tokens > 0 else est_tokens
        utilization_pct = min(100.0, round(used_chars / eff_budget_chars * 100.0, 1))
    else:
        eff_window_tokens = int(context_window_tokens or get_model_context_window(model, provider))
        eff_budget_chars = max(1, round(eff_window_tokens * 2.6))
        effective_tokens = max(est_tokens, int(input_tokens)) if input_tokens > 0 else est_tokens
        utilization_pct = min(100.0, round(effective_tokens / max(1, eff_window_tokens) * 100.0, 1))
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
        "budget_chars": eff_budget_chars,
        "context_window_tokens": eff_window_tokens,
        "utilization_pct": utilization_pct,
        "estimated_tokens": effective_tokens,
        "model": model,
        "history_turns_count": len(history),
        "stable_prefix_hash": stable_prefix_hash,
        "loaded_skills": loaded_skills,
        "permission_preset": permission_preset,
        "auto_compaction_count": auto_compaction_count,
        "runtime_context": {
            "hash": runtime_context_hash,
            "reused": runtime_context_reused,
        },
        "kv_cache": {
            "prompt_tokens": input_tokens,
            "cached_tokens": cached_tokens,
            "hit_ratio_pct": kv_hit_ratio,
            "prefix_stable": True,
        },
    }
