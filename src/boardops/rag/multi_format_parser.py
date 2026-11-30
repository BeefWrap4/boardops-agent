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
from pathlib import Path
from typing import Any

import docx
import openpyxl
import yaml

from boardops.rag.parser import (
    StructuredChunk,
    chunk_structured_page,
    extract_hardware_entities,
    parse_pdf_structured,
)

SUPPORTED_EXTENSIONS: tuple[str, ...] = (
    ".pdf",
    ".xlsx",
    ".csv",
    ".docx",
    ".md",
    ".yaml",
    ".yml",
    ".json",
    ".txt",
    ".log",
)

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
        padded = [str(row[i] if i < len(row) else "").replace("|", "/").replace("\n", " ").strip() for i in range(len(clean_hdr))]
        lines.append("| " + " | ".join(padded) + " |")
    return "\n".join(lines)


def _parse_excel(path: Path, *, rows_per_chunk: int = 8) -> list[StructuredChunk]:
    """解析多 Sheet Excel 工作簿，按行窗切片并保留表头与完整 Sheet 父上下文。"""
    wb = openpyxl.load_workbook(path, data_only=True)
    chunks: list[StructuredChunk] = []
    chunk_idx = 0
    for sheet_idx, sheet_name in enumerate(wb.sheetnames, start=1):
        ws = wb[sheet_name]
        all_rows = [
            ["" if cell is None else str(cell).strip() for cell in row]
            for row in ws.iter_rows(values_only=True)
        ]
        all_rows = [r for r in all_rows if any(r)]
        if len(all_rows) < 2:
            continue
        headers = all_rows[0]
        data_rows = all_rows[1:]
        full_sheet_md = f"### Sheet: {sheet_name}\n{_format_md_table(headers, data_rows)}"

        for start in range(0, len(data_rows), rows_per_chunk):
            sub_rows = data_rows[start : start + rows_per_chunk]
            r_start = start + 2  # Excel 行号（含第 1 行表头）
            r_end = r_start + len(sub_rows) - 1
            table_md = _format_md_table(headers, sub_rows)
            chunks.append(
                _make_chunk(
                    source_file=path.name,
                    page=sheet_idx,
                    chunk_index=chunk_idx,
                    section_title=f"Sheet:{sheet_name}",
                    child_body=table_md,
                    parent_text=full_sheet_md,
                    doc_type="excel",
                    source_locator=f"Sheet:{sheet_name} Rows:{r_start}-{r_end}",
                    has_table=True,
                )
            )
            chunk_idx += 1
    wb.close()
    return chunks


def _parse_csv(path: Path, *, rows_per_chunk: int = 10) -> list[StructuredChunk]:
    """解析 BOM / 总线地址 CSV 表，保留表头与完整表格父上下文。"""
    with path.open("r", encoding="utf-8", newline="") as f:
        rows = [row for row in csv.reader(f) if any(cell.strip() for cell in row)]
    if len(rows) < 2:
        return []
    headers = rows[0]
    data_rows = rows[1:]
    full_md = f"### CSV Table: {path.name}\n{_format_md_table(headers, data_rows)}"
    chunks: list[StructuredChunk] = []
    for idx, start in enumerate(range(0, len(data_rows), rows_per_chunk)):
        sub = data_rows[start : start + rows_per_chunk]
        r_start = start + 2
        r_end = r_start + len(sub) - 1
        chunks.append(
            _make_chunk(
                source_file=path.name,
                page=1,
                chunk_index=idx,
                section_title=path.stem,
                child_body=_format_md_table(headers, sub),
                parent_text=full_md,
                doc_type="csv",
                source_locator=f"Rows:{r_start}-{r_end}",
                has_table=True,
            )
        )
    return chunks


def _parse_docx(path: Path) -> list[StructuredChunk]:
    """解析 Word (.docx) 正式文档（ECN/勘误表），按章节标题与内嵌表格结构化切片。"""
    document = docx.Document(str(path))
    doc_title = path.stem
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

    # 提取文档中的内嵌表格
    table_mds: list[tuple[str, str]] = []
    for t_idx, tbl in enumerate(document.tables, start=1):
        t_rows = [[c.text.strip() for c in r.cells] for r in tbl.rows]
        if len(t_rows) >= 2:
            table_mds.append((f"{doc_title} - Table {t_idx}", _format_md_table(t_rows[0], t_rows[1:])))

    full_parent = "\n\n".join(
        [f"## {h}\n" + "\n".join(lines) for h, lines in sections]
        + [f"## {th}\n{tmd}" for th, tmd in table_mds]
    )
    chunks: list[StructuredChunk] = []
    idx = 0
    for sec_no, (heading, lines) in enumerate(sections, start=1):
        body = "\n".join(lines)
        chunks.append(
            _make_chunk(
                source_file=path.name,
                page=sec_no,
                chunk_index=idx,
                section_title=heading,
                child_body=f"## {heading}\n{body}",
                parent_text=f"## {heading}\n{body}\n\n" + (table_mds[0][1] if table_mds else ""),
                doc_type="docx",
                source_locator=f"Sec.{sec_no}",
                has_table=False,
            )
        )
        idx += 1

    for t_no, (th, tmd) in enumerate(table_mds, start=1):
        chunks.append(
            _make_chunk(
                source_file=path.name,
                page=len(sections) + t_no,
                chunk_index=idx,
                section_title=th,
                child_body=tmd,
                parent_text=full_parent[:4000],
                doc_type="docx",
                source_locator=f"Table.{t_no}",
                has_table=True,
            )
        )
        idx += 1
    return chunks


