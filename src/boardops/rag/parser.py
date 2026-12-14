"""V2 结构化硬件手册解析器 + 表格修复 + Parent-Child 父子分块模块。

针对 V1 评测暴露的两大核心问题做定向升级：
1. 寄存器位图/描述表格在 PDF 抽取时容易因列宽窄出现 <br> 断词（如 FCAL<br>_EN、RESE<br>T、POW<br>ERDO<br>WN），
   通过正则修复将断裂的寄存器标识符重新拼合，恢复完整表格结构。
2. 固定长度切块会从中间截断寄存器表格。本模块按 Markdown 标题和表格边界做原子切片，
   超大表格按行拆分时自动重复表头，并保留整页 Parent 上下文供生成阶段使用。
"""

from __future__ import annotations

import re
import uuid
from pathlib import Path

import pymupdf
import pymupdf4llm
from pydantic import BaseModel, Field

# TI 等厂商手册每页重复出现的页眉页脚噪音模式（去除后能显著提升检索信噪比）
BOILERPLATE_PATTERNS = (
    re.compile(r"Submit Documentation Feedback", re.IGNORECASE),
    re.compile(r"Copyright\s*©.*Texas Instruments.*", re.IGNORECASE),
    re.compile(r"Product Folder Links:.*", re.IGNORECASE),
    re.compile(r"^\*\*www\.ti\.com\*\*$|^www\.ti\.com$", re.IGNORECASE),
)

# 匹配表格窄列中被 <br> 拆断的大写寄存器/位域标识符，例如 RAMP<br>_EN、RESE<br>T、VCO_<br>PHAS<br>E
BROKEN_REG_TOKEN_RE = re.compile(r"([A-Z0-9_]{2,})<br>([A-Z0-9_]{1,})")
HEX_ADDR_RE = re.compile(r"\b0x[0-9A-Fa-f]{2,4}\b")
HEX_SUFFIX_RE = re.compile(r"\b(?=[0-9A-Fa-f]*\d)([0-9A-Fa-f]{2,4})h\b")
REG_INDEX_RE = re.compile(r"\bR\d{1,3}(?:\[\d+(?::\d+)?\])?\b")
UNDERSCORE_SYM_RE = re.compile(r"\b[A-Za-z][A-Za-z0-9]*_[A-Za-z0-9_]+\b")
HEADING_RE = re.compile(r"^#{1,4}\s+(.+)$")


class ParsedPage(BaseModel):
    """结构化解析后的单页芯片手册。"""

    source_file: str
    page: int = Field(ge=1)
    section_title: str
    registers: list[str]
    markdown: str


class StructuredChunk(BaseModel):
    """V2 父子分块结构体：child_text 用于精确检索，parent_text 用于给 LLM 提供完整上下文。"""

    chunk_id: str
    source_file: str
    page: int = Field(ge=1)
    chunk_index: int
    section_title: str
    registers: list[str]
    has_table: bool
    child_text: str
    parent_text: str
    # v2.0 企业级多源异构文档元数据（保持默认值兼容既有代码与测试）
    doc_type: str = "datasheet_pdf"
    subsystem: str = "general"
    chip_models: list[str] = Field(default_factory=list)
    source_locator: str = ""
    # v2.0 三阶多模态摄取溯源字段（Tier 1 文本 / Tier 2 表格 OCR / Tier 3 定向 VLM 图表）
    parse_tier: str = "tier1_text"
    image_ref: str = ""
    bbox: list[float] = Field(default_factory=list)
    doc_domain: str = ""


def clean_hardware_markdown(raw_md: str) -> str:
    """清洗芯片手册 Markdown：去页眉页脚噪音、拼合被 <br> 折断的寄存器字段名。"""
    text = raw_md.replace("\r\n", "\n")

    # 多次迭代修复连续多段折断（例如 VCO_<br>PHAS<br>E_SY<br>NC_E<br>N -> VCO_PHASE_SYNC_EN）
    prev = None
    while prev != text:
        prev = text
        text = BROKEN_REG_TOKEN_RE.sub(r"\1\2", text)

    # 剩余表格内正文换行符替换为空格，保留可读语义
    text = text.replace("<br>", " ")

    cleaned_lines: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            cleaned_lines.append("")
            continue
        if any(pat.search(stripped) for pat in BOILERPLATE_PATTERNS):
            continue
        cleaned_lines.append(line.rstrip())

    # 压缩连续多空行
    merged = re.sub(r"\n{3,}", "\n\n", "\n".join(cleaned_lines)).strip()
    return merged


