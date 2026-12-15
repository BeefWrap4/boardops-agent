"""BoardOps 硬件领域双插件适配器（`boardops-rag` 与 `boardops-diagnostics` 退化为零特权标准插件）。"""

from __future__ import annotations

import base64
import binascii
from pathlib import Path
from typing import Any

from boardops.auth.rbac import can_use_plugin
from boardops.harness.tool_hub import ToolDescriptor, ToolHub
from boardops.rag.multimodal import (
    DATASHEET_DIAGRAM_PRESETS,
    MultimodalHardwareAnalyzer,
    validate_image_magic_bytes,
)
from boardops.simulator.board_sim import aggregate_alarm_storm
from boardops.tools.fault_tree import query_fault_tree
from boardops.tools.issue_triage import collect_issue_triage_evidence
from boardops.tools.log_inspector import inspect_log_bundle
from boardops.tools.register_loader import register_def_records_to_schemas
from boardops.tools.register_tools import parse_register_hex


def _project_log_inspection_card(
    raw_res: dict[str, Any], spill_locator: str | None = None
) -> dict[str, Any] | None:
    """将四类现网离线日志巡检结果纯投影为前端结构化卡片。"""
    if not (
        raw_res.get("bundle_id")
        or raw_res.get("files_inspected")
        or raw_res.get("log_files_parsed")
    ):
        return None
    findings = raw_res.get("findings") if isinstance(raw_res.get("findings"), list) else []
    compact_findings = [
        {
            "severity": str(f.get("severity") or "INFO"),
            "category": str(f.get("category") or ""),
            "module": str(f.get("module") or ""),
            "summary": str(f.get("summary") or f.get("detail") or "")[:220],
            "source": str(f.get("evidence") or f.get("source") or f.get("file") or ""),
        }
        for f in findings[:8]
        if isinstance(f, dict)
    ]
    parsed_files = raw_res.get("files_inspected") or raw_res.get("log_files_parsed")
    file_list = (
        list(parsed_files.keys())
        if isinstance(parsed_files, dict)
        else (list(parsed_files) if isinstance(parsed_files, list) else [])
    )
    risk_raw = (
        raw_res.get("health_status")
        or raw_res.get("overall_risk")
        or raw_res.get("risk_level")
        or "HEALTHY"
    )
    inj_list = (
        raw_res.get("injection_warnings")
        if raw_res.get("injection_warnings") is not None
        else raw_res.get("injection_alerts")
    )
    return {
        "type": "domain_card",
        "card_kind": "log_inspection",
        "bundle_id": str(raw_res.get("bundle_id") or "inline_log_bundle"),
        "risk_level": str(risk_raw).upper(),
        "files": [str(x) for x in file_list[:8]],
        "total_findings": len(findings),
        "findings": compact_findings,
        "injection_alerts": len(inj_list or []),
        "decoded_registers_count": len(raw_res.get("decoded_registers") or []),
        "spill_locator": spill_locator or "",
    }


