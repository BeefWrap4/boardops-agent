"""LangGraph 显式状态机编排：将硬件诊断流程编译为可控有向图（带条件边自修复与最大步数防死循环）。"""

from __future__ import annotations

import time
from typing import Literal

from langgraph.graph import END, START, StateGraph

from boardops.agent.nodes import build_agent_nodes
from boardops.agent.state import DiagnosisReport, DiagnosisState, StructuredDiagnosis, TraceStep
from boardops.llm.client import LLMGateway, ProviderName
from boardops.rag.hybrid_v2 import HybridRAGv2
from boardops.simulator.board_sim import BoardScenario


def _route_after_verification(
    state: DiagnosisState,
) -> Literal["end", "retry", "escalate"]:
    """条件路由边：核验通过 -> 结束；未通过且未超重试上限 -> 自修复重试；否则 -> 安全转人工。"""
    if state.get("verified", False):
        return "end"
    retry_count = int(state.get("retry_count") or 0)
    max_retries = int(state.get("max_retries") or 1)
    if retry_count <= max_retries:
        return "retry"
    return "escalate"


class BoardDiagnosisAgent:
    """单板告警根因诊断 Agent 封装类（内置已编译的 LangGraph 状态机）。"""

    def __init__(
        self,
        *,
        scenarios: dict[str, BoardScenario] | None = None,
        rag_engine: HybridRAGv2 | None = None,
        llm_gateway: LLMGateway | None = None,
    ) -> None:
        nodes = build_agent_nodes(
            scenarios=scenarios,
            rag_engine=rag_engine,
            llm_gateway=llm_gateway,
        )
        builder = StateGraph(DiagnosisState)
        for name, fn in nodes.items():
            builder.add_node(name, fn)

        # 主干确定性 + 检索 + 推理 + 核验流水线
        builder.add_edge(START, "triage_and_denoise")
        builder.add_edge("triage_and_denoise", "inspect_hardware_state")
        builder.add_edge("inspect_hardware_state", "retrieve_datasheet")
        builder.add_edge("retrieve_datasheet", "synthesize_diagnosis")
        builder.add_edge("synthesize_diagnosis", "verify_diagnosis")

        # 防幻觉条件分支：通过结束 / 带纠错提示回路自修复 / 超限转人工降级
        builder.add_conditional_edges(
            "verify_diagnosis",
            _route_after_verification,
            {
                "end": END,
                "retry": "synthesize_diagnosis",
                "escalate": "escalate_to_human",
            },
        )
        builder.add_edge("escalate_to_human", END)
        self._graph = builder.compile()

    def diagnose(
        self,
        scenario_id: str,
        *,
        provider: ProviderName | None = None,
        model: str | None = None,
        max_retries: int = 1,
    ) -> DiagnosisReport:
        """执行端到端状态机诊断并返回强类型 DiagnosisReport。"""
        t0 = time.perf_counter()
        final_state = self._graph.invoke(
            {
                "scenario_id": scenario_id,
                "provider": provider,
                "model": model,
                "max_retries": max_retries,
                "trace": [],
            }
        )
        total_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        diag = StructuredDiagnosis.model_validate(final_state["diagnosis"])
        trace_steps = [TraceStep.model_validate(t) for t in final_state.get("trace", [])]

        return DiagnosisReport(
            scenario_id=scenario_id,
            scenario_title=str(final_state.get("scenario_title", "")),
            provider=str(final_state.get("used_provider", "local")),
            model=str(final_state.get("used_model", "")),
            verified=bool(final_state.get("verified", False)),
            retry_count=int(final_state.get("retry_count", 0)),
            verification_errors=list(final_state.get("verification_errors") or []),
            diagnosis=diag,
            alarm_summary=dict(final_state.get("alarm_summary") or {}),
            decoded_registers=list(final_state.get("decoded_registers") or []),
            fault_tree_hint=dict(final_state.get("fault_tree_hint") or {}),
            datasheet_hits=list(final_state.get("datasheet_hits") or []),
            trace=trace_steps,
            total_latency_ms=total_ms,
        )
