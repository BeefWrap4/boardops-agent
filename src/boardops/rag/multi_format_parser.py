"""企业级多源异构硬件知识库统一解析器（支持 7 类研发文档格式）。

支持格式：
1. .pdf       : 官方英文芯片数据手册（复用 pymupdf4llm 表格防断裂 + 父子分块）
2. .xlsx      : 多 Sheet 企业工程台账（保留表头锚点，按行窗口切分并附带 Sheet 级父上下文）
3. .csv       : 硬件 BOM / 总线地址分配表（保留表头与完整行上下文）
4. .docx      : Word 正式 ECN 工程变更单 / 勘误表（解析段落标题层级与内嵌表格）
5. .md        : Markdown 值班排障 SOP（按 H1/H2/H3 保留标题面包屑路径）
6. .yaml/.json: 单板供电树 / 时钟树 / I2C 拓扑与 PMBus 门限配置（按模块段结构化切片）
7. .txt/.log  : 历史脱敏故障工单复盘案例库（按工单段落切分并提取工单号定位）

同时自动为每个切片打上企业级元数据标签：
- doc_type      : datasheet_pdf / excel / csv / docx / markdown / yaml / json / log_txt
- subsystem     : clock / power / network / serdes / i2c_sensor / fpga / general
- chip_models   : 自动识别涉及的芯片型号（如 LMK04828, TPS546D24A, DP83867IR 等）
- source_locator: 精细定位锚点（如 P.107 / Sheet:Alarm_Codes Rows:1-12 / §2.1 / INC-2025-0519）
"""

from __future__ import annotations

import csv
import json
import re
import uuid
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any

import docx
import openpyxl
import pymupdf
import yaml

from boardops.rag.parser import (
    StructuredChunk,
    chunk_structured_page,
    extract_hardware_entities,
    parse_pdf_structured,
)

