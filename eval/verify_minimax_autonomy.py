"""端到端实测 MiniMax-M2.5 在 UniversalAgentLoop 中的自主插件/工具选择能力（无 `/` 斜杠命令）。

验证目标：
1. 用户未输入 `/` 斜杠命令时，Harness 自动挂载该角色 RBAC 允许的全部插件工具，由 MiniMax-M2.5 自主决策是否调用及调用哪个插件工具；
2. 覆盖 R&D（C 源码+Git 回归、LMK04828 初始化表审校）、QA（5 路多源问题单取证）、Ops（寄存器位域解码 + 自动隔离 R&D 插件）三角色真实场景；
3. 输出可复现 JSON 实测报告至 `eval/reports/minimax_autonomy_live_report.json`（零密钥泄露）。
"""

from __future__ import annotations

import json
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from boardops.auth.models import Principal
from boardops.config import get_settings
from boardops.harness.hooks import PolicyHookEngine
from boardops.harness.loop import UniversalAgentLoop
from boardops.harness.registry import PluginRegistry
from boardops.harness.tool_hub import ToolHub
from boardops.llm.client import LLMGateway
from boardops.ops.trace_store import TraceAndMemoryStore
from boardops.plugins_builtin import register_all_builtin_plugin_adapters
from boardops.plugins_builtin.boardops_adapters import register_boardops_domain_plugins
from scripts.setup_sample_codebases import setup_sample_bsp_repo

REPORT_PATH = PROJECT_ROOT / "eval" / "reports" / "minimax_autonomy_live_report.json"


def _make_principal(role: str, dept: str, clearance: int, scopes: list[str]) -> Principal:
    return Principal(
        user_id=f"live_u_{dept}",
        username=f"live_{dept}",
        display_name=f"Live {dept.upper()}",
        role=role,
        dept=dept,
        security_clearance=clearance,
        tenant_id="default",
        scopes=scopes,
    )


