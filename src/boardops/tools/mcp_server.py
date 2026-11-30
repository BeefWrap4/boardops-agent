"""BoardOps-Agent 标准 MCP 2.x 工具服务端（Model Context Protocol）。

通过官方 mcp 2.x SDK (`MCPServer`) 将 4 个核心硬件诊断工具以标准协议暴露出去：
1. query_board_alarms        : 获取单板仿真告警日志并执行确定性风暴去噪聚合
2. parse_register_bits       : 十六进制寄存器位域精确解析（杜绝大模型算错位域）
3. lookup_fault_tree         : 查询单板器件拓扑依赖与确定性故障树排查路径
4. search_hardware_datasheet : 调用 V2a 混合 RAG（Recall@5=100%, P95=39ms）检索真实 TI 手册

启动方式（供 Antigravity / Claude Desktop 等 MCP 客户端接入）：
    uv run --extra agent python -m boardops.tools.mcp_server
"""

from __future__ import annotations

from typing import Any

from mcp.server.mcpserver import MCPServer

from boardops.rag.hybrid_v2 import HybridRAGv2
from boardops.simulator.board_sim import aggregate_alarm_storm, build_builtin_scenarios
from boardops.tools.fault_tree import query_fault_tree
from boardops.tools.register_tools import parse_register_hex

mcp = MCPServer("boardops-hardware-tools")

_SCENARIOS = build_builtin_scenarios()
_RAG_V2: HybridRAGv2 | None = None


def _get_rag_v2() -> HybridRAGv2:
    global _RAG_V2
    if _RAG_V2 is None:
        _RAG_V2 = HybridRAGv2()
    return _RAG_V2


@mcp.tool()
def query_board_alarms(scenario_id: str) -> dict[str, Any]:
    """查询指定单板场景的原始告警日志，并返回确定性去噪、按首现时间排序的告警摘要。"""
    scenario = _SCENARIOS.get(scenario_id)
    if not scenario:
        return {"error": f"未知场景 ID: {scenario_id}", "available": sorted(_SCENARIOS)}
    summary = aggregate_alarm_storm(scenario.events)
    return {
        "scenario_id": scenario.scenario_id,
        "title": scenario.title,
        "summary": summary.model_dump(mode="json"),
    }


@mcp.tool()
def parse_register_bits(schema_id: str, hex_value: str) -> dict[str, Any]:
    """按芯片公开位域表精确解析十六进制寄存器值，输出每个 bit 的状态与异常清单。"""
    result = parse_register_hex(schema_id, hex_value)
    return result.model_dump(mode="json")


@mcp.tool()
def lookup_fault_tree(
    primary_device: str,
    primary_alarm_code: str,
    decoded_anomalies: list[str],
    mode_pin_meaning: str = "",
) -> dict[str, Any]:
    """根据首因器件、告警码和异常位域，查询单板拓扑影响范围与标准硬件排障路径。"""
    hint = query_fault_tree(
        primary_device,
        primary_alarm_code,
        decoded_anomalies,
        mode_pin_meaning=mode_pin_meaning,
    )
    return hint.model_dump(mode="json")


@mcp.tool()
def search_hardware_datasheet(
    query: str,
    top_k: int = 3,
    doc_types: list[str] | None = None,
    subsystems: list[str] | None = None,
) -> list[dict[str, Any]]:
    """调用 V2a 多源混合 RAG（支持 7 种文档格式与子系统元数据过滤）检索芯片手册与工程文档。"""
    hits = _get_rag_v2().retrieve(
        query,
        top_k=top_k,
        use_reranker=False,
        doc_types=doc_types,
        subsystems=subsystems,
    )
    return [
        {
            "source_file": h.source_file,
            "doc_type": h.doc_type,
            "subsystem": h.subsystem,
            "source_locator": h.source_locator,
            "page": h.page,
            "section_title": h.section_title,
            "score": h.score,
            "excerpt": h.child_text[:800],
        }
        for h in hits
    ]


if __name__ == "__main__":
    mcp.run()
