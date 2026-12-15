"""M1.3 单元测试：三阶多模态 PDF 解析漏斗、PPTX/RST 全格式解析、递归目录发现与毒丸 DLQ 隔离。"""

from __future__ import annotations

import asyncio
import zipfile
from pathlib import Path
from typing import Any

import pymupdf
import pytest

from boardops.ops.trace_store import TraceAndMemoryStore
from boardops.rag.cascading_parser import CascadingMultimodalParser, VLMDescriberProtocol
from boardops.rag.multi_format_parser import (
    discover_knowledge_files,
    infer_doc_domain,
    parse_file_to_chunks,
)
from boardops.workers.ingest_worker import process_ingest_event


class _StubVLM:
    def __init__(self) -> None:
        self.calls: list[tuple[str, int, str]] = []

    def describe_diagram(
        self,
        image_bytes: bytes,
        *,
        source_file: str,
        page: int,
        caption_hint: str = "",
    ) -> str:
        assert image_bytes.startswith(b"\x89PNG\r\n\x1a\n")
        self.calls.append((source_file, page, caption_hint))
        return (
            f"Timing diagram summary ({caption_hint}): CS* falling edge initiates 24-bit SPI frame "
            "A12-A0 and D7-D0 sampled on SCLK rising edge (0x182)."
        )


def _create_sample_pptx(path: Path, *, include_xxe: bool = False) -> None:
    slide_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"
       xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">
  <p:cSld><p:spTree>
    <p:sp><p:txBody>
      <a:p><a:r><a:t>5G 基站 LMK04828 时钟树设计评审</a:t></a:r></a:p>
      <a:p><a:r><a:t>上联 HUB-01 需升级至 V2.4.1 以修复 0x182 失锁告警。</a:t></a:r></a:p>
    </p:txBody></p:sp>
    <p:graphicFrame><a:graphic><a:graphicData>
      <a:tbl>
        <a:tr><a:tc><a:txBody><a:p><a:r><a:t>Register</a:t></a:r></a:p></a:txBody></a:tc>
              <a:tc><a:txBody><a:p><a:r><a:t>Expected</a:t></a:r></a:p></a:txBody></a:tc></a:tr>
        <a:tr><a:tc><a:txBody><a:p><a:r><a:t>0x182</a:t></a:r></a:p></a:txBody></a:tc>
              <a:tc><a:txBody><a:p><a:r><a:t>0x02</a:t></a:r></a:p></a:txBody></a:tc></a:tr>
      </a:tbl>
    </a:graphicData></a:graphic></p:graphicFrame>
  </p:spTree></p:cSld>