def extract_hardware_entities(text: str, *, limit: int = 24) -> list[str]:
    """抽取文本中的硬件关键标识符（十六进制寄存器地址、R编号、下划线寄存器/位域名）。"""
    seen: set[str] = set()
    entities: list[str] = []

    def _add(val: str) -> None:
        key = val.lower()
        if key not in seen and len(entities) < limit:
            seen.add(key)
            entities.append(val)

    for m in HEX_ADDR_RE.findall(text):
        norm_hex = f"0x{int(m, 16):X}"
        _add(m)
        if norm_hex.lower() != m.lower():
            _add(norm_hex)

    # 识别 TI PMBus/I2C 手册常见的后缀 h 十六进制地址（如 79h / 7Ah / 06h -> 同时产出 0x79）
    for hx in HEX_SUFFIX_RE.findall(text):
        val = int(hx, 16)
        _add(f"{hx}h")
        _add(f"0x{val:X}")

    for m in REG_INDEX_RE.findall(text):
        _add(m)
        if "[" in m:
            _add(m.split("[", 1)[0])

    for m in UNDERSCORE_SYM_RE.findall(text):
        # 过滤纯数字或过短噪音
        if len(m) >= 4:
            _add(m)

    return entities


def _extract_primary_heading(md_text: str) -> str:
    """提取本页主章节标题，便于元数据溯源与索引增强。"""
    for line in md_text.splitlines():
        m = HEADING_RE.match(line.strip())
        if m:
            return re.sub(r"[*_`]", "", m.group(1)).strip()
    return ""


def parse_pdf_structured(
    pdf_path: Path,
    *,
    max_pages: int = 1000,
    logical_source_file: str | None = None,
) -> list[ParsedPage]:
    """使用 pymupdf4llm 按页解析芯片手册为结构化 Markdown（保留表格与章节标题）。"""
    eff_source = (logical_source_file or pdf_path.name).strip() or pdf_path.name
    with pymupdf.open(pdf_path) as doc:
        if len(doc) > max_pages:
            raise ValueError(
                f"PDF 文档 '{eff_source}' 页数超过上限（{len(doc)} > {max_pages}），已拒绝解析"
            )
    page_docs = pymupdf4llm.to_markdown(
        str(pdf_path),
        page_chunks=True,
        show_progress=False,
    )
    pages: list[ParsedPage] = []
    last_section = ""

    for idx, page_item in enumerate(page_docs, start=1):
        raw_text = page_item.get("text", "") if isinstance(page_item, dict) else str(page_item)
        cleaned = clean_hardware_markdown(raw_text)
        if not cleaned:
            continue
        heading = _extract_primary_heading(cleaned) or last_section
        if heading:
            last_section = heading
        entities = extract_hardware_entities(cleaned)
        pages.append(
            ParsedPage(
                source_file=eff_source,
                page=idx,
                section_title=heading,
                registers=entities,
                markdown=cleaned,
            )
        )
    return pages


def _split_into_atomic_blocks(md_text: str) -> list[tuple[str, bool]]:
    """将单页 Markdown 拆分为原子块：普通段落块 vs 完整 Markdown 表格块（不拆散表格）。"""
    blocks: list[tuple[str, bool]] = []
    lines = md_text.splitlines()
    buf: list[str] = []
    in_table = False

    def _flush() -> None:
        nonlocal buf
        content = "\n".join(buf).strip()
        if content:
            blocks.append((content, in_table))
        buf = []

    for line in lines:
        is_table_line = line.lstrip().startswith("|")
        is_heading = bool(HEADING_RE.match(line.strip()))

        if is_table_line and not in_table:
            _flush()
            in_table = True
            buf.append(line)
        elif not is_table_line and in_table:
            _flush()
            in_table = False
            if line.strip():
                buf.append(line)
        elif is_heading and not in_table:
            _flush()
            buf.append(line)
        elif not line.strip() and not in_table:
            _flush()
        else:
            buf.append(line)

    _flush()
    return blocks


