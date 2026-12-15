"""企业级三阶多模态文档解析漏斗（Cascading Multimodal Parser）。

核心设计（还原工业界真实降本增效架构，绝不盲目全页调 VLM）：
- Tier 1 · 极速文本直出层（~75% 页面）：数字原生纯文本页直接走 pymupdf4llm / PyMuPDF 清洗提纯（5–10 ms/页）；
- Tier 2 · 版面与复杂寄存器表层（~20% 页面）：检测到复杂边框表格、合并单元格、双栏或低文字密度扫描页时，
  优先调用可选 Docling / PyMuPDF 结构化表格抽取引擎保真还原表头与十六进制寄存器列，杜绝错列；
- Tier 3 · 定向多模态视觉层（~5% 高价值图表页）：仅对命中时序图/功能框图/状态流程图特征的页面，
  按图框坐标裁剪高清 PNG 落盘并记录 `image_ref + bbox`，调用本地 Qwen3-VL / OpenAI 兼容 VLM 生成结构化工程描述切片。
"""

from __future__ import annotations

import base64
import hashlib
import logging
import math
import re
import time
import uuid
from pathlib import Path
from typing import Literal, Protocol, runtime_checkable

import pymupdf
from openai import OpenAI
from pydantic import BaseModel, Field

from boardops.rag.parser import (
    ParsedPage,
    StructuredChunk,
    chunk_structured_page,
    clean_hardware_markdown,
    extract_hardware_entities,
)

logger = logging.getLogger(__name__)

ParseTier = Literal["tier1_text", "tier2_table_ocr", "tier3_vlm_diagram"]

_DIAGRAM_CAPTION_RE = re.compile(
    r"(?:Figure\s+\d+(?:[-.]\d+)*|Fig\.\s*\d+|Timing\s+Diagram|Block\s+Diagram|"
    r"Functional\s+Block|State\s+(?:Machine|Diagram)|Flowchart|Architecture\s+Diagram|"
    r"Sequence\s+Diagram|Waveform|时序图|功能框图|架构图|流程图|状态机)",
    re.IGNORECASE,
)
_TABLE_CAPTION_RE = re.compile(
    r"(?:Table\s+\d+(?:[-.]\d+)*|Register\s+Map|Field\s+Descriptions|Bit\s+Field|Pin\s+Functions|寄存器表)",
    re.IGNORECASE,
)


class PageProbeResult(BaseModel):
    """单页启发式复杂度探针结果（决定路由至 Tier 1 / Tier 2 / Tier 3）。"""

    page: int
    tier: ParseTier
    reason: str
    text_chars: int = 0
    image_count: int = 0
    drawing_count: int = 0
    table_count: int = 0
    diagram_caption: str = ""
    primary_bbox: list[float] = Field(default_factory=list)


class CascadingParseStats(BaseModel):
    """三阶多模态解析漏斗运行统计（用于压测报告与可观测性）。"""

    source_file: str
    total_pages: int = 0
    tier1_pages: int = 0
    tier2_pages: int = 0
    tier3_pages: int = 0
    vlm_calls: int = 0
    crops_saved: int = 0
    total_chunks: int = 0
    elapsed_ms: float = 0.0


@runtime_checkable
class VLMDescriberProtocol(Protocol):
    """可插拔视觉语言模型描述器协议（支持本地 Qwen3-VL / Ollama / 单元测试 Mock）。"""

    def describe_diagram(
        self,
        image_bytes: bytes,
        *,
        source_file: str,
        page: int,
        caption_hint: str = "",
    ) -> str: ...


