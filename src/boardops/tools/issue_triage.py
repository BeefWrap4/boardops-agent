"""测试 / 现网反馈问题单多源取证定位引擎（Issue Triage）。

融合四类离线日志巡检 + 站级 OAM 只读回显 + 主备区版本核查 + 芯片寄存器位域解码 + 故障树，
打包成高信噪比结构化取证包，供 Agent 联合私有知识库（版本 Release Notes / 历史问题单 / 芯片手册）
输出带精确溯源的《缺陷根因分析与回归排查建议》。
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from boardops.tools.code_investigator import locate_c_code_by_log_or_symbol, trace_git_regression
from boardops.tools.fault_tree import query_fault_tree
from boardops.tools.log_inspector import inspect_log_bundle
from boardops.tools.oam_gateway import StationOAMGateway, get_station_oam_gateway

logger = logging.getLogger(__name__)
_DEFAULT_BSP_REPO = Path(__file__).resolve().parents[3] / "examples" / "sample_bsp_repo"

BUILTIN_ISSUE_TICKETS: dict[str, dict[str, Any]] = {
    "ISS-2026-0109": {
        "ticket_id": "ISS-2026-0109",
        "source": "集成测试反馈问题单",
        "title": "HUB-01 升级至 V2.4.0 后下联 RRU-01 反复上报时钟失锁与 CPRI 断链告警",
        "target_module": "RRU-01",
        "upstream_module": "HUB-01",
        "reported_version": "V2.4.0",
        "log_bundle_id": "site_hub_cpri_cascade",
        "symptom": "测试台架长稳烤机期间 RRU-01 偶发 ALM_PLL_UNLOCK 与 ALM_CPRI_LOS，现场怀疑 RRU-01 时钟芯片故障。",
    },
    "ISS-2025-0814": {
        "ticket_id": "ISS-2025-0814",
        "source": "现网巡检与运维反馈问题单",
        "title": "现网 RRU-02（V2.3.1）连续运行两周后偶发看门狗暖复位并伴随内存高水位告警",
        "target_module": "RRU-02",
        "upstream_module": "HUB-01",
        "reported_version": "V2.3.1",
        "log_bundle_id": "site_rru_memleak_patrol",
        "symptom": "现网巡检发现 RRU-02 在无人工操作情况下发生暖复位，恢复后内存占用仍缓慢上升。",
    },
}


def list_issue_tickets() -> list[dict[str, Any]]:
    return [
        {
            "ticket_id": t["ticket_id"],
            "source": t["source"],
            "title": t["title"],
            "target_module": t["target_module"],
            "reported_version": t["reported_version"],
            "log_bundle_id": t["log_bundle_id"],
        }
        for t in BUILTIN_ISSUE_TICKETS.values()
    ]


def collect_issue_triage_evidence(
    *,
    ticket_id: str | None = None,
    symptom: str | None = None,
    target_module: str | None = None,
    log_bundle_id: str | None = None,
    oam_gateway: StationOAMGateway | None = None,
    include_code_forensics: bool = True,
    repo_root: Path | None = None,
    custom_tickets: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """针对测试/现网问题单执行确定性多源取证（优先查项目自建真实问题单，并联合日志 + OAM + 位域解码 + 代码回归）。"""
    gw = oam_gateway or get_station_oam_gateway()
    tid = str(ticket_id or "").strip().upper()
    custom_map = {str(k).upper(): v for k, v in (custom_tickets or {}).items()}
    ticket = custom_map.get(tid) or BUILTIN_ISSUE_TICKETS.get(tid)

    if not tid and not symptom:
        avail = list(custom_map.values()) + list_issue_tickets()
        return {
            "ok": True,
            "available_tickets": avail,
            "hint": "请指定项目问题单 ticket_id 或提供自定义 symptom + target_module + log_bundle_id。",
        }

    eff_module = (
        str(target_module or (ticket["target_module"] if ticket else "RRU-01")).strip().upper()
    )
    eff_upstream = (
        str(ticket["upstream_module"]) if ticket and ticket.get("upstream_module") else None
    )
    eff_bundle = str(log_bundle_id or (ticket["log_bundle_id"] if ticket else "")).strip()
    eff_symptom = str(symptom or (ticket["symptom"] if ticket else "")).strip()

    # 1. 四类离线日志解析
    log_report = inspect_log_bundle(eff_bundle) if eff_bundle else {"ok": False, "skipped": True}

    # 2. 站级 OAM 只读查询（目标模块 + 上联汇聚模块的主备版本、光口与调试回显）
    banks_target = gw.inspect_module_banks(eff_module, owner="issue_triage_agent")
    optlink_res = gw.query_station_oam(
        "DSP OPTLINK", module_id=eff_upstream or eff_module, owner="issue_triage_agent"
    )
    dbginfo_res = gw.query_station_oam(
        "DSP DBGINFO", module_id=eff_upstream or eff_module, owner="issue_triage_agent"
    )
    banks_upstream = (
        gw.inspect_module_banks(eff_upstream, owner="issue_triage_agent")
        if eff_upstream and eff_upstream != eff_module
        else None
    )

    # 3. 如有寄存器解码异常，自动联动故障树
    fault_tree_hints: list[dict[str, Any]] = []
    for reg in log_report.get("decoded_registers") or []:
        anomalies = [str(a) for a in (reg.get("anomalies") or [])]
        ft = query_fault_tree("PLL_LMK04828", "PLL_UNLOCKED", anomalies)
        fault_tree_hints.append(ft.model_dump(mode="json") if hasattr(ft, "model_dump") else ft)

    # 4. 第 5 路取证：仅当调用方具备 R&D 源码权限（include_code_forensics=True）且代码仓就绪时执行，防 ops/viewer/guest 越权探测源码
    code_regression_hints: list[dict[str, Any]] = []
    eff_repo = repo_root
    if eff_repo is None:
        from boardops.config import get_settings

        cfg_repo = getattr(get_settings(), "rd_codebase_dir", None)
        eff_repo = Path(cfg_repo) if cfg_repo and Path(cfg_repo).exists() else _DEFAULT_BSP_REPO
    if include_code_forensics and eff_repo.exists() and (eff_repo / ".git").exists():
        probe_symbols: list[str] = []
        if "memleak" in eff_bundle.lower() or "内存" in eff_symptom:
            probe_symbols.append("ALM_CPRI_FRAME_LOSS")
        if "cpri" in eff_bundle.lower() or "时钟" in eff_symptom or "pll" in eff_symptom.lower():
            probe_symbols.append("ALM_PLL1_UNLOCK")
        for sym in probe_symbols[:2]:
            try:
                loc = locate_c_code_by_log_or_symbol(sym, repo_root=eff_repo, max_matches=3)
                if loc["match_count"] > 0:
                    top_file = loc["matches"][0]["file"]
                    git_res = trace_git_regression(top_file, repo_root=eff_repo, max_commits=2)
                    code_regression_hints.append(
                        {
                            "symbol": sym,
                            "top_location": loc["matches"][0]["location"],
                            "function": loc["matches"][0]["function"],
                            "recent_commits": [
                                {"commit": c["commit"], "date": c["date"], "subject": c["subject"]}
                                for c in git_res.get("commits", [])
                            ],
                        }
                    )
            except Exception as exc:  # noqa: BLE001
                logger.debug("跳过第5路源码取证符号 %s: %s", sym, exc)

    # 5. 构造建议检索关键词，驱动 Agent 进一步去 ES/Qdrant 核验 Release Notes / SOP / 手册
    rag_queries: list[str] = []
    if tid:
        rag_queries.append(f"{tid} 已知缺陷 触发条件 修复版本")
    if log_report.get("ok"):
        for f in (log_report.get("findings") or [])[:3]:
            rag_queries.append(f"{f['module']} {f['category']} {f['summary'][:40]}")

    return {
        "ok": True,
        "ticket": ticket
        or {
            "ticket_id": tid or "CUSTOM-ISSUE",
            "source": "自定义问题单",
            "target_module": eff_module,
            "symptom": eff_symptom,
            "log_bundle_id": eff_bundle,
        },
        "offline_log_inspection": log_report,
        "oam_target_banks": banks_target,
        "oam_upstream_banks": banks_upstream,
        "oam_optical_links": optlink_res,
        "oam_debug_telemetry": dbginfo_res,
        "fault_tree_hints": fault_tree_hints,
        "code_regression_hints": code_regression_hints,
        "recommended_rag_queries": rag_queries,
    }