MAX_DOCUMENT_BYTES = 25 * 1024 * 1024  # 25 MiB 上限，防大文件 DoS
MAX_ZIP_UNCOMPRESSED_BYTES = 100 * 1024 * 1024  # 100 MiB 解压总上限，防 ZIP 炸弹
MAX_ZIP_COMPRESSION_RATIO = 100.0
MAX_ZIP_ENTRIES = 5000
MAX_TABLE_ROWS = 10_000
MAX_TABLE_COLS = 256
MAX_TABLE_CHILD_CHARS = 16_000
MAX_PDF_PAGES = 1000
MAX_PARENT_CHARS = 4000
_XML_DTD_RE = re.compile(rb"<!(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)


def _read_text_with_fallback(path: Path) -> str:
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _validate_document_limits(path: Path) -> None:
    """解析前校验文件大小、ZIP 炸弹解压比与 PDF 页数上限，阻断资源耗尽攻击。"""
    if not path.exists() or not path.is_file():
        raise FileNotFoundError(f"文档不存在: {path}")
    file_size = path.stat().st_size
    if file_size > MAX_DOCUMENT_BYTES:
        raise ValueError(
            f"文档 '{path.name}' 体积过大（{file_size} bytes > {MAX_DOCUMENT_BYTES} bytes），已拒绝解析"
        )
    suffix = path.suffix.lower()
    if suffix in (".xlsx", ".docx", ".pptx"):
        try:
            with zipfile.ZipFile(path, "r") as zf:
                infos = zf.infolist()
                if len(infos) > MAX_ZIP_ENTRIES:
                    raise ValueError(
                        f"文档 '{path.name}' 压缩条目数过多（{len(infos)} > {MAX_ZIP_ENTRIES}），疑似 ZIP 炸弹"
                    )
                total_uncompressed = sum(max(0, info.file_size) for info in infos)
                if total_uncompressed > MAX_ZIP_UNCOMPRESSED_BYTES:
                    raise ValueError(
                        f"文档 '{path.name}' 解压体积超过安全上限（{total_uncompressed} > {MAX_ZIP_UNCOMPRESSED_BYTES}），已拦截"
                    )
                if file_size > 0 and (total_uncompressed / file_size) > MAX_ZIP_COMPRESSION_RATIO:
                    raise ValueError(
                        f"文档 '{path.name}' 压缩比异常（{total_uncompressed / file_size:.1f}x > {MAX_ZIP_COMPRESSION_RATIO}x），疑似 ZIP 炸弹"
                    )
                # 实际流式解压计量，阻断伪造 ZIP header file_size=0 的解压炸弹
                actual_uncompressed = 0
                for info in infos:
                    if info.is_dir():
                        continue
                    is_xml = info.filename.lower().endswith((".xml", ".rels"))
                    xml_tail = b""
                    with zf.open(info, "r") as zmember:
                        while True:
                            buf = zmember.read(65536)
                            if not buf:
                                break
                            actual_uncompressed += len(buf)
                            if actual_uncompressed > MAX_ZIP_UNCOMPRESSED_BYTES:
                                raise ValueError(
                                    f"文档 '{path.name}' 实际解压体积超过安全上限（>{MAX_ZIP_UNCOMPRESSED_BYTES}），已拦截"
                                )
                            if is_xml:
                                # 剔除 UTF-16/UTF-32 填充空字节，阻断通过 UTF-16LE/BE 编码绕过 <!DOCTYPE / <!ENTITY 检查
                                norm_buf = buf.replace(b"\x00", b"")
                                probe = xml_tail + norm_buf
                                if _XML_DTD_RE.search(probe):
                                    raise ValueError(
                                        f"文档 '{path.name}' 含非法 XML DOCTYPE/ENTITY 声明，疑似 XXE/DTD 实体膨胀攻击"
                                    )
                                xml_tail = norm_buf[-32:]
                            if (
                                file_size > 0
                                and (actual_uncompressed / file_size) > MAX_ZIP_COMPRESSION_RATIO
                            ):
                                raise ValueError(
                                    f"文档 '{path.name}' 实际压缩比异常（>{MAX_ZIP_COMPRESSION_RATIO}x），疑似 ZIP 炸弹"
                                )
        except zipfile.BadZipFile as exc:
            raise ValueError(f"文档 '{path.name}' 不是有效的 Office ZIP 容器: {exc}") from exc
    elif suffix == ".pdf":
        with pymupdf.open(path) as pdf_doc:
            if len(pdf_doc) > MAX_PDF_PAGES:
                raise ValueError(
                    f"PDF 文档 '{path.name}' 页数超过上限（{len(pdf_doc)} > {MAX_PDF_PAGES}），已拒绝解析"
                )


def _split_long_body(body: str, max_chunk_chars: int) -> list[str]:
    """将超长纯文本/Markdown 章节按字符上限安全切分，避免单块撑爆向量模型上下文。"""
    limit = max(200, int(max_chunk_chars))
    if len(body) <= limit * 2:
        return [body]
    overlap = min(120, limit // 4)
    step = max(1, limit - overlap)
    parts: list[str] = []
    for i in range(0, len(body), step):
        piece = body[i : i + limit].strip()
        if piece:
            parts.append(piece)
        if i + limit >= len(body):
            break
    return parts or [body[:limit]]


def _build_bounded_table_parent(
    title: str,
    headers: list[str],
    data_rows: list[list[str]],
    start: int,
    rows_per_chunk: int,
) -> str:
    """构造 O(1) 有界父上下文窗口（保留表头及当前窗口前后邻近行），彻底消除 O(N^2) 存储膨胀。"""
    win_start = max(0, start - rows_per_chunk)
    win_end = min(len(data_rows), start + rows_per_chunk * 2)
    parent = f"### {title}\n{_format_md_table(headers, data_rows[win_start:win_end])}"
    if len(parent) > MAX_PARENT_CHARS:
        cur_md = (
            f"### {title}\n{_format_md_table(headers, data_rows[start : start + rows_per_chunk])}"
        )
        return cur_md[:MAX_PARENT_CHARS]
    return parent


SUPPORTED_EXTENSIONS: tuple[str, ...] = (
    ".pdf",
    ".xlsx",
    ".csv",
    ".docx",
    ".pptx",
    ".md",
    ".rst",
    ".yaml",
    ".yml",
    ".json",
    ".txt",
    ".log",
)


def infer_doc_domain(source_name: str, text_preview: str = "") -> str:
    """自动识别文档所属领域（3GPP 规范 / 芯片手册 / Linux 内核文档 / 基站运维规程 / 通用）。"""
    low = f"{source_name}\n{text_preview[:400]}".lower()
    if any(
        k in low
        for k in ("3gpp", "ts_38", "ts 38.", "ts_28", "ts 28.", "o-ran", "oran", "gnb", "nr ")
    ):
        return "3gpp_spec"
    if source_name.lower().endswith(".rst") or any(
        k in low
        for k in ("linux kernel", "devicetree", "sysfs", "kbuild", "driver-api", "spi/spidev")
    ):
        return "linux_kernel"
    if any(
        k in low
        for k in (
            "datasheet",
            "lmk04828",
            "lmx2594",
            "ucd90120a",
            "tps546",
            "texas instruments",
            "analog devices",
        )
    ):
        return "chip_datasheet"
    if any(
        k in low
        for k in ("sop", "ecn", "errata", "postmortem", "release_notes", "oam", "weblmt", "bringup")
    ):
        return "telecom_sop"
    return "general"


# 已知硬件芯片到子系统的映射（用于自动元数据打标与子系统过滤）
KNOWN_CHIPS_SUBSYSTEM: dict[str, str] = {
    "LMK04828": "clock",
    "LMX2594": "clock",
    "UCD90120A": "power",
    "TPS546D24A": "power",
    "DP83867IR": "network",
    "DP83867": "network",
    "DS125DF1610": "serdes",
    "TCA9548A": "i2c_sensor",
    "INA226": "i2c_sensor",
    "TMP117": "i2c_sensor",
    "KINTEX7": "fpga",
    "FPGA": "fpga",
}

INCIDENT_ID_RE = re.compile(r"\[(INC-\d{4}-\d{4})\]")


def infer_chips_and_subsystem(source_name: str, text: str) -> tuple[list[str], str]:
    """根据文件名与正文内容自动推断涉及的芯片型号列表及所属子系统。"""
    combined = f"{source_name}\n{text}".upper()
    chips: list[str] = []
    subsystems_seen: list[str] = []

    for chip, subsys in KNOWN_CHIPS_SUBSYSTEM.items():
        if chip in combined:
            norm = "DP83867IR" if chip == "DP83867" else chip
            if norm not in chips:
                chips.append(norm)
            if subsys not in subsystems_seen:
                subsystems_seen.append(subsys)

    if len(subsystems_seen) == 1:
        subsystem = subsystems_seen[0]
    elif len(subsystems_seen) > 1:
        # 优先按文件名关键词归类；跨子系统汇总表标为 multi_subsystem
        low = source_name.lower()
        if "pmbus" in low or "power" in low:
            subsystem = "power"
        elif "clock" in low or "pll" in low:
            subsystem = "clock"
        else:
            subsystem = subsystems_seen[0]
    else:
        low = combined.lower()
        if any(k in low for k in ("pmbus", "power", "vout", "iout", "rail")):
            subsystem = "power"
        elif any(k in low for k in ("rgmii", "ethernet", "mdio", "phy")):
            subsystem = "network"
        elif any(k in low for k in ("serdes", "retimer", "cdr", "eom")):
            subsystem = "serdes"
        elif any(k in low for k in ("i2c", "smbus", "temp", "shunt")):
            subsystem = "i2c_sensor"
        elif any(k in low for k in ("pll", "vco", "holdover", "sysref")):
            subsystem = "clock"
        else:
            subsystem = "general"

    return chips, subsystem


def _make_chunk(
    *,
    source_file: str,
    page: int,
    chunk_index: int,
    section_title: str,
    child_body: str,
    parent_text: str,
    doc_type: str,
    source_locator: str,
    has_table: bool = False,
) -> StructuredChunk:
    """统一构造带企业元数据与检索头增强的 StructuredChunk。"""
    chips, subsystem = infer_chips_and_subsystem(source_file, f"{section_title}\n{child_body}")
    entities = extract_hardware_entities(f"{section_title}\n{child_body}")
    header_parts = [f"[{source_file} {source_locator}]", f"类型:{doc_type}", f"子系统:{subsystem}"]
    if chips:
        header_parts.append(f"芯片:{', '.join(chips[:4])}")
    if section_title:
        header_parts.append(f"章节:{section_title}")
    if entities:
        header_parts.append(f"实体:{', '.join(entities[:8])}")
    enriched_child = f"{' | '.join(header_parts)}\n{child_body.strip()}"

    chunk_id = str(
        uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"boardops-v2.0:{source_file}:{source_locator}:{chunk_index}",
        )
    )
    return StructuredChunk(
        chunk_id=chunk_id,
        source_file=source_file,
        page=max(1, page),
        chunk_index=chunk_index,
        section_title=section_title,
        registers=entities,
        has_table=has_table,
        child_text=enriched_child,
        parent_text=parent_text.strip(),
        doc_type=doc_type,
        subsystem=subsystem,
        chip_models=chips,
        source_locator=source_locator,
    )


def _format_md_table(headers: list[str], rows: list[list[str]]) -> str:
    """将表头与行数据格式化为标准 Markdown 表格。"""
    clean_hdr = [str(h or "").replace("|", "/").strip() for h in headers]
    sep = ["---"] * len(clean_hdr)
    lines = ["| " + " | ".join(clean_hdr) + " |", "| " + " | ".join(sep) + " |"]
    for row in rows:
        padded = [
            str(row[i] if i < len(row) else "").replace("|", "/").replace("\n", " ").strip()
            for i in range(len(clean_hdr))
        ]
        lines.append("| " + " | ".join(padded) + " |")
    return "\n".join(lines)


def _parse_excel(
    path: Path,
    *,
    rows_per_chunk: int = 8,
    _validated: bool = False,
    logical_source_file: str | None = None,
) -> list[StructuredChunk]:
    """解析多 Sheet Excel 工作簿，流式只读并构造有界父上下文窗口（防 O(N^2) 膨胀与内存耗尽）。"""
    if not _validated:
        _validate_document_limits(path)
    eff_name = (logical_source_file or path.name).strip() or path.name
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    chunks: list[StructuredChunk] = []
    chunk_idx = 0
    total_rows_seen = 0
    try:
        for sheet_idx, sheet_name in enumerate(wb.sheetnames, start=1):
            ws = wb[sheet_name]
            all_rows: list[list[str]] = []
            for row in ws.iter_rows(values_only=True, max_col=256):
                total_rows_seen += 1
                if total_rows_seen > MAX_TABLE_ROWS:
                    raise ValueError(
                        f"Excel 文档 '{path.name}' 行数超过上限（{MAX_TABLE_ROWS}），已拒绝解析"
                    )
                cleaned = ["" if cell is None else str(cell).strip()[:2000] for cell in row]
                if any(cleaned):
                    all_rows.append(cleaned)
            if len(all_rows) < 2:
                continue
            headers = all_rows[0]
            data_rows = all_rows[1:]

            for start in range(0, len(data_rows), rows_per_chunk):
                sub_rows = data_rows[start : start + rows_per_chunk]
                r_start = start + 2  # Excel 行号（含第 1 行表头）
                r_end = r_start + len(sub_rows) - 1
                table_md = _format_md_table(headers, sub_rows)[:MAX_TABLE_CHILD_CHARS]
                parent_md = _build_bounded_table_parent(
                    f"Sheet: {sheet_name}",
                    headers,
                    data_rows,
                    start,
                    rows_per_chunk,
                )
                chunks.append(
                    _make_chunk(
                        source_file=eff_name,
                        page=sheet_idx,
                        chunk_index=chunk_idx,
                        section_title=f"Sheet:{sheet_name}",
                        child_body=table_md,
                        parent_text=parent_md,
                        doc_type="excel",
                        source_locator=f"Sheet:{sheet_name} Rows:{r_start}-{r_end}",
                        has_table=True,
                    )
                )
                chunk_idx += 1
    finally:
        wb.close()
    return chunks


def _parse_csv(
    path: Path,
    *,
    rows_per_chunk: int = 10,
    _validated: bool = False,
    logical_source_file: str | None = None,
) -> list[StructuredChunk]:
    """解析 BOM / 总线地址 CSV 表，保留表头与有界窗口父上下文（防 O(N^2) 膨胀）。"""
    if not _validated:
        _validate_document_limits(path)
    eff_name = (logical_source_file or path.name).strip() or path.name
    eff_stem = Path(eff_name).stem
    import io as _io

    rows: list[list[str]] = []
    text_body = _read_text_with_fallback(path)
    for row_num, row in enumerate(csv.reader(_io.StringIO(text_body, newline="")), start=1):
        if row_num > MAX_TABLE_ROWS:
            raise ValueError(f"CSV 文档 '{path.name}' 行数超过上限（{MAX_TABLE_ROWS}），已拒绝解析")
        bounded_row = [cell.strip()[:2000] for cell in row[:MAX_TABLE_COLS]]
        if any(bounded_row):
            rows.append(bounded_row)
    if len(rows) < 2:
        return []
    headers = rows[0]
    data_rows = rows[1:]
    chunks: list[StructuredChunk] = []
    for idx, start in enumerate(range(0, len(data_rows), rows_per_chunk)):
        sub = data_rows[start : start + rows_per_chunk]
        r_start = start + 2
        r_end = r_start + len(sub) - 1
        parent_md = _build_bounded_table_parent(
            f"CSV Table: {eff_name}",
            headers,
            data_rows,
            start,
            rows_per_chunk,
        )
        chunks.append(
            _make_chunk(
                source_file=eff_name,
                page=1,
                chunk_index=idx,
                section_title=eff_stem,
                child_body=_format_md_table(headers, sub)[:MAX_TABLE_CHILD_CHARS],
                parent_text=parent_md,
                doc_type="csv",
                source_locator=f"Rows:{r_start}-{r_end}",
                has_table=True,
            )
        )
    return chunks


def _parse_docx(
    path: Path,
    *,
    max_chunk_chars: int = 1000,
    _validated: bool = False,
    logical_source_file: str | None = None,
) -> list[StructuredChunk]:
    """解析 Word (.docx) 正式文档（ECN/勘误表），按章节标题与内嵌表格结构化切片。"""
    if not _validated:
        _validate_document_limits(path)
    eff_name = (logical_source_file or path.name).strip() or path.name
    document = docx.Document(str(path))
    doc_title = Path(eff_name).stem
    sections: list[tuple[str, list[str]]] = []
    cur_heading = doc_title
    cur_lines: list[str] = []

    for para in document.paragraphs:
        txt = para.text.strip()
        if not txt:
            continue
        style_name = (para.style.name or "").lower() if para.style else ""
        if "heading 1" in style_name:
            doc_title = txt
            if cur_lines:
                sections.append((cur_heading, cur_lines))
                cur_lines = []
            cur_heading = txt
        elif "heading" in style_name:
            if cur_lines:
                sections.append((cur_heading, cur_lines))
                cur_lines = []
            cur_heading = txt
        else:
            cur_lines.append(txt)
    if cur_lines:
        sections.append((cur_heading, cur_lines))

    # 提取文档中的内嵌表格（强制受 MAX_TABLE_ROWS 上限保护）
    table_mds: list[tuple[str, str]] = []
    total_table_rows = 0
    for t_idx, tbl in enumerate(document.tables, start=1):
        total_table_rows += len(tbl.rows)
        if total_table_rows > MAX_TABLE_ROWS:
            raise ValueError(
                f"Word 文档 '{path.name}' 表格总行数超过上限（{MAX_TABLE_ROWS}），已拒绝解析"
            )
        t_rows = [[c.text.strip()[:2000] for c in r.cells[:MAX_TABLE_COLS]] for r in tbl.rows]
        if len(t_rows) >= 2:
            tmd = _format_md_table(t_rows[0], t_rows[1:])[:MAX_TABLE_CHILD_CHARS]
            table_mds.append((f"{doc_title} - Table {t_idx}", tmd))

    full_parent = "\n\n".join(
        [f"## {h}\n" + "\n".join(lines) for h, lines in sections]
        + [f"## {th}\n{tmd}" for th, tmd in table_mds]
    )
    chunks: list[StructuredChunk] = []
    idx = 0
    for sec_no, (heading, lines) in enumerate(sections, start=1):
        body = "\n".join(lines)
        parent_str = f"## {heading}\n{body}"[:MAX_PARENT_CHARS]
        for part_idx, part in enumerate(_split_long_body(body, max_chunk_chars)):
            loc = f"Sec.{sec_no}" if part_idx == 0 else f"Sec.{sec_no}.{part_idx + 1}"
            chunks.append(
                _make_chunk(
                    source_file=eff_name,
                    page=sec_no,
                    chunk_index=idx,
                    section_title=heading,
                    child_body=f"## {heading}\n{part}",
                    parent_text=parent_str,
                    doc_type="docx",
                    source_locator=loc,
                    has_table=False,
                )
            )
            idx += 1

    for t_no, (th, tmd) in enumerate(table_mds, start=1):
        chunks.append(
            _make_chunk(
                source_file=eff_name,
                page=len(sections) + t_no,
                chunk_index=idx,
                section_title=th,
                child_body=tmd[:MAX_PARENT_CHARS],
                parent_text=full_parent[:MAX_PARENT_CHARS],
                doc_type="docx",
                source_locator=f"Table.{t_no}",
                has_table=True,
            )
        )
        idx += 1
    return chunks


def _parse_markdown(
    path: Path,
    *,
    max_chunk_chars: int = 1000,
    _validated: bool = False,
    logical_source_file: str | None = None,
) -> list[StructuredChunk]:
    """按 H1/H2/H3 标题层级解析 Markdown 排障 SOP，保留完整标题面包屑。"""
    if not _validated:
        _validate_document_limits(path)
    eff_name = (logical_source_file or path.name).strip() or path.name
    text = _read_text_with_fallback(path).replace("\r\n", "\n")
    h1, h2, h3 = Path(eff_name).stem, "", ""
    sections: list[tuple[str, str, str]] = []  # (breadcrumb, locator, body)
    cur_lines: list[str] = []
    cur_crumb = h1
    cur_loc = "§0"
    sec_counter = 0

    def _flush() -> None:
        body = "\n".join(cur_lines).strip()
        if body:
            sections.append((cur_crumb, cur_loc, body))

    for line in text.splitlines():
        s = line.strip()
        if s.startswith("# "):
            _flush()
            cur_lines = []
            h1, h2, h3 = s[2:].strip(), "", ""
            cur_crumb = h1
            sec_counter += 1
            cur_loc = f"§{sec_counter}"
        elif s.startswith("## "):
            _flush()
            cur_lines = []
            h2, h3 = s[3:].strip(), ""
            cur_crumb = f"{h1} > {h2}"
            sec_counter += 1
            cur_loc = f"§{sec_counter}"
        elif s.startswith("### "):
            _flush()
            cur_lines = []
            h3 = s[4:].strip()
            cur_crumb = f"{h1} > {h2} > {h3}" if h2 else f"{h1} > {h3}"
            sec_counter += 1
            cur_loc = f"§{sec_counter}"
        else:
            cur_lines.append(line)
    _flush()

    chunks: list[StructuredChunk] = []
    chunk_idx = 0
    for idx, (crumb, loc, body) in enumerate(sections):
        parent_str = f"### {crumb}\n{body}"[:MAX_PARENT_CHARS]
        for part_idx, part in enumerate(_split_long_body(body, max_chunk_chars)):
            part_loc = loc if part_idx == 0 else f"{loc}.{part_idx + 1}"
            chunks.append(
                _make_chunk(
                    source_file=eff_name,
                    page=idx + 1,
                    chunk_index=chunk_idx,
                    section_title=crumb,
                    child_body=f"### {crumb}\n{part}",
                    parent_text=parent_str,
                    doc_type="markdown",
                    source_locator=part_loc,
                    has_table=("|" in part and "---" in part),
                )
            )
            chunk_idx += 1
    return chunks


def _safe_load_yaml_bounded(
    raw: str,
    *,
    max_aliases: int = 200,
    max_nodes: int = 50_000,
    max_expanded_chars: int = 8_000_000,
) -> Any:
    """防 YAML Billion Laughs 与标量别名放大炸弹的安全加载器：硬限制锚点引用次数、总节点数与展开后总字符体积。"""

    class _BoundedSafeLoader(yaml.SafeLoader):
        def __init__(self, stream: Any) -> None:
            super().__init__(stream)
            self._alias_count = 0
            self._node_count = 0

        def compose_node(self, parent: Any, index: Any) -> Any:
            if self.check_event(yaml.AliasEvent):
                self._alias_count += 1
                if self._alias_count > max_aliases:
                    raise ValueError(
                        f"YAML 别名展开次数超过安全上限（{max_aliases}），疑似 Billion Laughs 攻击"
                    )
            self._node_count += 1
            if self._node_count > max_nodes:
                raise ValueError(f"YAML 文档节点数超过安全上限（{max_nodes}），已拒绝解析")
            return super().compose_node(parent, index)

    data = yaml.load(raw, Loader=_BoundedSafeLoader)
    visited_budget = max_nodes
    expanded_chars = 0
    stack: list[Any] = [data]
    while stack:
        cur = stack.pop()
        visited_budget -= 1
        if visited_budget < 0:
            raise ValueError(f"YAML 展开后结构体积超过安全上限（{max_nodes} 节点），疑似别名炸弹")
        if isinstance(cur, dict):
            for k, v in cur.items():
                expanded_chars += len(str(k))
                stack.append(v)
        elif isinstance(cur, list):
            stack.extend(cur)
        elif isinstance(cur, (str, bytes)):
            expanded_chars += len(cur)
        else:
            expanded_chars += 8
        if expanded_chars > max_expanded_chars:
            raise ValueError(
                f"YAML 展开后标量总字符数超过安全上限（{max_expanded_chars}），疑似标量别名放大攻击"
            )
    return data


def _parse_yaml_or_json(
    path: Path,
    *,
    max_chunk_chars: int = 1000,
    _validated: bool = False,
    logical_source_file: str | None = None,
) -> list[StructuredChunk]:
    """解析 YAML/JSON 单板拓扑与电源门限配置文件，保留顶层标量元数据并按模块安全切分。"""
    if not _validated:
        _validate_document_limits(path)
    eff_name = (logical_source_file or path.name).strip() or path.name
    eff_stem = Path(eff_name).stem
    raw = _read_text_with_fallback(path)
    is_json = path.suffix.lower() == ".json"
    data: Any = json.loads(raw) if is_json else _safe_load_yaml_bounded(raw)
    doc_type = "json" if is_json else "yaml"

    chunks: list[StructuredChunk] = []
    chunk_idx = 0
    if isinstance(data, dict):
        scalars = {k: v for k, v in data.items() if not isinstance(v, (dict, list))}
        if scalars:
            meta_rendered = (
                json.dumps(scalars, ensure_ascii=False, indent=2)
                if is_json
                else yaml.safe_dump(scalars, allow_unicode=True, sort_keys=False)
            )
            for part_idx, part in enumerate(_split_long_body(meta_rendered, max_chunk_chars)):
                loc = "Metadata" if part_idx == 0 else f"Metadata.{part_idx + 1}"
                chunks.append(
                    _make_chunk(
                        source_file=eff_name,
                        page=1,
                        chunk_index=chunk_idx,
                        section_title=f"{eff_stem}.metadata",
                        child_body=part,
                        parent_text=meta_rendered[:MAX_PARENT_CHARS],
                        doc_type=doc_type,
                        source_locator=loc,
                        has_table=False,
                    )
                )
                chunk_idx += 1

        page_no = 2 if scalars else 1
        for key, val in data.items():
            if not isinstance(val, (dict, list)):
                continue
            rendered = (
                json.dumps({key: val}, ensure_ascii=False, indent=2)
                if is_json
                else yaml.safe_dump({key: val}, allow_unicode=True, sort_keys=False)
            )
            for part_idx, part in enumerate(_split_long_body(rendered, max_chunk_chars)):
                loc = f"Key:{key}" if part_idx == 0 else f"Key:{key}.{part_idx + 1}"
                chunks.append(
                    _make_chunk(
                        source_file=eff_name,
                        page=page_no,
                        chunk_index=chunk_idx,
                        section_title=f"{eff_stem}.{key}",
                        child_body=part,
                        parent_text=rendered[:MAX_PARENT_CHARS],
                        doc_type=doc_type,
                        source_locator=loc,
                        has_table=False,
                    )
                )
                chunk_idx += 1
            page_no += 1
    if not chunks:
        for part_idx, part in enumerate(_split_long_body(raw, max_chunk_chars)):
            loc = "Root" if part_idx == 0 else f"Root.{part_idx + 1}"
            chunks.append(
                _make_chunk(
                    source_file=eff_name,
                    page=1,
                    chunk_index=chunk_idx,
                    section_title=eff_stem,
                    child_body=part,
                    parent_text=raw[:MAX_PARENT_CHARS],
                    doc_type=doc_type,
                    source_locator=loc,
                    has_table=False,
                )
            )
            chunk_idx += 1
    return chunks


def _parse_log_or_txt(
    path: Path,
    *,
    max_chunk_chars: int = 1000,
    _validated: bool = False,
    logical_source_file: str | None = None,
) -> list[StructuredChunk]:
    """解析历史故障复盘案例库或纯文本日志，按空行段落切片并提取工单 ID。"""
    if not _validated:
        _validate_document_limits(path)
    eff_name = (logical_source_file or path.name).strip() or path.name
    raw = _read_text_with_fallback(path).replace("\r\n", "\n")
    paragraphs = [p.strip() for p in raw.split("\n\n") if p.strip()]
    chunks: list[StructuredChunk] = []
    chunk_idx = 0
    for idx, para in enumerate(paragraphs):
        m = INCIDENT_ID_RE.search(para)
        inc_id = m.group(1) if m else f"Case.{idx + 1}"
        parent_str = para[:MAX_PARENT_CHARS]
        for part_idx, part in enumerate(_split_long_body(para, max_chunk_chars)):
            loc = inc_id if part_idx == 0 else f"{inc_id}.{part_idx + 1}"
            chunks.append(
                _make_chunk(
                    source_file=eff_name,
                    page=idx + 1,
                    chunk_index=chunk_idx,
                    section_title=f"Postmortem {inc_id}",
                    child_body=part,
                    parent_text=parent_str,
                    doc_type="log_txt",
                    source_locator=loc,
                    has_table=False,
                )
            )
            chunk_idx += 1
    return chunks


def _parse_pptx(
    path: Path,
    *,
    max_chunk_chars: int = 1000,
    _validated: bool = False,
    logical_source_file: str | None = None,
) -> list[StructuredChunk]:
    """零第三方重依赖解析 PowerPoint (.pptx)：已通过 ZIP 炸弹与 XXE 校验，按幻灯片提取标题、正文与内嵌表格。"""
    if not _validated:
        _validate_document_limits(path)
    eff_name = (logical_source_file or path.name).strip() or path.name
    ns = {"a": "http://schemas.openxmlformats.org/drawingml/2006/main"}
    slide_re = re.compile(r"^ppt/slides/slide(\d+)\.xml$")
    chunks: list[StructuredChunk] = []

    with zipfile.ZipFile(path, "r") as zf:
        slide_entries: list[tuple[int, str]] = []
        for name in zf.namelist():
            m = slide_re.match(name)
            if m:
                slide_entries.append((int(m.group(1)), name))
        slide_entries.sort(key=lambda x: x[0])

        for slide_num, xml_name in slide_entries:
            raw_xml = zf.read(xml_name)
            if _XML_DTD_RE.search(raw_xml[:4096]):
                raise ValueError(f"PPTX '{eff_name}' 含非法 XML DTD/ENTITY 声明，已拒绝解析")
            root = ET.fromstring(raw_xml)
            lines: list[str] = []
            has_table = False

            # 先抽取幻灯片中的普通段落文本
            for p_elem in root.findall(".//a:p", ns):
                txt = "".join(t.text or "" for t in p_elem.findall(".//a:t", ns)).strip()
                if txt:
                    lines.append(txt)

            # 识别内嵌表格并格式化为 Markdown
            for tbl in root.findall(".//a:tbl", ns):
                rows_md: list[list[str]] = []
                for tr in tbl.findall("./a:tr", ns):
                    cells: list[str] = []
                    for tc in tr.findall("./a:tc", ns):
                        ctext = " ".join(
                            (t.text or "").strip()
                            for t in tc.findall(".//a:t", ns)
                            if (t.text or "").strip()
                        )
                        cells.append(ctext)
                    if any(cells):
                        rows_md.append(cells)
                if len(rows_md) >= 2:
                    has_table = True
                    lines.append(_format_md_table(rows_md[0], rows_md[1:]))

            slide_text = "\n".join(lines).strip()
            if not slide_text:
                continue
            title = lines[0][:96] if lines else f"Slide {slide_num}"
            domain = infer_doc_domain(eff_name, slide_text)
            for idx, piece in enumerate(_split_long_body(slide_text, max_chunk_chars)):
                c = _make_chunk(
                    source_file=eff_name,
                    page=slide_num,
                    chunk_index=idx,
                    section_title=title,
                    child_body=piece,
                    parent_text=slide_text[:MAX_PARENT_CHARS],
                    doc_type="pptx",
                    source_locator=f"Slide.{slide_num}",
                    has_table=has_table,
                )
                c.doc_domain = domain
                chunks.append(c)
    return chunks


_RST_UNDERLINE_RE = re.compile(r"^([=\-~^\"'`#*+])\1{2,}\s*$")


def _parse_rst(
    path: Path,
    *,
    max_chunk_chars: int = 1000,
    _validated: bool = False,
    logical_source_file: str | None = None,
) -> list[StructuredChunk]:
    """解析 Linux Kernel 官方 reStructuredText (.rst) 文档，保留节标题层级与父子上下文。"""
    if not _validated:
        _validate_document_limits(path)
    eff_name = (logical_source_file or path.name).strip() or path.name
    raw = _read_text_with_fallback(path)
    lines = raw.splitlines()
    sections: list[tuple[str, str]] = []
    cur_title = Path(eff_name).stem
    buf: list[str] = []

    i = 0
    while i < len(lines):
        ln = lines[i]
        # 标准 RST 节标题：非空文本行紧跟 >=3 个相同下划线字符
        if (
            i + 1 < len(lines)
            and ln.strip()
            and not ln.startswith((" ", "\t", ".. "))
            and _RST_UNDERLINE_RE.match(lines[i + 1].strip())
            and len(lines[i + 1].strip()) >= min(3, len(ln.strip()))
        ):
            body = "\n".join(buf).strip()
            if body:
                sections.append((cur_title, body))
            cur_title = ln.strip()
            buf = []
            i += 2
            continue
        buf.append(ln)
        i += 1

    tail = "\n".join(buf).strip()
    if tail:
        sections.append((cur_title, tail))
    if not sections and raw.strip():
        sections.append((cur_title, raw.strip()))

    domain = infer_doc_domain(eff_name, raw[:500])
    chunks: list[StructuredChunk] = []
    for sec_idx, (title, body) in enumerate(sections, start=1):
        parent = f"{title}\n\n{body}"[:MAX_PARENT_CHARS]
        for sub_idx, piece in enumerate(_split_long_body(body, max_chunk_chars)):
            c = _make_chunk(
                source_file=eff_name,
                page=sec_idx,
                chunk_index=sub_idx,
                section_title=title,
                child_body=piece,
                parent_text=parent,
                doc_type="rst",
                source_locator=f"Sec.{sec_idx} {title[:40]}",
                has_table=False,
            )
            c.doc_domain = domain
            chunks.append(c)
    return chunks


def parse_file_to_chunks(
    file_path: Path,
    *,
    max_chunk_chars: int = 1000,
    max_table_chars: int = 2400,
    logical_source_file: str | None = None,
    enable_cascading_pdf: bool = False,
    vlm_describer: Any | None = None,
    image_output_dir: Path | None = None,
) -> tuple[int, list[StructuredChunk]]:
    """统一多格式文档解析入口：返回 (页数/节数, StructuredChunk 列表)，支持三阶多模态 PDF 开关。"""
    _validate_document_limits(file_path)
    eff_name = (logical_source_file or file_path.name).strip() or file_path.name
    suffix = file_path.suffix.lower()
    if suffix == ".pdf":
        if enable_cascading_pdf:
            from boardops.rag.cascading_parser import CascadingMultimodalParser

            with pymupdf.open(file_path) as doc:
                preview_text = "\n".join(
                    doc[i].get_text("text")[:600] for i in range(min(2, len(doc)))
                )
            pdf_chips, pdf_subsys = infer_chips_and_subsystem(eff_name, preview_text)
            domain = infer_doc_domain(eff_name, preview_text)
            parser = CascadingMultimodalParser(
                vlm_describer=vlm_describer,
                image_output_dir=image_output_dir,
            )
            parsed_pages, chunks, _stats = parser.parse_pdf(
                file_path,
                logical_source_file=eff_name,
                max_chunk_chars=max_chunk_chars,
                max_table_chars=max_table_chars,
                doc_type="datasheet_pdf",
                subsystem=pdf_subsys,
                chip_models=pdf_chips,
                doc_domain=domain,
            )
            return len(parsed_pages) or _stats.total_pages, chunks

        parsed_pages = parse_pdf_structured(file_path, logical_source_file=eff_name)
        preview_text = "\n".join(p.markdown[:600] for p in parsed_pages[:2])
        pdf_chips, pdf_subsys = infer_chips_and_subsystem(eff_name, preview_text)
        domain = infer_doc_domain(eff_name, preview_text)
        chunks: list[StructuredChunk] = []
        for page_obj in parsed_pages:
            page_chunks = chunk_structured_page(
                page_obj,
                max_chunk_chars=max_chunk_chars,
                max_table_chars=max_table_chars,
            )
            for c in page_chunks:
                c.doc_type = "datasheet_pdf"
                c.subsystem = pdf_subsys
                c.chip_models = pdf_chips
                c.source_locator = f"P.{c.page}"
                c.doc_domain = domain
                chunks.append(c)
        return len(parsed_pages), chunks

    if suffix == ".xlsx":
        chunks = _parse_excel(file_path, _validated=True, logical_source_file=eff_name)
        return max(1, len({c.page for c in chunks})), chunks
    if suffix == ".csv":
        chunks = _parse_csv(file_path, _validated=True, logical_source_file=eff_name)
        return 1, chunks
    if suffix == ".docx":
        chunks = _parse_docx(
            file_path,
            max_chunk_chars=max_chunk_chars,
            _validated=True,
            logical_source_file=eff_name,
        )
        return len(chunks), chunks
    if suffix == ".pptx":
        chunks = _parse_pptx(
            file_path,
            max_chunk_chars=max_chunk_chars,
            _validated=True,
            logical_source_file=eff_name,
        )
        return max(1, len({c.page for c in chunks})), chunks
    if suffix == ".md":
        chunks = _parse_markdown(
            file_path,
            max_chunk_chars=max_chunk_chars,
            _validated=True,
            logical_source_file=eff_name,
        )
        return len(chunks), chunks
    if suffix == ".rst":
        chunks = _parse_rst(
            file_path,
            max_chunk_chars=max_chunk_chars,
            _validated=True,
            logical_source_file=eff_name,
        )
        return len(chunks), chunks
    if suffix in (".yaml", ".yml", ".json"):
        chunks = _parse_yaml_or_json(
            file_path,
            max_chunk_chars=max_chunk_chars,
            _validated=True,
            logical_source_file=eff_name,
        )
        return len(chunks), chunks
    if suffix in (".txt", ".log"):
        chunks = _parse_log_or_txt(
            file_path,
            max_chunk_chars=max_chunk_chars,
            _validated=True,
            logical_source_file=eff_name,
        )
        return len(chunks), chunks

    raise ValueError(f"暂不支持的文件格式: {file_path.name}（支持: {SUPPORTED_EXTENSIONS}）")


def discover_knowledge_files(directories: list[Path], *, recursive: bool = False) -> list[Path]:
    """扫描多个知识库目录，返回全部受支持格式的排序文件列表（支持企业级多级子目录递归扫描）。"""
    found: list[Path] = []
    seen_keys: set[str] = set()
    for directory in directories:
        if not directory.exists():
            continue
        iterator = sorted(directory.rglob("*")) if recursive else sorted(directory.iterdir())
        for p in iterator:
            if not p.is_file() or p.suffix.lower() not in SUPPORTED_EXTENSIONS:
                continue
            dedup_key = p.relative_to(directory).as_posix() if recursive else p.name
            if dedup_key not in seen_keys:
                found.append(p)
                seen_keys.add(dedup_key)
    return found