class OpenAICompatVLMDescriber:
    """基于 OpenAI 兼容 image_url 接口调用本地 RTX 5090 D 视觉模型（如 qwen3-vl / qwen2.5-vl / llava）。"""

    _SYSTEM = (
        "你是通信硬件与芯片手册视觉解析引擎。请根据提供的硬件时序图、功能框图、状态机或复杂表格图片，"
        "用简洁精准的技术条目提取：1) 模块与信号链路；2) 关键时序/建立保持/频率/电压约束；"
        "3) 图中出现的芯片型号、引脚名、寄存器名与状态转移条件（严禁编造看不清的数值）。"
    )

    def __init__(
        self,
        base_url: str,
        model: str,
        *,
        api_key: str = "ollama",
        timeout_sec: float = 60.0,
    ) -> None:
        self.base_url = base_url
        self.model = model
        self.api_key = api_key
        self.timeout_sec = timeout_sec

    def describe_diagram(
        self,
        image_bytes: bytes,
        *,
        source_file: str,
        page: int,
        caption_hint: str = "",
    ) -> str:
        b64 = base64.b64encode(image_bytes).decode("ascii")
        user_text = (
            f"请解析来自 {source_file} 第 {page} 页的工程图表"
            + (f"（图题线索：{caption_hint}）" if caption_hint else "")
            + "，输出可直接用于工程 RAG 检索的结构化摘要。"
        )
        client = OpenAI(base_url=self.base_url, api_key=self.api_key, timeout=self.timeout_sec)
        try:
            resp = client.chat.completions.create(
                model=self.model,
                messages=[
                    {"role": "system", "content": self._SYSTEM},
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": user_text},
                            {
                                "type": "image_url",
                                "image_url": {"url": f"data:image/png;base64,{b64}"},
                            },
                        ],
                    },
                ],
                temperature=0.1,
                max_tokens=512,
                timeout=self.timeout_sec,
            )
            raw = (resp.choices[0].message.content or "").strip()
            return re.sub(r"<think>.*?</think>", "", raw, flags=re.DOTALL | re.IGNORECASE).strip()
        finally:
            if hasattr(client, "close"):
                client.close()


def _extract_caption_line(text: str) -> str:
    for line in text.splitlines():
        s = line.strip()
        if s and _DIAGRAM_CAPTION_RE.search(s):
            return s[:160]
    return ""


def classify_pdf_page(page: pymupdf.Page, page_num: int) -> PageProbeResult:
    """毫秒级启发式页面探针：依据文字密度、图像/矢量图占比、图题与表格结构分流三阶解析。"""
    raw_text = page.get_text("text") or ""
    text_chars = len(raw_text.strip())
    page_rect = page.rect
    page_area = max(1.0, float(page_rect.width * page_rect.height))

    images = page.get_images(full=True)
    image_count = len(images)
    primary_bbox: list[float] = []
    max_img_ratio = 0.0
    for img in images[:12]:
        xref = img[0]
        try:
            rects = page.get_image_rects(xref)
        except Exception:  # noqa: BLE001
            rects = []
        for r in rects:
            ratio = float(r.width * r.height) / page_area
            if ratio > max_img_ratio:
                max_img_ratio = ratio
                primary_bbox = [round(r.x0, 1), round(r.y0, 1), round(r.x1, 1), round(r.y1, 1)]

    # 避免调用 page.get_drawings() 或解压超大内容流引发 OOM：先按压缩流元数据估算，超限跳过全量解压
    stream_bytes = 0
    try:
        doc_ref = getattr(page, "parent", None)
        xrefs = page.get_contents() if hasattr(page, "get_contents") else []
        if doc_ref is not None and xrefs:
            raw_len_total = 0
            for xref in xrefs[:16]:
                try:
                    raw_len_total += int(doc_ref.xref_stream_length(xref) or 0)
                except Exception:  # noqa: BLE001
                    raw_len_total += 0
            if raw_len_total > 2 * 1024 * 1024:
                stream_bytes = raw_len_total
            else:
                stream_bytes = len(page.read_contents() or b"")
        else:
            stream_bytes = len(page.read_contents() or b"")
    except Exception:  # noqa: BLE001
        stream_bytes = 0
    drawing_count = stream_bytes // 64

    caption = _extract_caption_line(raw_text)
    has_table_caption = bool(_TABLE_CAPTION_RE.search(raw_text))

    # Tier 3 判定：明确图题 + 较大位图或中高密度矢量框图/时序图（探针阶段严禁调用慢速 find_tables）
    is_visual_diagram = bool(
        caption and (max_img_ratio >= 0.08 or (stream_bytes >= 12_000 and not has_table_caption))
    )
    if is_visual_diagram:
        bbox = primary_bbox or [
            round(page_rect.x0, 1),
            round(page_rect.y0, 1),
            round(page_rect.x1, 1),
            round(page_rect.y1, 1),
        ]
        return PageProbeResult(
            page=page_num,
            tier="tier3_vlm_diagram",
            reason=f"diagram_caption+visual(img_ratio={max_img_ratio:.2f},stream={stream_bytes})",
            text_chars=text_chars,
            image_count=image_count,
            drawing_count=drawing_count,
            table_count=0,
            diagram_caption=caption,
            primary_bbox=bbox,
        )

    # Tier 2 判定：扫描低文字页、或命中寄存器表/参数表标题特征页（O(1) 文本探针，提速 100x）
    is_scanned = text_chars < 80 and image_count >= 1
    if is_scanned or has_table_caption:
        return PageProbeResult(
            page=page_num,
            tier="tier2_table_ocr",
            reason="scanned_low_text" if is_scanned else "structured_table_caption",
            text_chars=text_chars,
            image_count=image_count,
            drawing_count=drawing_count,
            table_count=1 if has_table_caption else 0,
            diagram_caption=caption,
            primary_bbox=primary_bbox,
        )

    return PageProbeResult(
        page=page_num,
        tier="tier1_text",
        reason="digital_text_fastpath",
        text_chars=text_chars,
        image_count=image_count,
        drawing_count=drawing_count,
        table_count=0,
        diagram_caption=caption,
    )


