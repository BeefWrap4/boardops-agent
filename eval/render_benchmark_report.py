"""离线基准与消融评测报告独立渲染器（与生产运营控制台解耦）。

用法：
    uv run python eval/render_benchmark_report.py --format md --output docs/benchmarks.md
    uv run python eval/render_benchmark_report.py --format html --output eval/reports/benchmark_report.html
"""

from __future__ import annotations

import argparse
import html
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_REPORTS_DIR = PROJECT_ROOT / "eval" / "reports"

REPORT_FILES: dict[str, tuple[str, str]] = {
    "rag_v3_300q_ablation": ("RAG 300 题混合检索与精排消融", "rag_v3_300q_ablation_report.json"),
    "bench_120k_es_vs_qdrant": ("116K 语料 ES 8.x vs Qdrant 基准", "bench_120k_es_vs_qdrant.json"),
    "agent_v2_90q_pass3": ("Agent 90 题 Pass@3 闭环基准", "agent_v2_90q_pass3_report.json"),
    "security_redteam": ("30/30 企业安全红队对抗测试", "security_redteam_report.json"),
    "harness_v4": ("Harness 微内核综合评测", "harness_v4_eval_report.json"),
    "distributed_v3": ("分布式多副本混沌压测", "distributed_v3_report.json"),
    "finetune_ablation": ("8B QLoRA + DPO 微调消融", "finetune_ablation_report.json"),
    "minimax_autonomy_live": ("MiniMax 实时自主工具调用验证", "minimax_autonomy_live_report.json"),
}


def load_benchmark_artifacts(reports_dir: Path = DEFAULT_REPORTS_DIR) -> list[dict[str, Any]]:
    """读取 eval/reports/ 目录下存在的离线评测 JSON 资产并提取关键摘要。"""
    entries: list[dict[str, Any]] = []
    for key, (title, filename) in REPORT_FILES.items():
        path = reports_dir / filename
        if not path.exists():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        summary_pairs: list[tuple[str, str]] = []
        if isinstance(data, dict):
            for k, v in data.items():
                if isinstance(v, (int, float, bool, str)) and len(str(v)) <= 120:
                    summary_pairs.append((str(k), str(v)))
                elif isinstance(v, dict) and k in ("summary", "overall", "metrics", "totals"):
                    for sk, sv in v.items():
                        if isinstance(sv, (int, float, bool, str)) and len(str(sv)) <= 120:
                            summary_pairs.append((f"{k}.{sk}", str(sv)))
        entries.append(
            {
                "key": key,
                "title": title,
                "filename": filename,
                "metrics": summary_pairs[:16],
            }
        )
    return entries


def render_markdown(entries: list[dict[str, Any]]) -> str:
    now_str = datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")
    lines = [
        "# BoardOps-Agent 离线评测与基准报告（自动生成）",
        "",
        f"> 生成时间：{now_str} · 数据来源：`eval/reports/*.json`（与生产运营控制台解耦，仅供工程基准审计与技术背书）",
        "",
    ]
    if not entries:
        lines.append("_当前目录未发现离线评测报告 JSON 文件。_")
        return "\n".join(lines) + "\n"

    for item in entries:
        lines.append(f"## {item['title']} (`{item['filename']}`)")
        lines.append("")
        if item["metrics"]:
            lines.append("| 指标项 | 观测值 |")
            lines.append("| :--- | :--- |")
            for k, v in item["metrics"]:
                safe_v = v.replace("|", "\\|").replace("\n", " ")
                lines.append(f"| `{k}` | {safe_v} |")
        else:
            lines.append("_结构化明细请直接查阅原始 JSON 文件。_")
        lines.append("")
    return "\n".join(lines)


def render_html(entries: list[dict[str, Any]]) -> str:
    now_str = datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")
    cards: list[str] = []
    for item in entries:
        rows_html = "".join(
            f"<tr><td><code>{html.escape(k)}</code></td><td>{html.escape(v)}</td></tr>"
            for k, v in item["metrics"]
        )
        table = (
            f"<table><thead><tr><th>指标项</th><th>观测值</th></tr></thead><tbody>{rows_html}</tbody></table>"
            if rows_html
            else "<p class='muted'>结构化明细请直接查阅原始 JSON 文件。</p>"
        )
        cards.append(
            f"<section class='card'><h2>{html.escape(item['title'])}</h2>"
            f"<div class='meta'>{html.escape(item['filename'])}</div>{table}</section>"
        )
    body = "".join(cards) if cards else "<p class='muted'>未发现离线评测 JSON 文件。</p>"
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>BoardOps-Agent 离线基准评测报告</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; margin: 0; padding: 32px; background: #f8fafc; color: #0f172a; }}
  main {{ max-width: 1040px; margin: 0 auto; }}
  h1 {{ font-size: 22px; margin: 0 0 8px; }}
  .sub {{ font-size: 13px; color: #64748b; margin-bottom: 24px; }}
  .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(420px, 1fr)); gap: 16px; }}
  .card {{ background: #fff; border: 1px solid #e2e8f0; border-radius: 12px; padding: 18px; }}
  .card h2 {{ font-size: 15px; margin: 0 0 4px; }}
  .meta {{ font-size: 12px; color: #64748b; margin-bottom: 12px; font-family: monospace; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 12px; }}
  th, td {{ text-align: left; padding: 6px 8px; border-bottom: 1px solid #f1f5f9; }}
  th {{ color: #475569; font-weight: 600; }}
  .muted {{ color: #64748b; font-size: 13px; }}
</style>
</head>
<body>
<main>
  <h1>BoardOps-Agent 离线基准与消融评测报告</h1>
  <p class="sub">生成时间：{html.escape(now_str)} · 独立于生产运营监控后台，零外部 CDN 依赖</p>
  <div class="grid">{body}</div>
</main>
</body>
</html>
"""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Render offline eval/reports/*.json benchmarks into standalone Markdown or HTML."
    )
    parser.add_argument(
        "--reports-dir",
        type=Path,
        default=DEFAULT_REPORTS_DIR,
        help="Directory containing offline benchmark JSON artifacts.",
    )
    parser.add_argument(
        "--format",
        choices=("md", "html"),
        default="html",
        help="Output report format.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional file path to write rendered output (defaults to stdout).",
    )
    args = parser.parse_args(argv)
    entries = load_benchmark_artifacts(args.reports_dir)
    rendered = render_markdown(entries) if args.format == "md" else render_html(entries)
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered, encoding="utf-8")
        print(f"Rendered {len(entries)} benchmark artifacts -> {args.output}")
    else:
        print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
