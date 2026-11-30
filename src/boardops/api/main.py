"""BoardOps-Agent FastAPI 后端服务入口（第 1 周基础调试接口，启动后访问 /docs 可视化测试）。"""

from __future__ import annotations

import json
import threading
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Annotated, Any

from fastapi import FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel

from boardops.agent.graph import BoardDiagnosisAgent
from boardops.agent.state import DiagnosisReport
from boardops.config import get_settings
from boardops.llm.client import LLMGateway, LLMResponse, ProviderName
from boardops.ops.guardrails import GuardrailCheckResult, run_input_guardrail
from boardops.ops.trace_store import TraceAndMemoryStore, TraceRecord
from boardops.rag.baseline import BaselineRAG, IngestReport, RagAnswer, create_qdrant_client
from boardops.rag.hybrid_v2 import HybridRAGv2
from boardops.rag.multimodal import (
    DATASHEET_DIAGRAM_PRESETS,
    MultimodalAnalysisResult,
    MultimodalHardwareAnalyzer,
    load_preset_png_bytes,
)
from boardops.simulator.board_sim import (
    AlarmStormSummary,
    aggregate_alarm_storm,
    build_builtin_scenarios,
)
from boardops.tools.register_tools import (
    RegisterParseResult,
    list_register_schemas,
    parse_register_hex,
)

# 初始化 FastAPI 应用实例，会自动生成 OpenAPI/Swagger 交互文档（/docs）
app = FastAPI(
    title="BoardOps-Agent API",
    version="1.0.0",
    description="面向硬件单板的私有化芯片手册问答与告警根因诊断平台（V2 混合检索 + LangGraph SSE Agent + 安全护栏 + Trace 审计）",
)

PROJECT_ROOT = Path(__file__).resolve().parents[3]
UI_INDEX_PATH = PROJECT_ROOT / "ui" / "index.html"
REPORTS_DIR = PROJECT_ROOT / "eval" / "reports"

# 启动时在内存中加载内置仿真场景；V1/V2 RAG 与诊断 Agent 共享 Qdrant 客户端与 SQLite Trace 存储
SCENARIOS = build_builtin_scenarios()
_QDRANT_SINGLETON: tuple[object, str] | None = None
_RAG_V1_ENGINE: BaselineRAG | None = None
_RAG_V2_ENGINE: HybridRAGv2 | None = None
_DIAGNOSIS_AGENT: BoardDiagnosisAgent | None = None
_TRACE_STORE: TraceAndMemoryStore | None = None
# 并发背压信号量：防止突发大量推理请求直接打爆本地 GPU 显存队列
_LLM_SEMAPHORE = threading.BoundedSemaphore(get_settings().max_concurrent_llm_requests)
_DEMO_RATE_LOCK = threading.Lock()
_DEMO_IP_BUCKETS: dict[str, deque[float]] = defaultdict(deque)


def _enforce_demo_rate_limit(request: Request) -> None:
    """Cloud Run 公开演示模式按来源 IP 施加滑动窗口限流，防止公网刷爆云端 LLM 配额。"""
    settings = get_settings()
    if not settings.demo_mode:
        return
    xff = request.headers.get("x-forwarded-for", "")
    client_ip = xff.split(",")[0].strip() if xff else (request.client.host if request.client else "unknown")
    now = time.time()
    cutoff = now - 3600.0
    with _DEMO_RATE_LOCK:
        bucket = _DEMO_IP_BUCKETS[client_ip]
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        if len(bucket) >= settings.demo_rate_limit_per_hour:
            raise HTTPException(
                status_code=429,
                detail=f"公开演示环境限流：每小时最多 {settings.demo_rate_limit_per_hour} 次实时大模型推理（确定性解码器与评测看板不限次）。",
            )
        bucket.append(now)