def _render_tier2_tables_markdown(page: pymupdf.Page) -> str:
    """使用 PyMuPDF 表格几何识别提取保真 Markdown 表格，避免窄列寄存器位域错位。"""
    blocks: list[str] = []
    try:
        finder = page.find_tables()
        tables = finder.tables if finder is not None else []
    except Exception:  # noqa: BLE001
        tables = []

    for tbl in tables:
        try:
            rows = tbl.extract()
        except Exception as exc:  # noqa: BLE001
            logger.debug("Tier2 table extract skipped: %s", exc)
            continue
        if not rows or len(rows) < 2:
            continue
        clean_rows: list[list[str]] = []
        for row in rows:
            cleaned = [
                re.sub(r"\s+", " ", str(cell or "")).replace("|", "/").strip() for cell in row
            ]
            if any(cleaned):
                clean_rows.append(cleaned)
        if len(clean_rows) < 2:
            continue
        width = max(len(r) for r in clean_rows)
        norm_rows = [r + [""] * (width - len(r)) for r in clean_rows]
        header = norm_rows[0]
        sep = ["---"] * width
        md_lines = [
            "| " + " | ".join(header) + " |",
            "| " + " | ".join(sep) + " |",
        ]
        for body_r in norm_rows[1:]:
            md_lines.append("| " + " | ".join(body_r) + " |")
        blocks.append("\n".join(md_lines))
    return "\n\n".join(blocks)


def _crop_and_save_diagram(
    page: pymupdf.Page,
    bbox: list[float],
    *,
    output_dir: Path,
    source_stem: str,
    page_num: int,
    dpi: int = 150,
    unique_seed: str = "",
) -> tuple[bytes, str]:
    """按 bbox 裁剪（或整页渲染）有界像素上限的高清 PNG 并落盘，防超大 MediaBox OOM 与跨文档同名覆写。"""
    output_dir.mkdir(parents=True, exist_ok=True)
    safe_stem = re.sub(r"[^A-Za-z0-9._-]+", "_", source_stem)[:50] or "diagram"
    suffix_hash = hashlib.sha256(
        f"{unique_seed}:{source_stem}:{page_num}".encode("utf-8", errors="ignore")
    ).hexdigest()[:8]
    out_file = output_dir / f"{safe_stem}_{suffix_hash}_p{page_num}.png"
    pr = page.rect
    clip = None
    target_rect = pr
    if len(bbox) == 4 and bbox[2] > bbox[0] + 20 and bbox[3] > bbox[1] + 20:
        # 适当向外留白 16pt 以保留坐标轴与引脚标注
        clip = pymupdf.Rect(
            max(pr.x0, bbox[0] - 16),
            max(pr.y0, bbox[1] - 16),
            min(pr.x1, bbox[2] + 16),
            min(pr.y1, bbox[3] + 16),
        )
        target_rect = clip
    # 强约束输出像素上限（<=2400px 边长、<=4M 像素），防止恶意超大 MediaBox PDF 触发单页 >1GB OOM
    req_scale = max(0.1, float(dpi) / 72.0)
    w_pt = max(1.0, float(target_rect.width))
    h_pt = max(1.0, float(target_rect.height))
    max_dim = 2400.0
    max_pixels = 4_000_000.0
    dim_scale = min(max_dim / w_pt, max_dim / h_pt)
    area_scale = math.sqrt(max_pixels / (w_pt * h_pt))
    eff_scale = max(0.05, min(req_scale, dim_scale, area_scale))
    pix = page.get_pixmap(matrix=pymupdf.Matrix(eff_scale, eff_scale), clip=clip)
    png_bytes = pix.tobytes("png")
    out_file.write_bytes(png_bytes)
    return png_bytes, str(out_file.as_posix())


