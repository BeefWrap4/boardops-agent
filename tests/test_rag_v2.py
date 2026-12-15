"""V2 混合 RAG 离线单元测试（表格断词修复、父子分块、硬件 BM25 分词、RRF 与端到端 Mock）。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from qdrant_client import QdrantClient

from boardops.rag.hybrid_v2 import (
    HardwareBM25Index,
    HybridRAGv2,
    expand_hardware_query,
    hardware_tokenize,
    rrf_fuse,
)
from boardops.rag.parser import (
    ParsedPage,
    chunk_structured_page,
    clean_hardware_markdown,
    extract_hardware_entities,
)


class MockEmbedder:
    """仅返回常数向量，用来验证混合检索中 BM25 + RRF 在纯向量失效时仍能精准捞出目标寄存器页。"""

    def embed_batch(self, texts: list[str], batch_size: int = 16) -> list[list[float]]:
        return [[0.5, 0.5, 0.5, 0.5] for _ in texts]


class MockReranker:
    """简单基于词重合度打分的 Mock Reranker，用于离线测试 V2 精排管线。"""

    def rerank(
        self,
        query: str,
        candidates: list[dict[str, Any]],
        *,
        top_k: int = 5,
    ) -> list[tuple[dict[str, Any], float]]:
        q_tokens = set(hardware_tokenize(query))
        scored: list[tuple[dict[str, Any], float]] = []
        for cand in candidates:
            c_tokens = set(hardware_tokenize(str(cand["child_text"])))
            overlap = len(q_tokens & c_tokens) / max(1, len(q_tokens))
            scored.append((cand, round(overlap, 4)))
        scored.sort(key=lambda x: x[1], reverse=True)
        return scored[:top_k]


def test_clean_hardware_markdown_heals_broken_register_cells() -> None:
    raw = (
        "Submit Documentation Feedback\n"
        "Copyright © 2017–2019, Texas Instruments Incorporated\n"
        "|R0|RAMP<br>_EN|VCO_<br>PHAS<br>E_SY<br>NC_E<br>N|FCAL<br>_EN|RESE<br>T|POW<br>ERDO<br>WN|\n"
    )
    cleaned = clean_hardware_markdown(raw)
    assert "Copyright" not in cleaned
    assert "RAMP_EN" in cleaned
    assert "VCO_PHASE_SYNC_EN" in cleaned
    assert "FCAL_EN" in cleaned
    assert "RESET" in cleaned
    assert "POWERDOWN" in cleaned


def test_hardware_tokenize_and_bilingual_expansion() -> None:
    expanded = expand_hardware_query("LMK04828 进入保持模式时电荷泵状态")
    assert "Holdover" in expanded
    assert "charge pump" in expanded

    tokens = hardware_tokenize("Register 0x0184 RB_PLL1_LD_LOST R0[15] R59")
    assert "0x0184" in tokens
    assert "0x184" in tokens  # 归一化去前导零，兼容 0x0184 与 0x184 互查
    assert "rb_pll1_ld_lost" in tokens
    assert "r0" in tokens
    assert "r59" in tokens


def test_table_preserving_chunking_repeats_header_when_split() -> None:
    rows = "\n".join(f"|{i}|REG_FIELD_{i}|Description text for bit field {i}|" for i in range(40))
    table_md = f"# Register 0x184\n\n|BIT|NAME|DESCRIPTION|\n|---|---|---|\n{rows}"
    parsed = ParsedPage(
        source_file="ti_lmk04828_datasheet.pdf",
        page=100,
        section_title="Register 0x184",
        registers=extract_hardware_entities(table_md),
        markdown=table_md,
    )
    chunks = chunk_structured_page(parsed, max_chunk_chars=400, max_table_chars=600)
    assert len(chunks) >= 2
    # 每个切分后的子表都必须保留表头 "|BIT|NAME|DESCRIPTION|"
    assert all("|BIT|NAME|DESCRIPTION|" in c.child_text for c in chunks if c.has_table)
    assert all("0x184" in c.child_text for c in chunks)


def test_rrf_fuse_prioritizes_shared_top_hit() -> None:
    fused = rrf_fuse(["a", "b", "c"], ["b", "d", "a"], k=60, dense_weight=1.0, bm25_weight=1.5)
    assert fused[0][0] == "b"


def test_hybrid_v2_recovers_exact_register_when_dense_is_blind(tmp_path: Path) -> None:
    # 即使向量模型完全瞎（所有向量相同），V2 的 BM25 + RRF + Rerank 也必须精准找回 0x184 页面
    p99 = ParsedPage(
        source_file="ti_lmk04828_datasheet.pdf",
        page=99,
        section_title="Register 0x182",
        registers=["0x182", "RB_PLL1_LD_LOST"],
        markdown="# Register 0x182\nRB_PLL1_LD_LOST indicates PLL1 DLD loss.",
    )
    p100 = ParsedPage(
        source_file="ti_lmk04828_datasheet.pdf",
        page=100,
        section_title="Register 0x184",
        registers=["0x184", "RB_CLKin2_SEL"],
        markdown="# Register 0x184\nTable 83. Register 0x184 contains RB_CLKin2_SEL and RB_DAC_VALUE.",
    )
    chunks = chunk_structured_page(p99) + chunk_structured_page(p100)

    qdrant = QdrantClient(":memory:")
    bm25 = HardwareBM25Index(tmp_path / "bm25.json")
    bm25.build(chunks)

    rag = HybridRAGv2(
        qdrant_client=qdrant,
        qdrant_mode="memory",
        embedder=MockEmbedder(),  # type: ignore[arg-type]
        bm25_index=bm25,
        reranker=MockReranker(),
    )
    try:
        from qdrant_client.models import Distance, PointStruct, VectorParams

        from boardops.ops.security import ACLContext

        qdrant.create_collection(
            collection_name=rag.collection,
            vectors_config=VectorParams(size=4, distance=Distance.COSINE),
        )
        qdrant.upsert(
            collection_name=rag.collection,
            points=[
                PointStruct(
                    id=c.chunk_id,
                    vector=[0.5, 0.5, 0.5, 0.5],
                    payload={
                        "source_file": c.source_file,
                        "page": c.page,
                        "section_title": c.section_title,
                        "allowed_depts": ["public"],
                        "security_level": 0,
                        "child_text": c.child_text,
                        "parent_text": c.parent_text,
                    },
                )
                for c in chunks
            ],
        )

        # 未提供 ACLContext 时严格 Fail-Closed 返回空列表
        assert (
            rag.retrieve("LMK04828 寄存器 0x184 的各个位域是什么？", top_k=2, use_reranker=True)
            == []
        )

        hits = rag.retrieve(
            "LMK04828 寄存器 0x184 的各个位域是什么？",
            top_k=2,
            use_reranker=True,
            acl_context=ACLContext(user_dept="admin", security_clearance=2),
        )
        assert hits[0].page == 100
        assert "0x184" in hits[0].parent_text
    finally:
        rag.close()
