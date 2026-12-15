"""LangGraph 诊断状态机数据结构定义（类比嵌入式有限状态机 FSM 的全局上下文结构体）。"""

from __future__ import annotations

from typing import Any, Literal, TypedDict

from pydantic import BaseModel, Field


class TraceStep(BaseModel):
    """单个状态机节点的执行轨迹（供 API 返回和后续前端可视化展示）。"""

    node: str
    status: Literal["ok", "warn", "retry", "escalated", "pending_approval"]
    latency_ms: float
    summary: str


class StructuredDiagnosis(BaseModel):
    """LLM 综合推理后输出的结构化诊断报告（严格校验字段类型）。"""

    root_device: str = Field(
        description="定位到的根因器件名，证据不足时填 UNKNOWN_INSUFFICIENT_EVIDENCE"
    )
    root_category: str = Field(description="标准故障分类枚举值")
    confidence: Literal["HIGH", "MEDIUM", "LOW"] = "MEDIUM"
    escalate_to_human: bool = Field(
        default=False,
        description="当证据不足或存在冲突时必须设为 true，转人工硬件工程师复测",
    )
    root_cause_summary: str = Field(description="简洁清晰的中文根因结论")
    evidence_chain: list[str] = Field(default_factory=list, description="支撑根因的逐条因果证据链")
    action_steps: list[str] = Field(
        default_factory=list, description="可执行的软件/硬件排查修复步骤"
    )
    citations: list[str] = Field(
        default_factory=list,
        description="引用的芯片手册出处列表，严格格式如 '[ti_lmk04828_datasheet.pdf P.48]'",
    )


class DiagnosisReport(BaseModel):
    """最终对外返回的完整诊断结果（含结构化结论、Verifier 核验状态、原始工具证据、人工审批状态与轨迹）。"""

    scenario_id: str
    scenario_title: str
    provider: str
    model: str
    verified: bool
    retry_count: int
    verification_errors: list[str] = Field(default_factory=list)
    diagnosis: StructuredDiagnosis
    alarm_summary: dict[str, Any]
    decoded_registers: list[dict[str, Any]]
    fault_tree_hint: dict[str, Any]
    datasheet_hits: list[dict[str, Any]]
    trace: list[TraceStep]
    total_latency_ms: float
    thread_id: str | None = None
    status: Literal["completed", "pending_approval", "rejected", "failed"] = "completed"
    pending_approval: dict[str, Any] | None = None
    remediation_result: dict[str, Any] | None = None


class DiagnosisState(TypedDict, total=False):
    """LangGraph 状态机在各节点之间传递的共享状态字典。"""

    # 输入参数
    scenario_id: str
    scenario_title: str
    thread_id: str
    session_id: str
    provider: str | None
    model: str | None
    max_retries: int
    require_approval: bool
    acl_context: dict[str, Any] | None

    # 确定性工具节点采集的客观硬件证据
    alarm_summary: dict[str, Any]
    decoded_registers: list[dict[str, Any]]
    fault_tree_hint: dict[str, Any]
    datasheet_hits: list[dict[str, Any]]

    # LLM 生成与 Verifier 核验状态
    raw_llm_output: str
    used_provider: str
    used_model: str
    diagnosis: dict[str, Any] | None
    verified: bool
    verification_errors: list[str]
    retry_count: int

    # 高危写操作人工审批与执行结果（LangGraph Checkpoint 持久化字段）
    pending_approval: dict[str, Any] | None
    remediation_result: dict[str, Any] | None

    # 全链路节点执行轨迹
    trace: list[dict[str, Any]]
