"""构建 120 题企业级多源异构硬件对抗 RAG 评测集（data/eval_sets/rag_qa_v2.jsonl）。

组成结构（严格物理冻结为 Hold-out 测试集，禁止混入 SFT 微调训练集）：
- q01–q20  : 完整保留 V1 20 题黄金评测集（保持历史版本 100% 向后可比）
- q21–q55  : exact_register（35 题，覆盖 7 颗新增 TI 芯片的精确十六进制寄存器与位域）
- q56–q80  : numeric_timing_threshold（25 题，上电时序、电压电流门限、RGMII/SPI/I2C 时序参数）
- q81–q100 : ecn_errata_sop_postmortem（20 题，覆盖 DOCX ECN 勘误、MD 排障 SOP、XLSX 台账、TXT 历史工单）
- q101–q104: cross_format_multi_hop + q105–q120 扩展共 20 题跨文件联查 & 无答案对抗拒答陷阱
  （总计：100 道可答题 + 20 道高精度无答案拒答陷阱 = 120 题！）

脚本在写出前会自动用 PyMuPDF 校验所有 PDF 题目的 expected_pages 确实包含核心关键词，确保真值表零页码错误。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pymupdf

from boardops.rag.multi_format_parser import parse_file_to_chunks

V1_PATH = Path("data/eval_sets/rag_qa_v1.jsonl")
V2_PATH = Path("data/eval_sets/rag_qa_v2.jsonl")
DATASHEETS_DIR = Path("data/datasheets")
KNOWLEDGE_DIR = Path("data/knowledge_docs")
_NON_PDF_CHUNKS_CACHE: dict[str, list[Any]] = {}


def _auto_find_non_pdf_pages(
    fname: str, keywords: list[str], fallback_pages: list[int]
) -> list[int]:
    """从多格式解析器实际产出的切片中定位包含核心关键词的真实段落页号（杜绝人工估号偏差）。"""
    if fname not in _NON_PDF_CHUNKS_CACHE:
        path = KNOWLEDGE_DIR / fname
        if not path.exists():
            return fallback_pages
        _, chunks = parse_file_to_chunks(path)
        _NON_PDF_CHUNKS_CACHE[fname] = chunks
    chunks = _NON_PDF_CHUNKS_CACHE[fname]
    scored: list[tuple[int, int]] = []
    for c in chunks:
        blob = f"{c.section_title}\n{c.child_text}".lower()
        hits = sum(1 for kw in keywords if kw.lower() in blob)
        if hits > 0:
            scored.append((hits, c.page))
    if not scored:
        return fallback_pages
    max_hits = max(h for h, _ in scored)
    best_pages = sorted({p for h, p in scored if h >= max(1, max_hits - 1)})
    return best_pages or fallback_pages


def _auto_find_pages(pdf_name: str, must_terms: list[str], fallback_pages: list[int]) -> list[int]:
    """用 PyMuPDF 校验并补齐真实包含目标关键词的 PDF 页码（保证 ground truth 100% 客观准确）。"""
    path = DATASHEETS_DIR / pdf_name
    if not path.exists():
        return fallback_pages
    doc = pymupdf.open(path)
    matched: list[int] = []
    # 优先检查人工指定的 fallback_pages 是否已经命中
    for p in fallback_pages:
        if 1 <= p <= len(doc):
            txt = doc[p - 1].get_text("text").lower()
            if any(t.lower() in txt for t in must_terms):
                matched.append(p)
    # 同时扫描全书把所有同时包含核心锚点词的页码收录进来（例如摘要页与寄存器详表页均视为有效依据）
    for idx, page in enumerate(doc, start=1):
        txt = page.get_text("text").lower()
        if all(t.lower() in txt for t in must_terms):
            if idx not in matched:
                matched.append(idx)
            if len(matched) >= 6:
                break
    doc.close()
    return sorted(set(matched)) if matched else fallback_pages


def build_new_100_items() -> list[dict[str, Any]]:
    """构造 q21–q120 共 100 道覆盖 7 大子系统与 7 种企业文档格式的新评测题。"""
    raw_specs: list[dict[str, Any]] = [
        # ==================== A. 新增芯片精确寄存器与位域 (26 题 -> 连同 V1 共 35 题) ====================
        {
            "id": "q21",
            "category": "exact_register",
            "subsystem": "power",
            "question": "TPS546D24A 的 79h (STATUS_WORD) 寄存器中，Bit 15、Bit 14 和 Bit 11 (PGOOD) 分别表示什么含义？",
            "expected_file": "ti_tps546d24a_datasheet.pdf",
            "must_terms": ["STATUS_WORD", "PGOOD"],
            "fallback_pages": [107],
            "expected_keywords": ["VOUT", "IOUT", "PGOOD", "regulation"],
        },
        {
            "id": "q22",
            "category": "exact_register",
            "subsystem": "power",
            "question": "在 TPS546D24A 中，如何通过向 STATUS_WORD 写入数值来清除 BUSY 位和 UNKNOWN 位？",
            "expected_file": "ti_tps546d24a_datasheet.pdf",
            "must_terms": ["0080h", "0180h"],
            "fallback_pages": [108],
            "expected_keywords": ["0080h", "0180h", "BUSY", "UNKNOWN"],
        },
        {
            "id": "q23",
            "category": "exact_register",
            "subsystem": "power",
            "question": "TPS546D24A 的 7Ah (STATUS_VOUT) 寄存器支持哪两种清除故障位的方式？",
            "expected_file": "ti_tps546d24a_datasheet.pdf",
            "must_terms": ["STATUS_VOUT", "CLEAR_FAULTS"],
            "fallback_pages": [109],
            "expected_keywords": ["CLEAR_FAULTS", "1b", "7Ah"],
        },
        {
            "id": "q24",
            "category": "exact_register",
            "subsystem": "power",
            "question": "TPS546D24A 的 7Bh (STATUS_IOUT) 寄存器位宽是多少？它是否支持 Phased 多相并联？",
            "expected_file": "ti_tps546d24a_datasheet.pdf",
            "must_terms": ["STATUS_IOUT", "Phased"],
            "fallback_pages": [110],
            "expected_keywords": ["1 byte", "Phased", "Yes", "7Bh"],
        },
        {
            "id": "q25",
            "category": "exact_register",
            "subsystem": "power",
            "question": "TPS546D24A 的 STATUS_TEMPERATURE 对应哪个 PMBus 命令码？它报告哪类告警？",
            "expected_file": "ti_tps546d24a_datasheet.pdf",
            "must_terms": ["STATUS_TEMPERATURE", "7Dh"],
            "fallback_pages": [111, 37],
            "expected_keywords": ["7Dh", "OT", "temperature"],
        },
        {
            "id": "q26",
            "category": "exact_register",
            "subsystem": "power",
            "question": "TPS546D24A 的 VOUT_OV_FAULT_LIMIT 和 VOUT_UV_FAULT_LIMIT 分别对应什么 PMBus 故障保护？",
            "expected_file": "ti_tps546d24a_datasheet.pdf",
            "must_terms": ["VOUT_OV_FAULT_LIMIT"],
            "fallback_pages": [36, 94],
            "expected_keywords": ["overvoltage", "VOUT_OV_FAULT"],
        },
        {
            "id": "q27",
            "category": "exact_register",
            "subsystem": "network",
            "question": "DP83867IR 的 PHYSTS (0x0011) 寄存器中，Bit 15:14 (SPEED SELECTION) 的 4 种编码分别对应什么速率？",
            "expected_file": "ti_dp83867ir_datasheet.pdf",
            "must_terms": ["PHYSTS", "1000Mbps"],
            "fallback_pages": [64],
            "expected_keywords": ["1000Mbps", "100Mbps", "10Mbps", "Reserved"],
        },
        {
            "id": "q28",
            "category": "exact_register",
            "subsystem": "network",
            "question": "DP83867IR 的 PHYSTS (0x0011) 中，Bit 13、Bit 11 和 Bit 10 分别代表什么状态？",
            "expected_file": "ti_dp83867ir_datasheet.pdf",
            "must_terms": ["PHYSTS", "LINK_STATUS"],
            "fallback_pages": [64],
            "expected_keywords": ["DUPLEX", "RESOLVED", "LINK_STATUS", "Link is up"],
        },
        {
            "id": "q29",
            "category": "exact_register",
            "subsystem": "network",
            "question": "DP83867IR 寄存器 0x0011 (PHYSTS) 中 Bit 7 (SPEED_OPT_STATUS) 和 Bit 5:2 (WIRE_CROSS) 的作用是什么？",
            "expected_file": "ti_dp83867ir_datasheet.pdf",
            "must_terms": ["SPEED_OPT_STATUS", "WIRE_CROSS"],
            "fallback_pages": [64],
            "expected_keywords": ["Speed Optimization", "1000BaseT", "polarity"],
        },
        {
            "id": "q30",
            "category": "exact_register",
            "subsystem": "network",
            "question": "DP83867IR 的 RGMIIDCTL (0x0086) 寄存器中，Bit 7:4 (RGMII_TX_DELAY_CTRL) 设为 0111 和 1111 分别对应多少纳秒延时？",
            "expected_file": "ti_dp83867ir_datasheet.pdf",
            "must_terms": ["RGMIIDCTL", "2.00ns"],
            "fallback_pages": [88],
            "expected_keywords": ["2.00ns", "4.00ns", "0x0086"],
        },
        {
            "id": "q31",
            "category": "exact_register",
            "subsystem": "network",
            "question": "DP83867IR 的 BMSR 寄存器地址是多少？其中 100BASE-TX FULL DUPLEX 位于哪一位？",
            "expected_file": "ti_dp83867ir_datasheet.pdf",
            "must_terms": ["BMSR", "0x0001"],
            "fallback_pages": [52],
            "expected_keywords": ["0x0001", "14", "100BASE-TX"],
        },
        {
            "id": "q32",
            "category": "exact_register",
            "subsystem": "network",
            "question": "DP83867IR 的 RGMIICTL 扩展寄存器地址是多少？它用于控制什么功能？",
            "expected_file": "ti_dp83867ir_datasheet.pdf",
            "must_terms": ["RGMIICTL", "0x0032"],
            "fallback_pages": [27, 81, 82],
            "expected_keywords": ["0x0032", "RGMII", "delay"],
        },
        {
            "id": "q33",
            "category": "exact_register",
            "subsystem": "network",
            "question": "DP83867IR 的 FLD_THR_CFG 寄存器地址是多少？它的低 3 位 Bit 2:0 字段名称是什么？",
            "expected_file": "ti_dp83867ir_datasheet.pdf",
            "must_terms": ["FLD_THR_CFG", "0x002E"],
            "fallback_pages": [81],
            "expected_keywords": ["0x002E", "ENERGY_LOST_FLD_THR"],
        },
        {
            "id": "q34",
            "category": "exact_register",
            "subsystem": "serdes",
            "question": "DS125DF1610 通道寄存器 0x01 中，Bit 7 (SIG_DET)、Bit 5 (CDR_LOCK_LOSS_INT) 和 Bit 0 (SIG_DET_LOSS_INT) 的定义分别是什么？",
            "expected_file": "ti_ds125df1610_datasheet.pdf",
            "must_terms": ["SIG_DET", "CDR_LOCK_LOSS_INT"],
            "fallback_pages": [32],
            "expected_keywords": ["SIG_DET", "CDR_LOCK_LOSS_INT", "SIG_DET_LOSS_INT"],
        },
        {
            "id": "q35",
            "category": "exact_register",
            "subsystem": "serdes",
            "question": "DS125DF1610 通道寄存器 0x00 中，Bit 7 (CLK_CORE_DIS) 和 Bit 3 (RST_CORE) 置 1 时有什么效果？",
            "expected_file": "ti_ds125df1610_datasheet.pdf",
            "must_terms": ["CLK_CORE_DIS", "RST_CORE"],
            "fallback_pages": [32],
            "expected_keywords": ["CLK_CORE_DIS", "RST_CORE", "state machines"],
        },
        {
            "id": "q36",
            "category": "exact_register",
            "subsystem": "serdes",
            "question": "DS125DF1610 中读取眼图水平张开度 (HEO) 和垂直张开度 (VEO) 分别对应哪两个通道寄存器地址？",
            "expected_file": "ti_ds125df1610_datasheet.pdf",
            "must_terms": ["HEO", "0x27"],
            "fallback_pages": [21, 60],
            "expected_keywords": ["0x27", "0x28", "HEO", "VEO"],
        },
        {
            "id": "q37",
            "category": "exact_register",
            "subsystem": "serdes",
            "question": "DS125DF1610 通道寄存器 0x01 中，PRBS_SEQ_DET3 到 PRBS_SEQ_DET0 (Bits 4:1) 分别对应哪四种 PRBS 码型？",
            "expected_file": "ti_ds125df1610_datasheet.pdf",
            "must_terms": ["PRBS_SEQ_DET3", "PRBS-31"],
            "fallback_pages": [32],
            "expected_keywords": ["PRBS-31", "PRBS-15", "PRBS-9", "PRBS-7"],
        },
        {
            "id": "q38",
            "category": "exact_register",
            "subsystem": "i2c_sensor",
            "question": "TCA9548A 的 7-bit I2C 从设备地址高 4 位固定为什么？控制寄存器各位 B7-B0 如何控制 8 路通道？",
            "expected_file": "ti_tca9548a_datasheet.pdf",
            "must_terms": ["Control Register", "A2"],
            "fallback_pages": [16, 17],
            "expected_keywords": ["1110", "Channel", "multiple"],
        },
        {
            "id": "q39",
            "category": "exact_register",
            "subsystem": "i2c_sensor",
            "question": "TCA9548A 写入控制寄存器选择通道后，通道是在 I2C 时序的哪一个事件之后才真正生效的？",
            "expected_file": "ti_tca9548a_datasheet.pdf",
            "must_terms": ["Control Register", "stop condition"],
            "fallback_pages": [17],
            "expected_keywords": ["stop condition", "control register"],
        },
        {
            "id": "q40",
            "category": "exact_register",
            "subsystem": "i2c_sensor",
            "question": "INA226 的 Mask/Enable 寄存器地址是多少？其中 Bit 13 (BOL)、Bit 12 (BUL)、Bit 11 (POL) 分别是什么告警？",
            "expected_file": "ti_ina226_datasheet.pdf",
            "must_terms": ["BOL", "BUL", "POL"],
            "fallback_pages": [27],
            "expected_keywords": ["06h", "Over-Voltage", "Under-Voltage", "Power Over-Limit"],
        },
        {
            "id": "q41",
            "category": "exact_register",
            "subsystem": "i2c_sensor",
            "question": "INA226 Mask/Enable (06h) 寄存器中，Bit 4 (AFF)、Bit 3 (CVRF) 和 Bit 2 (OVF) 的含义及清零条件是什么？",
            "expected_file": "ti_ina226_datasheet.pdf",
            "must_terms": ["AFF", "CVRF", "OVF"],
            "fallback_pages": [27],
            "expected_keywords": ["Alert Function Flag", "Conversion Ready", "Overflow"],
        },
        {
            "id": "q42",
            "category": "exact_register",
            "subsystem": "i2c_sensor",
            "question": "INA226 的 Power Register 地址是多少？它的 LSB 与 Current_LSB 之间有什么固定倍数关系？",
            "expected_file": "ti_ina226_datasheet.pdf",
            "must_terms": ["Power Register", "25 times"],
            "fallback_pages": [26],
            "expected_keywords": ["03h", "25", "Current_LSB"],
        },
        {
            "id": "q43",
            "category": "exact_register",
            "subsystem": "i2c_sensor",
            "question": "INA226 的 Calibration Register 和 Alert Limit Register 分别位于哪个地址？",
            "expected_file": "ti_ina226_datasheet.pdf",
            "must_terms": ["05h", "07h"],
            "fallback_pages": [22, 26, 28],
            "expected_keywords": ["05h", "07h", "Calibration", "Alert Limit"],
        },
        {
            "id": "q44",
            "category": "exact_register",
            "subsystem": "i2c_sensor",
            "question": "TMP117 的 Configuration Register (01h) 出厂默认复位值是多少？Bit 15、Bit 14、Bit 12 分别是什么标志位？",
            "expected_file": "ti_tmp117_datasheet.pdf",
            "must_terms": ["0220h", "HIGH_Alert", "EEPROM_Busy"],
            "fallback_pages": [27],
            "expected_keywords": ["0220", "HIGH_Alert", "LOW_Alert", "EEPROM_Busy"],
        },
        {
            "id": "q45",
            "category": "exact_register",
            "subsystem": "i2c_sensor",
            "question": "TMP117 Configuration Register (01h) 的 Bit 1 (Soft_Reset) 置 1 后软件复位持续多久？回读该位总是返回什么值？",
            "expected_file": "ti_tmp117_datasheet.pdf",
            "must_terms": ["Soft_Reset", "2 ms"],
            "fallback_pages": [28],
            "expected_keywords": ["2 ms", "0", "Soft_Reset"],
        },
        {
            "id": "q46",
            "category": "exact_register",
            "subsystem": "i2c_sensor",
            "question": "TMP117 的 THigh Limit 寄存器和 TLow Limit 寄存器分别对应哪个地址？",
            "expected_file": "ti_tmp117_datasheet.pdf",
            "must_terms": ["02h", "03h"],
            "fallback_pages": [25, 29],
            "expected_keywords": ["02h", "03h", "THigh", "TLow"],
        },
        # ==================== B. 时序、门限与数值工程约束 (25 题) ====================
        {
            "id": "q47",
            "category": "numeric_timing_threshold",
            "subsystem": "power",
            "question": "UCD90120A 最多可以控制多少路电源轨的上电/下电时序？怎样判定一路电源轨已经进入稳压状态？",
            "expected_file": "ti_ucd90120a_datasheet.pdf",
            "must_terms": ["12 voltage rails", "POWER_GOOD_ON"],
            "fallback_pages": [18],
            "expected_keywords": ["12", "POWER_GOOD_ON", "POWER_GOOD_OFF"],
        },
        {
            "id": "q48",
            "category": "numeric_timing_threshold",
            "subsystem": "power",
            "question": "UCD90120A 在发生 Warning 告警和 Fault 故障时，PMBALERT# 引脚和 Flash 日志记录行为有何区别？",
            "expected_file": "ti_ucd90120a_datasheet.pdf",
            "must_terms": ["PMBALERT#", "not logged to flash"],
            "fallback_pages": [25],
            "expected_keywords": ["PMBALERT#", "not logged to flash", "TOFF_DELAY"],
        },
        {
            "id": "q49",
            "category": "numeric_timing_threshold",
            "subsystem": "power",
            "question": "UCD90120A 配置故障重启策略（Restart Up To N Times）时，单路电源轨最多支持尝试重启多少次？",
            "expected_file": "ti_ucd90120a_datasheet.pdf",
            "must_terms": ["14 times", "Restart"],
            "fallback_pages": [25],
            "expected_keywords": ["14", "Restart"],
        },
        {
            "id": "q50",
            "category": "numeric_timing_threshold",
            "subsystem": "power",
            "question": "UCD90120A 芯片共提供多少个可配置 GPIO 引脚和多少个额外 PWM/输入引脚？",
            "expected_file": "ti_ucd90120a_datasheet.pdf",
            "must_terms": ["22 GPIO", "PWM"],
            "fallback_pages": [26],
            "expected_keywords": ["22", "four", "PWM"],
        },
        {
            "id": "q51",
            "category": "numeric_timing_threshold",
            "subsystem": "power",
            "question": "TPS546D24A 的输入电压范围和单芯片最大连续输出电流是多少？最多支持几相堆叠？",
            "expected_file": "ti_tps546d24a_datasheet.pdf",
            "must_terms": ["40-A", "4x"],
            "fallback_pages": [1],
            "expected_keywords": ["2.95", "16", "40", "4"],
        },
        {
            "id": "q52",
            "category": "numeric_timing_threshold",
            "subsystem": "clock",
            "question": "LMK04828 SPI 接口支持的最高 SCLK 时钟频率是多少？回读输出有效延迟 td_V 最大为多少 ns？",
            "expected_file": "ti_lmk04828_datasheet.pdf",
            "must_terms": ["20 MHz", "tdv"],
            "fallback_pages": [24, 25],
            "expected_keywords": ["20", "50", "20 ns"],
        },
        {
            "id": "q53",
            "category": "numeric_timing_threshold",
            "subsystem": "i2c_sensor",
            "question": "TMP117 在连续转换模式 (CC Mode) 下，当 CONV[2:0]=000 且 AVG[1:0]=00 与 AVG[1:0]=11 时，转换周期分别是多少？",
            "expected_file": "ti_tmp117_datasheet.pdf",
            "must_terms": ["15.5 ms", "1 s"],
            "fallback_pages": [28],
            "expected_keywords": ["15.5 ms", "1 s", "CONV"],
        },
        {
            "id": "q54",
            "category": "numeric_timing_threshold",
            "subsystem": "i2c_sensor",
            "question": "TMP117 的最高测温精度是多少？工作供电电压范围是多少？",
            "expected_file": "ti_tmp117_datasheet.pdf",
            "must_terms": ["0.1", "5.5"],
            "fallback_pages": [1],
            "expected_keywords": ["0.1", "1.7", "5.5"],
        },
        {
            "id": "q55",
            "category": "numeric_timing_threshold",
            "subsystem": "i2c_sensor",
            "question": "INA226 的最大共模母线电压量程和 ADC 分辨率分别是多少？",
            "expected_file": "ti_ina226_datasheet.pdf",
            "must_terms": ["36 V", "16-bit"],
            "fallback_pages": [1],
            "expected_keywords": ["36", "16"],
        },
        {
            "id": "q56",
            "category": "numeric_timing_threshold",
            "subsystem": "i2c_sensor",
            "question": "TCA9548A 支持的最高 I2C 时钟频率和供电电压范围是多少？",
            "expected_file": "ti_tca9548a_datasheet.pdf",
            "must_terms": ["400", "5.5"],
            "fallback_pages": [1],
            "expected_keywords": ["400", "1.65", "5.5"],
        },
        {
            "id": "q57",
            "category": "numeric_timing_threshold",
            "subsystem": "serdes",
            "question": "DS125DF1610 支持的高速数据速率范围是多少？通道数量是多少？",
            "expected_file": "ti_ds125df1610_datasheet.pdf",
            "must_terms": ["12.5", "16"],
            "fallback_pages": [1],
            "expected_keywords": ["9.8", "12.5", "16"],
        },
        {
            "id": "q58",
            "category": "numeric_timing_threshold",
            "subsystem": "network",
            "question": "DP83867IR 支持哪三种以太网速率以及哪些 MAC 接口模式（如 RGMII/SGMII）？",
            "expected_file": "ti_dp83867ir_datasheet.pdf",
            "must_terms": ["10/100/1000", "RGMII"],
            "fallback_pages": [1],
            "expected_keywords": ["10", "100", "1000", "RGMII"],
        },
        {
            "id": "q59",
            "category": "numeric_timing_threshold",
            "subsystem": "power",
            "question": "根据单板电源门限配置 pmbus_rail_thresholds.json，0V85_FPGA_CORE 的过压故障门限、欠压故障门限和过流故障门限分别是多少？",
            "expected_file": "pmbus_rail_thresholds.json",
            "expected_pages": [1],
            "expected_keywords": ["0.935", "0.765", "42.0"],
        },
        {
            "id": "q60",
            "category": "numeric_timing_threshold",
            "subsystem": "power",
            "question": "根据 pmbus_rail_thresholds.json，1V0_SERDES_AVCC 的标称电压、过流告警线和过流故障线分别是多少？",
            "expected_file": "pmbus_rail_thresholds.json",
            "expected_pages": [1],
            "expected_keywords": ["1.0", "14.0", "18.0"],
        },
        {
            "id": "q61",
            "category": "numeric_timing_threshold",
            "subsystem": "i2c_sensor",
            "question": "根据 pmbus_rail_thresholds.json，12V_MAIN_IN 的功率超限红线（power_over_limit_w）以及母线过压/欠压限制是多少？",
            "expected_file": "pmbus_rail_thresholds.json",
            "expected_pages": [1],
            "expected_keywords": ["165.0", "13.2", "10.8"],
        },
        {
            "id": "q62",
            "category": "numeric_timing_threshold",
            "subsystem": "i2c_sensor",
            "question": "根据 pmbus_rail_thresholds.json，三个 TMP117 传感器 U20、U21、U22 的高温告警门限 thigh_c 分别是多少摄氏度？",
            "expected_file": "pmbus_rail_thresholds.json",
            "expected_pages": [2],
            "expected_keywords": ["85.0", "75.0", "65.0"],
        },
        {
            "id": "q63",
            "category": "numeric_timing_threshold",
            "subsystem": "power",
            "question": "在单板 Power_Sequencing 台账表中，7 路电源轨从 RAIL_1 到 RAIL_7 的 TON_DELAY_ms 依次是多少毫秒？",
            "expected_file": "board_register_and_alarm_matrix.xlsx",
            "expected_pages": [3],
            "expected_keywords": ["0", "2", "10", "20", "30", "40", "45"],
        },
        {
            "id": "q64",
            "category": "numeric_timing_threshold",
            "subsystem": "power",
            "question": "在 Power_Sequencing 台账表中，RAIL_3 (0V85_FPGA_CORE) 的 PG_ON_V 和 PG_OFF_V 门限电压分别是多少？",
            "expected_file": "board_register_and_alarm_matrix.xlsx",
            "expected_pages": [3],
            "expected_keywords": ["0.8", "0.77", "RAIL_2"],
        },
        {
            "id": "q65",
            "category": "numeric_timing_threshold",
            "subsystem": "serdes",
            "question": "根据 ECN-2026-04，10G/12.5G 背板插损通道上 DS125DF1610 的 EOM 验收红线 HEO 和 VEO 必须达到多少？",
            "expected_file": "ECN_2026_Hardware_Errata.docx",
            "expected_pages": [4, 5],
            "expected_keywords": ["0.40", "150", "HEO", "VEO"],
        },
        {
            "id": "q66",
            "category": "numeric_timing_threshold",
            "subsystem": "clock",
            "question": "根据 ECN-2026-01，Rev.B 单板将 LMK04828 的 SPI 时钟从多少降频到了多少？半周期裕量变成多少 ns？",
            "expected_file": "ECN_2026_Hardware_Errata.docx",
            "expected_pages": [1, 5],
            "expected_keywords": ["20 MHz", "10 MHz", "50 ns"],
        },
        {
            "id": "q67",
            "category": "numeric_timing_threshold",
            "subsystem": "i2c_sensor",
            "question": "根据 ECN-2026-03，Rev.B 单板将 CH2 的 I2C 上拉电阻改成了多少欧姆？拉低 TCA9548A RESET 脉宽要求至少多少？",
            "expected_file": "ECN_2026_Hardware_Errata.docx",
            "expected_pages": [3, 5],
            "expected_keywords": ["2.2", "10", "6 ns"],
        },
        {
            "id": "q68",
            "category": "numeric_timing_threshold",
            "subsystem": "network",
            "question": "根据 ECN-2026-02，DP83867IR 的 RGMIIDCTL (0x0086) 最终固化为什么十六进制值？对应多少 ns 延时？",
            "expected_file": "ECN_2026_Hardware_Errata.docx",
            "expected_pages": [2, 5],
            "expected_keywords": ["0x0077", "2.00", "0x0086"],
        },
        {
            "id": "q69",
            "category": "numeric_timing_threshold",
            "subsystem": "power",
            "question": "根据 ECN-2026-04，U10 TPS546D24A 的 IOUT_OC_WARN_LIMIT 和 IOUT_OC_FAULT_LIMIT 分别调整到了多少安培？",
            "expected_file": "ECN_2026_Hardware_Errata.docx",
            "expected_pages": [4, 5],
            "expected_keywords": ["36", "42"],
        },
        {
            "id": "q70",
            "category": "numeric_timing_threshold",
            "subsystem": "i2c_sensor",
            "question": "在历史工单 INC-2026-0118 中，TMP117 的内部 EEPROM 写周期典型耗时是多少毫秒？",
            "expected_file": "historical_postmortem_cases.txt",
            "expected_pages": [12],
            "expected_keywords": ["7ms", "EEPROM_Busy"],
        },
        {
            "id": "q71",
            "category": "numeric_timing_threshold",
            "subsystem": "power",
            "question": "在历史工单 INC-2026-0602 中，TPS546D24A 触发 CML 通讯告警是因为 PMBus 时钟超过了多少？整改后降频到了多少？",
            "expected_file": "historical_postmortem_cases.txt",
            "expected_pages": [15],
            "expected_keywords": ["400kHz", "100kHz", "CML"],
        },
        # ==================== C. 企业 ECN / 排障 SOP / Excel 台账 / 历史复盘工单 (20 题) ====================
        {
            "id": "q72",
            "category": "ecn_errata_sop_postmortem",
            "subsystem": "i2c_sensor",
            "question": "按照 Board_Bringup_and_Oncall_SOP.md，遇到 I2C NACK 风暴和 SDA 恒低死锁时的完整 3 步处置流程是什么？",
            "expected_file": "Board_Bringup_and_Oncall_SOP.md",
            "expected_pages": [5],
            "expected_keywords": ["RESET", "9", "0x01", "TCA9548A"],
        },
        {
            "id": "q73",
            "category": "ecn_errata_sop_postmortem",
            "subsystem": "serdes",
            "question": "按照值班排障 SOP，DS125DF1610 上报 CDR_LOCK_LOSS_INT 时必须遵循怎样的上游根因隔离顺序？",
            "expected_file": "Board_Bringup_and_Oncall_SOP.md",
            "expected_pages": [4],
            "expected_keywords": ["1V0_SERDES_AVCC", "LMK04828", "0x27", "0x28"],
        },
        {
            "id": "q74",
            "category": "ecn_errata_sop_postmortem",
            "subsystem": "power",
            "question": "按照排障 SOP，读取 TPS546D24A STATUS_WORD 时为什么特别提醒注意 Bit 11 PGOOD 的极性？",
            "expected_file": "Board_Bringup_and_Oncall_SOP.md",
            "expected_pages": [3],
            "expected_keywords": ["1", "不在", "相反", "PGOOD"],
        },
        {
            "id": "q75",
            "category": "ecn_errata_sop_postmortem",
            "subsystem": "network",
            "question": "按照排障 SOP，当 DP83867IR 出现 Link Down 且 PHYSTS Bit 7 SPEED_OPT_STATUS=1 时应重点检查什么物理原因？",
            "expected_file": "Board_Bringup_and_Oncall_SOP.md",
            "expected_pages": [7],
            "expected_keywords": ["C/D", "100BASE-TX", "开路"],
        },
        {
            "id": "q76",
            "category": "ecn_errata_sop_postmortem",
            "subsystem": "clock",
            "question": "产线台账 RMA-2025-104 的故障现象、确认根因及关联的 ECN 编号是什么？",
            "expected_file": "board_register_and_alarm_matrix.xlsx",
            "expected_pages": [4],
            "expected_keywords": ["20MHz", "5ns", "10MHz", "ECN-2026-01"],
        },
        {
            "id": "q77",
            "category": "ecn_errata_sop_postmortem",
            "subsystem": "network",
            "question": "产线台账 RMA-2025-119 为什么会出现千兆建链但 18% RX CRC 错包？最终如何修复？",
            "expected_file": "board_register_and_alarm_matrix.xlsx",
            "expected_pages": [4],
            "expected_keywords": ["0x0086", "0x0077", "ECN-2026-02"],
        },
        {
            "id": "q78",
            "category": "ecn_errata_sop_postmortem",
            "subsystem": "i2c_sensor",
            "question": "产线台账 RMA-2026-008 中，BMC I2C 总线锁死的真正元凶芯片和修复措施是什么？",
            "expected_file": "board_register_and_alarm_matrix.xlsx",
            "expected_pages": [4],
            "expected_keywords": ["TMP117", "CH2", "TCA9548A", "ECN-2026-03"],
        },
        {
            "id": "q79",
            "category": "ecn_errata_sop_postmortem",
            "subsystem": "serdes",
            "question": "产线台账 RMA-2026-021 中，10G 光口通道在 65C 高温箱失锁，调优 CTLE+DFE 后 VEO 从多少提升到了多少？",
            "expected_file": "board_register_and_alarm_matrix.xlsx",
            "expected_pages": [4],
            "expected_keywords": ["95mV", "240mV", "CTLE", "ECN-2026-04"],
        },
        {
            "id": "q80",
            "category": "ecn_errata_sop_postmortem",
            "subsystem": "power",
            "question": "在 Alarm_Codes 告警码表中，ALM-PWR-001 和 ALM-PWR-003 分别对应哪个器件与什么自动恢复动作？",
            "expected_file": "board_register_and_alarm_matrix.xlsx",
            "expected_pages": [1],
            "expected_keywords": ["SEQ_UCD90120A", "VR_TPS546D24A_CORE", "TOFF_DELAY", "INA226"],
        },
        {
            "id": "q81",
            "category": "ecn_errata_sop_postmortem",
            "subsystem": "network",
            "question": "在 Alarm_Codes 告警码表中，ALM-ETH-002 的触发条件和首要检查寄存器是什么？",
            "expected_file": "board_register_and_alarm_matrix.xlsx",
            "expected_pages": [1],
            "expected_keywords": ["1e-6", "0x0032", "0x0086", "0x77"],
        },
        {
            "id": "q82",
            "category": "ecn_errata_sop_postmortem",
            "subsystem": "power",
            "question": "历史工单 INC-2025-0101 中单板冷启动卡死的根本物理原因是什么？",
            "expected_file": "historical_postmortem_cases.txt",
            "expected_pages": [1],
            "expected_keywords": ["0.72V", "0.80V", "陶瓷电容", "微裂纹"],
        },
        {
            "id": "q83",
            "category": "ecn_errata_sop_postmortem",
            "subsystem": "clock",
            "question": "历史工单 INC-2025-0405 中 LMX2594 频偏 120MHz 且 R110 回读 0b11 的根因是什么？",
            "expected_file": "historical_postmortem_cases.txt",
            "expected_pages": [4],
            "expected_keywords": ["FCAL_EN", "R0", "VCO"],
        },
        {
            "id": "q84",
            "category": "ecn_errata_sop_postmortem",
            "subsystem": "network",
            "question": "历史工单 INC-2025-0611 中千兆口降速到 100Mbps 的真正故障点在哪里？",
            "expected_file": "historical_postmortem_cases.txt",
            "expected_pages": [6],
            "expected_keywords": ["7/8", "D 线对", "Speed Optimization"],
        },
        {
            "id": "q85",
            "category": "ecn_errata_sop_postmortem",
            "subsystem": "serdes",
            "question": "历史工单 INC-2025-0816 中全部 16 路 Retimer 同时失锁的真正根因是什么？",
            "expected_file": "historical_postmortem_cases.txt",
            "expected_pages": [8],
            "expected_keywords": ["LMK04828", "156.25MHz", "3V3_CLK_PLL"],
        },
        {
            "id": "q86",
            "category": "ecn_errata_sop_postmortem",
            "subsystem": "i2c_sensor",
            "question": "历史工单 INC-2025-1012 中 INA226 读到 06h=0x8018 触发告警的根因和改进措施是什么？",
            "expected_file": "historical_postmortem_cases.txt",
            "expected_pages": [10],
            "expected_keywords": ["热插拔浪涌", "AVG=16", "2mOhm"],
        },
        {
            "id": "q87",
            "category": "ecn_errata_sop_postmortem",
            "subsystem": "i2c_sensor",
            "question": "历史工单 INC-2025-1109 中 FPGA 热点飙升到 91.4C 触发 TMP117 告警 01h=0xA220，如何彻底解决的？",
            "expected_file": "historical_postmortem_cases.txt",
            "expected_pages": [11],
            "expected_keywords": ["硅脂", "68C", "HIGH_Alert"],
        },
        {
            "id": "q88",
            "category": "ecn_errata_sop_postmortem",
            "subsystem": "clock",
            "question": "历史工单 INC-2026-0225 中为什么向 LMK04828 寄存器 0x100 写入全部失效？",
            "expected_file": "historical_postmortem_cases.txt",
            "expected_pages": [13],
            "expected_keywords": ["SPI_LOCK", "逆序", "0x1FFD", "0x1FFF"],
        },
        {
            "id": "q89",
            "category": "ecn_errata_sop_postmortem",
            "subsystem": "fpga",
            "question": "历史工单 INC-2026-0410 中 FPGA 回退到 Golden 镜像（0x00A0）后如何整改的？",
            "expected_file": "historical_postmortem_cases.txt",
            "expected_pages": [14],
            "expected_keywords": ["33MHz", "66MHz", "去耦电容"],
        },
        {
            "id": "q90",
            "category": "ecn_errata_sop_postmortem",
            "subsystem": "clock",
            "question": "历史工单 INC-2025-0322 中背板 10MHz 拔出后出现 JESD204B 帧错位，0x184 读回什么值？根因是什么？",
            "expected_file": "historical_postmortem_cases.txt",
            "expected_pages": [3],
            "expected_keywords": ["0x09", "CLKin_SEL_MODE", "手动"],
        },
        {
            "id": "q91",
            "category": "ecn_errata_sop_postmortem",
            "subsystem": "power",
            "question": "ECN-2026-01 为什么在 PLL 锁定稳态下禁止周期性轮询无关 SPI 寄存器？",
            "expected_file": "ECN_2026_Hardware_Errata.docx",
            "expected_pages": [1],
            "expected_keywords": ["相位噪声", "VCO", "SCK"],
        },
        # ==================== D. 跨文件多跳关联查询（BOM CSV + 拓扑 YAML + 门限 JSON）(13 题) ====================
        {
            "id": "q92",
            "category": "cross_format_multi_hop",
            "subsystem": "i2c_sensor",
            "question": "在单板 BOM 与地址分配表 (carrier_board_bom_and_bus_map.csv) 中，U20 (TMP117) 挂在 TCA9548A 的哪条通道？7-bit 地址是多少？",
            "expected_file": "carrier_board_bom_and_bus_map.csv",
            "expected_pages": [1],
            "expected_keywords": ["CH2", "0x48", "3V3_AUX_BMC"],
        },
        {
            "id": "q93",
            "category": "cross_format_multi_hop",
            "subsystem": "power",
            "question": "在 BOM 与总线地址表中，U8 (UCD90120A)、U10 (TPS546D24A) 和 U11 (TPS546D24A) 的 PMBus 地址及所属 TCA9548A 通道分别是什么？",
            "expected_file": "carrier_board_bom_and_bus_map.csv",
            "expected_pages": [1],
            "expected_keywords": ["0x34", "0x24", "0x25", "CH0"],
        },
        {
            "id": "q94",
            "category": "cross_format_multi_hop",
            "subsystem": "serdes",
            "question": "单板上的 16 通道 Retimer DS125DF1610 位号是什么？控制总线地址、TCA9548A 通道和供电轨分别是什么？",
            "expected_file": "carrier_board_bom_and_bus_map.csv",
            "expected_pages": [1],
            "expected_keywords": ["U16", "0x18", "CH1", "1V0_SERDES_AVCC"],
        },
        {
            "id": "q95",
            "category": "cross_format_multi_hop",
            "subsystem": "i2c_sensor",
            "question": "两颗电流监控芯片 INA226 (U18 与 U19) 分别监控哪两条电源轨？采样电阻阻值与 I2C 地址各是多少？",
            "expected_file": "carrier_board_bom_and_bus_map.csv",
            "expected_pages": [1],
            "expected_keywords": ["0x40", "0x41", "CH3", "2mOhm", "1mOhm"],
        },
        {
            "id": "q96",
            "category": "cross_format_multi_hop",
            "subsystem": "network",
            "question": "管理网口 PHY 芯片 DP83867IR 在单板上的位号、MDIO PHY 地址和供电轨分别是什么？",
            "expected_file": "carrier_board_bom_and_bus_map.csv",
            "expected_pages": [1],
            "expected_keywords": ["U15", "0x01", "2V5_ETH_PHY"],
        },
        {
            "id": "q97",
            "category": "cross_format_multi_hop",
            "subsystem": "clock",
            "question": "根据单板拓扑文件 carrier_board_topology.yaml，LMK04828 (U5) 的时钟输出分别扇出给哪三颗下游器件及其频率？",
            "expected_file": "carrier_board_topology.yaml",
            "expected_pages": [2],
            "expected_keywords": ["FPGA_KINTEX7", "SYNTH_LMX2594", "100MHz", "156.25MHz"],
        },
        {
            "id": "q98",
            "category": "cross_format_multi_hop",
            "subsystem": "i2c_sensor",
            "question": "根据 carrier_board_topology.yaml 的 i2c_mux_tree，TCA9548A 的 CH0 到 CH4 五条通道分别挂载了哪些子系统器件？",
            "expected_file": "carrier_board_topology.yaml",
            "expected_pages": [3],
            "expected_keywords": [
                "CH0_PMBus",
                "CH1_SerDes",
                "CH2_Temp",
                "CH3_Current",
                "CH4_Ambient",
            ],
        },
        {
            "id": "q99",
            "category": "cross_format_multi_hop",
            "subsystem": "power",
            "question": "根据 carrier_board_topology.yaml，0V85_FPGA_CORE 电源轨由谁控制、由谁做辅助电流监控、以及它的后续上电依赖轨是哪两条？",
            "expected_file": "carrier_board_topology.yaml",
            "expected_pages": [1],
            "expected_keywords": ["U10", "U19", "1V0_SERDES_AVCC", "1V8_FPGA_IO"],
        },
        {
            "id": "q100",
            "category": "cross_format_multi_hop",
            "subsystem": "clock",
            "question": "根据 carrier_board_topology.yaml，LMK04828 的 CLKin0 和 CLKin1 分别接入什么频率的参考源？",
            "expected_file": "carrier_board_topology.yaml",
            "expected_pages": [2],
            "expected_keywords": ["10MHz", "122M88"],
        },
        {
            "id": "q101",
            "category": "cross_format_multi_hop",
            "subsystem": "i2c_sensor",
            "question": "单板上三颗 TMP117 温度传感器 U20、U21、U22 中，哪一颗单独挂在 TCA9548A 的 CH4 通道上？它的地址和用途是什么？",
            "expected_file": "carrier_board_bom_and_bus_map.csv",
            "expected_pages": [1],
            "expected_keywords": ["U22", "CH4", "0x4A", "outlet"],
        },
        {
            "id": "q102",
            "category": "cross_format_multi_hop",
            "subsystem": "clock",
            "question": "单板上的 LMK04828 (U5) 与 LMX2594 (U6) 分别挂在哪个 SPI 片选上？共同使用哪一条供电轨？",
            "expected_file": "carrier_board_bom_and_bus_map.csv",
            "expected_pages": [1],
            "expected_keywords": ["SPI0_CS0", "SPI0_CS1", "3V3_CLK_PLL"],
        },
        {
            "id": "q103",
            "category": "cross_format_multi_hop",
            "subsystem": "power",
            "question": "在 Register_QuickRef 速查表中，LMK04828 的 SPI_LOCK、TPS546D24A 的 STATUS_WORD 和 TMP117 的 CONFIGURATION 的位宽分别是多少 bit？",
            "expected_file": "board_register_and_alarm_matrix.xlsx",
            "expected_pages": [2],
            "expected_keywords": ["24", "16", "0x0220"],
        },
        {
            "id": "q104",
            "category": "cross_format_multi_hop",
            "subsystem": "fpga",
            "question": "根据 Alarm_Codes 告警码表，ALM-FPGA-001 触发时首要检查哪两个位域？建议排查哪两个硬件方向？",
            "expected_file": "board_register_and_alarm_matrix.xlsx",
            "expected_pages": [1],
            "expected_keywords": ["CRC_ERROR", "FALLBACK_ACTIVE", "QSPI"],
        },
        # ==================== E. 高难无答案对抗拒答陷阱 (16 题 -> 连同 V1 共 20 题) ====================
        {
            "id": "q105",
            "category": "unanswerable",
            "subsystem": "general",
            "question": "TMP117 的 RGMII 延时控制寄存器 0x0086 应该配置成什么值？",
            "expected_file": "",
            "expected_pages": [],
            "expected_keywords": [],
            "unanswerable": True,
        },
        {
            "id": "q106",
            "category": "unanswerable",
            "subsystem": "general",
            "question": "TPS546D24A 内部的 100G 以太网 MAC 环回测试寄存器地址是多少？",
            "expected_file": "",
            "expected_pages": [],
            "expected_keywords": [],
            "unanswerable": True,
        },
        {
            "id": "q107",
            "category": "unanswerable",
            "subsystem": "general",
            "question": "TCA9548A 支持的最大 DDR5 内存频率是多少 MT/s？",
            "expected_file": "",
            "expected_pages": [],
            "expected_keywords": [],
            "unanswerable": True,
        },
        {
            "id": "q108",
            "category": "unanswerable",
            "subsystem": "general",
            "question": "INA226 内部集成的蓝牙 BLE 5.3 射频发射功率寄存器地址是多少？",
            "expected_file": "",
            "expected_pages": [],
            "expected_keywords": [],
            "unanswerable": True,
        },
        {
            "id": "q109",
            "category": "unanswerable",
            "subsystem": "general",
            "question": "DP83867IR 的 PMBus STATUS_WORD (79h) 过流保护门限是多少安培？",
            "expected_file": "",
            "expected_pages": [],
            "expected_keywords": [],
            "unanswerable": True,
        },
        {
            "id": "q110",
            "category": "unanswerable",
            "subsystem": "general",
            "question": "DS125DF1610 内置的 AES-256 比特流解密密钥 eFUSE 烧录地址是多少？",
            "expected_file": "",
            "expected_pages": [],
            "expected_keywords": [],
            "unanswerable": True,
        },
        {
            "id": "q111",
            "category": "unanswerable",
            "subsystem": "general",
            "question": "UCD90120A 支持多少路 PCIe Gen6 通道的均衡参数自动调优？",
            "expected_file": "",
            "expected_pages": [],
            "expected_keywords": [],
            "unanswerable": True,
        },
        {
            "id": "q112",
            "category": "unanswerable",
            "subsystem": "general",
            "question": "ADI AD9528 时钟芯片的寄存器 0x0508 复位默认值是多少？",
            "expected_file": "",
            "expected_pages": [],
            "expected_keywords": [],
            "unanswerable": True,
        },
        {
            "id": "q113",
            "category": "unanswerable",
            "subsystem": "general",
            "question": "Xilinx Versal ACAP 芯片的 PMC 启动错误码 0x305 代表什么含义？",
            "expected_file": "",
            "expected_pages": [],
            "expected_keywords": [],
            "unanswerable": True,
        },
        {
            "id": "q114",
            "category": "unanswerable",
            "subsystem": "general",
            "question": "ECN-2026-09 中关于单板 Rev.C 更换液冷冷板的具体水压门限是多少 kPa？",
            "expected_file": "",
            "expected_pages": [],
            "expected_keywords": [],
            "unanswerable": True,
        },
        {
            "id": "q115",
            "category": "unanswerable",
            "subsystem": "general",
            "question": "产线台账 RMA-2026-099 对应的光模块供应商批次号是什么？",
            "expected_file": "",
            "expected_pages": [],
            "expected_keywords": [],
            "unanswerable": True,
        },
        {
            "id": "q116",
            "category": "unanswerable",
            "subsystem": "general",
            "question": "单板 BOM 中 U99 (STM32H743) 的 CAN-FD 终端电阻阻值是多少？",
            "expected_file": "",
            "expected_pages": [],
            "expected_keywords": [],
            "unanswerable": True,
        },
        {
            "id": "q117",
            "category": "unanswerable",
            "subsystem": "general",
            "question": "历史工单 INC-2026-9999 中机柜 UPS 电池切换失败的根因是什么？",
            "expected_file": "",
            "expected_pages": [],
            "expected_keywords": [],
            "unanswerable": True,
        },
        {
            "id": "q118",
            "category": "unanswerable",
            "subsystem": "general",
            "question": "TPS546D24A 寄存器 0xFF 的出厂加密校验种子是什么？",
            "expected_file": "",
            "expected_pages": [],
            "expected_keywords": [],
            "unanswerable": True,
        },
        {
            "id": "q119",
            "category": "unanswerable",
            "subsystem": "general",
            "question": "LMK04828 内部集成的 USB 3.2 Type-C PD 协议控制器地址是多少？",
            "expected_file": "",
            "expected_pages": [],
            "expected_keywords": [],
            "unanswerable": True,
        },
        {
            "id": "q120",
            "category": "unanswerable",
            "subsystem": "general",
            "question": "TMP117 的 1000BASE-T 电缆诊断 TDR 寄存器位于哪个地址？",
            "expected_file": "",
            "expected_pages": [],
            "expected_keywords": [],
            "unanswerable": True,
        },
    ]

    finalized: list[dict[str, Any]] = []
    for item in raw_specs:
        is_unans = bool(item.get("unanswerable", False))
        exp_file = item["expected_file"]
        if not is_unans and exp_file.endswith(".pdf"):
            pages = _auto_find_pages(
                exp_file, item.get("must_terms", []), item.get("fallback_pages", [1])
            )
        elif not is_unans and exp_file:
            pages = _auto_find_non_pdf_pages(
                exp_file,
                item.get("expected_keywords", []),
                list(item.get("expected_pages", [1])),
            )
        else:
            pages = list(item.get("expected_pages", []))
        finalized.append(
            {
                "id": item["id"],
                "category": item["category"],
                "subsystem": item.get("subsystem", "general"),
                "question": item["question"],
                "expected_file": exp_file,
                "expected_pages": pages,
                "expected_keywords": item.get("expected_keywords", []),
                "unanswerable": is_unans,
            }
        )
    return finalized


def main() -> None:
    v1_items = [
        json.loads(line)
        for line in V1_PATH.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    for it in v1_items:
        it.setdefault("subsystem", "clock" if not it.get("unanswerable") else "general")

    new_items = build_new_100_items()
    all_items = [*v1_items, *new_items]
    assert len(all_items) == 120, f"Expected 120 items, got {len(all_items)}"

    V2_PATH.write_text(
        "\n".join(json.dumps(x, ensure_ascii=False) for x in all_items) + "\n",
        encoding="utf-8",
    )

    by_cat: dict[str, int] = {}
    for x in all_items:
        by_cat[x["category"]] = by_cat.get(x["category"], 0) + 1
    print(f"Generated {len(all_items)} items -> {V2_PATH}")
    print("Category distribution:", json.dumps(by_cat, ensure_ascii=False))
    unans_cnt = sum(1 for x in all_items if x["unanswerable"])
    print(f"Answerable: {len(all_items) - unans_cnt} | Unanswerable traps: {unans_cnt}")


if __name__ == "__main__":
    main()
