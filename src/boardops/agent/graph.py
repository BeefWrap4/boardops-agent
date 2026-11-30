"""LangGraph 显式状态机编排：将硬件诊断流程编译为可控有向图（带条件边自修复与最大步数防死循环）。"""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from typing import Any, Literal

from langgraph.graph import END, START, StateGraph

from boardops.agent.nodes import build_agent_nodes
from boardops.agent.state import DiagnosisReport, DiagnosisState, StructuredDiagnosis, TraceStep
from boardops.llm.client import LLMGateway, ProviderName
from boardops.ops.trace_store import TraceAndMemoryStore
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
    """单板告警根因诊断 Agent 封装类（支持同步执行、LangGraph 原生 SSE 节点流式推送、多轮追问记忆）。"""

    def __init__(
        self,
        *,
        scenarios: dict[str, BoardScenario] | None = None,
        rag_engine: HybridRAGv2 | None = None,
        llm_gateway: LLMGateway | None = None,
    ) -> None:
        self._rag_engine = rag_engine
        self._llm = llm_gateway or LLMGateway()
        nodes = build_agent_nodes(
            scenarios=scenarios,
            rag_engine=rag_engine,
            llm_gateway=self._llm,
        )
        builder = StateGraph(DiagnosisState)
        for name, fn in nodes.items():
            builder.add_node(name, fn)

        builder.add_edge(START, "triage_and_denoise")
        builder.add_edge("triage_and_denoise", "inspect_hardware_state")
        builder.add_edge("inspect_hardware_state", "retrieve_datasheet")
        builder.add_edge("retrieve_datasheet", "synthesize_diagnosis")
        builder.add_edge("synthesize_diagnosis", "verify_diagnosis")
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

    def _state_to_report(
        self,
        scenario_id: str,
        final_state: dict[str, Any],
        total_ms: float,
    ) -> DiagnosisReport:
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

    def diagnose(
        self,
        scenario_id: str,
        *,
        provider: ProviderName | None = None,
        model: str | None = None,
        max_retries: int = 1,
    ) -> DiagnosisReport:
        """同步执行端到端状态机诊断并返回强类型 DiagnosisReport。"""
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
        return self._state_to_report(
            scenario_id,
            dict(final_state),
            round((time.perf_counter() - t0) * 1000.0, 2),
        )

    def diagnose_stream(
        self,
        scenario_id: str,
        *,
        provider: ProviderName | None = None,
        model: str | None = None,
        max_retries: int = 1,
    ) -> Iterator[dict[str, Any]]:
        """基于 LangGraph 原生 .stream(stream_mode='updates') 逐节点实时推送 SSE 状态事件。"""
        t0 = time.perf_counter()
        merged_state: dict[str, Any] = {
            "scenario_id": scenario_id,
            "provider": provider,
            "model": model,
            "max_retries": max_retries,
            "trace": [],
        }

        for update_chunk in self._graph.stream(merged_state, stream_mode="updates"):
            for node_name, node_delta in update_chunk.items():
                if isinstance(node_delta, dict):
                    merged_state.update(node_delta)
                    trace_list = node_delta.get("trace") or []
                    latest_step = trace_list[-1] if trace_list else None
                    yield {
                        "event": "node_update",
                        "node": node_name,
                        "trace_step": latest_step,
                    }

        report = self._state_to_report(
            scenario_id,
            merged_state,
            round((time.perf_counter() - t0) * 1000.0, 2),
        )
        yield {"event": "done", "report": report.model_dump(mode="json")}

    def followup(
        self,
        session_id: str,
        question: str,
        memory_store: TraceAndMemoryStore,
        *,
        provider: ProviderName | None = None,
        model: str | None = None,
    ) -> dict[str, Any]:
        """基于 SQLite 长短期记忆裁剪的多轮故障追问（保留诊断背景锚点 + 最近多轮对话 + 实时手册检索）。"""
        history = memory_store.get_trimmed_history(session_id, max_chars=3200, max_recent_turns=8)
        extra_docs: list[dict[str, Any]] = []
        if self._rag_engine is not None:
            try:
                hits = self._rag_engine.retrieve(question, top_k=2, use_reranker=False)
                extra_docs = [
                    {
                        "source": f"[{h.source_file} P.{h.page}]",
                        "excerpt": h.child_text[:600],
                    }
                    for h in hits
                ]
            except (RuntimeError, ValueError, OSError):
                extra_docs = []

        history_text = "\n".join(f"[{t.role.upper()}] {t.content}" for t in history)
        prompt = (
            f"会话历史与初始硬件诊断上下文：\n{history_text}\n\n"
            f"补充芯片手册参考：{json.dumps(extra_docs, ensure_ascii=False)}\n\n"
            f"工程师追问：{question}\n"
            "请结合上述诊断上下文与手册片段，用简洁、可操作的中文给出后续排查建议（禁止编造寄存器值）："
        )
        resp = self._llm.generate(
            prompt,
            system_instruction="你是资深硬件单板故障诊断工程师，擅长承接历史诊断结论回答后续排查追问。",
            provider=provider,
            model=model,
            temperature=0.1,
            max_tokens=1024,
            disable_thinking=True,
        )
        memory_store.append_turn(session_id, "user", question)
        memory_store.append_turn(session_id, "assistant", resp.text)
        return {
            "session_id": session_id,
            "answer": resp.text,
            "provider": resp.provider,
            "model": resp.model,
            "latency_ms": resp.latency_ms,
            "history_turns_used": len(history),
            "datasheet_refs": [d["source"] for d in extra_docs],
        }
