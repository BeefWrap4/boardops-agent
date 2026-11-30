"""V1 Baseline RAG 离线单元测试（使用内存版 Qdrant + 模拟 Embedder/LLM，不依赖外部服务）。"""

from __future__ import annotations

from pathlib import Path

from qdrant_client import QdrantClient

from boardops.llm.client import LLMResponse
from boardops.rag.baseline import BaselineRAG, chunk_page_text


class DummyEmbedder:
    """确定性关键词投影向量器：仅用于单元测试验证入库与检索流程。"""

    KEYWORDS = ("holdover", "spi", "0x1ffd", "lmx2594", "vco", "register", "clock")

    def embed_batch(self, texts: list[str], batch_size: int = 16) -> list[list[float]]:
        vectors: list[list[float]] = []
        for t in texts:
            low = t.lower()
            vec = [1.0 if kw in low else 0.05 for kw in self.KEYWORDS]
            vectors.append(vec)
        return vectors


class DummyLLM:
    """模拟大模型网关：验证 RAG 上下文拼装与返回结构体字段。"""

    def generate(self, prompt: str, **kwargs: object) -> LLMResponse:
        assert "P." in prompt
        return LLMResponse(
            text="SPI_LOCK 位于 0x1FFD-0x1FFF [mock.pdf P.101]。",
            provider="local",
            model="dummy-model",
            latency_ms=12.5,
            total_tokens=42,
        )


def test_chunk_page_text_overlap_and_stability() -> None:
    text = "A" * 1000
    c1 = chunk_page_text("doc.pdf", 5, text, chunk_size=400, chunk_overlap=100)
    c2 = chunk_page_text("doc.pdf", 5, text, chunk_size=400, chunk_overlap=100)

    assert len(c1) == 3
    assert [x.chunk_id for x in c1] == [x.chunk_id for x in c2]
    assert all(x.page == 5 and x.source_file == "doc.pdf" for x in c1)


def test_baseline_rag_ingest_retrieve_and_query_in_memory(tmp_path: Path) -> None:
    import pymupdf

    # 动态生成一份 2 页测试 PDF
    pdf_path = tmp_path / "mock.pdf"
    doc = pymupdf.open()
    p1 = doc.new_page()
    p1.insert_text((72, 72), "Holdover mode keeps clock stable when PLL1 loses reference.")
    p2 = doc.new_page()
    p2.insert_text((72, 72), "SPI register 0x1FFD locks writes to SPI registers.")
    doc.save(pdf_path)
    doc.close()

    rag = BaselineRAG(
        qdrant_client=QdrantClient(":memory:"),
        qdrant_mode="memory",
        embedder=DummyEmbedder(),  # type: ignore[arg-type]
        llm_gateway=DummyLLM(),  # type: ignore[arg-type]
    )
    try:
        report = rag.ingest_directory(tmp_path, chunk_size=300, chunk_overlap=50)
        assert report.total_pages == 2
        assert report.total_chunks == 2
        assert report.vector_dim == len(DummyEmbedder.KEYWORDS)

        hits = rag.retrieve("How does SPI register 0x1FFD work?", top_k=2)
        assert hits[0].page == 2
        assert hits[0].source_file == "mock.pdf"

        ans = rag.query("How does SPI register 0x1FFD work?", top_k=2)
        assert "0x1FFD" in ans.answer
        assert ans.total_tokens == 42
        assert len(ans.citations) == 2
    finally:
        rag.close()