def _parse_markdown(path: Path) -> list[StructuredChunk]:
    """按 H1/H2/H3 标题层级解析 Markdown 排障 SOP，保留完整标题面包屑。"""
    text = path.read_text(encoding="utf-8").replace("\r\n", "\n")
    h1, h2, h3 = path.stem, "", ""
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
    for idx, (crumb, loc, body) in enumerate(sections):
        chunks.append(
            _make_chunk(
                source_file=path.name,
                page=idx + 1,
                chunk_index=idx,
                section_title=crumb,
                child_body=f"### {crumb}\n{body}",
                parent_text=f"### {crumb}\n{body}",
                doc_type="markdown",
                source_locator=loc,
                has_table=("|" in body and "---" in body),
            )
        )
    return chunks


def _parse_yaml_or_json(path: Path) -> list[StructuredChunk]:
    """解析 YAML/JSON 单板拓扑与电源门限配置文件，按顶层模块切片。"""
    raw = path.read_text(encoding="utf-8")
    is_json = path.suffix.lower() == ".json"
    data: Any = json.loads(raw) if is_json else yaml.safe_load(raw)
    doc_type = "json" if is_json else "yaml"

    chunks: list[StructuredChunk] = []
    if isinstance(data, dict):
        for idx, (key, val) in enumerate(data.items()):
            if not isinstance(val, (dict, list)):
                continue
            rendered = (
                json.dumps({key: val}, ensure_ascii=False, indent=2)
                if is_json
                else yaml.safe_dump({key: val}, allow_unicode=True, sort_keys=False)
            )
            chunks.append(
                _make_chunk(
                    source_file=path.name,
                    page=idx + 1,
                    chunk_index=idx,
                    section_title=f"{path.stem}.{key}",
                    child_body=rendered,
                    parent_text=raw[:4000],
                    doc_type=doc_type,
                    source_locator=f"Key:{key}",
                    has_table=False,
                )
            )
    if not chunks:
        chunks.append(
            _make_chunk(
                source_file=path.name,
                page=1,
                chunk_index=0,
                section_title=path.stem,
                child_body=raw[:2000],
                parent_text=raw[:4000],
                doc_type=doc_type,
                source_locator="Root",
                has_table=False,
            )
        )
    return chunks


def _parse_log_or_txt(path: Path) -> list[StructuredChunk]:
    """解析历史故障复盘案例库或纯文本日志，按空行段落切片并提取工单 ID。"""
    raw = path.read_text(encoding="utf-8").replace("\r\n", "\n")
    paragraphs = [p.strip() for p in raw.split("\n\n") if p.strip()]
    chunks: list[StructuredChunk] = []
    for idx, para in enumerate(paragraphs):
        m = INCIDENT_ID_RE.search(para)
        inc_id = m.group(1) if m else f"Case.{idx + 1}"
        chunks.append(
            _make_chunk(
                source_file=path.name,
                page=idx + 1,
                chunk_index=idx,
                section_title=f"Postmortem {inc_id}",
                child_body=para,
                parent_text=para,
                doc_type="log_txt",
                source_locator=inc_id,
                has_table=False,
            )
        )
    return chunks


def parse_file_to_chunks(
    file_path: Path,
    *,
    max_chunk_chars: int = 1000,
    max_table_chars: int = 2400,
) -> tuple[int, list[StructuredChunk]]:
    """统一多格式文档解析入口：返回 (页数/节数, StructuredChunk 列表)。"""
    suffix = file_path.suffix.lower()
    if suffix == ".pdf":
        parsed_pages = parse_pdf_structured(file_path)
        pdf_chips, pdf_subsys = infer_chips_and_subsystem(file_path.name, "")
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
                chunks.append(c)
        return len(parsed_pages), chunks

    if suffix == ".xlsx":
        chunks = _parse_excel(file_path)
        return max(1, len({c.page for c in chunks})), chunks
    if suffix == ".csv":
        chunks = _parse_csv(file_path)
        return 1, chunks
    if suffix == ".docx":
        chunks = _parse_docx(file_path)
        return len(chunks), chunks
    if suffix == ".md":
        chunks = _parse_markdown(file_path)
        return len(chunks), chunks
    if suffix in (".yaml", ".yml", ".json"):
        chunks = _parse_yaml_or_json(file_path)
        return len(chunks), chunks
    if suffix in (".txt", ".log"):
        chunks = _parse_log_or_txt(file_path)
        return len(chunks), chunks

    raise ValueError(f"暂不支持的文件格式: {file_path.name}（支持: {SUPPORTED_EXTENSIONS}）")


def discover_knowledge_files(directories: list[Path]) -> list[Path]:
    """扫描多个知识库目录，返回全部受支持格式的排序文件列表。"""
    found: list[Path] = []
    seen_names: set[str] = set()
    for directory in directories:
        if not directory.exists():
            continue
        for p in sorted(directory.iterdir()):
            if p.is_file() and p.suffix.lower() in SUPPORTED_EXTENSIONS and p.name not in seen_names:
                found.append(p)
                seen_names.add(p.name)
    return found