def _get_shared_qdrant():
    global _QDRANT_SINGLETON
    if _QDRANT_SINGLETON is None:
        _QDRANT_SINGLETON = create_qdrant_client(get_settings())
    return _QDRANT_SINGLETON


def get_rag_engine() -> BaselineRAG:
    """获取进程内单例 V1 BaselineRAG 引擎。"""
    global _RAG_V1_ENGINE
    if _RAG_V1_ENGINE is None:
        client, mode = _get_shared_qdrant()
        _RAG_V1_ENGINE = BaselineRAG(qdrant_client=client, qdrant_mode=mode)  # type: ignore[arg-type]
    return _RAG_V1_ENGINE


def get_rag_v2_engine() -> HybridRAGv2:
    """获取进程内单例 V2 HybridRAGv2 引擎（结构化表格 + Dense/BM25 RRF + BGE Rerank）。"""
    global _RAG_V2_ENGINE
    if _RAG_V2_ENGINE is None:
        client, mode = _get_shared_qdrant()
        _RAG_V2_ENGINE = HybridRAGv2(qdrant_client=client, qdrant_mode=mode)  # type: ignore[arg-type]
    return _RAG_V2_ENGINE


def get_diagnosis_agent() -> BoardDiagnosisAgent:
    """获取进程内单例 LangGraph 单板告警诊断 Agent。"""
    global _DIAGNOSIS_AGENT
    if _DIAGNOSIS_AGENT is None:
        _DIAGNOSIS_AGENT = BoardDiagnosisAgent(
            scenarios=SCENARIOS,
            rag_engine=get_rag_v2_engine(),
        )
    return _DIAGNOSIS_AGENT


def get_trace_store() -> TraceAndMemoryStore:
    """获取进程内单例 SQLite Trace 审计与多轮会话记忆存储。"""
    global _TRACE_STORE
    if _TRACE_STORE is None:
        _TRACE_STORE = TraceAndMemoryStore(get_settings().trace_db_path)
    return _TRACE_STORE


def _format_sse(event_name: str, payload: dict[str, Any]) -> str:
    """编码标准 Server-Sent Events (SSE) 帧。"""
    return f"event: {event_name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


class RegisterParseRequest(BaseModel):
    """寄存器解码接口请求体（FastAPI 自动按此模型校验入参 JSON）。"""

    schema_id: str
    hex_value: str


class LLMPingRequest(BaseModel):
    """模型网关连通性测试请求体。"""

    prompt: str = "用一句话说明什么是锁相环（PLL）失锁。"
    provider: ProviderName | None = None
    model: str | None = None


class ScenarioPreprocessResponse(BaseModel):
    """告警预处理接口返回体：包含降噪后的告警摘要 + 自动解码出的异常寄存器清单。"""

    scenario_id: str
    title: str
    storm_summary: AlarmStormSummary
    decoded_registers: list[RegisterParseResult]


@app.get("/health")
def health() -> dict[str, str | bool]:
    """健康检查接口：查看当前默认模型后端及 Gemini Key 配置状态。"""
    settings = get_settings()
    return {
        "status": "ok",
        "default_provider": settings.default_llm_provider,
        "local_model": settings.local_llm_model,
        "gemini_configured": bool(settings.gemini_api_key),
        "demo_mode": settings.demo_mode,
    }


@app.get("/tools/register-schemas")
def get_register_schemas() -> list[dict[str, str | int]]:
    """查询系统已支持的芯片寄存器位域模板列表。"""
    return list_register_schemas()


@app.post("/tools/parse-register", response_model=RegisterParseResult)
def api_parse_register(req: RegisterParseRequest) -> RegisterParseResult:
    """精确解析十六进制寄存器值，输出每个位域含义及异常清单。"""
    try:
        return parse_register_hex(req.schema_id, req.hex_value)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/sim/scenarios")