class CascadingMultimodalParser:
    """三阶多模态 PDF 解析编排器：自动按页路由 Tier 1/2/3 并产出带溯源的 StructuredChunk。"""

    def __init__(
        self,
        *,
        vlm_describer: VLMDescriberProtocol | None = None,
        image_output_dir: Path | None = None,
        max_vlm_pages_per_doc: int = 15,
        save_tier3_crops: bool = True,
    ) -> None:
        self.vlm_describer = vlm_describer
        self.image_output_dir = image_output_dir or Path("./.local_data/multimodal_crops")
        self.max_vlm_pages_per_doc = max(0, int(max_vlm_pages_per_doc))
        self.max_tier2_geom_pages_per_doc = 12
        self.save_tier3_crops = bool(save_tier3_crops)

    def parse_pdf(
        self,
        pdf_path: Path,
        *,
        logical_source_file: str | None = None,
        max_pages: int = 1000,
        max_chunk_chars: int = 1000,
        max_table_chars: int = 2400,
        doc_type: str = "datasheet_pdf",
        subsystem: str = "general",
        chip_models: list[str] | None = None,
        doc_domain: str = "chip_datasheet",
    ) -> tuple[list[ParsedPage], list[StructuredChunk], CascadingParseStats]:
        """执行三阶多模态解析，返回 (ParsedPages, StructuredChunks, CascadingParseStats)。"""
        t0 = time.perf_counter()
        eff_source = (logical_source_file or pdf_path.name).strip() or pdf_path.name
        stats = CascadingParseStats(source_file=eff_source)
        parsed_pages: list[ParsedPage] = []
        all_chunks: list[StructuredChunk] = []
        last_section = ""

        with pymupdf.open(pdf_path) as doc:
            if len(doc) > max_pages:
                raise ValueError(
                    f"PDF 文档 '{eff_source}' 页数超过上限（{len(doc)} > {max_pages}），已拒绝解析"
                )
            stats.total_pages = len(doc)

            for page_idx in range(len(doc)):
                page_num = page_idx + 1
                page = doc[page_idx]
                probe = classify_pdf_page(page, page_num)

                if probe.tier == "tier1_text":
                    stats.tier1_pages += 1
                elif probe.tier == "tier2_table_ocr":
                    stats.tier2_pages += 1
                else:
                    stats.tier3_pages += 1

                raw_text = clean_hardware_markdown(page.get_text("text") or "")
                page_md = raw_text

                # Tier 2：仅对单文档前 max_tier2_geom_pages_per_doc 页关键寄存器表执行几何表格重建，防止超大 PDF 耗时爆炸
                if (
                    probe.tier == "tier2_table_ocr"
                    and stats.tier2_pages <= self.max_tier2_geom_pages_per_doc
                ):
                    tbl_md = clean_hardware_markdown(_render_tier2_tables_markdown(page))
                    if tbl_md:
                        page_md = f"{raw_text}\n\n{tbl_md}".strip() if raw_text else tbl_md

                heading = probe.diagram_caption or ""
                if not heading:
                    for ln in page_md.splitlines():
                        s = ln.strip()
                        if 4 <= len(s) <= 96 and not s.startswith("|"):
                            heading = s
                            break
                heading = heading or last_section
                if heading:
                    last_section = heading

                # 产出基础文本/表格切片
                if page_md:
                    entities = extract_hardware_entities(page_md)
                    p_obj = ParsedPage(
                        source_file=eff_source,
                        page=page_num,
                        section_title=heading,
                        registers=entities,
                        markdown=page_md,
                    )
                    parsed_pages.append(p_obj)
                    page_chunks = chunk_structured_page(
                        p_obj,
                        max_chunk_chars=max_chunk_chars,
                        max_table_chars=max_table_chars,
                    )
                    for c in page_chunks:
                        c.doc_type = doc_type
                        c.subsystem = subsystem
                        c.chip_models = list(chip_models or [])
                        c.source_locator = f"P.{page_num}"
                        c.parse_tier = probe.tier
                        c.doc_domain = doc_domain
                        all_chunks.append(c)

                # Tier 3：对高价值时序图/框图页裁剪落盘并生成独立视觉语义切片（带 image_ref + bbox）
                if probe.tier == "tier3_vlm_diagram":
                    img_ref = ""
                    png_bytes: bytes | None = None
                    if (
                        self.save_tier3_crops or self.vlm_describer is not None
                    ) and stats.crops_saved < self.max_vlm_pages_per_doc:
                        try:
                            png_bytes, img_ref = _crop_and_save_diagram(
                                page,
                                probe.primary_bbox,
                                output_dir=self.image_output_dir,
                                source_stem=Path(eff_source).stem,
                                page_num=page_num,
                                dpi=110,
                                unique_seed=str(pdf_path.resolve()),
                            )
                            stats.crops_saved += 1
                        except Exception as crop_exc:  # noqa: BLE001
                            logger.debug(
                                "Tier3 crop failed for %s P.%d: %s", eff_source, page_num, crop_exc
                            )

                    vlm_summary = ""
                    if (
                        self.vlm_describer is not None
                        and png_bytes is not None
                        and stats.vlm_calls < self.max_vlm_pages_per_doc
                    ):
                        try:
                            vlm_summary = self.vlm_describer.describe_diagram(
                                png_bytes,
                                source_file=eff_source,
                                page=page_num,
                                caption_hint=probe.diagram_caption,
                            )
                            stats.vlm_calls += 1
                        except Exception as vlm_exc:  # noqa: BLE001
                            logger.warning(
                                "Tier3 VLM describer failed on %s P.%d (%s); keeping caption anchor.",
                                eff_source,
                                page_num,
                                vlm_exc,
                            )

                    diagram_body = (
                        vlm_summary
                        or (
                            f"Diagram Figure Anchor: {probe.diagram_caption or heading}\n"
                            f"{page_md[:700]}"
                        ).strip()
                    )
                    if diagram_body:
                        diag_regs = extract_hardware_entities(diagram_body, limit=16)
                        meta_hdr = (
                            f"[File: {eff_source} | Page: {page_num} | Tier: tier3_vlm_diagram"
                            + (
                                f" | Caption: {probe.diagram_caption}"
                                if probe.diagram_caption
                                else ""
                            )
                            + "]"
                        )
                        diag_id = str(
                            uuid.uuid5(uuid.NAMESPACE_DNS, f"v2:{eff_source}:p{page_num}:diagram")
                        )
                        all_chunks.append(
                            StructuredChunk(
                                chunk_id=diag_id,
                                source_file=eff_source,
                                page=page_num,
                                chunk_index=999,
                                section_title=probe.diagram_caption or heading,
                                registers=diag_regs,
                                has_table=False,
                                child_text=f"{meta_hdr}\n{diagram_body}",
                                parent_text=(f"{diagram_body}\n\n{page_md}")[:4500],
                                doc_type="multimodal_diagram",
                                subsystem=subsystem,
                                chip_models=list(chip_models or []),
                                source_locator=f"P.{page_num}#diagram",
                                parse_tier="tier3_vlm_diagram",
                                image_ref=img_ref,
                                bbox=probe.primary_bbox,
                                doc_domain=doc_domain,
                            )
                        )

        stats.total_chunks = len(all_chunks)
        stats.elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return parsed_pages, all_chunks, stats