</p:sld>"""
    if include_xxe:
        slide_xml = '<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>\n' + slide_xml
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("ppt/slides/slide1.xml", slide_xml)


def _create_3tier_pdf(path: Path) -> None:
    doc = pymupdf.open()
    # Page 1: Tier 1 pure digital text
    p1 = doc.new_page()
    p1.insert_text(
        (72, 72), "1. Overview\nLMK04828 is an ultra-low noise clock jitter cleaner for 5G BBU."
    )

    # Page 2: Tier 2 structured register table
    p2 = doc.new_page()
    p2.insert_text((72, 48), "Table 2. Register Map Summary")
    # Draw crisp 3x3 grid for PyMuPDF find_tables()
    xs = [72, 180, 320, 480]
    ys = [70, 100, 130, 160]
    for y in ys:
        p2.draw_line((xs[0], y), (xs[-1], y))
    for x in xs:
        p2.draw_line((x, ys[0]), (x, ys[-1]))
    rows = [
        ["Address", "Field", "Description"],
        ["0x182", "RB_PLL1_LD_LOST", "PLL1 lock detect lost flag"],
        ["0x184", "RB_DAC_VALUE", "Holdover DAC readback"],
    ]
    for r_idx, row in enumerate(rows):
        for c_idx, cell in enumerate(row):
            p2.insert_text((xs[c_idx] + 6, ys[r_idx] + 20), cell)

    # Page 3: Tier 3 high-value visual diagram (large embedded PNG + Figure caption)
    p3 = doc.new_page()
    p3.insert_text((72, 60), "Figure 7. SPI Write Timing Diagram (LMK04828)")
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 320, 220), False)
    pix.clear_with(240)
    p3.insert_image(pymupdf.Rect(72, 90, 500, 420), pixmap=pix)

    doc.save(path)
    doc.close()


def test_pptx_rst_and_recursive_discovery(tmp_path: Path) -> None:
    """验证 .pptx/.rst 全格式解析、XXE 拦截与递归多级目录发现。"""
    sub = tmp_path / "kernel" / "spi"
    sub.mkdir(parents=True)

    pptx_path = tmp_path / "clock_review.pptx"
    _create_sample_pptx(pptx_path)
    slides, pptx_chunks = parse_file_to_chunks(pptx_path)
    assert slides == 1
    assert len(pptx_chunks) >= 1
    assert pptx_chunks[0].doc_type == "pptx"
    assert pptx_chunks[0].has_table is True
    assert "0x182" in pptx_chunks[0].child_text

    bad_pptx = tmp_path / "xxe.pptx"
    _create_sample_pptx(bad_pptx, include_xxe=True)
    with pytest.raises(ValueError, match="DTD|ENTITY"):
        parse_file_to_chunks(bad_pptx)

    rst_path = sub / "spidev.rst"
    rst_path.write_text(
        "SPI Userspace API\n"
        "=================\n\n"
        "Linux kernel SPI driver supports half-duplex and full-duplex register access.\n\n"
        "Clock Polarity\n"
        "--------------\n\n"
        "Use SPI_MODE_0 for LMK04828 24-bit programming frames.\n",
        encoding="utf-8",
    )
    sec_cnt, rst_chunks = parse_file_to_chunks(rst_path)
    assert sec_cnt >= 2
    assert rst_chunks[0].doc_type == "rst"
    assert rst_chunks[0].doc_domain == "linux_kernel"
    assert infer_doc_domain("3GPP_TS_38.104_v18.pdf") == "3gpp_spec"

    flat = discover_knowledge_files([tmp_path], recursive=False)
    rec = discover_knowledge_files([tmp_path], recursive=True)
    assert all(p.name != "spidev.rst" for p in flat)
    assert any(p.name == "spidev.rst" for p in rec)


def test_cascading_3tier_multimodal_parser_routing_and_vlm(tmp_path: Path) -> None:
    """验证三阶多模态解析器准确将 3 页分别路由至 Tier 1 / Tier 2 / Tier 3，并落盘 PNG + bbox。"""
    pdf_path = tmp_path / "synthetic_lmk04828.pdf"
    _create_3tier_pdf(pdf_path)

    vlm = _StubVLM()
    assert isinstance(vlm, VLMDescriberProtocol)
    crops_dir = tmp_path / "crops"
    parser = CascadingMultimodalParser(vlm_describer=vlm, image_output_dir=crops_dir)
    _pages, chunks, stats = parser.parse_pdf(
        pdf_path,
        chip_models=["LMK04828"],
        subsystem="clock",
    )
    assert stats.total_pages == 3
    assert stats.tier1_pages == 1
    assert stats.tier2_pages == 1
    assert stats.tier3_pages == 1
    assert stats.vlm_calls == 1
    assert stats.crops_saved == 1

    diag_chunks = [c for c in chunks if c.doc_type == "multimodal_diagram"]
    assert len(diag_chunks) == 1
    assert diag_chunks[0].parse_tier == "tier3_vlm_diagram"
    assert Path(diag_chunks[0].image_ref).exists()
    assert len(diag_chunks[0].bbox) == 4
    assert "SPI frame" in diag_chunks[0].child_text


def test_poison_pill_corrupt_pdf_routes_to_dlq(tmp_path: Path) -> None:
    """验证损坏的毒丸 PDF 在 ingest-worker 消费重试后自动进入 DLQ，不崩溃流水线。"""
    staging = tmp_path / "staging"
    staging.mkdir()
    corrupt_pdf = staging / "corrupt_poison.pdf"
    corrupt_pdf.write_bytes(b"%PDF-1.4\nNOT_A_VALID_PDF_STREAM_CORRUPTED")

    store = TraceAndMemoryStore(tmp_path / "dlq_test.db")
    dlq_messages: list[dict[str, Any]] = []

    async def _publish_dlq(msg: dict[str, Any]) -> None:
        dlq_messages.append(msg)

    class _MinimalRag:
        def ingest_single_file_v3(self, file_path: Path, **kwargs: Any) -> dict[str, Any]:
            _ = kwargs
            parse_file_to_chunks(file_path, enable_cascading_pdf=True)
            return {"chunk_count": 0}

    result = asyncio.run(
        process_ingest_event(
            {
                "job_id": "job_poison_1",
                "filename": "corrupt_poison.pdf",
                "file_path": str(corrupt_pdf),
                "tenant_id": "default",
            },
            rag_engine=_MinimalRag(),  # type: ignore[arg-type]
            store=store,
            publish_dlq=_publish_dlq,
            max_retries=2,
            backoff_base_sec=0.01,
            allowed_staging_dir=staging,
        )
    )
    assert result["status"] == "DLQ_FAILED"
    assert result["attempts"] == 2
    assert len(dlq_messages) == 1
    assert dlq_messages[0]["dlq_topic"] == "rag.ingest.dlq"
    store.close()
