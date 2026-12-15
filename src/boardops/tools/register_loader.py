"""BYOD 芯片寄存器字典解析器：支持标准 ARM CMSIS-SVD XML 与自定义 YAML，安全转换为 RegisterSchema。"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from typing import Any

import yaml

from boardops.tools.register_tools import BitFieldSpec, RegisterSchema

MAX_REG_SPEC_BYTES = 4 * 1024 * 1024  # 4 MiB 上限
MAX_REGISTERS_PER_UPLOAD = 200
_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9_]+")
_BIT_RANGE_RE = re.compile(r"^\[(\d+):(\d+)\]$")
_XML_DANGEROUS_RE = re.compile(r"<!(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)


def _clean_schema_id(raw: str) -> str:
    cleaned = _SAFE_ID_RE.sub("_", (raw or "").strip().upper()).strip("_")
    return cleaned[:96] or "CUSTOM_REG"


def _parse_int(val: Any, default: int = 0) -> int:
    if val is None:
        return default
    if isinstance(val, bool):
        return int(val)
    if isinstance(val, int):
        return val
    s = str(val).strip().replace("_", "")
    if not s:
        return default
    if s.startswith("#"):
        return int(s[1:], 2)
    return int(s, 0)


def _normalize_bit_width(raw: int) -> int:
    if raw in (8, 16, 32, 64):
        return raw
    if raw <= 8:
        return 8
    if raw <= 16:
        return 16
    if raw <= 32:
        return 32
    return 64


def parse_yaml_register_spec(
    raw_text: str,
    *,
    source_filename: str = "custom_registers.yaml",
) -> list[dict[str, Any]]:
    """解析自定义 YAML 寄存器字典文件，返回可直接落库的结构化定义列表。"""
    if len(raw_text.encode("utf-8")) > MAX_REG_SPEC_BYTES:
        raise ValueError("寄存器字典文件超过 4 MiB 安全上限。")
    try:
        parsed = yaml.safe_load(raw_text)
    except yaml.YAMLError as exc:
        raise ValueError(f"YAML 寄存器文件语法错误：{exc}") from exc

    if isinstance(parsed, list):
        default_device = "CUSTOM_DEVICE"
        default_ref = source_filename
        raw_regs = parsed
    elif isinstance(parsed, dict):
        default_device = str(parsed.get("device") or parsed.get("device_name") or "CUSTOM_DEVICE")
        default_ref = str(parsed.get("datasheet_ref") or source_filename)
        raw_regs = parsed.get("registers") or []
    else:
        raise ValueError("YAML 寄存器定义根节点必须为对象（含 registers 列表）或列表。")  # noqa: TRY004

    if not isinstance(raw_regs, list) or not raw_regs:
        raise ValueError("YAML 寄存器文件未包含任何 registers 定义。")
    if len(raw_regs) > MAX_REGISTERS_PER_UPLOAD:
        raise ValueError(f"单次上传寄存器定义数量超过上限（{MAX_REGISTERS_PER_UPLOAD}）。")

    results: list[dict[str, Any]] = []
    for item in raw_regs:
        if not isinstance(item, dict):
            continue
        device_name = str(item.get("device") or item.get("device_name") or default_device).strip()
        reg_name = str(item.get("register_name") or item.get("name") or "").strip()
        if not reg_name:
            raise ValueError("YAML 寄存器项缺少 register_name / name 字段。")
        addr_int = _parse_int(item.get("address", 0))
        bit_width = _normalize_bit_width(_parse_int(item.get("bit_width", 32), 32))
        schema_id = _clean_schema_id(
            str(item.get("schema_id") or f"{device_name}_{reg_name}")
        )
        access = str(item.get("access") or "").strip().lower()
        read_only = bool(item.get("read_only", False)) or access in ("read-only", "ro", "r")
        datasheet_ref = str(item.get("datasheet_ref") or default_ref).strip()

        raw_fields = item.get("fields") or []
        fields: list[dict[str, Any]] = []
        for f in raw_fields:
            if not isinstance(f, dict):
                continue
            fname = str(f.get("name") or "").strip()
            if not fname:
                continue
            if "msb" in f and "lsb" in f:
                msb = _parse_int(f["msb"])
                lsb = _parse_int(f["lsb"])
            elif "bit_offset" in f:
                lsb = _parse_int(f["bit_offset"])
                width = max(1, _parse_int(f.get("bit_width", 1), 1))
                msb = lsb + width - 1
            elif "bit" in f:
                lsb = msb = _parse_int(f["bit"])
            else:
                raise ValueError(f"寄存器 '{reg_name}' 位域 '{fname}' 缺少 msb/lsb 或 bit_offset。")
            if msb < lsb or msb >= bit_width or lsb < 0:
                raise ValueError(
                    f"寄存器 '{reg_name}' 位域 '{fname}' 位宽越界：[{msb}:{lsb}] 超出 {bit_width}-bit。"
                )
            vmap = {
                _parse_int(k): str(v)
                for k, v in (f.get("value_map") or {}).items()
            }
            abn = [_parse_int(v) for v in (f.get("abnormal_values") or [])]
            fields.append(
                {
                    "name": fname,
                    "msb": msb,
                    "lsb": lsb,
                    "description": str(f.get("description") or fname),
                    "value_map": {str(k): v for k, v in vmap.items()},
                    "abnormal_values": abn,
                }
            )
        if not fields:
            fields.append(
                {
                    "name": "RAW_VALUE",
                    "msb": bit_width - 1,
                    "lsb": 0,
                    "description": f"{reg_name} 原始寄存器值",
                    "value_map": {},
                    "abnormal_values": [],
                }
            )
        results.append(
            {
                "schema_id": schema_id,
                "device_name": device_name,
                "register_name": reg_name,
                "address": f"0x{addr_int:04X}",
                "bit_width": bit_width,
                "read_only": read_only,
                "source_format": "yaml",
                "source_filename": source_filename,
                "datasheet_ref": datasheet_ref,
                "fields": fields,
            }
        )
    if not results:
        raise ValueError("未解析出有效的寄存器定义。")
    return results


def parse_cmsis_svd_xml(
    raw_text: str,
    *,
    source_filename: str = "device.svd",
) -> list[dict[str, Any]]:
    """安全解析标准 ARM CMSIS-SVD XML（严格拦截 DOCTYPE/ENTITY 防 XXE 与实体膨胀攻击）。"""
    if len(raw_text.encode("utf-8")) > MAX_REG_SPEC_BYTES:
        raise ValueError("SVD 文件超过 4 MiB 安全上限。")
    if _XML_DANGEROUS_RE.search(raw_text):
        raise ValueError("安全拦截：SVD XML 禁止包含 DOCTYPE 或外部 ENTITY 声明（防 XXE 攻击）。")
    try:
        root = ET.fromstring(raw_text)
    except ET.ParseError as exc:
        raise ValueError(f"CMSIS-SVD XML 语法解析失败：{exc}") from exc

    device_name = (root.findtext("name") or "SVD_DEVICE").strip()
    device_size = _parse_int(root.findtext("size"), 32)
    results: list[dict[str, Any]] = []

    peripherals_el = root.find("peripherals")
    if peripherals_el is None:
        raise ValueError("CMSIS-SVD XML 缺少 <peripherals> 节点。")

    for periph in peripherals_el.findall("peripheral"):
        p_name = (periph.findtext("name") or "PERIPH").strip()
        base_addr = _parse_int(periph.findtext("baseAddress"), 0)
        p_size = _parse_int(periph.findtext("size"), device_size)
        regs_el = periph.find("registers")
        if regs_el is None:
            continue
        for reg in regs_el.findall("register"):
            if len(results) >= MAX_REGISTERS_PER_UPLOAD:
                break
            r_name = (reg.findtext("name") or "").strip()
            if not r_name:
                continue
            offset = _parse_int(reg.findtext("addressOffset"), 0)
            full_addr = base_addr + offset
            r_size = _normalize_bit_width(_parse_int(reg.findtext("size"), p_size))
            access = (reg.findtext("access") or "").strip().lower()
            read_only = access in ("read-only", "read-only-once")
            desc = (reg.findtext("description") or f"{p_name}.{r_name}").strip()

            fields: list[dict[str, Any]] = []
            fields_el = reg.find("fields")
            if fields_el is not None:
                for fld in fields_el.findall("field"):
                    fname = (fld.findtext("name") or "").strip()
                    if not fname:
                        continue
                    fdesc = (fld.findtext("description") or fname).strip()
                    bit_range_txt = (fld.findtext("bitRange") or "").strip()
                    if bit_range_txt:
                        m = _BIT_RANGE_RE.match(bit_range_txt)
                        if not m:
                            continue
                        msb, lsb = int(m.group(1)), int(m.group(2))
                    elif fld.findtext("msb") is not None and fld.findtext("lsb") is not None:
                        msb = _parse_int(fld.findtext("msb"))
                        lsb = _parse_int(fld.findtext("lsb"))
                    else:
                        lsb = _parse_int(fld.findtext("bitOffset"), 0)
                        width = max(1, _parse_int(fld.findtext("bitWidth"), 1))
                        msb = lsb + width - 1
                    if msb < lsb or msb >= r_size or lsb < 0:
                        continue
                    vmap: dict[str, str] = {}
                    abn: list[int] = []
                    for enums in fld.findall("enumeratedValues"):
                        for ev in enums.findall("enumeratedValue"):
                            ev_val_raw = ev.findtext("value")
                            ev_name = (ev.findtext("name") or ev.findtext("description") or "").strip()
                            if ev_val_raw is None or not ev_name:
                                continue
                            try:
                                iv = _parse_int(ev_val_raw)
                            except ValueError:
                                continue
                            vmap[str(iv)] = ev_name
                            low_n = ev_name.lower()
                            if any(
                                kw in low_n
                                for kw in ("fault", "error", "err", "unlock", "fail", "overtemp", "alarm")
                            ):
                                abn.append(iv)
                    fields.append(
                        {
                            "name": fname,
                            "msb": msb,
                            "lsb": lsb,
                            "description": fdesc[:200],
                            "value_map": vmap,
                            "abnormal_values": sorted(set(abn)),
                        }
                    )
            if not fields:
                fields.append(
                    {
                        "name": "RAW_VALUE",
                        "msb": r_size - 1,
                        "lsb": 0,
                        "description": desc[:200],
                        "value_map": {},
                        "abnormal_values": [],
                    }
                )
            schema_id = _clean_schema_id(f"{device_name}_{p_name}_{r_name}")
            results.append(
                {
                    "schema_id": schema_id,
                    "device_name": f"{device_name} / {p_name}",
                    "register_name": r_name,
                    "address": f"0x{full_addr:04X}",
                    "bit_width": r_size,
                    "read_only": read_only,
                    "source_format": "svd",
                    "source_filename": source_filename,
                    "datasheet_ref": f"{source_filename} ({p_name}.{r_name})",
                    "fields": fields,
                }
            )

    if not results:
        raise ValueError("CMSIS-SVD XML 中未发现可解析的寄存器定义。")
    return results


def parse_register_spec_upload(filename: str, raw_bytes: bytes) -> list[dict[str, Any]]:
    """根据扩展名自动路由解析 CMSIS-SVD (.svd/.xml) 或 YAML (.yaml/.yml) 寄存器字典。"""
    if len(raw_bytes) > MAX_REG_SPEC_BYTES:
        raise ValueError("上传的寄存器定义文件超过 4 MiB 安全上限。")
    text = raw_bytes.decode("utf-8", errors="replace")
    lower = (filename or "").strip().lower()
    if lower.endswith((".svd", ".xml")):
        return parse_cmsis_svd_xml(text, source_filename=filename)
    if lower.endswith((".yaml", ".yml")):
        return parse_yaml_register_spec(text, source_filename=filename)
    raise ValueError("不支持的寄存器字典格式，仅支持 .svd / .xml / .yaml / .yml。")


def register_def_records_to_schemas(records: list[dict[str, Any]]) -> dict[str, RegisterSchema]:
    """将数据库落盘的项目自定义寄存器记录转换为 RegisterSchema 字典供确定性解码器直接调用。"""
    schemas: dict[str, RegisterSchema] = {}
    for rec in records:
        specs: list[BitFieldSpec] = []
        for f in rec.get("fields") or []:
            if not isinstance(f, dict):
                continue
            raw_vmap = f.get("value_map") or {}
            vmap = {_parse_int(k): str(v) for k, v in raw_vmap.items()}
            abn = {_parse_int(v) for v in (f.get("abnormal_values") or [])}
            specs.append(
                BitFieldSpec(
                    name=str(f.get("name") or "FIELD"),
                    msb=int(f.get("msb", 0)),
                    lsb=int(f.get("lsb", 0)),
                    description=str(f.get("description") or ""),
                    value_map=vmap,
                    abnormal_values=abn,
                )
            )
        if not specs:
            continue
        schema_id = str(rec["schema_id"])
        schemas[schema_id] = RegisterSchema(
            schema_id=schema_id,
            device=str(rec.get("device_name") or "CUSTOM"),
            register_name=str(rec.get("register_name") or schema_id),
            address=str(rec.get("address") or "0x0000"),
            bit_width=_normalize_bit_width(int(rec.get("bit_width") or 32)),
            datasheet_ref=str(rec.get("datasheet_ref") or rec.get("source_filename") or "Project Spec"),
            fields=specs,
        )
    return schemas


def register_def_records_to_readonly_map(records: list[dict[str, Any]]) -> dict[int, dict[str, str]]:
    """从项目自定义寄存器定义中提取只读寄存器地址表，直接赋能 Bring-up C 驱动审校器。"""
    ro_map: dict[int, dict[str, str]] = {}
    for rec in records:
        if not rec.get("read_only"):
            continue
        try:
            addr_int = _parse_int(rec.get("address"))
        except ValueError:
            continue
        ro_map[addr_int] = {
            "chip": str(rec.get("device_name") or "ProjectChip"),
            "field": str(rec.get("register_name") or rec.get("schema_id") or ""),
            "citation": str(rec.get("datasheet_ref") or rec.get("source_filename") or "Project SVD/YAML"),
            "reason": (
                f"{rec.get('address')} ({rec.get('register_name')}) 在项目寄存器字典中被定义为只读寄存器，"
                "Bring-up 初始化表严禁对其执行写操作。"
            ),
        }
    return ro_map
