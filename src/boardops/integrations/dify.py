"""Dify 企业级原生桥接适配器：External Knowledge API、只读 OpenAPI 工具导出与双轨编排边界定义。

严格遵循 Dify External Knowledge API 规范（POST /retrieval + error_code 1001/1002/2001）：
- 所有外部知识库检索强制由服务端 Principal 派生 ACLContext（tenant_id / dept / security_clearance），
  绝不信任客户端 metadata_condition 放宽或绕过权限边界；
- Custom Tool OpenAPI 仅导出只读诊断/查询端点，高危写操作（主备区换包、生产配置修改）
  显式收口至 BoardOps 代码级微内核 HITL 审批状态机与幂等 MCP 网关。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from boardops.ops.security import ACLContext

PROJECT_ROOT = Path(__file__).resolve().parents[3]
DIFY_WORKFLOW_DSL_PATH = PROJECT_ROOT / "integrations" / "dify" / "boardops_triage_chatflow.yml"


@dataclass(frozen=True, slots=True)
class DifyKnowledgeBaseSpec:
    """受控虚拟知识库映射：将 Dify knowledge_id 绑定至 BoardOps 多源语料切片与安全域。"""

    knowledge_id: str
    display_name: str
    description: str
    doc_types: tuple[str, ...] | None
    default_use_reranker: bool = True


DIFY_KNOWLEDGE_CATALOG: dict[str, DifyKnowledgeBaseSpec] = {
    "boardops-all": DifyKnowledgeBaseSpec(
        knowledge_id="boardops-all",
        display_name="全量硬件与通信运维知识库 (116K)",
        description="统一检索 TI 芯片手册、通信 SOP/ECN 勘误、历史复盘、Linux 内核文档与多模态图表，强制前置执行 Chunk 级 ACL 隔离。",
        doc_types=None,
        default_use_reranker=True,
    ),
    "boardops-datasheets": DifyKnowledgeBaseSpec(
        knowledge_id="boardops-datasheets",
        display_name="芯片数据手册与原理图库",
        description="聚焦原厂 PDF Datasheet 与三级级联解析提取的寄存器位域表、SPI 时序图及输入滤波原理图。",
        doc_types=("datasheet_pdf", "multimodal_diagram"),
        default_use_reranker=True,
    ),
    "boardops-oam-sop": DifyKnowledgeBaseSpec(
        knowledge_id="boardops-oam-sop",
        display_name="站级 OAM SOP 与勘误复盘库",
        description="覆盖站级离线日志巡检 SOP、ECN 硬件勘误、历史故障复盘、寄存器告警矩阵与单板总线拓扑。",
        doc_types=("markdown", "docx", "log_txt", "yaml", "json", "excel", "csv"),
        default_use_reranker=True,
    ),
    "boardops-rd-docs": DifyKnowledgeBaseSpec(
        knowledge_id="boardops-rd-docs",
        display_name="底软研发与 Linux 内核文档库",
        description="覆盖 Linux Kernel 子系统文档（.rst）、设计评审材料（.pptx）及关联芯片手册。",
        doc_types=("rst", "pptx", "datasheet_pdf", "multimodal_diagram"),
        default_use_reranker=True,
    ),
}

# 仅允许客户端 metadata_condition 在下列只读业务维度内收窄过滤，禁止触碰任何安全/租户字段
_ALLOWED_METADATA_FILTER_FIELDS = frozenset(
    {"doc_type", "subsystem", "chip_model", "source_file", "parse_tier"}
)

TWO_TIER_ROUTING_BOUNDARY: list[dict[str, Any]] = [
    {
        "scenario": "标准文档问答 / 芯片寄存器速查 / 新人入职 SOP 引导",
        "recommended_tier": "Tier 1 · Dify Chatflow + BoardOps External Knowledge API",
        "reason": "线性问答、零写操作副作用，业务方可用低代码快速调优提示词，同时底层无缝继承 BoardOps 116K ES/Qdrant 混合检索与 0 越权 ACL。",
        "write_allowed": False,
        "entry_endpoint": "POST /integrations/dify/retrieval",
    },
    {
        "scenario": "站级网元拓扑只读巡检 / 寄存器十六进制位域解码 / 问题单初筛",
        "recommended_tier": "Tier 1 · Dify Custom Tool (Read-Only OpenAPI 3.1)",
        "reason": "确定性只读 HTTP 工具调用，通过 Scoped API Key (tools:read) 受限授权，零状态变更风险。",
        "write_allowed": False,
        "entry_endpoint": "GET /integrations/dify/openapi.json",
    },
    {
        "scenario": "四类现网长日志深度巡检 / 跨源码 Git 回归追溯 / 长会话溢出压缩与 /fork 分叉",
        "recommended_tier": "Tier 2 · BoardOps UniversalAgentLoop 微内核 Harness",
        "reason": "涉及 SpillStore 48/52 排他落盘、两阶段安全上下文压缩、只读并行/写串行屏障、外源日志污点标记与事件账本分叉，超出低代码 DAG 表达边界。",
        "write_allowed": False,
        "entry_endpoint": "POST /chat/stream",
    },
    {
        "scenario": "主备区（Active/Standby Bank）受控换包 / 生产调试 CLI 补丁下发 / 硬件写操作",
        "recommended_tier": "Tier 2 · BoardOps LangGraph 7 节点状态机 + HITL 审批 + 幂等 MCP 写网关",
        "reason": "严禁在低代码 HTTP 节点暴露写权限；必须经由 PG 16 Checkpoint 断电续跑、原子 pending->executing 审批抢占、防变砖双保险与 HMAC 幂等执行。",
        "write_allowed": True,
        "entry_endpoint": "POST /chat/sessions/{session_id}/approve",
    },
]


class DifyRetrievalSetting(BaseModel):
    """Dify External Knowledge API `retrieval_setting` 契约。"""

    top_k: int = Field(default=5, ge=1, le=20)
    score_threshold: float = Field(default=0.0, ge=0.0, le=1.0)


class DifyMetadataCondition(BaseModel):
    """Dify External Knowledge API 单条元数据过滤条件。"""

    name: str = Field(min_length=1, max_length=64)
    comparison_operator: Literal[
        "contains",
        "not contains",
        "start with",
        "end with",
        "is",
        "is not",
        "empty",
        "not empty",
        "in",
        "not in",
    ] = "is"
    value: Any = None


class DifyMetadataFilter(BaseModel):
    """Dify External Knowledge API `metadata_condition` 复合过滤契约。"""

    logical_operator: Literal["and", "or"] = "and"
    conditions: list[DifyMetadataCondition] = Field(default_factory=list, max_length=12)


class DifyRetrievalRequest(BaseModel):
    """Dify 官方 External Knowledge API 请求体（POST /retrieval）。"""

    knowledge_id: str = Field(min_length=1, max_length=128)
    query: str = Field(min_length=1, max_length=8000)
    retrieval_setting: DifyRetrievalSetting = Field(default_factory=DifyRetrievalSetting)
    metadata_condition: DifyMetadataFilter | None = None


class DifyRetrievalRecord(BaseModel):
    """Dify 官方 External Knowledge API 单条召回记录。"""

    content: str
    score: float = Field(ge=0.0, le=1.0)
    title: str
    metadata: dict[str, Any] = Field(default_factory=dict)


class DifyRetrievalResponse(BaseModel):
    """Dify 官方 External Knowledge API 响应体。"""

    records: list[DifyRetrievalRecord] = Field(default_factory=list)


def resolve_dify_knowledge_base(knowledge_id: str) -> DifyKnowledgeBaseSpec | None:
    """解析受控虚拟知识库 ID，未知 ID 返回 None（由上层返回官方 error_code=2001）。"""
    return DIFY_KNOWLEDGE_CATALOG.get((knowledge_id or "").strip())


def list_dify_knowledge_bases(
    custom_collections: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """列出所有可挂载至 Dify 的受控知识库元数据（含租户自建自定义集合动态映射）。"""
    items = [
        {
            "knowledge_id": spec.knowledge_id,
            "display_name": spec.display_name,
            "description": spec.description,
            "doc_types": list(spec.doc_types) if spec.doc_types is not None else ["*"],
            "default_use_reranker": spec.default_use_reranker,
            "source": "builtin",
        }
        for spec in DIFY_KNOWLEDGE_CATALOG.values()
    ]
    seen = {it["knowledge_id"] for it in items}
    for col in custom_collections or []:
        slug = str(col.get("slug") or "").strip()
        if not slug or slug in seen:
            continue
        seen.add(slug)
        items.insert(
            0,
            {
                "knowledge_id": slug,
                "display_name": str(col.get("name") or slug),
                "description": str(col.get("description") or "租户自定义知识库集合（自动同步 ACL）"),
                "doc_types": ["*"],
                "default_use_reranker": True,
                "source": "custom",
                "document_count": int(col.get("document_count") or 0),
                "collection_id": col.get("collection_id"),
            },
        )
    return items


def normalize_dify_score(raw_score: float, *, batch_max: float | None = None) -> float:
    """将 ES/Qdrant RRF 或 Reranker 原始得分单调归一至 Dify 规范的 [0.0, 1.0] 相似度区间。"""
    if not math.isfinite(raw_score) or raw_score <= 0.0:
        return 0.0
    if raw_score > 1.0:
        # 兼容未归一化的 BM25 / Reranker logit：单调平滑映射至 (0.5, 1.0)
        return round(min(1.0, raw_score / (raw_score + 1.0)), 4)
    # RRF (k=60) 典型输出位于 0.008–0.065 区间，若整批最大值偏低则按双路 RRF 理论峰 0.0328 比例缩放
    effective_max = batch_max if (batch_max is not None and math.isfinite(batch_max)) else raw_score
    if 0.0 < effective_max < 0.12:
        denom = max(0.0328, effective_max)
        return round(min(1.0, max(0.0, raw_score / denom)), 4)
    return round(min(1.0, max(0.0, raw_score)), 4)


def _match_single_condition(actual: Any, op: str, expected: Any) -> bool:
    actual_str = "" if actual is None else str(actual).strip().lower()
    if op == "empty":
        return not actual_str
    if op == "not empty":
        return bool(actual_str)
    if op in ("in", "not in"):
        items = expected if isinstance(expected, list) else [expected]
        norm_items = {str(x).strip().lower() for x in items if x is not None}
        matched = actual_str in norm_items
        return matched if op == "in" else not matched
    exp_str = "" if expected is None else str(expected).strip().lower()
    if op == "is":
        return actual_str == exp_str
    if op == "is not":
        return actual_str != exp_str
    if op == "contains":
        return exp_str in actual_str
    if op == "not contains":
        return exp_str not in actual_str
    if op == "start with":
        return actual_str.startswith(exp_str)
    if op == "end with":
        return actual_str.endswith(exp_str)
    return True


def _passes_metadata_condition(
    metadata: dict[str, Any],
    condition_group: DifyMetadataFilter | None,
) -> bool:
    """在白名单只读字段上应用 Dify metadata_condition，绝不放宽 ACL。"""
    if condition_group is None or not condition_group.conditions:
        return True
    active = [
        c for c in condition_group.conditions if c.name.strip().lower() in _ALLOWED_METADATA_FILTER_FIELDS
    ]
    if not active:
        return True
    results = [
        _match_single_condition(metadata.get(c.name.strip().lower()), c.comparison_operator, c.value)
        for c in active
    ]
    if condition_group.logical_operator == "or":
        return any(results)
    return all(results)


def _extract_pre_filters(
    spec: DifyKnowledgeBaseSpec,
    condition_group: DifyMetadataFilter | None,
) -> tuple[list[str] | None, list[str] | None, list[str] | None]:
    """提取可安全下推至检索引擎的前置过滤条件（仅在 logical_operator='and' 时下推，避免语义偏差）。"""
    doc_types = list(spec.doc_types) if spec.doc_types is not None else None
    subsystems: list[str] | None = None
    chip_models: list[str] | None = None

    if condition_group is None or condition_group.logical_operator != "and":
        return doc_types, subsystems, chip_models

    for cond in condition_group.conditions:
        field = cond.name.strip().lower()
        if cond.comparison_operator not in ("is", "in") or cond.value is None:
            continue
        vals = (
            [str(v).strip() for v in cond.value if str(v).strip()]
            if isinstance(cond.value, list)
            else [str(cond.value).strip()]
        )
        vals = [v for v in vals if v]
        if not vals:
            continue
        if field == "doc_type":
            if doc_types is None:
                doc_types = vals
            else:
                narrowed = [v for v in vals if v in doc_types]
                doc_types = narrowed or ["__no_matching_doc_type__"]
        elif field == "subsystem":
            subsystems = vals
        elif field == "chip_model":
            chip_models = [v.upper() for v in vals]
    return doc_types, subsystems, chip_models


def execute_dify_retrieval(
    req: DifyRetrievalRequest,
    *,
    rag_engine: Any,
    acl_context: ACLContext,
    use_reranker: bool | None = None,
    custom_spec: DifyKnowledgeBaseSpec | None = None,
    allowed_source_files: set[str] | None = None,
) -> tuple[DifyRetrievalSpecResult, DifyRetrievalResponse]:
    """执行符合 Dify External Knowledge API 规范的多租户受控混合检索（支持内置域与租户自建集合）。"""
    spec = resolve_dify_knowledge_base(req.knowledge_id) or custom_spec
    if spec is None:
        raise KeyError(req.knowledge_id)

    doc_types, subsystems, chip_models = _extract_pre_filters(spec, req.metadata_condition)
    if doc_types == ["__no_matching_doc_type__"]:
        return (
            DifyRetrievalSpecResult(
                knowledge_id=spec.knowledge_id,
                raw_hit_count=0,
                returned_count=0,
                doc_types=[],
            ),
            DifyRetrievalResponse(records=[]),
        )

    eff_rerank = spec.default_use_reranker if use_reranker is None else use_reranker
    fetch_k = min(20, max(req.retrieval_setting.top_k, req.retrieval_setting.top_k * 2))
    hits = rag_engine.retrieve(
        req.query,
        top_k=fetch_k,
        use_reranker=eff_rerank,
        doc_types=doc_types,
        subsystems=subsystems,
        chip_models=chip_models,
        acl_context=acl_context,
    )

    batch_max = max((float(getattr(h, "score", 0.0)) for h in hits), default=0.0)
    records: list[DifyRetrievalRecord] = []
    threshold = float(req.retrieval_setting.score_threshold)

    for hit in hits:
        raw_score = float(getattr(hit, "score", 0.0))
        norm_score = normalize_dify_score(raw_score, batch_max=batch_max)
        if norm_score < threshold:
            continue
        source_file = str(getattr(hit, "source_file", "unknown"))
        if allowed_source_files is not None and source_file not in allowed_source_files:
            continue
        page = int(getattr(hit, "page", 0))
        section_title = str(getattr(hit, "section_title", "") or "")
        doc_type = str(getattr(hit, "doc_type", "datasheet_pdf"))
        subsystem = str(getattr(hit, "subsystem", "general"))
        parse_tier = str(getattr(hit, "parse_tier", "tier1_text"))
        source_locator = str(getattr(hit, "source_locator", "") or f"{source_file} P.{page}")
        sec_level = int(getattr(hit, "security_level", 0))
        content_body = str(getattr(hit, "parent_text", "") or getattr(hit, "child_text", "")).strip()
        if not content_body:
            continue

        meta: dict[str, Any] = {
            "source_file": source_file,
            "page": page,
            "section_title": section_title,
            "doc_type": doc_type,
            "subsystem": subsystem,
            "parse_tier": parse_tier,
            "source_locator": source_locator,
            "security_level": sec_level,
            "knowledge_id": spec.knowledge_id,
            "raw_score": round(raw_score, 6),
            "acl_tenant": acl_context.tenant_id,
            "acl_clearance": acl_context.security_clearance,
        }
        if not _passes_metadata_condition(meta, req.metadata_condition):
            continue
        title = f"{source_file} (P.{page})" if page > 0 else source_file
        if section_title:
            title = f"{title} · {section_title}"
        records.append(
            DifyRetrievalRecord(
                content=content_body,
                score=norm_score,
                title=title,
                metadata=meta,
            )
        )
        if len(records) >= req.retrieval_setting.top_k:
            break

    return (
        DifyRetrievalSpecResult(
            knowledge_id=spec.knowledge_id,
            raw_hit_count=len(hits),
            returned_count=len(records),
            doc_types=doc_types or ["*"],
        ),
        DifyRetrievalResponse(records=records),
    )


@dataclass(frozen=True, slots=True)
class DifyRetrievalSpecResult:
    """内部观测摘要（用于审计 Trace 记录）。"""

    knowledge_id: str
    raw_hit_count: int
    returned_count: int
    doc_types: list[str]


def build_dify_readonly_openapi(server_url: str = "http://127.0.0.1:8008") -> dict[str, Any]:
    """生成可直接导入 Dify Custom Tool 的严格只读 OpenAPI 3.1.0 契约（显式排除所有高危写接口）。"""
    clean_server = (server_url or "http://127.0.0.1:8008").rstrip("/")
    return {
        "openapi": "3.1.0",
        "info": {
            "title": "BoardOps-Agent Read-Only Enterprise Tools for Dify",
            "version": "6.3.0",
            "description": (
                "供 Dify 低代码工作流安全挂载的只读企业工具集（Scoped API Key: rag / tools:read）。"
                "所有高危写操作（主备区换包、生产 CLI 补丁）均被刻意排除，必须经由 BoardOps Harness HITL 审批状态机执行。"
            ),
        },
        "x-boardops-governance": {
            "write_endpoints_excluded": True,
            "required_auth": "Bearer bops_live_* (Scoped API Key)",
            "escalation_target": f"{clean_server}/studio",
            "adr_reference": "docs/adr_workflow_vs_harness.md (ADR-11)",
        },
        "servers": [{"url": clean_server}],
        "security": [{"BearerAuth": []}],
        "components": {
            "securitySchemes": {
                "BearerAuth": {
                    "type": "http",
                    "scheme": "bearer",
                    "bearerFormat": "BoardOps Scoped API Key (bops_live_*) or JWT",
                }
            }
        },
        "paths": {
            "/integrations/dify/retrieval": {
                "post": {
                    "operationId": "boardopsExternalKnowledgeRetrieval",
                    "summary": "多租户 ACL 受控混合检索（Dify External Knowledge API）",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "required": ["knowledge_id", "query", "retrieval_setting"],
                                    "properties": {
                                        "knowledge_id": {
                                            "type": "string",
                                            "enum": list(DIFY_KNOWLEDGE_CATALOG.keys()),
                                        },
                                        "query": {"type": "string"},
                                        "retrieval_setting": {
                                            "type": "object",
                                            "properties": {
                                                "top_k": {"type": "integer", "default": 5},
                                                "score_threshold": {
                                                    "type": "number",
                                                    "default": 0.35,
                                                },
                                            },
                                        },
                                    },
                                }
                            }
                        },
                    },
                    "responses": {"200": {"description": "Dify records payload"}},
                }
            },
            "/oam/topology": {
                "get": {
                    "operationId": "getStationOamTopology",
                    "summary": "只读查询站级 BBU-HUB-RRU 拓扑与 WebLMT 会话池状态",
                    "responses": {"200": {"description": "Station topology and pool status"}},
                }
            },
            "/oam/logs/bundles": {
                "get": {
                    "operationId": "listOfflineLogBundles",
                    "summary": "只读列出脱敏四类现网离线日志巡检包",
                    "responses": {"200": {"description": "Offline log bundle metadata"}},
                }
            },
            "/oam/tickets": {
                "get": {
                    "operationId": "listIssueTickets",
                    "summary": "只读列出测试与现网反馈问题单清单",
                    "responses": {"200": {"description": "Issue ticket list"}},
                }
            },
            "/tools/parse-register": {
                "post": {
                    "operationId": "parseHardwareRegisterHex",
                    "summary": "确定性解析芯片十六进制寄存器位域与异常清单",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "required": ["schema_id", "hex_value"],
                                    "properties": {
                                        "schema_id": {"type": "string", "example": "lmk04828_0x182"},
                                        "hex_value": {"type": "string", "example": "0x00"},
                                    },
                                }
                            }
                        },
                    },
                    "responses": {"200": {"description": "Decoded bitfields and anomalies"}},
                }
            },
        },
    }


def load_dify_workflow_dsl() -> dict[str, Any]:
    """读取仓库内可直接导入 Dify 的双轨排障 Chatflow DSL YAML 及其架构治理元数据。"""
    dsl_yaml = (
        DIFY_WORKFLOW_DSL_PATH.read_text(encoding="utf-8")
        if DIFY_WORKFLOW_DSL_PATH.exists()
        else ""
    )
    return {
        "filename": DIFY_WORKFLOW_DSL_PATH.name,
        "format": "dify-dsl-v0.1.5",
        "mode": "advanced-chat",
        "available": bool(dsl_yaml),
        "yaml": dsl_yaml,
        "knowledge_bases": list_dify_knowledge_bases(),
        "routing_boundary": TWO_TIER_ROUTING_BOUNDARY,
    }