def list_scenarios() -> list[dict[str, str | int]]:
    """列出所有内置单板故障仿真场景。"""
    return [
        {
            "scenario_id": s.scenario_id,
            "title": s.title,
            "description": s.description,
            "raw_event_count": len(s.events),
        }
        for s in SCENARIOS.values()
    ]


@app.get("/sim/scenarios/{scenario_id}/preprocess", response_model=ScenarioPreprocessResponse)
def preprocess_scenario(scenario_id: str) -> ScenarioPreprocessResponse:
    """对指定故障场景执行确定性预处理：告警风暴去噪聚合 + 自动解析附带寄存器快照。"""
    scenario = SCENARIOS.get(scenario_id)
    if not scenario:
        raise HTTPException(status_code=404, detail=f"Scenario '{scenario_id}' not found.")

    summary = aggregate_alarm_storm(scenario.events)
    decoded: list[RegisterParseResult] = []
    for cluster in summary.clusters:
        if cluster.register_schema and cluster.register_hex:
            decoded.append(parse_register_hex(cluster.register_schema, cluster.register_hex))

    return ScenarioPreprocessResponse(
        scenario_id=scenario.scenario_id,
        title=scenario.title,
        storm_summary=summary,
        decoded_registers=decoded,
    )


@app.post("/llm/ping", response_model=LLMResponse)
def llm_ping(req: LLMPingRequest) -> LLMResponse:
    """测试本地 Ollama/vLLM 或云端 Gemini 模型网关是否连通，并返回耗时与 Token 统计。"""
    gateway = LLMGateway()
    try:
        return gateway.generate(req.prompt, provider=req.provider, model=req.model)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"LLM call failed: {exc}") from exc


class RagIngestRequest(BaseModel):
    """V1 手册入库参数。"""

    chunk_size: int = 800
    chunk_overlap: int = 120
    recreate: bool = True


class RagQueryRequest(BaseModel):
    """V1 手册问答请求体。"""

    question: str
    top_k: int = 5
    provider: ProviderName | None = None
    model: str | None = None


@app.post("/rag/ingest", response_model=IngestReport)
def rag_ingest(req: RagIngestRequest) -> IngestReport:
    """扫描 data/datasheets/*.pdf 并写入 Qdrant 向量库（V1 固定切片 + bge-m3）。"""
    try:
        return get_rag_engine().ingest_directory(
            chunk_size=req.chunk_size,
            chunk_overlap=req.chunk_overlap,
            recreate=req.recreate,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"RAG ingest failed: {exc}") from exc


@app.post("/rag/query", response_model=RagAnswer)
def rag_query(req: RagQueryRequest) -> RagAnswer:
    """基于 V1 Baseline RAG 检索芯片手册并生成带页码溯源的回答。"""
    try:
        return get_rag_engine().query(
            req.question,
            top_k=req.top_k,
            provider=req.provider,
            model=req.model,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"RAG query failed: {exc}") from exc


class RagV2IngestRequest(BaseModel):
    """V2 结构化混合检索入库参数。"""

    max_chunk_chars: int = 1000
    max_table_chars: int = 2400
    recreate: bool = True


class RagV2QueryRequest(BaseModel):
    """V2 混合检索 + 多源过滤 + 精排问答请求体。"""

    question: str
    top_k: int = 5
    use_reranker: bool = False
    use_cache: bool = True
    doc_types: list[str] | None = None
    subsystems: list[str] | None = None
    chip_models: list[str] | None = None
    provider: ProviderName | None = None
    model: str | None = None


@app.post("/rag/v2/ingest", response_model=IngestReport)
def rag_v2_ingest(req: RagV2IngestRequest) -> IngestReport:
    """V2 全量入库：Markdown 表格解析 + 父子分块 + Qdrant 稠密向量 + BM25 稀疏索引。"""
    try:
        return get_rag_v2_engine().ingest_directory(
            max_chunk_chars=req.max_chunk_chars,
            max_table_chars=req.max_table_chars,
            recreate=req.recreate,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"RAG V2 ingest failed: {exc}") from exc


