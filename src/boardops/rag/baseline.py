"""V1 Baseline RAG 流水线（第 1 周基线版本）。

设计说明：
1. 本模块刻意采用最经典的“朴素 RAG”方案：
   PyMuPDF 逐页抽文本 -> 固定字符窗口分块 -> Ollama bge-m3 向量化 -> Qdrant 纯向量 Top-K 召回 -> LLM 溯源生成。
2. 为什么要先做 V1 Baseline？
   工程上必须先测出基线分数，才能在第 2 周引入“结构化表格解析 + 混合检索 + Rerank + 中英术语改写”时，
   用真实指标证明每一步优化的收益，而不是凭感觉调参。
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from pathlib import Path

import httpx
import pymupdf
from pydantic import BaseModel, Field
from qdrant_client import QdrantClient
from qdrant_client.models import Distance, PointStruct, VectorParams

from boardops.config import Settings, get_settings
from boardops.llm.client import LLMGateway, ProviderName

logger = logging.getLogger(__name__)

# 强制要求带页码溯源、证据不足必须拒答的系统提示词
RAG_SYSTEM_PROMPT = """你是资深硬件与嵌入式系统工程师助手。
请严格依据下方提供的芯片手册片段回答用户问题，必须遵守以下规则：
1. 只使用提供片段中的事实，禁止凭记忆编造寄存器地址、位域定义或电气参数。
2. 每个关键结论后面必须标注来源，格式如 [ti_lmk04828_datasheet.pdf P.80]。
3. 如果提供的片段中没有足够信息回答该问题，请直接明确回复：“参考手册中未找到相关依据”，不要猜测。
4. 默认使用简洁、准确的中文作答，专业术语和寄存器名保留英文原文。"""


class TextChunk(BaseModel):
    """分块后的单个文本片段（最小检索单元）。"""

    chunk_id: str
    source_file: str
    page: int = Field(ge=1)  # 1-based 页码，与 PDF 阅读器一致
    chunk_index: int
    text: str


class RetrievedChunk(BaseModel):
    """向量检索命中的片段及相似度分数。"""

    source_file: str
    page: int
    score: float
    text: str


class IngestReport(BaseModel):
    """入库统计报告。"""

    qdrant_mode: str
    collection: str
    files_processed: list[str]
    total_pages: int
    total_chunks: int
    vector_dim: int
    elapsed_sec: float


class RagAnswer(BaseModel):
    """RAG 问答完整返回结构体（含回答正文、溯源片段、语义缓存状态、耗时与 Token 统计）。"""

    question: str
    answer: str
    provider: str
    model: str
    qdrant_mode: str
    retrieve_ms: float
    generate_ms: float
    total_tokens: int
    citations: list[RetrievedChunk]
    cache_hit: bool = False
    cache_similarity: float = 0.0
    trace_id: str = ""


def extract_pdf_pages(pdf_path: Path) -> list[tuple[int, str]]:
    """使用 PyMuPDF 逐页提取纯文本，返回 [(1-based页码, 文本), ...]。"""
    pages: list[tuple[int, str]] = []
    with pymupdf.open(pdf_path) as doc:
        for idx, page in enumerate(doc, start=1):
            raw_text = page.get_text("text")
            # 合并多余空白行，避免无意义空行挤占分块窗口
            cleaned = "\n".join(line.strip() for line in raw_text.splitlines() if line.strip())
            if cleaned:
                pages.append((idx, cleaned))
    return pages


def chunk_page_text(
    source_file: str,
    page: int,
    text: str,
    *,
    chunk_size: int = 800,
    chunk_overlap: int = 120,
) -> list[TextChunk]:
    """固定字符窗口滑动切片（V1 朴素策略：简单快速，但可能切碎长表格）。"""
    if chunk_size <= chunk_overlap:
        raise ValueError("chunk_size 必须大于 chunk_overlap")

    chunks: list[TextChunk] = []
    step = chunk_size - chunk_overlap
    start = 0
    idx = 0
    while start < len(text):
        piece = text[start : start + chunk_size].strip()
        if piece:
            # 使用确定性 UUID5，重复入库同一页同一分块时可幂等覆盖
            stable_id = str(uuid.uuid5(uuid.NAMESPACE_DNS, f"{source_file}:p{page}:c{idx}"))
            chunks.append(
                TextChunk(
                    chunk_id=stable_id,
                    source_file=source_file,
                    page=page,
                    chunk_index=idx,
                    text=piece,
                )
            )
            idx += 1
        if start + chunk_size >= len(text):
            break
        start += step
    return chunks


class OllamaEmbedder:
    """调用本机 Ollama /api/embed 接口进行批量文本向量化（默认使用 bge-m3，复用长连接池）。"""

    def __init__(self, base_url: str, model: str, timeout: float = 120.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = timeout
        self._client_lock = threading.Lock()
        self._client: httpx.Client | None = None

    def _get_client(self) -> httpx.Client:
        with self._client_lock:
            if self._client is None or self._client.is_closed:
                self._client = httpx.Client(
                    timeout=self.timeout,
                    limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
                )
            return self._client

    def close(self) -> None:
        with self._client_lock:
            if self._client is not None and not self._client.is_closed:
                self._client.close()
                self._client = None

    def embed_batch(self, texts: list[str], batch_size: int = 16) -> list[list[float]]:
        """分批调用 Ollama 生成稠密向量，复用持久 HTTP 连接避免高频建连开销。"""
        if not texts:
            return []

        all_vectors: list[list[float]] = []
        url = f"{self.base_url}/api/embed"
        client = self._get_client()
        for i in range(0, len(texts), batch_size):
            batch = texts[i : i + batch_size]
            resp = client.post(url, json={"model": self.model, "input": batch})
            resp.raise_for_status()
            data = resp.json()
            embeddings = data.get("embeddings")
            if not embeddings or len(embeddings) != len(batch):
                raise RuntimeError(f"Ollama /api/embed 返回向量数量异常: {data.keys()}")
            all_vectors.extend(embeddings)
        return all_vectors


def create_qdrant_client(settings: Settings) -> tuple[QdrantClient, str]:
    """创建 Qdrant 客户端：优先连接远程服务（支持 API Key 鉴权）；分布式生产模式不可达时快速失败防止脑裂。"""
    api_key = (getattr(settings, "qdrant_api_key", "") or "").strip() or None
    probe_headers = {"api-key": api_key} if api_key else None
    try:
        resp = httpx.get(
            f"{settings.qdrant_url.rstrip('/')}/collections",
            headers=probe_headers,
            timeout=1.5,
        )
        if resp.status_code == 200:
            return (
                QdrantClient(url=settings.qdrant_url, api_key=api_key, check_compatibility=False),
                f"server({settings.qdrant_url})",
            )
    except httpx.HTTPError as exc:
        logger.debug("连接远程 Qdrant 失败: %s", exc)

    if (
        settings.use_qdrant_native_hybrid
        and not settings.demo_mode
        and not settings.allow_dev_defaults
    ):
        raise RuntimeError(
            f"分布式原生混合检索模式（USE_QDRANT_NATIVE_HYBRID=true）下无法连接远程 Qdrant: "
            f"{settings.qdrant_url}。为防止多副本本地文件脑裂，已拒绝静默降级。"
        )

    local_path = settings.qdrant_local_path
    local_path.mkdir(parents=True, exist_ok=True)
    logger.info("未检测到运行中的 Docker Qdrant，自动切换为本地持久化模式: %s", local_path)
    return QdrantClient(path=str(local_path)), f"local({local_path})"


class BaselineRAG:
    """V1 Baseline RAG 引擎：负责 PDF 入库、纯向量检索与带页码溯源的问答生成。"""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        qdrant_client: QdrantClient | None = None,
        qdrant_mode: str | None = None,
        embedder: OllamaEmbedder | None = None,
        llm_gateway: LLMGateway | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        if qdrant_client is not None:
            self.qdrant = qdrant_client
            self.qdrant_mode = qdrant_mode or "custom"
        else:
            self.qdrant, self.qdrant_mode = create_qdrant_client(self.settings)

        self.embedder = embedder or OllamaEmbedder(
            base_url=self.settings.ollama_base_url,
            model=self.settings.local_embed_model,
        )
        self.llm = llm_gateway or LLMGateway(self.settings)
        self.collection = self.settings.qdrant_collection

    def close(self) -> None:
        """释放 Qdrant 与 Ollama HTTP 连接。"""
        if hasattr(self.embedder, "close"):
            self.embedder.close()
        self.qdrant.close()

    def ingest_directory(
        self,
        datasheets_dir: Path | None = None,
        *,
        chunk_size: int = 800,
        chunk_overlap: int = 120,
        recreate: bool = True,
        batch_size: int = 16,
    ) -> IngestReport:
        """扫描目录下的全部芯片 PDF 手册，完成切片、向量化并写入 Qdrant。"""
        t0 = time.perf_counter()
        target_dir = datasheets_dir or self.settings.datasheets_dir
        pdf_files = sorted(target_dir.glob("*.pdf"))
        if not pdf_files:
            raise FileNotFoundError(f"目录下未找到任何 PDF 手册: {target_dir}")

        all_chunks: list[TextChunk] = []
        total_pages = 0
        for pdf_path in pdf_files:
            pages = extract_pdf_pages(pdf_path)
            total_pages += len(pages)
            for page_num, page_text in pages:
                all_chunks.extend(
                    chunk_page_text(
                        pdf_path.name,
                        page_num,
                        page_text,
                        chunk_size=chunk_size,
                        chunk_overlap=chunk_overlap,
                    )
                )

        # 调用本地 Ollama bge-m3 批量生成稠密向量
        vectors = self.embedder.embed_batch([c.text for c in all_chunks], batch_size=batch_size)
        vector_dim = len(vectors[0])

        # 重建或确保 Qdrant Collection 存在
        exists = self.qdrant.collection_exists(self.collection)
        if recreate and exists:
            self.qdrant.delete_collection(self.collection)
            exists = False
        if not exists:
            self.qdrant.create_collection(
                collection_name=self.collection,
                vectors_config=VectorParams(size=vector_dim, distance=Distance.COSINE),
            )

        # 分批写入向量点，保留文件名与页码元数据供溯源与评测使用
        points = [
            PointStruct(
                id=chunk.chunk_id,
                vector=vec,
                payload={
                    "source_file": chunk.source_file,
                    "page": chunk.page,
                    "chunk_index": chunk.chunk_index,
                    "text": chunk.text,
                },
            )
            for chunk, vec in zip(all_chunks, vectors, strict=True)
        ]
        for i in range(0, len(points), 128):
            self.qdrant.upsert(collection_name=self.collection, points=points[i : i + 128])

        return IngestReport(
            qdrant_mode=self.qdrant_mode,
            collection=self.collection,
            files_processed=[p.name for p in pdf_files],
            total_pages=total_pages,
            total_chunks=len(all_chunks),
            vector_dim=vector_dim,
            elapsed_sec=round(time.perf_counter() - t0, 2),
        )

    def retrieve(self, question: str, *, top_k: int = 5) -> list[RetrievedChunk]:
        """纯向量 Top-K 检索（V1 基线检索方法，评测 Recall@K / MRR 时可直接调用）。"""
        if not self.qdrant.collection_exists(self.collection):
            raise RuntimeError(
                f"向量集合 '{self.collection}' 尚未初始化，请先执行入库（/rag/ingest 或 CLI 入库）。"
            )

        query_vec = self.embedder.embed_batch([question], batch_size=1)[0]
        response = self.qdrant.query_points(
            collection_name=self.collection,
            query=query_vec,
            limit=top_k,
        )
        results: list[RetrievedChunk] = []
        for hit in response.points:
            payload = hit.payload or {}
            results.append(
                RetrievedChunk(
                    source_file=str(payload.get("source_file", "")),
                    page=int(payload.get("page", 0)),
                    score=round(float(hit.score), 4),
                    text=str(payload.get("text", "")),
                )
            )
        return results

    def query(
        self,
        question: str,
        *,
        top_k: int = 5,
        provider: ProviderName | None = None,
        model: str | None = None,
    ) -> RagAnswer:
        """执行完整 V1 RAG 问答：检索 Top-K 片段 -> 拼装带页码上下文 -> 调用大模型生成。"""
        t0 = time.perf_counter()
        citations = self.retrieve(question, top_k=top_k)
        retrieve_ms = round((time.perf_counter() - t0) * 1000.0, 2)

        # 组装带显式出处标签的上下文块，迫使模型引用准确文件名和页码
        context_blocks = [
            f"--- 片段 {idx} [{c.source_file} P.{c.page}] (相似度: {c.score}) ---\n{c.text}"
            for idx, c in enumerate(citations, start=1)
        ]
        user_prompt = (
            "以下是检索到的芯片手册参考片段：\n\n"
            + "\n\n".join(context_blocks)
            + f"\n\n用户问题：{question}\n请严格按规则作答："
        )

        llm_resp = self.llm.generate(
            user_prompt,
            system_instruction=RAG_SYSTEM_PROMPT,
            provider=provider,
            model=model,
            temperature=0.1,
            max_tokens=1024,
        )
        return RagAnswer(
            question=question,
            answer=llm_resp.text,
            provider=llm_resp.provider,
            model=llm_resp.model,
            qdrant_mode=self.qdrant_mode,
            retrieve_ms=retrieve_ms,
            generate_ms=llm_resp.latency_ms,
            total_tokens=llm_resp.total_tokens,
            citations=citations,
        )
