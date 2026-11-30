"""第 3 周 LangGraph 诊断 Agent、Verifier 自修复闭环与 MCP 2.x 工具服务端离线单元测试。"""

from __future__ import annotations

import json

from boardops.agent.graph import BoardDiagnosisAgent
from boardops.agent.nodes import extract_json_payload
from boardops.llm.client import LLMResponse
from boardops.simulator.board_sim import build_builtin_scenarios
from boardops.tools.mcp_server import (
    lookup_fault_tree,
    mcp,
    parse_register_bits,
    query_board_alarms,
)


class ScriptedLLM:
    """按预设剧本依次返回结果的 Mock LLM（用于精确验证正常通过、幻觉拦截自修复、超限转人工三条分支）。"""

    def __init__(self, responses: list[str]) -> None:
        self.responses = responses
        self.calls = 0
        self.last_prompt = ""

    def generate(self, prompt: str, **kwargs: object) -> LLMResponse:
        self.last_prompt = prompt
        idx = min(self.calls, len(self.responses) - 1)
        self.calls += 1
        return LLMResponse(
            text=self.responses[idx],
            provider="local",
            model="scripted-mock",
            latency_ms=15.0,
            total_tokens=120,
        )


def test_ten_builtin_scenarios_and_mcp_tools() -> None:
    scenarios = build_builtin_scenarios()
    assert len(scenarios) == 30
    assert mcp.name == "boardops-hardware-tools"

    alarm_res = query_board_alarms("pll_unlock_cascade")
    assert alarm_res["summary"]["first_abnormal_event"]["device"] == "PLL_LMK04828"

    reg_res = parse_register_bits("XILINX_7SERIES_CONFIG_STAT", "0x00001500")
    assert any(f["name"] == "MODE_PINS" and "JTAG" in f["meaning"] for f in reg_res["fields"])

    ft_res = lookup_fault_tree(
        "FPGA_XC7K",
        "FPGA_BOOT_STALLED",
        ["DONE[14]=0 (LOW (Not Configured))"],
        mode_pin_meaning="JTAG (101)",
    )
    assert ft_res["suspected_category"] == "BOOT_MODE_STRAPPING_ERROR"


def test_extract_json_strips_qwen3_think_block() -> None:
    raw = (
        "<think>先分析一下 0x5C 的位域...</think>\n"
        '```json\n{"root_device": "PLL_LMK04828", "root_category": "REF_CLOCK_LOSS"}\n```'
    )
    obj = extract_json_payload(raw)
    assert obj["root_device"] == "PLL_LMK04828"


def test_verifier_catches_hallucination_and_self_repairs() -> None:
    """核心防幻觉测试：第 1 次故意编造不存在的 0xDEAD 和假页码 P.999 -> Verifier 拦截 -> 带着纠错反馈重试成功。"""
    bad_attempt = json.dumps(
        {
            "root_device": "PLL_LMK04828",
            "root_category": "REF_CLOCK_LOSS",
            "confidence": "HIGH",
            "escalate_to_human": False,
            "root_cause_summary": "寄存器 0xDEAD 显示失锁 [ti_lmk04828_datasheet.pdf P.999]",
            "evidence_chain": ["读到虚假值 0xDEAD"],
            "action_steps": ["检查参考时钟"],
            "citations": ["[ti_lmk04828_datasheet.pdf P.999]"],
        },
        ensure_ascii=False,
    )
    good_attempt = json.dumps(
        {
            "root_device": "PLL_LMK04828",
            "root_category": "REF_CLOCK_LOSS",
            "confidence": "HIGH",
            "escalate_to_human": False,
            "root_cause_summary": "PLL_LMK04828 状态寄存器 0x5C 显示参考时钟全丢导致级联失锁。",
            "evidence_chain": ["PLL_REF_LOS 最早发生且 0x5C 解码 CLKIN_SEL=NONE_VALID"],
            "action_steps": ["用示波器检测 CLKin0/1/2 输入时钟"],
            "citations": [],
        },
        ensure_ascii=False,
    )
    mock_llm = ScriptedLLM([bad_attempt, good_attempt])
    agent = BoardDiagnosisAgent(rag_engine=None, llm_gateway=mock_llm)  # type: ignore[arg-type]

    report = agent.diagnose("pll_unlock_cascade", max_retries=1)
    assert mock_llm.calls == 2
    assert "0xdead" in mock_llm.last_prompt.lower()
    assert report.verified is True
    assert report.retry_count == 1
    assert report.diagnosis.root_category == "REF_CLOCK_LOSS"


def test_verifier_escalates_safely_when_max_retries_exceeded() -> None:
    """当模型持续输出幻觉时，状态机必须在 max_retries 后安全降级转人工，绝不死循环。"""
    always_bad = json.dumps(
        {
            "root_device": "FPGA_XC7K",
            "root_category": "BITSTREAM_CRC_ERROR",
            "confidence": "HIGH",
            "escalate_to_human": False,
            "root_cause_summary": "编造寄存器 0xBEEF",
            "evidence_chain": ["0xBEEF 异常"],
            "action_steps": ["重启"],
            "citations": [],
        },
        ensure_ascii=False,
    )
    mock_llm = ScriptedLLM([always_bad])
    agent = BoardDiagnosisAgent(rag_engine=None, llm_gateway=mock_llm)  # type: ignore[arg-type]

    report = agent.diagnose("fpga_crc_bitstream_fail", max_retries=1)
    assert mock_llm.calls == 2
    assert report.verified is False
    assert report.diagnosis.escalate_to_human is True
    assert report.trace[-1].node == "escalate_to_human"


def test_insufficient_evidence_scenario_enforces_human_escalation() -> None:
    """证据不足陷阱场景：要求正确识别为 INSUFFICIENT_EVIDENCE 并转人工排查。"""
    proper_escalation = json.dumps(
        {
            "root_device": "UNKNOWN_INSUFFICIENT_EVIDENCE",
            "root_category": "INSUFFICIENT_EVIDENCE",
            "confidence": "LOW",
            "escalate_to_human": True,
            "root_cause_summary": "当前仅见偶发 SerDes 误码且无寄存器快照，证据不足以定界硬故障，需人工复测。",
            "evidence_chain": ["底层 PMIC/PLL/FPGA 均正常，无异常寄存器 Dump"],
            "action_steps": ["抓取 SerDes PCS/PMA 状态并用示波器测眼图"],
            "citations": [],
        },
        ensure_ascii=False,
    )
    mock_llm = ScriptedLLM([proper_escalation])
    agent = BoardDiagnosisAgent(rag_engine=None, llm_gateway=mock_llm)  # type: ignore[arg-type]

    report = agent.diagnose("ambiguous_intermittent_serdes")
    assert report.verified is True
    assert report.diagnosis.root_category == "INSUFFICIENT_EVIDENCE"
    assert report.diagnosis.escalate_to_human is True