@app.post("/rag/v2/sync")
def rag_v2_sync(force_recreate: bool = False) -> dict[str, Any]:
    """V2.1 多源异构知识库 SHA-256 增量同步（仅重建新增/修改/删除文件）。"""
    try:
        return get_rag_v2_engine().sync_knowledge_directories(force_recreate=force_recreate)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"RAG V2 incremental sync failed: {exc}") from exc


@app.post("/rag/v2/query", response_model=RagAnswer)
def rag_v2_query(req: RagV2QueryRequest, request: Request) -> RagAnswer:
    """基于 V2.1 多源混合 RAG（安全护栏 + 硬件防误命中语义缓存 + 元数据过滤 + RRF + 父上下文）生成带页码溯源的回答。"""
    _enforce_demo_rate_limit(request)
    guard = run_input_guardrail(req.question)
    if guard.blocked:
        raise HTTPException(status_code=400, detail=guard.reason)

    with _LLM_SEMAPHORE:
        try:
            ans = get_rag_v2_engine().query(
                req.question,
                top_k=req.top_k,
                use_reranker=req.use_reranker,
                use_cache=req.use_cache,
                doc_types=req.doc_types,
                subsystems=req.subsystems,
                chip_models=req.chip_models,
                provider=req.provider,
                model=req.model,
            )
            ans.trace_id = get_trace_store().save_trace(
                endpoint="/rag/v2/query",
                provider=ans.provider,
                model=ans.model,
                latency_ms=ans.retrieve_ms + ans.generate_ms,
                total_tokens=ans.total_tokens,
                cache_hit=ans.cache_hit,
                input_summary=req.question,
                output_summary=ans.answer,
                detail={"citations": [f"{c.source_file} P.{c.page}" for c in ans.citations]},
            )
            return ans
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"RAG V2 query failed: {exc}") from exc


