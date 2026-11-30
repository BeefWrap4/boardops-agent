"""V2 生产级硬件手册混合 RAG 引擎。

核心升级（全部直击 V1 评测痛点）：
1. 结构化 Markdown 解析 + 表格防断裂 + Parent-Child 父子分块（src/boardops/rag/parser.py）
2. 中英硬件术语 Query 扩展（解决中文提问查英文芯片手册的词法鸿沟）
3. 双路混合检索：Qdrant 稠密向量 (bge-m3) + 硬件标识符友好型 BM25 稀疏检索 + 自适应 RRF 融合
   - 当问题包含精确十六进制地址（如 0x184、0x182）或寄存器号（如 R0、R59）时自动提高 BM25 权重
4. 本地交叉编码器精排：加载本机 E:\\AI_Models\\Rerankers\\BAAI\\bge-reranker-v2-m3 做 Top-N 精排
5. 生成阶段注入完整 Parent 页面上下文，避免回答时缺少表格表头或上下文约束。
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel
from qdrant_client import QdrantClient
from qdrant_client.models import Distance, PointStruct, VectorParams
from rank_bm25 import BM25Okapi

from boardops.config import Settings, get_settings
from boardops.llm.client import LLMGateway, ProviderName
from boardops.ops.semantic_cache import HardwareSemanticCache
from boardops.rag.baseline import (
    RAG_SYSTEM_PROMPT,
    IngestReport,
    OllamaEmbedder,
    RagAnswer,
    RetrievedChunk,
    create_qdrant_client,
)
from boardops.rag.parser import StructuredChunk, chunk_structured_page, parse_pdf_structured

logger = logging.getLogger(__name__)

# 中英硬件工程高频术语对照表（零延迟、确定性扩展，专门弥补中文问题检索英文手册的 BM25 词法断层）
HARDWARE_BILINGUAL_GLOSSARY: dict[str, str] = {
    "锁相环": "PLL",
    "保持模式": "Holdover HOLDOVER_EN",
    "失锁": "loss of lock unlock LOS DLD",
    "电荷泵": "charge pump TRI-STATED CPout1",
    "去耦电容": "decoupling capacitance bypass capacitor",
    "小数杂散": "fractional spurs ferrite bead",
    "移位寄存器": "shift register",
    "编程格式": "programming 24-bit register",
    "写入顺序": "written sequentially in order",
    "回读": "read back readback RB_",
    "校准": "calibration VCO",
    "锁定检测": "lock detect LD_TYPE LD_DLY MUXout",
    "自动输入时钟切换": "Input Clock Switching Automatic Mode CLKin_SEL_MODE",
    "超时": "timeout LOS_TIMEOUT",
    "复位": "RESET",
    "掉电": "POWERDOWN",
    "控制位": "register field bit description",
    "位域": "bit field description register table",
    "上电": "power-up sequence",
    "电源": "power supply VCC LDO",
}

HEX_RE = re.compile(r"0x[0-9a-f]+")
REG_RE = re.compile(r"\br\d{1,3}(?:\[\d+(?::\d+)?\])?\b")
ASCII_WORD_RE = re.compile(r"[a-z0-9_]+")
CJK_SEQ_RE = re.compile(r"[\u4e00-\u9fff]+")
QUERY_HAS_EXACT_REG_RE = re.compile(
    r"(?:0x[0-9A-Fa-f]{2,4}|\bR\d{1,3}\b|\b[A-Z][A-Z0-9]*_[A-Z0-9_]+\b)"
)


class RerankerProtocol(Protocol):
    """精排器统一接口协议（方便单元测试中注入 Mock Reranker）。"""

    def rerank(
        self,
        query: str,
        candidates: list[dict[str, Any]],
        *,
        top_k: int,
    ) -> list[tuple[dict[str, Any], float]]: ...


def expand_hardware_query(question: str) -> str:
    """中英硬件术语扩展：保留原始问题与精确寄存器符号，并追加英文芯片手册对应术语。"""
    expansions: list[str] = []
    for zh_term, en_terms in HARDWARE_BILINGUAL_GLOSSARY.items():
        if zh_term in question:
            expansions.append(en_terms)
    if not expansions:
        return question
    return f"{question} {' '.join(expansions)}"


def hardware_tokenize(text: str) -> list[str]:
    """硬件标识符友好型分词器（专门供 BM25 稀疏检索使用）。

    关键设计：
    1. 保留完整十六进制地址，同时补充去前导零形式（如 0x0184 -> 同时产生 0x0184 和 0x184）。
    2. 保留完整下划线位域名（如 rb_pll1_ld_lost），同时切出子词以支持部分匹配。
    3. 保留 R0/R59/R105[1:0] 等短寄存器名（普通分词器常把 R0 这种 2 字符词过滤掉）。
    4. 中文采用 2-gram 切分，兼顾中英混合查询。
    """
    low = text.lower()
    tokens: list[str] = []

    # 1. 精确十六进制地址（加权写入两次提升稀疏匹配权重）
    for hx in HEX_RE.findall(low):
        tokens.append(hx)
        norm_hx = f"0x{int(hx, 16):x}"
        if norm_hx != hx:
            tokens.append(norm_hx)

    # 2. 精确 R 编号寄存器（如 r0、r59、r105[1:0]）
    for reg in REG_RE.findall(low):
        tokens.append(reg)
        if "[" in reg:
            tokens.append(reg.split("[", 1)[0])

    # 3. 英文标识符与下划线寄存器名
    for word in ASCII_WORD_RE.findall(low):
        if len(word) >= 2:
            tokens.append(word)
            if "_" in word:
                for part in word.split("_"):
                    if len(part) >= 2:
                        tokens.append(part)

    # 4. 中文 2-gram
    for seq in CJK_SEQ_RE.findall(low):
        if len(seq) == 1:
            tokens.append(seq)
        else:
            for i in range(len(seq) - 1):
                tokens.append(seq[i : i + 2])

    return tokens


def rrf_fuse(
    dense_ranked: list[str],
    bm25_ranked: list[str],
    *,
    k: int = 60,
    dense_weight: float = 1.0,
    bm25_weight: float = 1.2,
) -> list[tuple[str, float]]:
    """倒数排名融合算法（Reciprocal Rank Fusion）：无需归一化两路分数即可稳定融合排序。"""
    scores: dict[str, float] = {}
    for rank, cid in enumerate(dense_ranked, start=1):
        scores[cid] = scores.get(cid, 0.0) + dense_weight / (k + rank)
    for rank, cid in enumerate(bm25_ranked, start=1):
        scores[cid] = scores.get(cid, 0.0) + bm25_weight / (k + rank)
    return sorted(scores.items(), key=lambda x: x[1], reverse=True)


class HardwareBM25Index:
    """轻量级持久化 BM25 稀疏检索索引（与 Qdrant 稠密索引互补，专注精确寄存器与术语）。"""

    def __init__(self, index_path: Path | None = None) -> None:
        self.index_path = index_path
        self._docs: list[dict[str, Any]] = []
        self._by_id: dict[str, dict[str, Any]] = {}
        self._bm25: BM25Okapi | None = None

    def build(self, chunks: list[StructuredChunk]) -> None:
        """基于结构化子块构建内存 BM25 索引，并可选落盘保存。"""
        self._docs = [
            {
                "chunk_id": c.chunk_id,
                "source_file": c.source_file,
                "page": c.page,
                "section_title": c.section_title,
                "registers": c.registers,
                "has_table": c.has_table,
                "child_text": c.child_text,
                "parent_text": c.parent_text,
            }
            for c in chunks
        ]
        self._rebuild_runtime()
        if self.index_path is not None:
            self.index_path.parent.mkdir(parents=True, exist_ok=True)
            self.index_path.write_text(
                json.dumps(self._docs, ensure_ascii=False),
                encoding="utf-8",
            )

    def load(self) -> None:
        """从磁盘加载已保存的 BM25 语料索引（毫秒级加载）。"""
        if self.index_path is None or not self.index_path.exists():
            raise RuntimeError(
                f"BM25 索引文件不存在: {self.index_path}，请先执行 V2 入库。"
            )
        self._docs = json.loads(self.index_path.read_text(encoding="utf-8"))
        self._rebuild_runtime()

    def _rebuild_runtime(self) -> None:
        self._by_id = {d["chunk_id"]: d for d in self._docs}
        tokenized_corpus = [hardware_tokenize(d["child_text"]) for d in self._docs]
        self._bm25 = BM25Okapi(tokenized_corpus) if tokenized_corpus else None

    def ensure_loaded(self) -> None:
        if self._bm25 is None:
            self.load()

    def get_doc(self, chunk_id: str) -> dict[str, Any] | None:
        self.ensure_loaded()
        return self._by_id.get(chunk_id)

    def search(self, query: str, *, top_n: int = 25) -> list[tuple[str, float]]:
        """执行 BM25 稀疏检索，返回 [(chunk_id, bm25_score), ...]。"""
        self.ensure_loaded()
        if self._bm25 is None or not self._docs:
            return []
        q_tokens = hardware_tokenize(query)
        if not q_tokens:
            return []
        raw_scores = self._bm25.get_scores(q_tokens)
        ranked_indices = sorted(
            range(len(raw_scores)),
            key=lambda i: float(raw_scores[i]),
            reverse=True,
        )[:top_n]
        return [
            (self._docs[i]["chunk_id"], float(raw_scores[i]))
            for i in ranked_indices
            if float(raw_scores[i]) > 0.0
        ]


class LocalBgeReranker:
    """本地 BGE-Reranker-v2-m3 交叉编码器精排器（纯离线加载本机 E 盘权重）。"""

    def __init__(self, model_path: Path) -> None:
        self.model_path = model_path
        self._tokenizer: Any = None
        self._model: Any = None
        self._device: str = "cpu"

    def _load(self) -> None:
        if self._model is not None:
            return
        if not self.model_path.exists():
            raise FileNotFoundError(f"本地 Reranker 模型目录不存在: {self.model_path}")

        import torch
        from transformers import AutoModelForSequenceClassification, AutoTokenizer

        self._device = "cuda" if torch.cuda.is_available() else "cpu"
        logger.info("正在加载本地 Reranker: %s (device=%s)", self.model_path, self._device)
        self._tokenizer = AutoTokenizer.from_pretrained(
            str(self.model_path),
            local_files_only=True,
        )
        dtype = torch.float16 if self._device == "cuda" else torch.float32
        self._model = AutoModelForSequenceClassification.from_pretrained(
            str(self.model_path),
            local_files_only=True,
            dtype=dtype,
        )
        self._model.to(self._device)
        self._model.eval()

    def rerank(
        self,
        query: str,
        candidates: list[dict[str, Any]],
        *,
        top_k: int = 5,
    ) -> list[tuple[dict[str, Any], float]]:
        """对 RRF 粗排候选做交叉编码精排，输出 sigmoid 归一化相关性分数 [0, 1]。"""
        if not candidates:
            return []
        self._load()
        import torch

        pairs = [(query, str(c["child_text"])[:1600]) for c in candidates]
        inputs = self._tokenizer(
            pairs,
            padding=True,
            truncation=True,
            max_length=512,
            return_tensors="pt",
        ).to(self._device)

        with torch.inference_mode():
            logits = self._model(**inputs).logits.view(-1).float()
            scores = torch.sigmoid(logits).cpu().tolist()

        paired = list(zip(candidates, scores, strict=True))
        paired.sort(key=lambda x: x[1], reverse=True)
        return [(cand, round(float(sc), 4)) for cand, sc in paired[:top_k]]


class HybridRetrievedChunk(BaseModel):
    """V2 检索命中结果（包含子块文本、父页上下文以及检索来源轨迹）。"""

    source_file: str
    page: int
    section_title: str = ""
    score: float
    child_text: str
    parent_text: str


class HybridRAGv2:
    """V2 混合 RAG 引擎：结构化解析 + 父子分块 + Dense/BM25 RRF + 本地 BGE Rerank。"""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        qdrant_client: QdrantClient | None = None,
        qdrant_mode: str | None = None,
        embedder: OllamaEmbedder | None = None,
        bm25_index: HardwareBM25Index | None = None,
        reranker: RerankerProtocol | None = None,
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
        self.bm25 = bm25_index or HardwareBM25Index(self.settings.bm25_index_path)
        self.reranker: RerankerProtocol = reranker or LocalBgeReranker(
            self.settings.local_reranker_path
        )
        self.llm = llm_gateway or LLMGateway(self.settings)
        self.semantic_cache = HardwareSemanticCache(self.qdrant)
        self.collection = self.settings.qdrant_collection_v2

    def close(self) -> None:
        self.qdrant.close()

    def ingest_directory(
        self,
        datasheets_dir: Path | None = None,
        *,
        max_chunk_chars: int = 1000,
        max_table_chars: int = 2400,
        recreate: bool = True,
        batch_size: int = 16,
    ) -> IngestReport:
        """V2 全量入库：Markdown 表格解析 -> 父子分块 -> 同时构建 Qdrant 稠密库与 BM25 稀疏库。"""
        t0 = time.perf_counter()
        target_dir = datasheets_dir or self.settings.datasheets_dir
        pdf_files = sorted(target_dir.glob("*.pdf"))
        if not pdf_files:
            raise FileNotFoundError(f"目录下未找到任何 PDF 手册: {target_dir}")

        all_chunks: list[StructuredChunk] = []
        total_pages = 0
        for pdf_path in pdf_files:
            parsed_pages = parse_pdf_structured(pdf_path)
            total_pages += len(parsed_pages)
            for page_obj in parsed_pages:
                all_chunks.extend(
                    chunk_structured_page(
                        page_obj,
                        max_chunk_chars=max_chunk_chars,
                        max_table_chars=max_table_chars,
                    )
                )

        # 1. 构建并持久化 BM25 稀疏索引（毫秒级）
        self.bm25.build(all_chunks)

        # 2. 用本地 Ollama bge-m3 对增强后的子块做向量化并写入 Qdrant v2 集合
        vectors = self.embedder.embed_batch(
            [c.child_text for c in all_chunks],
            batch_size=batch_size,
        )
        vector_dim = len(vectors[0])

        exists = self.qdrant.collection_exists(self.collection)
        if recreate and exists:
            self.qdrant.delete_collection(self.collection)
            exists = False
        if not exists:
            self.qdrant.create_collection(
                collection_name=self.collection,
                vectors_config=VectorParams(size=vector_dim, distance=Distance.COSINE),
            )

        points = [
            PointStruct(
                id=c.chunk_id,
                vector=vec,
                payload={
                    "source_file": c.source_file,
                    "page": c.page,
                    "chunk_index": c.chunk_index,
                    "section_title": c.section_title,
                    "registers": c.registers,
                    "has_table": c.has_table,
                    "child_text": c.child_text,
                    "parent_text": c.parent_text,
                },
            )
            for c, vec in zip(all_chunks, vectors, strict=True)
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

    def retrieve(
        self,
        question: str,
        *,
        top_k: int = 5,
        recall_k: int = 25,
        rerank_pool: int = 15,
        use_reranker: bool = True,
    ) -> list[HybridRetrievedChunk]:
        """执行 V2 混合检索：中英术语扩展 -> Dense+BM25 双路召回 -> 自适应 RRF -> 可选 BGE 精排。"""
        if not self.qdrant.collection_exists(self.collection):
            raise RuntimeError(
                f"V2 向量集合 '{self.collection}' 尚未初始化，请先执行 V2 入库。"
            )

        # 1. 中英硬件术语扩展
        expanded_query = expand_hardware_query(question)

        # 2. 路径 A：Qdrant 稠密向量召回 Top-recall_k
        q_vec = self.embedder.embed_batch([expanded_query], batch_size=1)[0]
        dense_resp = self.qdrant.query_points(
            collection_name=self.collection,
            query=q_vec,
            limit=recall_k,
        )
        dense_ids: list[str] = []
        payload_cache: dict[str, dict[str, Any]] = {}
        for hit in dense_resp.points:
            cid = str(hit.id)
            dense_ids.append(cid)
            payload_cache[cid] = dict(hit.payload or {})

        # 3. 路径 B：硬件词法 BM25 稀疏召回 Top-recall_k
        bm25_hits = self.bm25.search(expanded_query, top_n=recall_k)
        bm25_ids = [cid for cid, _ in bm25_hits]

        # 4. 查询自适应 RRF 融合：含精确十六进制/寄存器符号时提高 BM25 权重，避免语义稀释
        has_exact_reg = bool(QUERY_HAS_EXACT_REG_RE.search(question))
        bm25_weight = 1.65 if has_exact_reg else 1.1
        fused = rrf_fuse(dense_ids, bm25_ids, k=60, dense_weight=1.0, bm25_weight=bm25_weight)

        # 收集候选文档详情（优先取 Qdrant payload，缺失则从 BM25 文档表补齐）
        candidates: list[tuple[dict[str, Any], float]] = []
        for cid, rrf_score in fused[: max(rerank_pool, top_k)]:
            doc = payload_cache.get(cid) or self.bm25.get_doc(cid)
            if doc is not None:
                candidates.append((doc, rrf_score))

        # 5. 可选精排：使用本地 bge-reranker-v2-m3 对 Top-15 做交叉编码精排
        if use_reranker and candidates:
            reranked = self.reranker.rerank(
                expanded_query,
                [doc for doc, _ in candidates],
                top_k=top_k,
            )
            final_pairs = reranked
        else:
            final_pairs = [(doc, round(sc, 4)) for doc, sc in candidates[:top_k]]

        return [
            HybridRetrievedChunk(
                source_file=str(doc.get("source_file", "")),
                page=int(doc.get("page", 0)),
                section_title=str(doc.get("section_title", "")),
                score=float(score),
                child_text=str(doc.get("child_text", "")),
                parent_text=str(doc.get("parent_text", doc.get("child_text", ""))),
            )
            for doc, score in final_pairs
        ]

    def _build_rag_prompt(self, question: str, hits: list[HybridRetrievedChunk]) -> str:
        """Parent-Child 去重拼装完整父页上下文，避免同一页重复送入浪费 Token。"""
        seen_pages: set[tuple[str, int]] = set()
        context_blocks: list[str] = []
        for idx, h in enumerate(hits, start=1):
            page_key = (h.source_file, h.page)
            if page_key in seen_pages:
                continue
            seen_pages.add(page_key)
            context_blocks.append(
                f"--- 参考页 {idx} [{h.source_file} P.{h.page}] (章节: {h.section_title} | 相关性: {h.score}) ---\n"
                f"{h.parent_text}"
            )
        return (
            "以下是混合检索与精排后命中的芯片手册完整参考页内容：\n\n"
            + "\n\n".join(context_blocks)
            + f"\n\n用户问题：{question}\n请严格按规则作答："
        )

    def query(
        self,
        question: str,
        *,
        top_k: int = 5,
        use_reranker: bool = True,
        use_cache: bool = True,
        provider: ProviderName | None = None,
        model: str | None = None,
    ) -> RagAnswer:
        """执行完整 V2 RAG 问答：硬件双重门控语义缓存 -> 子块混合检索 -> 父页去重生成。"""
        active_provider: ProviderName = provider or self.settings.default_llm_provider
        t0 = time.perf_counter()

        # 1. 硬件防误命中语义缓存查询（相似度 >= 0.94 且寄存器实体指纹完全一致才命中）
        query_vec: list[float] | None = None
        if use_cache:
            expanded = expand_hardware_query(question)
            query_vec = self.embedder.embed_batch([expanded], batch_size=1)[0]
            cached, sim = self.semantic_cache.lookup(
                question,
                query_vec,
                provider=active_provider,
                use_reranker=use_reranker,
            )
            if cached is not None:
                ans = RagAnswer.model_validate(cached)
                ans.question = question
                ans.retrieve_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                ans.generate_ms = 0.0
                ans.total_tokens = 0
                ans.cache_hit = True
                ans.cache_similarity = sim
                return ans

        hits = self.retrieve(question, top_k=top_k, use_reranker=use_reranker)
        retrieve_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        user_prompt = self._build_rag_prompt(question, hits)

        llm_resp = self.llm.generate(
            user_prompt,
            system_instruction=RAG_SYSTEM_PROMPT,
            provider=active_provider,
            model=model,
            temperature=0.1,
            max_tokens=1536,
            disable_thinking=True,
        )
        citations = [
            RetrievedChunk(
                source_file=h.source_file,
                page=h.page,
                score=h.score,
                text=h.child_text,
            )
            for h in hits
        ]
        result = RagAnswer(
            question=question,
            answer=llm_resp.text,
            provider=llm_resp.provider,
            model=llm_resp.model,
            qdrant_mode=self.qdrant_mode,
            retrieve_ms=retrieve_ms,
            generate_ms=llm_resp.latency_ms,
            total_tokens=llm_resp.total_tokens,
            citations=citations,
            cache_hit=False,
        )
        if use_cache and query_vec is not None:
            self.semantic_cache.store(
                question,
                query_vec,
                result.model_dump(mode="json"),
                provider=active_provider,
                use_reranker=use_reranker,
            )
        return result

    def query_stream(
        self,
        question: str,
        *,
        top_k: int = 5,
        use_reranker: bool = False,
        use_cache: bool = True,
        provider: ProviderName | None = None,
        model: str | None = None,
    ) -> Iterator[dict[str, Any]]:
        """SSE 流式 RAG 问答生成器：先推命中切片 -> 逐 Token 推回答（极低 TTFT）-> 推汇总统计并写缓存。"""
        active_provider: ProviderName = provider or self.settings.default_llm_provider
        active_model = model or (
            self.settings.local_llm_model
            if active_provider == "local"
            else self.settings.gemini_model
        )
        t0 = time.perf_counter()

        query_vec: list[float] | None = None
        if use_cache:
            expanded = expand_hardware_query(question)
            query_vec = self.embedder.embed_batch([expanded], batch_size=1)[0]
            cached, sim = self.semantic_cache.lookup(
                question,
                query_vec,
                provider=active_provider,
                use_reranker=use_reranker,
            )
            if cached is not None:
                ans = RagAnswer.model_validate(cached)
                hit_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                yield {
                    "event": "citations",
                    "citations": [c.model_dump(mode="json") for c in ans.citations],
                    "retrieve_ms": hit_ms,
                    "cache_hit": True,
                    "cache_similarity": sim,
                }
                yield {"event": "token", "delta": ans.answer}
                yield {
                    "event": "done",
                    "provider": ans.provider,
                    "model": ans.model,
                    "retrieve_ms": hit_ms,
                    "ttft_ms": hit_ms,
                    "generate_ms": 0.0,
                    "cache_hit": True,
                    "cache_similarity": sim,
                    "answer": ans.answer,
                }
                return

        hits = self.retrieve(question, top_k=top_k, use_reranker=use_reranker)
        retrieve_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        citations = [
            RetrievedChunk(
                source_file=h.source_file,
                page=h.page,
                score=h.score,
                text=h.child_text,
            )
            for h in hits
        ]
        yield {
            "event": "citations",
            "citations": [c.model_dump(mode="json") for c in citations],
            "retrieve_ms": retrieve_ms,
            "cache_hit": False,
            "cache_similarity": 0.0,
        }

        user_prompt = self._build_rag_prompt(question, hits)
        t_gen = time.perf_counter()
        ttft_ms = 0.0
        parts: list[str] = []
        for delta in self.llm.generate_stream(
            user_prompt,
            system_instruction=RAG_SYSTEM_PROMPT,
            provider=active_provider,
            model=active_model,
            temperature=0.1,
            max_tokens=1536,
            disable_thinking=True,
        ):
            if not parts:
                ttft_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            parts.append(delta)
            yield {"event": "token", "delta": delta}

        full_answer = "".join(parts).strip()
        gen_ms = round((time.perf_counter() - t_gen) * 1000.0, 2)
        if use_cache and query_vec is not None and full_answer:
            cache_obj = RagAnswer(
                question=question,
                answer=full_answer,
                provider=active_provider,
                model=active_model,
                qdrant_mode=self.qdrant_mode,
                retrieve_ms=retrieve_ms,
                generate_ms=gen_ms,
                total_tokens=0,
                citations=citations,
            )
            self.semantic_cache.store(
                question,
                query_vec,
                cache_obj.model_dump(mode="json"),
                provider=active_provider,
                use_reranker=use_reranker,
            )

        yield {
            "event": "done",
            "provider": active_provider,
            "model": active_model,
            "retrieve_ms": retrieve_ms,
            "ttft_ms": ttft_ms or round((time.perf_counter() - t0) * 1000.0, 2),
            "generate_ms": gen_ms,
            "cache_hit": False,
            "cache_similarity": 0.0,
            "answer": full_answer,
        }