def _project_issue_triage_card(
    raw_res: dict[str, Any], spill_locator: str | None = None
) -> dict[str, Any] | None:
    """将问题单多源取证结果纯投影为前端结构化卡片。"""
    tkt = raw_res.get("ticket") if isinstance(raw_res.get("ticket"), dict) else {}
    if not (
        raw_res.get("ticket_id")
        or raw_res.get("target_module")
        or tkt.get("ticket_id")
        or tkt.get("target_module")
    ):
        return None
    hints = (
        raw_res.get("fault_tree_hints") if isinstance(raw_res.get("fault_tree_hints"), list) else []
    )
    log_rep = (
        raw_res.get("offline_log_inspection")
        if isinstance(raw_res.get("offline_log_inspection"), dict)
        else (raw_res.get("log_report") if isinstance(raw_res.get("log_report"), dict) else {})
    )
    return {
        "type": "domain_card",
        "card_kind": "issue_triage",
        "ticket_id": str(raw_res.get("ticket_id") or tkt.get("ticket_id") or "CUSTOM"),
        "title": str(
            tkt.get("title") or raw_res.get("symptom") or tkt.get("symptom") or "问题单多源取证"
        )[:180],
        "target_module": str(raw_res.get("target_module") or tkt.get("target_module") or "--"),
        "upstream_module": str(raw_res.get("upstream_module") or tkt.get("upstream_module") or ""),
        "reported_version": str(tkt.get("reported_version") or "--"),
        "log_bundle_id": str(raw_res.get("log_bundle_id") or tkt.get("log_bundle_id") or ""),
        "findings_count": len(log_rep.get("findings") or []),
        "fault_tree_hints": [
            str(h.get("root_cause") or h.get("summary") or h.get("device") or "")[:180]
            for h in hints[:4]
            if isinstance(h, dict)
        ],
        "spill_locator": spill_locator or "",
    }


