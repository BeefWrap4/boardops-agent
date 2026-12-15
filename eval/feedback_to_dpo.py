"""线上 👍/👎 用户反馈 → 自动脱敏、防 Hold-out 泄露清洗与下一轮 DPO 偏好对数据飞轮。

流程：
1. 读取 PostgreSQL / SQLite 的 `message_feedback` 与关联 `chat_messages`；
2. 抽取 `rating = -1`（Bad Case）作为 `rejected`，配对同会话或人工/强模型修正后的高分回答作为 `chosen`；
3. 自动执行两重确定性安全清洗：
   - PII / 密钥 / IP / MAC 脱敏（`redact_sensitive_info`）；
   - Hold-out 评测集防泄露过滤（与 `harness_routing_v4.json` / `hardware_qa_120.json` 做 n-gram Jaccard 相似度剔除）；
4. 导出标准 TRL DPO JSONL（`data/finetune/online_feedback_dpo.jsonl`）及统计报告（`eval/reports/feedback_flywheel_report.json`）。
"""

from __future__ import annotations

import argparse
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from boardops.ops.guardrails import redact_sensitive_info
from boardops.ops.pg_store import create_trace_store

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUT_JSONL = PROJECT_ROOT / "data" / "finetune" / "online_feedback_dpo.jsonl"
DEFAULT_REPORT_PATH = PROJECT_ROOT / "eval" / "reports" / "feedback_flywheel_report.json"

_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]")


def _char_ngrams(text: str, n: int = 3) -> set[str]:
    norm = re.sub(r"\s+", "", text.lower())
    if len(norm) < n:
        return {norm} if norm else set()
    return {norm[i : i + n] for i in range(len(norm) - n + 1)}


def jaccard_similarity(a: str, b: str) -> float:
    sa = _char_ngrams(a)
    sb = _char_ngrams(b)
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)


def load_holdout_prompts() -> list[str]:
    prompts: list[str] = []
    routing_path = PROJECT_ROOT / "data" / "eval_sets" / "harness_routing_v4.json"
    if routing_path.exists():
        data = json.loads(routing_path.read_text(encoding="utf-8"))
        prompts.extend(str(c.get("message") or "") for c in data.get("cases") or [])
    qa120 = PROJECT_ROOT / "data" / "eval_sets" / "hardware_qa_120.json"
    if qa120.exists():
        data = json.loads(qa120.read_text(encoding="utf-8"))
        items = data if isinstance(data, list) else (data.get("questions") or [])
        prompts.extend(
            str(c.get("question") or c.get("query") or "") for c in items if isinstance(c, dict)
        )
    return [p for p in prompts if p.strip()]


def build_dpo_pairs_from_store(
    store: Any,
    *,
    tenant_id: str | None = None,
    holdout_prompts: list[str] | None = None,
    leakage_threshold: float = 0.72,
    chosen_rewriter: Any | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """从持久化反馈与消息表提取清洗后的 DPO 偏好对，返回 (pairs, report)。"""
    feedback_rows = store.list_message_feedback(limit=500, tenant_id=tenant_id)
    holdouts = holdout_prompts if holdout_prompts is not None else load_holdout_prompts()

    by_session_msgs: dict[str, list[dict[str, Any]]] = {}
    positive_by_prompt: dict[str, str] = {}

    def _get_msgs(sid: str) -> list[dict[str, Any]]:
        if sid not in by_session_msgs:
            by_session_msgs[sid] = store.list_chat_messages(sid, limit=200)
        return by_session_msgs[sid]

    def _find_turn_pair(sid: str, msg_id: str) -> tuple[str, str] | None:
        msgs = _get_msgs(sid)
        target_idx = -1
        for i, m in enumerate(msgs):
            if str(m["id"]) == str(msg_id) and m["role"] == "assistant":
                target_idx = i
                break
        if target_idx < 0:
            return None
        user_prompt = ""
        for j in range(target_idx - 1, -1, -1):
            if msgs[j]["role"] == "user":
                user_prompt = str(msgs[j]["content"])
                break
        if not user_prompt:
            return None
        return user_prompt, str(msgs[target_idx]["content"])

    # 先索引正反馈高分回答，用于同题自动配对
    for fb in feedback_rows:
        if int(fb["rating"]) > 0:
            pair = _find_turn_pair(fb["session_id"], fb["message_id"])
            if pair is not None:
                positive_by_prompt[pair[0].strip()] = pair[1]

    exported: list[dict[str, Any]] = []
    skipped_leakage = 0
    skipped_unpaired = 0
    redacted_count = 0
    seen_prompts: set[str] = set()

    for fb in feedback_rows:
        if int(fb["rating"]) >= 0:
            continue
        pair = _find_turn_pair(fb["session_id"], fb["message_id"])
        if pair is None:
            skipped_unpaired += 1
            continue
        raw_prompt, raw_rejected = pair
        if raw_prompt.strip() in seen_prompts:
            continue

        # Hold-out 评测集防泄露检测
        if any(jaccard_similarity(raw_prompt, h) >= leakage_threshold for h in holdouts):
            skipped_leakage += 1
            continue

        chosen = positive_by_prompt.get(raw_prompt.strip(), "")
        if not chosen and chosen_rewriter is not None:
            chosen = str(
                chosen_rewriter(raw_prompt, raw_rejected, fb.get("reason") or "") or ""
            ).strip()
        if not chosen:
            skipped_unpaired += 1
            continue

        safe_prompt, tags_p = redact_sensitive_info(raw_prompt)
        safe_chosen, tags_c = redact_sensitive_info(chosen)
        safe_rejected, tags_r = redact_sensitive_info(raw_rejected)
        all_tags = sorted(set(tags_p + tags_c + tags_r))
        if all_tags:
            redacted_count += 1

        seen_prompts.add(raw_prompt.strip())
        exported.append(
            {
                "prompt": safe_prompt,
                "chosen": safe_chosen,
                "rejected": safe_rejected,
                "meta": {
                    "feedback_id": fb["feedback_id"],
                    "model_name": fb.get("model_name", ""),
                    "reason": fb.get("reason", ""),
                    "redacted_tags": all_tags,
                    "source": "online_message_feedback",
                },
            }
        )

    summary = store.get_feedback_summary(tenant_id=tenant_id)
    report = {
        "generated_at": datetime.now(UTC).isoformat(),
        "version": "4.2.0",
        "feedback_summary": summary,
        "negative_scanned": sum(1 for r in feedback_rows if int(r["rating"]) < 0),
        "exported_dpo_pairs": len(exported),
        "skipped_holdout_leakage": skipped_leakage,
        "skipped_unpaired": skipped_unpaired,
        "pii_redacted_pairs": redacted_count,
        "leakage_threshold": leakage_threshold,
    }
    return exported, report


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Export online 👍/👎 feedback to zero-leakage DPO JSONL"
    )
    parser.add_argument("--out-jsonl", type=Path, default=DEFAULT_OUT_JSONL)
    parser.add_argument("--report", type=Path, default=DEFAULT_REPORT_PATH)
    parser.add_argument("--tenant-id", default=None)
    args = parser.parse_args()

    store = create_trace_store()
    pairs, report = build_dpo_pairs_from_store(store, tenant_id=args.tenant_id)
    args.out_jsonl.parent.mkdir(parents=True, exist_ok=True)
    with args.out_jsonl.open("w", encoding="utf-8") as fh:
        for p in pairs:
            fh.write(json.dumps(p, ensure_ascii=False) + "\n")
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