@app.post("/rag/v2/query/stream")
def rag_v2_query_stream(req: RagV2QueryRequest, request: Request) -> StreamingResponse:
    """SSE 真流式 V2.1 RAG 问答接口：逐 Token 推送显著降低首字延迟 (TTFT)，命中语义缓存可毫秒级返回。"""
    _enforce_demo_rate_limit(request)
    guard = run_input_guardrail(req.question)
    if guard.blocked:
        raise HTTPException(status_code=400, detail=guard.reason)

    def _event_gen():
        with _LLM_SEMAPHORE:
            for item in get_rag_v2_engine().query_stream(
                req.question,
                top_k=req.top_k,
                use_reranker=req.use_reranker,
                use_cache=req.use_cache,
                doc_types=req.doc_types,
                subsystems=req.subsystems,
                chip_models=req.chip_models,
                provider=req.provider,
                model=req.model,
            ):
                ev = item["event"]
                if ev == "done":
                    tid = get_trace_store().save_trace(
                        endpoint="/rag/v2/query/stream",
                        provider=str(item.get("provider", "local")),
                        model=str(item.get("model", "")),
                        latency_ms=float(item.get("retrieve_ms", 0))
                        + float(item.get("generate_ms", 0)),
                        cache_hit=bool(item.get("cache_hit", False)),
                        input_summary=req.question,
                        output_summary=str(item.get("answer", "")),
                        detail={"ttft_ms": item.get("ttft_ms", 0)},
                    )
                    item["trace_id"] = tid
                yield _format_sse(ev, item)

    return StreamingResponse(
        _event_gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


class AgentDiagnoseRequest(BaseModel):
    """LangGraph 单板告警诊断 Agent 请求体。"""

    scenario_id: str
    session_id: str | None = None
    provider: ProviderName | None = None
    model: str | None = None
    max_retries: int = 1


class AgentFollowupRequest(BaseModel):
    """基于多轮会话记忆的故障追问请求体。"""

    session_id: str
    question: str
    provider: ProviderName | None = None
    model: str | None = None


def _persist_diagnosis_trace_and_memory(
    report: DiagnosisReport,
    session_id: str | None,
) -> str:
    store = get_trace_store()
    trace_id = store.save_trace(
        endpoint="/agent/diagnose",
        provider=report.provider,
        model=report.model,
        latency_ms=report.total_latency_ms,
        verified=report.verified,
        retry_count=report.retry_count,
        input_summary=f"{report.scenario_id}: {report.scenario_title}",
        output_summary=f"{report.diagnosis.root_device}/{report.diagnosis.root_category} - {report.diagnosis.root_cause_summary}",
        detail=report.model_dump(mode="json"),
    )
    if session_id:
        anchor = (
            f"场景={report.scenario_id}({report.scenario_title}) | "
            f"根因={report.diagnosis.root_device}/{report.diagnosis.root_category} | "
            f"结论={report.diagnosis.root_cause_summary} | "
            f"异常寄存器={json.dumps([r.get('anomalies', []) for r in report.decoded_registers], ensure_ascii=False)}"
        )
        store.append_turn(session_id, "system_context", anchor)
    return trace_id


@app.post("/agent/diagnose", response_model=DiagnosisReport)
def agent_diagnose(req: AgentDiagnoseRequest, request: Request) -> DiagnosisReport:
    """触发 LangGraph 状态机执行端到端告警诊断，自动写入 SQLite Trace 并初始化多轮会话记忆锚点。"""
    _enforce_demo_rate_limit(request)
    if req.scenario_id not in SCENARIOS:
        raise HTTPException(status_code=404, detail=f"Scenario '{req.scenario_id}' not found.")
    with _LLM_SEMAPHORE:
        try:
            report = get_diagnosis_agent().diagnose(
                req.scenario_id,
                provider=req.provider,
                model=req.model,
                max_retries=req.max_retries,
            )
            _persist_diagnosis_trace_and_memory(report, req.session_id or req.scenario_id)
            return report
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"Agent diagnosis failed: {exc}") from exc


@app.post("/agent/diagnose/stream")
def agent_diagnose_stream(req: AgentDiagnoseRequest, request: Request) -> StreamingResponse:
    """SSE 实时推送 LangGraph 诊断状态机每个节点的完成进度与耗时，解决长耗时 Agent 干等体验问题。"""
    _enforce_demo_rate_limit(request)
    if req.scenario_id not in SCENARIOS:
        raise HTTPException(status_code=404, detail=f"Scenario '{req.scenario_id}' not found.")

    def _event_gen():
        with _LLM_SEMAPHORE:
            for item in get_diagnosis_agent().diagnose_stream(
                req.scenario_id,
                provider=req.provider,
                model=req.model,
                max_retries=req.max_retries,
            ):
                ev = item["event"]
                if ev == "done":
                    report = DiagnosisReport.model_validate(item["report"])
                    tid = _persist_diagnosis_trace_and_memory(
                        report, req.session_id or req.scenario_id
                    )
                    item["trace_id"] = tid
                yield _format_sse(ev, item)

    return StreamingResponse(
        _event_gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/agent/followup")
def agent_followup(req: AgentFollowupRequest, request: Request) -> dict[str, Any]:
    """基于 SQLite 长短期记忆与滑动窗口裁剪的多轮故障排查追问接口。"""
    _enforce_demo_rate_limit(request)
    guard = run_input_guardrail(req.question)
    if guard.blocked:
        raise HTTPException(status_code=400, detail=guard.reason)
    with _LLM_SEMAPHORE:
        try:
            res = get_diagnosis_agent().followup(
                req.session_id,
                req.question,
                get_trace_store(),
                provider=req.provider,
                model=req.model,
            )
            res["trace_id"] = get_trace_store().save_trace(
                endpoint="/agent/followup",
                provider=res["provider"],
                model=res["model"],
                latency_ms=res["latency_ms"],
                input_summary=f"[{req.session_id}] {req.question}",
                output_summary=res["answer"],
                detail=res,
            )
            return res
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"Followup failed: {exc}") from exc