def register_boardops_domain_plugins(
    tool_hub: ToolHub,
    *,
    rag_engine: Any,
    diagnosis_agent: Any,
    mcp_client: Any,
    scenarios: dict[str, Any],
) -> None:
    """将硬件多源 RAG、寄存器位域解码、复合确定性诊断图与领域 UI 投影器注册至 ToolHub。"""
    tool_hub.register_ui_projector("log_inspection_card", _project_log_inspection_card)
    tool_hub.register_ui_projector("issue_triage_card", _project_issue_triage_card)

    # ==================== 1. boardops-rag（严格只读） ====================
    if rag_engine is not None:

        def _search_datasheet(args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
            q = str(args.get("query") or "").strip()
            p_cfgs = (
                ctx.get("plugin_configs") if isinstance(ctx.get("plugin_configs"), dict) else {}
            )
            rag_cfg = (
                p_cfgs.get("boardops-rag") if isinstance(p_cfgs.get("boardops-rag"), dict) else {}
            )
            cfg_top_k = int(rag_cfg.get("top_k", 5) or 5)
            req_top_k = args.get("top_k")
            top_k = max(1, min(int(req_top_k if req_top_k is not None else cfg_top_k), 15))
            want_rerank = bool(rag_cfg.get("rerank_enabled", False))
            acl = ctx.get("acl")
            try:
                hits = rag_engine.retrieve(
                    q, top_k=top_k, use_reranker=want_rerank, acl_context=acl
                )
            except FileNotFoundError:
                hits = rag_engine.retrieve(q, top_k=top_k, use_reranker=False, acl_context=acl)
            proj_kb_ids = ctx.get("project_kb_collection_ids") or []
            store = ctx.get("store")
            principal = ctx.get("principal")
            if proj_kb_ids and store is not None and principal is not None and hasattr(store, "list_kb_documents"):
                allowed_sources: set[str] = set()
                for cid in proj_kb_ids:
                    for d in store.list_kb_documents(
                        tenant_id=principal.tenant_id, collection_id=str(cid), limit=500
                    ):
                        if d.get("logical_source_file"):
                            allowed_sources.add(str(d["logical_source_file"]))
                if allowed_sources:
                    hits = [h for h in hits if h.source_file in allowed_sources]
            cites = [
                {
                    "source_file": h.source_file,
                    "page": h.page,
                    "score": round(float(h.score), 4),
                    "section_title": getattr(h, "section_title", ""),
                    "security_level": int(getattr(h, "security_level", 0) or 0),
                    "text": h.child_text[:420],
                }
                for h in hits
            ]
            max_sec = max((c["security_level"] for c in cites), default=0)
            return {
                "ok": True,
                "hit_count": len(cites),
                "max_security_level": max_sec,
                "citations": cites,
            }

        tool_hub.register(
            ToolDescriptor(
                full_name="boardops-rag__search_hardware_datasheet",
                plugin="boardops-rag",
                short_name="search_hardware_datasheet",
                description="检索企业 16 份硬件多源知识库（TI 芯片手册 / ECN 勘误 / SOP / BOM / 历史复盘，自动应用当前用户部门与密级 ACL 前置过滤）。",
                input_schema={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "检索问题或芯片/寄存器关键词"},
                        "top_k": {"type": "integer", "description": "返回片段数（1-8）"},
                    },
                    "required": ["query"],
                },
                risk_level="read",
                ui_renderer="citations",
                source_kind="local_adapter",
                required_scope="rag",
                is_concurrency_safe=True,
                timeout_sec=20.0,
            ),
            _search_datasheet,
        )

    def _analyze_diagram(args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
        analyzer = MultimodalHardwareAnalyzer()
        extra = ctx.get("extra_payload") or {}
        active_provider = ctx.get("provider")
        active_model = ctx.get("model")
        question = str(args.get("question") or "").strip() or None
        preset_id = str(args.get("preset_id") or extra.get("preset_diagram_id") or "").strip()
        img_b64 = str(extra.get("image_base64") or "").strip()
        img_mime = str(extra.get("image_mime") or "image/png").split(";", 1)[0].strip().lower()
        if img_b64:
            if img_mime not in ("image/png", "image/jpeg", "image/jpg", "image/gif", "image/webp"):
                return {"ok": False, "error": f"不支持的图片 MIME 类型: {img_mime}"}
            try:
                raw_bytes = base64.b64decode(img_b64.split(",", 1)[-1].strip(), validate=True)
            except (binascii.Error, ValueError):
                return {"ok": False, "error": "图片 Base64 格式无效"}
            if not validate_image_magic_bytes(raw_bytes, img_mime):
                return {"ok": False, "error": f"上传图片魔数与声明 MIME 类型 '{img_mime}' 不匹配"}
            res = analyzer.analyze_image_bytes(
                raw_bytes,
                mime_type=img_mime,
                question=question
                or "请提取图中的关键信号特征、建立/保持时间参数、潜在异常与排查建议。",
                provider=active_provider,
                model=active_model,
                source_label="chat_uploaded_image",
            )
        else:
            pid = preset_id or DATASHEET_DIAGRAM_PRESETS[0].preset_id
            res, _ = analyzer.analyze_datasheet_preset(
                pid,
                question=question,
                provider=active_provider,
                model=active_model,
            )
        return {
            "ok": True,
            "provider": res.provider,
            "model": res.model,
            "source_label": res.source_label,
            "latency_ms": res.latency_ms,
            "analysis_markdown": res.analysis_markdown,
            "warnings": res.warnings,
            "_usage_tokens": int(res.total_tokens or 256),
        }

    tool_hub.register(
        ToolDescriptor(
            full_name="boardops-rag__analyze_hardware_diagram",
            plugin="boardops-rag",
            short_name="analyze_hardware_diagram",
            required_scope="rag",
            description="调用多模态视觉引擎解析芯片手册预设时序图/框图或当前对话上传的示波器波形截图。",
            input_schema={
                "type": "object",
                "properties": {
                    "preset_id": {
                        "type": "string",
                        "description": "可选预置图表 ID，如 lmk_spi_timing / lmk_block_diagram / lmk_dld_flowchart / lmx_block_diagram",
                    },
                    "question": {
                        "type": "string",
                        "description": "针对该时序图或波形截图的具体分析问题",
                    },
                },
            },
            risk_level="read",
            source_kind="local_adapter",
        ),
        _analyze_diagram,
    )

    # ==================== 2. boardops-diagnostics（严格只读 · 日志巡检 + 问题单定位 + 芯片位域解码） ====================

    def _inspect_logs(args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
        p_cfgs = ctx.get("plugin_configs") if isinstance(ctx.get("plugin_configs"), dict) else {}
        diag_cfg = (
            p_cfgs.get("boardops-diagnostics")
            if isinstance(p_cfgs.get("boardops-diagnostics"), dict)
            else {}
        )
        max_items = int(diag_cfg.get("max_anomaly_items", 30) or 30)
        noise_fold = bool(diag_cfg.get("noise_folding_enabled", True))
        bid = str(args.get("bundle_id") or "").strip()
        raw_logs = args.get("raw_logs")
        if isinstance(raw_logs, dict) and raw_logs:
            return inspect_log_bundle(
                bundle_id=bid or "inline_bundle",
                raw_logs={str(k): str(v) for k, v in raw_logs.items()},
                noise_folding_enabled=noise_fold,
                max_anomaly_items=max_items,
            )
        if mcp_client is not None and getattr(mcp_client, "is_remote", False):
            return dict(mcp_client.call_tool("inspect_device_logs", {"bundle_id": bid}))
        return inspect_log_bundle(
            bundle_id=bid or None,
            noise_folding_enabled=noise_fold,
            max_anomaly_items=max_items,
        )

    tool_hub.register(
        ToolDescriptor(
            full_name="boardops-diagnostics__inspect_device_logs",
            plugin="boardops-diagnostics",
            short_name="inspect_device_logs",
            description=(
                "确定性巡检现网四类离线日志（run.log 运行日志 / alarm.log 告警日志 / blackbox.log 黑匣子 / os.log 操作系统日志），"
                "自动完成心跳噪音折叠、内存泄漏趋势判定、看门狗复位提取、寄存器解码与文件名行号溯源。"
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "bundle_id": {
                        "type": "string",
                        "description": "离线日志包 ID（留空列出可用日志包，如 site_rru_memleak_patrol / site_hub_cpri_cascade）",
                    },
                    "raw_logs": {
                        "type": "object",
                        "description": '可选直接传入的四类原始日志映射，如 {"run.log": "...", "os.log": "..."}',
                    },
                },
            },
            risk_level="read",
            trust_boundary="external",
            ui_renderer="log_inspection_card",
            source_kind="local_adapter",
            is_concurrency_safe=True,
            timeout_sec=15.0,
        ),
        _inspect_logs,
    )

    def _triage_ticket(args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
        principal = ctx.get("principal")
        allow_code = (
            can_use_plugin(principal, "boardops-rd-assist", "read-write-guarded")
            if principal is not None
            else False
        )
        tid = str(args.get("ticket_id") or "").strip()
        symptom = str(args.get("symptom") or "").strip()
        mod_id = str(args.get("target_module") or "").strip()
        bid = str(args.get("log_bundle_id") or "").strip()
        if mcp_client is not None and getattr(mcp_client, "is_remote", False):
            res = dict(
                mcp_client.call_tool(
                    "triage_issue_ticket",
                    {
                        "ticket_id": tid,
                        "symptom": symptom,
                        "target_module": mod_id,
                        "log_bundle_id": bid,
                    },
                )
            )
            if not allow_code:
                res["code_regression_hints"] = []
            return res
        custom_tickets = {
            str(t["ticket_id"]).upper(): t
            for t in (ctx.get("project_tickets") or [])
            if isinstance(t, dict) and t.get("ticket_id")
        }
        repo_override = ctx.get("rd_repo_root")
        return collect_issue_triage_evidence(
            ticket_id=tid or None,
            symptom=symptom or None,
            target_module=mod_id or None,
            log_bundle_id=bid or None,
            include_code_forensics=allow_code,
            repo_root=Path(str(repo_override)) if repo_override else None,
            custom_tickets=custom_tickets or None,
        )

    tool_hub.register(
        ToolDescriptor(
            full_name="boardops-diagnostics__triage_issue_ticket",
            plugin="boardops-diagnostics",
            short_name="triage_issue_ticket",
            description=(
                "针对测试/现网反馈问题单执行多源确定性取证（联合四类离线日志、目标与上联模块 OAM 光口与调试回显、"
                "主备区版本及芯片位域解码），返回结构化证据包供结合知识库定位缺陷根因。"
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "ticket_id": {
                        "type": "string",
                        "description": "问题单 ID（留空列出预置问题单，如 ISS-2026-0109 / ISS-2025-0814）",
                    },
                    "symptom": {"type": "string", "description": "可选自定义问题现象描述"},
                    "target_module": {
                        "type": "string",
                        "description": "可选目标模块 ID，如 RRU-01 / RRU-02 / HUB-01",
                    },
                    "log_bundle_id": {"type": "string", "description": "可选关联离线日志包 ID"},
                },
            },
            risk_level="read",
            trust_boundary="external",
            ui_renderer="issue_triage_card",
            source_kind="local_adapter",
            is_concurrency_safe=False,
            timeout_sec=30.0,
        ),
        _triage_ticket,
    )

    def _query_alarms(args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
        _ = ctx
        sid = str(args.get("scenario_id") or "").strip()
        if not sid:
            return {"ok": True, "available_scenarios": sorted(scenarios.keys())}
        sc = scenarios.get(sid)
        if sc is None:
            return {
                "ok": False,
                "error": f"未知故障场景 ID：{sid}",
                "available_scenarios": sorted(scenarios.keys())[:10],
            }
        summary = aggregate_alarm_storm(sc.events)
        return {
            "ok": True,
            "scenario_id": sid,
            "title": sc.title,
            "summary": summary.model_dump(mode="json"),
        }

    tool_hub.register(
        ToolDescriptor(
            full_name="boardops-diagnostics__query_board_alarms",
            plugin="boardops-diagnostics",
            short_name="query_board_alarms",
            description="查询并确定性去噪聚合单板告警风暴（按首现时间排序保留根因因果顺序，并提取寄存器快照）。",
            input_schema={
                "type": "object",
                "properties": {
                    "scenario_id": {
                        "type": "string",
                        "description": "单板故障场景 ID（留空则列出可用场景）",
                    },
                },
            },
            risk_level="read",
            source_kind="local_adapter",
        ),
        _query_alarms,
    )

    def _parse_reg(args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
        schema_id = str(args.get("schema_id") or "")
        hex_val = str(args.get("hex_value") or "")
        proj_reg_defs = ctx.get("project_register_defs") or []
        extra_schemas = register_def_records_to_schemas(proj_reg_defs) if proj_reg_defs else None
        if extra_schemas and schema_id in extra_schemas:
            parsed = parse_register_hex(
                schema_id, hex_val, extra_schemas=extra_schemas
            ).model_dump(mode="json")
        elif mcp_client is not None and getattr(mcp_client, "is_remote", False):
            parsed = dict(
                mcp_client.call_tool(
                    "parse_register_bits", {"schema_id": schema_id, "hex_value": hex_val}
                )
            )
        else:
            parsed = parse_register_hex(
                schema_id, hex_val, extra_schemas=extra_schemas
            ).model_dump(mode="json")
        return {"ok": True, "registers": [parsed], "summary": parsed}

    tool_hub.register(
        ToolDescriptor(
            full_name="boardops-diagnostics__parse_register_bits",
            plugin="boardops-diagnostics",
            short_name="parse_register_bits",
            description="确定性解析 7 颗 TI/Xilinx 硬件芯片寄存器的十六进制位域状态与异常标志（严禁心算位域）。",
            input_schema={
                "type": "object",
                "properties": {
                    "schema_id": {
                        "type": "string",
                        "description": "寄存器 Schema ID，如 TI_LMK04828_PLL_STATUS",
                    },
                    "hex_value": {"type": "string", "description": "十六进制寄存器读值，如 0x05"},
                },
                "required": ["schema_id", "hex_value"],
            },
            risk_level="read",
            ui_renderer="register_table",
            source_kind="local_adapter",
            is_concurrency_safe=True,
            timeout_sec=15.0,
        ),
        _parse_reg,
    )

    def _lookup_ft(args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
        _ = ctx
        dev = str(args.get("device") or "")
        code = str(args.get("alarm_code") or "")
        anomalies = [str(a) for a in (args.get("decoded_anomalies") or []) if str(a).strip()]
        mode_pin = str(args.get("mode_pin_meaning") or "")
        res = query_fault_tree(dev, code, anomalies, mode_pin_meaning=mode_pin)
        return {
            "ok": True,
            "fault_tree": res.model_dump(mode="json") if hasattr(res, "model_dump") else res,
        }

    tool_hub.register(
        ToolDescriptor(
            full_name="boardops-diagnostics__lookup_fault_tree",
            plugin="boardops-diagnostics",
            short_name="lookup_fault_tree",
            description="查询单板 7 大子系统（电源/时钟/FPGA/PHY/Retimer/I2C/传感）硬件拓扑因果故障树。",
            input_schema={
                "type": "object",
                "properties": {
                    "device": {
                        "type": "string",
                        "description": "器件名，如 PLL_LMK04828 / VR_TPS546D24A_CORE",
                    },
                    "alarm_code": {"type": "string", "description": "告警码"},
                    "decoded_anomalies": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "可选的已解码寄存器异常位域列表，用于精确命中细粒度故障树分支",
                    },
                    "mode_pin_meaning": {
                        "type": "string",
                        "description": "可选的 FPGA 启动模式引脚采样含义（如 JTAG (101)）",
                    },
                },
                "required": ["device", "alarm_code"],
            },
            risk_level="read",
            source_kind="local_adapter",
        ),
        _lookup_ft,
    )

    if diagnosis_agent is not None:

        def _run_diag(args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
            sid = str(args.get("scenario_id") or "")
            if sid not in scenarios:
                return {
                    "ok": False,
                    "error": f"未知故障场景 ID：{sid}，可选场景示例：{sorted(scenarios.keys())[:8]}",
                }
            acl = ctx.get("acl")
            rep = diagnosis_agent.diagnose(
                sid,
                provider=ctx.get("provider"),
                model=ctx.get("model"),
                require_approval=False,
                acl_context=acl,
            )
            return {
                "ok": True,
                "scenario_id": sid,
                "root_device": rep.diagnosis.root_device,
                "root_category": rep.diagnosis.root_category,
                "confidence": rep.diagnosis.confidence,
                "verified": rep.verified,
                "root_cause_summary": rep.diagnosis.root_cause_summary,
                "evidence_chain": rep.diagnosis.evidence_chain,
                "action_steps": rep.diagnosis.action_steps,
                "registers": rep.decoded_registers,
                "citations": [
                    {
                        "source_file": h["source_file"],
                        "page": h["page"],
                        "score": h.get("score", 0.0),
                        "text": h.get("excerpt", ""),
                    }
                    for h in rep.datasheet_hits
                ],
            }

        tool_hub.register(
            ToolDescriptor(
                full_name="boardops-diagnostics__run_board_diagnosis",
                plugin="boardops-diagnostics",
                short_name="run_board_diagnosis",
                description="组合确定性诊断工具：运行完整 7 节点 LangGraph 状态机（告警风暴去噪 + 位域解码 + 故障树 + 手册核验 + 4 规则防幻觉 Verifier）定位单板根因。",
                input_schema={
                    "type": "object",
                    "properties": {
                        "scenario_id": {
                            "type": "string",
                            "description": "内置仿真单板故障场景 ID，如 spi_bus_lockout",
                        },
                    },
                    "required": ["scenario_id"],
                },
                risk_level="read",
                source_kind="local_adapter",
                is_concurrency_safe=True,
                timeout_sec=45.0,
            ),
            _run_diag,
        )