def _split_large_table(table_md: str, max_table_chars: int) -> list[str]:
    """若单个寄存器大表超过 max_table_chars，按行切分并在每个子表顶部自动重复表头。"""
    if len(table_md) <= max_table_chars:
        return [table_md]

    lines = [ln for ln in table_md.splitlines() if ln.strip()]
    if len(lines) <= 3:
        return [table_md]

    # 标准 Markdown 表格前两行为表头 + 分隔线
    header = lines[:2] if "---" in lines[1] else lines[:1]
    body_rows = lines[len(header) :]
    sub_tables: list[str] = []
    current = list(header)
    cur_len = sum(len(x) + 1 for x in header)

    for row in body_rows:
        if len(current) > len(header) and cur_len + len(row) + 1 > max_table_chars:
            sub_tables.append("\n".join(current))
            current = list(header)
            cur_len = sum(len(x) + 1 for x in header)
        current.append(row)
        cur_len += len(row) + 1

    if len(current) > len(header):
        sub_tables.append("\n".join(current))
    return sub_tables or [table_md]


def chunk_structured_page(
    parsed: ParsedPage,
    *,
    max_chunk_chars: int = 1000,
    max_table_chars: int = 2400,
) -> list[StructuredChunk]:
    """执行表格感知 + Parent-Child 父子分块，并注入章节与寄存器元数据前缀。"""
    blocks = _split_into_atomic_blocks(parsed.markdown)
    # 父上下文限制在 4500 字符内，保证单页上下文完整又不撑爆本地小模型窗口
    parent_text = parsed.markdown[:4500]
    raw_chunks: list[tuple[str, bool, str]] = []

    active_section = parsed.section_title
    buf_parts: list[str] = []
    buf_len = 0
    buf_has_table = False

    def _flush_buf() -> None:
        nonlocal buf_parts, buf_len, buf_has_table
        if buf_parts:
            raw_chunks.append(("\n\n".join(buf_parts), buf_has_table, active_section))
            buf_parts = []
            buf_len = 0
            buf_has_table = False

    for block_text, is_table in blocks:
        if not is_table:
            heading_match = HEADING_RE.match(block_text.splitlines()[0].strip())
            if heading_match:
                _flush_buf()
                active_section = re.sub(r"[*_`]", "", heading_match.group(1)).strip()

        if is_table:
            sub_tables = _split_large_table(block_text, max_table_chars=max_table_chars)
            for idx_t, tbl in enumerate(sub_tables):
                # 第一张子表优先与紧挨着的表标题/段落合并；后续子表独立成块
                if idx_t == 0 and buf_parts and buf_len + len(tbl) <= max_table_chars:
                    buf_parts.append(tbl)
                    buf_len += len(tbl)
                    buf_has_table = True
                    _flush_buf()
                else:
                    _flush_buf()
                    raw_chunks.append((tbl, True, active_section))
            continue

        if buf_parts and buf_len + len(block_text) > max_chunk_chars:
            _flush_buf()

        # 单个超长纯文本段落兜底切分（确保步长恒 >= 1，兼容任意小的 max_chunk_chars）
        if len(block_text) > max_chunk_chars:
            overlap = min(120, max(0, max_chunk_chars // 4))
            step = max(1, max_chunk_chars - overlap)
            for i in range(0, len(block_text), step):
                piece = block_text[i : i + max_chunk_chars].strip()
                if piece:
                    raw_chunks.append((piece, False, active_section))
                if i + max_chunk_chars >= len(block_text):
                    break
        else:
            buf_parts.append(block_text)
            buf_len += len(block_text) + 2

    _flush_buf()

    chunks: list[StructuredChunk] = []
    for idx, (body, has_table, section) in enumerate(raw_chunks):
        chunk_regs = extract_hardware_entities(body, limit=16)
        # 在子块头部拼接结构化锚点：大幅增强 BM25 和向量对芯片型号/页码/寄存器编号的区分度
        meta_header_parts = [f"File: {parsed.source_file}", f"Page: {parsed.page}"]
        if section:
            meta_header_parts.append(f"Section: {section}")
        if chunk_regs:
            meta_header_parts.append("Registers: " + ", ".join(chunk_regs[:10]))
        meta_header = "[" + " | ".join(meta_header_parts) + "]"
        enriched_child = f"{meta_header}\n{body}"

        stable_id = str(
            uuid.uuid5(uuid.NAMESPACE_DNS, f"v2:{parsed.source_file}:p{parsed.page}:c{idx}")
        )
        chunks.append(
            StructuredChunk(
                chunk_id=stable_id,
                source_file=parsed.source_file,
                page=parsed.page,
                chunk_index=idx,
                section_title=section,
                registers=chunk_regs,
                has_table=has_table,
                child_text=enriched_child,
                parent_text=parent_text,
            )
        )
    return chunks