# ==================== 生产可观测性（Trace 审计）与安全护栏调试接口 ====================


@app.get("/ops/traces", response_model=list[TraceRecord])
def list_ops_traces(limit: int = 20) -> list[TraceRecord]:
    """查询 SQLite 持久化的最近请求审计 Trace 列表。"""
    return get_trace_store().list_recent_traces(limit=min(max(1, limit), 100))


@app.get("/ops/traces/{trace_id}", response_model=TraceRecord)
def get_ops_trace_detail(trace_id: str) -> TraceRecord:
    """按 trace_id 回溯完整推理与核验明细（线上 Bad Case 排查入口）。"""
    rec = get_trace_store().get_trace(trace_id)
    if rec is None:
        raise HTTPException(status_code=404, detail=f"Trace '{trace_id}' not found.")
    return rec


class GuardrailTestRequest(BaseModel):
    text: str
    redact_for_cloud: bool = True


@app.post("/ops/guardrail/check", response_model=GuardrailCheckResult)
def check_guardrail(req: GuardrailTestRequest) -> GuardrailCheckResult:
    """在线测试提示词注入检测与上云前敏感 IP/MAC/SN/密钥自动脱敏。"""
    return run_input_guardrail(req.text, redact_for_cloud=req.redact_for_cloud)


# ==================== 第 4 周：Stitch 前端控制台、多模态图纸分析与评测看板接口 ====================


@app.get("/", include_in_schema=False)
def serve_console_ui() -> FileResponse:
    """直接挂载基于 Stitch 设计规范构建的工业硬件诊断控制台界面。"""
    if not UI_INDEX_PATH.exists():
        raise HTTPException(status_code=404, detail="UI file ui/index.html not found.")
    return FileResponse(UI_INDEX_PATH, media_type="text/html; charset=utf-8")


@app.get("/eval/reports")
def get_eval_reports() -> dict[str, Any]:
    """读取 eval/reports/ 下的 v1.x + v2.0 真实评测与消融实验 JSON，供评测看板可视化展示。"""
    files = {
        "rag_ablation": REPORTS_DIR / "rag_v1_vs_v2_report.json",
        "rag_v2_120q_base": REPORTS_DIR / "rag_v2_enterprise_120q_base.json",
        "rag_v2_120q": REPORTS_DIR / "rag_v2_enterprise_120q.json",
        "agent_v3": REPORTS_DIR / "agent_v3_report.json",
        "architecture_comparison": REPORTS_DIR / "architecture_comparison.json",
        "concurrency_bench": REPORTS_DIR / "concurrency_bench.json",
        "gemini_ultra": REPORTS_DIR / "gemini_ultra_eval.json",
        "sft_dataset_quality": Path("data/finetune/dataset_quality_report.json"),
        "dpo_dataset_quality": Path("data/finetune/dpo_dataset_report.json"),
        "qlora_metrics": REPORTS_DIR / "qlora_training_metrics.json",
        "dpo_metrics": REPORTS_DIR / "dpo_training_metrics.json",
        "vllm_benchmark": REPORTS_DIR / "vllm_benchmark_report.json",
        "gpu_rerank": REPORTS_DIR / "gpu_rerank_report.json",
        "finetune_ablation": REPORTS_DIR / "finetune_ablation_report.json",
        "raw_sft_gain": REPORTS_DIR / "raw_sft_gain_probe.json",
    }
    payload: dict[str, Any] = {}
    for key, path in files.items():
        if path.exists():
            payload[key] = json.loads(path.read_text(encoding="utf-8"))
        else:
            payload[key] = None
    payload["has_qlora_loss_curve"] = (REPORTS_DIR / "qlora_loss_curve.png").exists()
    payload["has_dpo_curve"] = (REPORTS_DIR / "dpo_training_curve.png").exists()
    return payload


