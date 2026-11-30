"""BoardOps-Agent FastAPI 后端服务入口（第 1 周基础调试接口，启动后访问 /docs 可视化测试）。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Any

from fastapi import FastAPI, File, Form, HTTPException, Response, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel

from boardops.agent.graph import BoardDiagnosisAgent
from boardops.agent.state import DiagnosisReport
from boardops.config import get_settings
from boardops.llm.client import LLMGateway, LLMResponse, ProviderName
from boardops.rag.baseline import BaselineRAG, IngestReport, RagAnswer, create_qdrant_client
from boardops.rag.hybrid_v2 import HybridRAGv2
from boardops.rag.multimodal import (
    DATASHEET_DIAGRAM_PRESETS,
    MultimodalAnalysisResult,
    MultimodalHardwareAnalyzer,
    render_pdf_page_png_bytes,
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
    description="面向硬件单板的私有化芯片手册问答与告警根因诊断平台（V2 混合检索 + LangGraph Agent + 多模态分析）",
)

PROJECT_ROOT = Path(__file__).resolve().parents[3]
UI_INDEX_PATH = PROJECT_ROOT / "ui" / "index.html"
REPORTS_DIR = PROJECT_ROOT / "eval" / "reports"

# 启动时在内存中加载内置仿真场景；V1/V2 RAG 与诊断 Agent 共享 Qdrant 客户端，避免本地磁盘模式文件锁冲突
SCENARIOS = build_builtin_scenarios()
_QDRANT_SINGLETON: tuple[object, str] | None = None
_RAG_V1_ENGINE: BaselineRAG | None = None
_RAG_V2_ENGINE: HybridRAGv2 | None = None
_DIAGNOSIS_AGENT: BoardDiagnosisAgent | None = None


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
    """V2 混合检索 + 精排问答请求体。"""

    question: str
    top_k: int = 5
    use_reranker: bool = True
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


@app.post("/rag/v2/query", response_model=RagAnswer)
def rag_v2_query(req: RagV2QueryRequest) -> RagAnswer:
    """基于 V2 混合 RAG（Dense + BM25 + RRF + BGE-Reranker-v2-m3 + 父上下文）生成带页码溯源的回答。"""
    try:
        return get_rag_v2_engine().query(
            req.question,
            top_k=req.top_k,
            use_reranker=req.use_reranker,
            provider=req.provider,
            model=req.model,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"RAG V2 query failed: {exc}") from exc


class AgentDiagnoseRequest(BaseModel):
    """LangGraph 单板告警诊断 Agent 请求体。"""

    scenario_id: str
    provider: ProviderName | None = None
    model: str | None = None
    max_retries: int = 1


@app.post("/agent/diagnose", response_model=DiagnosisReport)
def agent_diagnose(req: AgentDiagnoseRequest) -> DiagnosisReport:
    """触发 LangGraph 状态机执行端到端告警诊断：去噪 -> 寄存器解码 -> 故障树 -> 手册 RAG -> LLM 推理 -> Verifier 防幻觉核验。"""
    if req.scenario_id not in SCENARIOS:
        raise HTTPException(status_code=404, detail=f"Scenario '{req.scenario_id}' not found.")
    try:
        return get_diagnosis_agent().diagnose(
            req.scenario_id,
            provider=req.provider,
            model=req.model,
            max_retries=req.max_retries,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Agent diagnosis failed: {exc}") from exc


# ==================== 第 4 周：Stitch 前端控制台、多模态图纸分析与评测看板接口 ====================


@app.get("/", include_in_schema=False)
def serve_console_ui() -> FileResponse:
    """直接挂载基于 Stitch 设计规范构建的工业硬件诊断控制台界面。"""
    if not UI_INDEX_PATH.exists():
        raise HTTPException(status_code=404, detail="UI file ui/index.html not found.")
    return FileResponse(UI_INDEX_PATH, media_type="text/html; charset=utf-8")


@app.get("/eval/reports")
def get_eval_reports() -> dict[str, Any]:
    """读取 eval/reports/ 下的真实评测与消融实验 JSON，供评测看板可视化展示。"""
    files = {
        "rag_ablation": REPORTS_DIR / "rag_v1_vs_v2_report.json",
        "agent_v3": REPORTS_DIR / "agent_v3_report.json",
        "architecture_comparison": REPORTS_DIR / "architecture_comparison.json",
    }
    payload: dict[str, Any] = {}
    for key, path in files.items():
        if path.exists():
            payload[key] = json.loads(path.read_text(encoding="utf-8"))
        else:
            payload[key] = None
    return payload


@app.get("/multimodal/presets")
def get_multimodal_presets() -> list[dict[str, Any]]:
    """列出内置的 4 张公开芯片手册经典图表页（时序图、PLL 框图、DLD 状态流程图）。"""
    return [p.model_dump() for p in DATASHEET_DIAGRAM_PRESETS]


@app.get("/multimodal/presets/{preset_id}/image")
def get_multimodal_preset_image(preset_id: str) -> Response:
    """将指定预设的 PDF 图表页实时渲染为 PNG 图片，供前端直观预览。"""
    preset = next((p for p in DATASHEET_DIAGRAM_PRESETS if p.preset_id == preset_id), None)
    if preset is None:
        raise HTTPException(status_code=404, detail=f"Preset '{preset_id}' not found.")
    pdf_path = get_settings().datasheets_dir / preset.pdf_file
    try:
        png_bytes = render_pdf_page_png_bytes(pdf_path, preset.page, dpi=140)
    except (FileNotFoundError, ValueError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return Response(content=png_bytes, media_type="image/png")


class MultimodalPresetRequest(BaseModel):
    preset_id: str
    question: str | None = None
    provider: ProviderName | None = None
    model: str | None = None


@app.post("/multimodal/analyze-preset", response_model=MultimodalAnalysisResult)
def analyze_multimodal_preset(req: MultimodalPresetRequest) -> MultimodalAnalysisResult:
    """调用多模态模型（Gemini 4 或本地 llava）深度解读内置芯片手册图表页。"""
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
    file: Annotated[UploadFile, File()],
    question: Annotated[str, Form()] = "请解读该示波器波形/硬件图纸中的关键信号特征、潜在异常和排查建议。",
    provider: Annotated[ProviderName | None, Form()] = None,
    model: Annotated[str | None, Form()] = None,
) -> MultimodalAnalysisResult:
    """上传示波器波形截图、逻辑分析仪截图或原理图局部，执行多模态硬件分析。"""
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
