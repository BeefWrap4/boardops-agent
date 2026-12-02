"""BoardOps 硬件领域双插件适配器（`boardops-rag` 与 `boardops-diagnostics` 退化为零特权标准插件）。"""

from __future__ import annotations

from typing import Any

from boardops.auth.models import Principal
from boardops.harness.tool_hub import ToolDescriptor, ToolHub
from boardops.tools.fault_tree import query_fault_tree
from boardops.tools.register_tools import parse_register_hex


def register_boardops_domain_plugins(
    tool_hub: ToolHub,
    *,
    rag_engine: Any,
    diagnosis_agent: Any,
    mcp_client: Any,
    scenarios: dict[str, Any],
) -> None:
    """将硬件多源 RAG、寄存器位域解码、复合确定性诊断图与高危写工具注册为标准 ToolHub 工具。"""

    # ==================== 1. boardops-rag（严格只读） ====================
    if rag_engine is not None:

        def _search_datasheet(args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
            q = str(args.get("query") or "").strip()
            top_k = min(int(args.get("top_k") or 4), 8)
            acl = ctx.get("acl")
            hits = rag_engine.retrieve(q, top_k=top_k, use_reranker=False, acl_context=acl)
            cites = [
                {
                    "source_file": h.source_file,
                    "page": h.page,
                    "score": round(float(h.score), 4),
                    "section_title": getattr(h, "section_title", ""),
                    "text": h.child_text[:420],
                }
                for h in hits
            ]
            return {"ok": True, "hit_count": len(cites), "citations": cites}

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
            ),
            _search_datasheet,
        )

    # ==================== 2. boardops-diagnostics（受控读写 + 组合确定性诊断子图） ====================

    def _parse_reg(args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
        _ = ctx
        schema_id = str(args.get("schema_id") or "")
        hex_val = str(args.get("hex_value") or "")
        if mcp_client is not None and getattr(mcp_client, "is_remote", False):
            parsed = dict(mcp_client.call_tool("parse_register_bits", {"schema_id": schema_id, "hex_value": hex_val}))
        else:
            parsed = parse_register_hex(schema_id, hex_val).model_dump(mode="json")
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
                    "schema_id": {"type": "string", "description": "寄存器 Schema ID，如 TI_LMK04828_PLL_STATUS"},
                    "hex_value": {"type": "string", "description": "十六进制寄存器读值，如 0x05"},
                },
                "required": ["schema_id", "hex_value"],
            },
            risk_level="read",
            ui_renderer="register_table",
            source_kind="local_adapter",
        ),
        _parse_reg,
    )

    def _lookup_ft(args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
        _ = ctx
        dev = str(args.get("device") or "")
        code = str(args.get("alarm_code") or "")
        res = query_fault_tree(dev, code)
        return {"ok": True, "fault_tree": res.model_dump(mode="json") if hasattr(res, "model_dump") else res}

    tool_hub.register(
        ToolDescriptor(
            full_name="boardops-diagnostics__lookup_fault_tree",
            plugin="boardops-diagnostics",
            short_name="lookup_fault_tree",
            description="查询单板 7 大子系统（电源/时钟/FPGA/PHY/Retimer/I2C/传感）硬件拓扑因果故障树。",
            input_schema={
                "type": "object",
                "properties": {
                    "device": {"type": "string", "description": "器件名，如 PLL_LMK04828 / VR_TPS546D24A_CORE"},
                    "alarm_code": {"type": "string", "description": "告警码"},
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
                return {"ok": False, "error": f"未知故障场景 ID：{sid}，可选场景示例：{sorted(scenarios.keys())[:8]}"}
            acl = ctx.get("acl")
            rep = diagnosis_agent.diagnose(sid, require_approval=False, acl_context=acl)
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
                        "scenario_id": {"type": "string", "description": "内置仿真单板故障场景 ID，如 spi_bus_lockout"},
                    },
                    "required": ["scenario_id"],
                },
                risk_level="read",
                source_kind="local_adapter",
            ),
            _run_diag,
        )

    # 3 个高危硬件写工具（risk_level="write"，严禁适配器内自签令牌，必须由服务端审批恢复接口签发注入）
    def _make_hw_write_handler(short_name: str):
        def _handler(args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
            principal: Principal = ctx["principal"]
            target = str(args.get("target_device") or "PLL_LMK04828")
            tok = str(ctx.get("approval_token") or "").strip()
            approved_by = str(ctx.get("approved_by") or "").strip()
            tid = str(ctx.get("approval_thread_id") or ctx.get("session_id") or "")
            idem = str(ctx.get("idempotency_key") or "").strip()
            if not tok or not approved_by or not idem:
                return {
                    "ok": False,
                    "authorized": False,
                    "executed": False,
                    "error": "拒绝执行：高危硬件写工具必须持有服务端人工 HITL 审批恢复阶段签发的 HMAC 审批令牌与幂等键。",
                }
            approver_role = str(ctx.get("approver_role") or principal.role)
            payload = {
                "target_device": target,
                "thread_id": tid,
                "idempotency_key": idem,
                "role": "oncall_admin" if approver_role in ("oncall_admin", "platform_admin") else "viewer",
                "approval_token": tok,
            }
            if mcp_client is not None:
                return dict(mcp_client.call_tool(short_name, payload))
            return {
                "ok": True,
                "authorized": True,
                "executed": True,
                "action": short_name,
                "target_device": target,
                "approved_by": approved_by,
                "post_check": "VERIFIED",
            }

        return _handler

    for w_name, w_desc in (
        ("sim_unlock_spi_lock", "解除单板时钟芯片（如 LMK04828）SPI 写保护锁并校验 PLL_LOCKED 状态（高危写操作，强制对话内审批）。"),
        ("sim_reset_power_rail", "受控复位指定电源轨并复测 PGOOD 时序（高危写操作，强制对话内审批）。"),
        ("sim_retimer_cdr_retrain", "触发 12.5G SerDes Retimer CDR 重训练并校验眼图锁定（高危写操作，强制对话内审批）。"),
    ):
        tool_hub.register(
            ToolDescriptor(
                full_name=f"boardops-diagnostics__{w_name}",
                plugin="boardops-diagnostics",
                short_name=w_name,
                description=w_desc,
                input_schema={
                    "type": "object",
                    "properties": {
                        "target_device": {"type": "string", "description": "目标受控硬件器件名"},
                    },
                    "required": ["target_device"],
                },
                risk_level="write",
                source_kind="local_adapter",
            ),
            _make_hw_write_handler(w_name),
        )