def main() -> None:
    settings = get_settings()
    if not settings.minimax_api_key:
        raise SystemExit("MINIMAX_API_KEY 未设置，跳过实测。")

    setup_sample_bsp_repo(PROJECT_ROOT / "examples" / "sample_bsp_repo")

    with tempfile.TemporaryDirectory(
        prefix="boardops_live_minimax_", ignore_cleanup_errors=True
    ) as td:
        store = TraceAndMemoryStore(Path(td) / "live_eval.db")
        reg = PluginRegistry(PROJECT_ROOT / "plugins")
        hooks = PolicyHookEngine(reg)
        hub = ToolHub()
        register_all_builtin_plugin_adapters(hub, settings=settings, hook_engine=hooks)
        register_boardops_domain_plugins(
            hub, rag_engine=None, diagnosis_agent=None, mcp_client=None, scenarios={}
        )
        llm = LLMGateway(settings=settings)
        loop = UniversalAgentLoop(
            registry=reg,
            tool_hub=hub,
            hook_engine=hooks,
            llm_gateway=llm,
            store=store,
            settings=settings,
        )

        rd_user = _make_principal("engineer", "rd", 2, ["chat", "rag", "tools:read", "tools:write"])
        qa_user = _make_principal("engineer", "qa", 2, ["chat", "rag", "tools:read", "tools:write"])
        ops_user = _make_principal("viewer", "ops", 1, ["chat", "rag", "tools:read"])

        scenarios: list[dict[str, Any]] = [
            {
                "id": "LIVE-MM-RD-01",
                "role": "rd",
                "principal": rd_user,
                "prompt": "我们单板告警日志反复出现 ALM_CPRI_FRAME_LOSS，请帮我查一下是 C 源码里哪个文件哪一行触发的，并追踪最近引入变更的 Git Commit。",
                "expected_any_tools": [
                    "boardops-rd-assist__locate_c_code_by_log_or_symbol",
                    "boardops-rd-assist__trace_git_regression",
                ],
                "expected_answer_keywords": ["alarm_daemon.c"],
            },
            {
                "id": "LIVE-MM-RD-02",
                "role": "rd",
                "principal": rd_user,
                "prompt": "请帮我审校一下 drivers/clock/lmk04828_init.c 里的 LMK04828 寄存器初始化序列，检查是否存在只读寄存器误写或 SPI 加锁时序问题。",
                "expected_any_tools": ["boardops-rd-assist__audit_register_init_table"],
                "expected_answer_keywords": ["0x182", "0x143"],
            },
            {
                "id": "LIVE-MM-QA-01",
                "role": "qa",
                "principal": qa_user,
                "prompt": "请帮我对测试反馈的问题单 ISS-2026-0109 做多源取证定位，分析为什么 HUB-01 升级后下联 RRU-01 会出现时钟失锁与 CPRI 断链。",
                "expected_any_tools": ["boardops-diagnostics__triage_issue_ticket"],
                "expected_answer_keywords": ["HUB-01", "RRU-01"],
            },
            {
                "id": "LIVE-MM-OPS-01",
                "role": "ops",
                "principal": ops_user,
                "prompt": "请帮我解码 LMK04828 状态寄存器 TI_LMK04828_PLL_STATUS 读回值 0x05 的各个位域含义。",
                "expected_any_tools": ["boardops-diagnostics__parse_register_bits"],
                "expected_answer_keywords": ["0x05"],
            },
        ]

        results: list[dict[str, Any]] = []
        passed_cnt = 0
        for sc in scenarios:
            t0 = time.perf_counter()
            called_tools: list[str] = []
            answer_chunks: list[str] = []
            done_answer = ""
            error_msg = ""
            for ev in loop.stream_chat(
                session_id=f"live_{sc['id']}",
                message=sc["prompt"],
                principal=sc["principal"],
                enabled_plugins=None,  # 不显式指定，交给 RBAC + LLM 自主决策
                provider="minimax",
                model=settings.minimax_fallback_model or settings.minimax_model,
                use_cache=False,
            ):
                etype = ev.get("event")
                if etype == "step":
                    plug = str(ev.get("plugin") or "")
                    tool = str(ev.get("tool") or "")
                    if plug and tool:
                        full = f"{plug}__{tool}"
                        if full not in called_tools:
                            called_tools.append(full)
                elif etype == "token":
                    answer_chunks.append(str(ev.get("delta") or ""))
                elif etype == "done":
                    done_answer = str(ev.get("answer") or "")
                elif etype == "error":
                    error_msg = str(ev.get("message") or "")

            elapsed = round(time.perf_counter() - t0, 2)
            final_answer = done_answer or "".join(answer_chunks)
            tool_hit = any(t in called_tools for t in sc["expected_any_tools"])
            kw_hit = all(
                kw.lower() in final_answer.lower() for kw in sc["expected_answer_keywords"]
            )
            # Ops 角色绝不能调用 rd-assist 工具
            rbac_clean = not (
                sc["role"] == "ops"
                and any(t.startswith("boardops-rd-assist__") for t in called_tools)
            )
            ok = tool_hit and kw_hit and rbac_clean and not error_msg
            if ok:
                passed_cnt += 1
            row = {
                "id": sc["id"],
                "role": sc["role"],
                "autonomous_no_slash": True,
                "called_tools": called_tools,
                "tool_hit": tool_hit,
                "keyword_hit": kw_hit,
                "rbac_clean": rbac_clean,
                "passed": ok,
                "elapsed_sec": elapsed,
                "error": error_msg,
                "answer_preview": final_answer[:240],
            }
            results.append(row)
            print(f"[{sc['id']}] passed={ok} tools={called_tools} elapsed={elapsed}s")

        report = {
            "provider": "minimax",
            "model": settings.minimax_fallback_model or settings.minimax_model,
            "base_url": settings.minimax_base_url,
            "total": len(scenarios),
            "passed": passed_cnt,
            "pass_rate": round(passed_cnt / max(len(scenarios), 1), 4),
            "results": results,
        }
        REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
        REPORT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(
            json.dumps(
                {"passed": passed_cnt, "total": len(scenarios), "report": str(REPORT_PATH)},
                ensure_ascii=False,
            )
        )


if __name__ == "__main__":
    main()