@app.get("/eval/reports/qlora_loss_curve.png")
def get_qlora_loss_curve() -> FileResponse:
    """返回 QLoRA 训练/验证 Loss 曲线图 PNG。"""
    img_path = REPORTS_DIR / "qlora_loss_curve.png"
    if not img_path.exists():
        raise HTTPException(status_code=404, detail="qlora_loss_curve.png not found.")
    return FileResponse(img_path, media_type="image/png")


@app.get("/eval/reports/dpo_training_curve.png")
def get_dpo_training_curve() -> FileResponse:
    """返回 Stage-2 DPO Loss 与 Chosen/Rejected Reward Margin 曲线图 PNG。"""
    img_path = REPORTS_DIR / "dpo_training_curve.png"
    if not img_path.exists():
        raise HTTPException(status_code=404, detail="dpo_training_curve.png not found.")
    return FileResponse(img_path, media_type="image/png")


@app.get("/multimodal/presets")
def get_multimodal_presets() -> list[dict[str, Any]]:
    """列出内置的 4 张公开芯片手册经典图表页（时序图、PLL 框图、DLD 状态流程图）。"""
    return [p.model_dump() for p in DATASHEET_DIAGRAM_PRESETS]


@app.get("/multimodal/presets/{preset_id}/image")
def get_multimodal_preset_image(preset_id: str) -> Response:
    """返回预渲染或实时渲染的公开芯片手册图表 PNG 图片，供前端直观预览。"""
    preset = next((p for p in DATASHEET_DIAGRAM_PRESETS if p.preset_id == preset_id), None)
    if preset is None:
        raise HTTPException(status_code=404, detail=f"Preset '{preset_id}' not found.")
    try:
        png_bytes = load_preset_png_bytes(preset, get_settings(), dpi=140)
    except (FileNotFoundError, ValueError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return Response(content=png_bytes, media_type="image/png")


class MultimodalPresetRequest(BaseModel):
    preset_id: str
    question: str | None = None
    provider: ProviderName | None = None
    model: str | None = None


@app.post("/multimodal/analyze-preset", response_model=MultimodalAnalysisResult)
def analyze_multimodal_preset(req: MultimodalPresetRequest, request: Request) -> MultimodalAnalysisResult:
    """调用多模态模型（Gemini 4 或本地 llava）深度解读内置芯片手册图表页。"""
    _enforce_demo_rate_limit(request)
    analyzer = MultimodalHardwareAnalyzer()
    try:
        res, _ = analyzer.analyze_datasheet_preset(
            req.preset_id,
            question=req.question,
            provider=req.provider,
            model=req.model,
        )
        return res
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Multimodal analysis failed: {exc}") from exc


@app.post("/multimodal/analyze-upload", response_model=MultimodalAnalysisResult)
async def analyze_multimodal_upload(
    request: Request,
    file: Annotated[UploadFile, File()],
    question: Annotated[str, Form()] = "请解读该示波器波形/硬件图纸中的关键信号特征、潜在异常和排查建议。",
    provider: Annotated[ProviderName | None, Form()] = None,
    model: Annotated[str | None, Form()] = None,
) -> MultimodalAnalysisResult:
    """上传示波器波形截图、逻辑分析仪截图或原理图局部，执行多模态硬件分析。"""
    _enforce_demo_rate_limit(request)
    raw_bytes = await file.read()
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="上传文件为空。")
    mime = file.content_type or "image/png"
    analyzer = MultimodalHardwareAnalyzer()
    try:
        return analyzer.analyze_image_bytes(
            raw_bytes,
            mime_type=mime,
            question=question,
            provider=provider,
            model=model,
            source_label=file.filename or "uploaded_image",
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Multimodal upload analysis failed: {exc}") from exc
