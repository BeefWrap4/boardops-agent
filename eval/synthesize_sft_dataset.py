"""BoardOps-Agent v2.0 企业级微调数据集自动合成与 4 重确定性清洗管线。

设计原则（直击 2026 社招大模型微调高频拷打）：
1. **教师蒸馏 + 确定性真值锚定**：所有单板告警诊断与位域推理样本均先经过 `register_tools.py`
   与 `fault_tree.py` 算出 100% 客观位域/根因真值，再由云端教师模型（Gemini 4）生成多样化中文推理
   与结构化输出，杜绝教师模型把幻觉教给 8B 学生模型。
2. **4 大能力黄金配比（目标清洗后 ~1,000–1,150 条 ChatML 样本）**：
   - Pillar A (~45%): 多子系统级联告警结构化 JSON 诊断（完全对齐 LangGraph synthesize_diagnosis 格式）
   - Pillar B (~30%): 7 种异构硬件文档溯源问答 + 25% 严格无答案拒答负样本
   - Pillar C (~15%): 多轮硬件排障追问与寄存器位域联合推理
   - Pillar D (~10%): 通用中文技术/Python/Linux/JSON 防遗忘回放缓冲 (Replay Buffer)
3. **4 重确定性清洗门禁 (Rejection Sampling)**：
   - Gate 1 (Schema & 枚举门禁): 诊断输出必须通过 Pydantic `StructuredDiagnosis` 校验且匹配真值器件/分类；
   - Gate 2 (十六进制防幻觉门禁): 回复中的每一个 `0x...` 必须真实存在于输入证据中；
   - Gate 3 (页码溯源 & 拒答门禁): 回复中的 `[xxx.pdf P.N]` 必须存在于上下文，负样本必须包含规范拒答；
   - Gate 4 (零数据泄露物理去重): 使用本地 `bge-m3` 计算每条候选样本与 120 题 Hold-out RAG 测试集、
     30 组 Hold-out 故障场景的余弦相似度，凡 `sim >= 0.85` 强制剔除；数据集内部 `sim >= 0.96` 去重。

产出文件：
- data/finetune/boardops_sft_v1_train.jsonl  (90% 训练集，ChatML messages 格式)
- data/finetune/boardops_sft_v1_val.jsonl    (10% 验证集)
- data/finetune/dataset_quality_report.json  (4 重清洗漏斗统计与配比报告)
- data/eval_sets/general_forgetting_eval_20q.jsonl (20 题防灾难性遗忘回归评测集)

运行方式：
    uv run --extra agent python eval/synthesize_sft_dataset.py
"""

from __future__ import annotations

import concurrent.futures
import json
import random
import re
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np

from boardops.agent.nodes import (
    CITATION_RE,
    DIAGNOSIS_SYSTEM_PROMPT,
    VALID_ROOT_DEVICES,
    _normalize_hex_set,
    extract_json_payload,
)
from boardops.agent.state import StructuredDiagnosis
from boardops.config import get_settings
from boardops.llm.client import LLMGateway
from boardops.rag.baseline import RAG_SYSTEM_PROMPT, OllamaEmbedder
from boardops.rag.hybrid_v2 import HybridRAGv2
from boardops.simulator.board_sim import (
    AlarmEvent,
    aggregate_alarm_storm,
    build_builtin_scenarios,
)
from boardops.tools.fault_tree import VALID_ROOT_CATEGORIES, query_fault_tree
from boardops.tools.register_tools import parse_register_hex

OUT_DIR = Path("data/finetune")
RAG_V2_EVAL_PATH = Path("data/eval_sets/rag_qa_v2.jsonl")
FORGETTING_EVAL_PATH = Path("data/eval_sets/general_forgetting_eval_20q.jsonl")

REFUSAL_MARKERS = (
    "未找到相关依据",
    "未提供",
    "没有提及",
    "未包含",
    "无法从",
    "手册中未",
    "参考资料中未",
)

JSON_ARRAY_RE = re.compile(r"\[.*\]", re.DOTALL)


def _extract_json_array(text: str) -> list[dict[str, Any]]:
    cleaned = re.sub(r"```(?:json)?", "", text, flags=re.IGNORECASE).replace("```", "").strip()
    m = JSON_ARRAY_RE.search(cleaned)
    if not m:
        return []
    try:
        arr = json.loads(m.group(0))
        return [x for x in arr if isinstance(x, dict)] if isinstance(arr, list) else []
    except json.JSONDecodeError:
        return []


# ==================== 参数化单板故障变异模板（严格不同于 30 组 Hold-out 场景） ====================
MUTATION_TEMPLATES: list[dict[str, Any]] = [
    {
        "family": "pll_ref_loss",
        "device": "PLL_LMK04828",
        "stage": "STAGE2_CLK",
        "codes": ["PLL_REF_LOS", "CLKIN_ALL_LOST", "PLL1_LOS_ACTIVE"],
        "schema": "TI_LMK04828_PLL_STATUS",
        "hex_pool": ["0x1C", "0x18", "0x5C", "0x3C", "0x7C"],
        "cascade": [
            ("FPGA_XC7K", "FPGA_CLK_UNSTABLE", "STAGE3_FPGA"),
            ("RETIMER_DS125DF1610", "SERDES_CDR_UNLOCK", "STAGE4_SERDES"),
        ],
    },
    {
        "family": "pll_vco_cal",
        "device": "PLL_LMK04828",
        "stage": "STAGE2_CLK",
        "codes": ["PLL_VCO_CAL_FAIL", "PLL2_CAL_TIMEOUT"],
        "schema": "TI_LMK04828_PLL_STATUS",
        "hex_pool": ["0x21", "0x25", "0x29", "0x31"],
        "cascade": [("FPGA_XC7K", "FPGA_GT_PLL_UNLOCK", "STAGE3_FPGA")],
    },
    {
        "family": "pll_dac_sat",
        "device": "PLL_LMK04828",
        "stage": "STAGE2_CLK",
        "codes": ["PLL_HOLDOVER_SAT", "PLL1_DAC_LIMIT"],
        "schema": "TI_LMK04828_PLL_STATUS",
        "hex_pool": ["0x46", "0x4E", "0x56"],
        "cascade": [("SERDES_CH0", "SERDES_PPM_DRIFT", "STAGE4_SERDES")],
    },
    {
        "family": "pll_spi_lock",
        "device": "PLL_LMK04828",
        "stage": "STAGE2_CLK",
        "codes": ["PLL_SPI_WRITE_LOCKED"],
        "schema": "TI_LMK04828_PLL_STATUS",
        "hex_pool": ["0x00", "0x04"],
        "cascade": [("FPGA_XC7K", "FPGA_NO_SYSREF", "STAGE3_FPGA")],
    },
    {
        "family": "fpga_crc",
        "device": "FPGA_XC7K",
        "stage": "STAGE3_FPGA",
        "codes": ["FPGA_CRC_FAIL", "FPGA_BITSTREAM_CRC_ERR"],
        "schema": "XILINX_7SERIES_CONFIG_STAT",
        "hex_pool": ["0x00000103", "0x00000101", "0x00001103"],
        "cascade": [("SERDES_CH0", "SERDES_LINK_INIT_FAIL", "STAGE4_SERDES")],
    },
    {
        "family": "fpga_idcode",
        "device": "FPGA_XC7K",
        "stage": "STAGE3_FPGA",
        "codes": ["FPGA_IDCODE_ERR", "FPGA_ID_MISMATCH"],
        "schema": "XILINX_7SERIES_CONFIG_STAT",
        "hex_pool": ["0x00008100", "0x00008102"],
        "cascade": [],
    },
    {
        "family": "fpga_decrypt",
        "device": "FPGA_XC7K",
        "stage": "STAGE3_FPGA",
        "codes": ["FPGA_AES_DECRYPT_FAIL", "FPGA_KEY_MISMATCH"],
        "schema": "XILINX_7SERIES_CONFIG_STAT",
        "hex_pool": ["0x00010100", "0x00010102"],
        "cascade": [],
    },
    {
        "family": "fpga_boot_mode",
        "device": "FPGA_XC7K",
        "stage": "STAGE3_FPGA",
        "codes": ["FPGA_BOOT_STALLED", "FPGA_DONE_TIMEOUT"],
        "schema": "XILINX_7SERIES_CONFIG_STAT",
        "hex_pool": ["0x00001500"],
        "cascade": [],
    },
    {
        "family": "pmic_uv",
        "device": "PMIC_U1",
        "stage": "STAGE1_PWR",
        "codes": ["PMIC_UV_FAULT", "PMIC_UV_1V0_DROOP"],
        "schema": None,
        "hex_pool": [None],
        "cascade": [
            ("PLL_LMK04828", "PLL_UNLOCK", "STAGE2_CLK"),
            ("FPGA_XC7K", "FPGA_INIT_LOW", "STAGE3_FPGA"),
        ],
    },
    {
        "family": "ucd_seq_timeout",
        "device": "SEQ_UCD90120A",
        "stage": "STAGE1_PWR",
        "codes": ["POWER_SEQ_TIMEOUT", "UCD_PG_TIMEOUT"],
        "schema": None,
        "hex_pool": [None],
        "cascade": [
            ("PLL_LMK04828", "PLL_RAIL_ABSENT", "STAGE2_CLK"),
            ("FPGA_XC7K", "FPGA_PWR_OFF", "STAGE3_FPGA"),
        ],
    },
    {
        "family": "tps_oc",
        "device": "VR_TPS546D24A_CORE",
        "stage": "STAGE1_PWR",
        "codes": ["PMBUS_IOUT_OC_FAULT", "PMBUS_OC_SHUTDOWN"],
        "schema": "TI_TPS546D24A_STATUS_WORD",
        "hex_pool": ["0x4810", "0x4850", "0xC850", "0x4814"],
        "cascade": [
            ("FPGA_XC7K", "FPGA_BROWNOUT_RST", "STAGE3_FPGA"),
            ("RETIMER_DS125DF1610", "SERDES_TX_OFF", "STAGE4_SERDES"),
        ],
    },
    {
        "family": "tps_ov",
        "device": "VR_TPS546D24A_SERDES",
        "stage": "STAGE1_PWR",
        "codes": ["PMBUS_VOUT_OV_FAULT"],
        "schema": "TI_TPS546D24A_STATUS_WORD",
        "hex_pool": ["0x8820", "0x8860", "0x8821"],
        "cascade": [("RETIMER_DS125DF1610", "SERDES_RAIL_SHUTDOWN", "STAGE4_SERDES")],
    },
    {
        "family": "tps_uv",
        "device": "VR_TPS546D24A_CORE",
        "stage": "STAGE1_PWR",
        "codes": ["PMBUS_VOUT_UV_FAULT"],
        "schema": "TI_TPS546D24A_STATUS_WORD",
        "hex_pool": ["0x8808", "0xA808", "0x8848"],
        "cascade": [("FPGA_XC7K", "FPGA_CORE_UNDERVOLT", "STAGE3_FPGA")],
    },
    {
        "family": "tps_cml",
        "device": "VR_TPS546D24A_SERDES",
        "stage": "STAGE1_PWR",
        "codes": ["PMBUS_CML_FAULT"],
        "schema": "TI_TPS546D24A_STATUS_WORD",
        "hex_pool": ["0x0082", "0x0002", "0x0083"],
        "cascade": [],
    },
    {
        "family": "eth_link_down",
        "device": "PHY_DP83867IR",
        "stage": "STAGE4_NET",
        "codes": ["ETH_LINK_DOWN", "ETH_SPEED_DOWNSHIFT"],
        "schema": "TI_DP83867IR_PHYSTS",
        "hex_pool": ["0x0002", "0x0000", "0x6C82", "0x4C82"],
        "cascade": [],
    },
    {
        "family": "eth_rgmii_crc",
        "device": "PHY_DP83867IR",
        "stage": "STAGE4_NET",
        "codes": ["RGMII_RX_CRC_STORM", "RGMII_TX_CRC_ERR"],
        "schema": "TI_DP83867IR_PHYSTS",
        "hex_pool": ["0xBC02", "0xAC02"],
        "cascade": [],
    },
    {
        "family": "serdes_channel_loss",
        "device": "RETIMER_DS125DF1610",
        "stage": "STAGE4_SERDES",
        "codes": ["SERDES_CDR_UNLOCK", "SERDES_SIG_DET_LOSS"],
        "schema": "TI_DS125DF1610_CH_STATUS",
        "hex_pool": ["0xA0", "0x21", "0xA1", "0xE0"],
        "cascade": [],
    },
    {
        "family": "i2c_deadlock",
        "device": "MUX_TCA9548A",
        "stage": "STAGE2_BUS",
        "codes": ["I2C_SDA_STUCK_LOW", "I2C_BUS_ARBITRATION_LOST"],
        "schema": None,
        "hex_pool": [None],
        "cascade": [
            ("TEMP_TMP117_FPGA", "I2C_NACK", "STAGE2_BUS"),
            ("MON_INA226_12V", "I2C_NACK", "STAGE2_BUS"),
            ("VR_TPS546D24A_CORE", "PMBUS_TIMEOUT", "STAGE2_BUS"),
        ],
    },
    {
        "family": "ina226_surge",
        "device": "MON_INA226_12V",
        "stage": "STAGE1_PWR",
        "codes": ["INA226_POWER_ALERT", "INA226_SHUNT_OC"],
        "schema": "TI_INA226_MASK_ENABLE",
        "hex_pool": ["0x8818", "0x8018", "0x0818", "0x1014", "0x2018"],
        "cascade": [],
    },
    {
        "family": "tmp117_overtemp",
        "device": "TEMP_TMP117_FPGA",
        "stage": "STAGE2_ENV",
        "codes": ["TMP117_HIGH_ALERT", "THERMAL_HOTSPOT_CRIT"],
        "schema": "TI_TMP117_CONFIG",
        "hex_pool": ["0xA220", "0x8220", "0xA224"],
        "cascade": [("FPGA_XC7K", "FPGA_THERMAL_THROTTLE", "STAGE3_FPGA")],
    },
    {
        "family": "tmp117_eeprom",
        "device": "TEMP_TMP117_FPGA",
        "stage": "STAGE2_ENV",
        "codes": ["TMP117_EEPROM_BUSY"],
        "schema": "TI_TMP117_CONFIG",
        "hex_pool": ["0x1220", "0x3220"],
        "cascade": [],
    },
    {
        "family": "lmx_unlock",
        "device": "SYNTH_LMX2594",
        "stage": "STAGE2_CLK",
        "codes": ["LMX2594_VCO_UNLOCK", "RF_LO_FREQ_DRIFT"],
        "schema": None,
        "hex_pool": [None],
        "cascade": [],
    },
    {
        "family": "insufficient_trap",
        "device": "CHASSIS_MISC",
        "stage": "STAGE4_APP",
        "codes": ["TRANSIENT_PARITY_WARN", "SOFT_WATCHDOG_SLIP", "SINGLE_FRAME_DROP"],
        "schema": None,
        "hex_pool": [None],
        "cascade": [],
    },
]


def _build_mutated_diagnosis_prompt(
    rng: random.Random,
    rag: HybridRAGv2,
    rag_cache: dict[str, list[dict[str, Any]]],
    idx: int,
) -> dict[str, Any]:
    """程序化构造一条全新单板故障实例并执行确定性工具链（告警聚合 + 位域解码 + 故障树 + V2.1 RAG）。"""
    tpl = MUTATION_TEMPLATES[idx % len(MUTATION_TEMPLATES)]
    base_t = datetime(2026, 10, 1, 8, 0, 0, tzinfo=UTC) + timedelta(minutes=idx * 7)
    code = rng.choice(tpl["codes"])
    reg_hex = rng.choice(tpl["hex_pool"])
    schema = tpl["schema"]
    slot_id = rng.randint(1, 14)
    temp_c = rng.randint(38, 96)
    noise_reps = rng.randint(4, 24)

    events: list[AlarmEvent] = []
    if tpl["family"] == "insufficient_trap":
        events.append(
            AlarmEvent(
                timestamp=base_t,
                boot_stage=tpl["stage"],
                device=tpl["device"],
                severity="WARN",
                alarm_code=code,
                message=f"Slot-{slot_id} observed 1 isolated transient warning at {temp_c}C; no hardware register fault captured.",
            )
        )
    else:
        events.append(
            AlarmEvent(
                timestamp=base_t + timedelta(milliseconds=rng.randint(5, 30)),
                boot_stage=tpl["stage"],
                device=tpl["device"],
                severity="CRITICAL" if "CML" not in code else "WARN",
                alarm_code=code,
                message=f"Slot-{slot_id} ambient {temp_c}C: {tpl['device']} triggered {code}"
                + (f" ({reg_hex})" if reg_hex else ""),
                register_schema=schema,
                register_hex=reg_hex,
            )
        )
        # 注入真实级联下游告警风暴
        for c_idx, (c_dev, c_code, c_stage) in enumerate(tpl["cascade"]):
            for r in range(noise_reps):
                events.append(
                    AlarmEvent(
                        timestamp=base_t
                        + timedelta(milliseconds=45 + c_idx * 15 + r * rng.randint(3, 9)),
                        boot_stage=c_stage,
                        device=c_dev,
                        severity="ERROR",
                        alarm_code=c_code,
                        message=f"Slot-{slot_id} downstream cascade #{r + 1}: {c_dev} reported {c_code}",
                    )
                )
        # 随机乱序模拟真实日志采集抖动
        if rng.random() < 0.35:
            rng.shuffle(events)

    summary = aggregate_alarm_storm(events)
    first = summary.first_abnormal_event
    assert first is not None
    decoded_list: list[dict[str, Any]] = []
    primary_anoms: list[str] = []
    mode_meaning = ""
    for cluster in summary.clusters:
        if cluster.register_schema and cluster.register_hex:
            parsed = parse_register_hex(cluster.register_schema, cluster.register_hex)
            decoded_list.append(parsed.model_dump(mode="json"))
            if cluster.device == first.device:
                primary_anoms.extend(parsed.anomalies)
                for f in parsed.fields:
                    if f.name == "MODE_PINS":
                        mode_meaning = f.meaning

    hint = query_fault_tree(
        first.device,
        first.alarm_code,
        primary_anoms,
        mode_pin_meaning=mode_meaning,
    )

    # 缓存同类故障树查询对应的 V2.1 RAG 检索结果，加速千条级构造
    hits_payload: list[dict[str, Any]] = []
    seen_pages: set[tuple[str, int]] = set()
    for q in hint.recommended_datasheet_queries[:2]:
        if q not in rag_cache:
            got = rag.retrieve(q, top_k=2, use_reranker=False)
            rag_cache[q] = [
                {
                    "source_file": h.source_file,
                    "page": h.page,
                    "section_title": h.section_title,
                    "score": h.score,
                    "excerpt": h.parent_text[:1000],
                }
                for h in got
            ]
        for h in rag_cache[q]:
            key = (h["source_file"], h["page"])
            if key not in seen_pages:
                seen_pages.add(key)
                hits_payload.append(h)

    user_prompt = (
        f"故障场景：Slot-{slot_id} 单板实时告警诊断（{tpl['family']}-{idx}）\n\n"
        f"【1. 告警风暴去噪摘要】\n{json.dumps(summary.model_dump(mode='json'), ensure_ascii=False, indent=2)}\n\n"
        f"【2. 寄存器精确位域解码】\n{json.dumps(decoded_list, ensure_ascii=False, indent=2)}\n\n"
        f"【3. 确定性单板故障树先验】\n{json.dumps(hint.model_dump(mode='json'), ensure_ascii=False, indent=2)}\n\n"
        f"【4. 芯片手册片段（仅可引用以下真实页码）】\n{json.dumps(hits_payload, ensure_ascii=False, indent=2)}\n\n"
        "请严格按照系统提示输出唯一合法的 JSON 根因诊断报告："
    )
    evidence_blob = json.dumps(
        {
            "alarm_summary": summary.model_dump(mode="json"),
            "decoded_registers": decoded_list,
            "fault_tree_hint": hint.model_dump(mode="json"),
            "datasheet_hits": hits_payload,
        },
        ensure_ascii=False,
    )
    allowed_pdf_cites = {
        (h["source_file"], int(h["page"]))
        for h in hits_payload
        if str(h["source_file"]).endswith(".pdf")
    }
    return {
        "pillar": "A_diagnosis_json",
        "system": DIAGNOSIS_SYSTEM_PROMPT,
        "user": user_prompt,
        "expected_device": hint.suspected_root_device,
        "expected_category": hint.suspected_category,
        "sufficient_evidence": hint.sufficient_evidence,
        "allowed_hex": _normalize_hex_set(evidence_blob),
        "allowed_pdf_cites": allowed_pdf_cites,
        "dedup_text": f"{tpl['device']} {code} {reg_hex or ''} {hint.suspected_category} {slot_id}",
    }


def _generate_pillar_a(
    gw: LLMGateway,
    rag: HybridRAGv2,
    *,
    count: int,
    seed: int = 42,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """合成并清洗 Pillar A：单板告警结构化 JSON 诊断样本。"""
    rng = random.Random(seed)
    rag_cache: dict[str, list[dict[str, Any]]] = {}
    tasks = [_build_mutated_diagnosis_prompt(rng, rag, rag_cache, i) for i in range(count)]

    stats = {
        "raw": count,
        "gate1_schema_fail": 0,
        "gate2_hex_fail": 0,
        "gate3_cite_fail": 0,
        "api_err": 0,
        "kept": 0,
    }
    kept: list[dict[str, Any]] = []

    first_err_logged = False

    def _distill_one(task: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
        nonlocal first_err_logged
        try:
            resp = gw.generate(
                task["user"],
                system_instruction=task["system"],
                provider="gemini",
                model="gemini-4-hydrogen",
                temperature=0.35,
                max_tokens=1536,
                json_mode=True,
                disable_thinking=True,
            )
            obj = extract_json_payload(resp.text)
            diag = StructuredDiagnosis.model_validate(obj)
        except Exception as exc:  # noqa: BLE001
            if not first_err_logged:
                first_err_logged = True
                print(f"    [Pillar A sample error] {type(exc).__name__}: {str(exc)[:220]}")
            return "api_or_schema", None

        # Gate 1: 严格匹配确定性真值器件、分类与证据不足转人工约束
        if (
            diag.root_device not in VALID_ROOT_DEVICES
            or diag.root_category not in VALID_ROOT_CATEGORIES
            or diag.root_device != task["expected_device"]
            or diag.root_category != task["expected_category"]
            or (not task["sufficient_evidence"] and not diag.escalate_to_human)
        ):
            return "gate1", None

        # Gate 2: 零编造十六进制值校验
        claimed_blob = " ".join([diag.root_cause_summary, *diag.evidence_chain, *diag.action_steps])
        if _normalize_hex_set(claimed_blob) - task["allowed_hex"]:
            return "gate2", None

        # Gate 3: 零虚假 PDF 页码校验
        cite_blob = " ".join([claimed_blob, *diag.citations])
        for fname, pstr in CITATION_RE.findall(cite_blob):
            if (fname.strip(), int(pstr)) not in task["allowed_pdf_cites"]:
                return "gate3", None

        canonical_json = json.dumps(diag.model_dump(mode="json"), ensure_ascii=False)
        return "ok", {
            "pillar": "A_diagnosis_json",
            "dedup_text": f"{task['dedup_text']} {diag.root_cause_summary}",
            "messages": [
                {"role": "system", "content": task["system"]},
                {"role": "user", "content": task["user"]},
                {"role": "assistant", "content": canonical_json},
            ],
        }

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        for status, rec in ex.map(_distill_one, tasks):
            if status == "ok" and rec is not None:
                kept.append(rec)
                stats["kept"] += 1
            elif status == "gate1":
                stats["gate1_schema_fail"] += 1
            elif status == "gate2":
                stats["gate2_hex_fail"] += 1
            elif status == "gate3":
                stats["gate3_cite_fail"] += 1
            else:
                stats["api_err"] += 1

    return kept, stats


def _generate_pillar_b_rag_qa(
    gw: LLMGateway,
    bm25_docs: list[dict[str, Any]],
    holdout_pages: set[tuple[str, int]],
    *,
    pos_batches: int = 95,
    neg_batches: int = 30,
    seed: int = 101,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """合成并清洗 Pillar B：多源硬件文档溯源问答（仅从未进入测试集的页面采样）+ 严格拒答负样本。"""
    rng = random.Random(seed)
    # 排除 Hold-out 测试集出现过的 PDF 页码，确保文档级零泄露
    safe_docs = [
        d
        for d in bm25_docs
        if len(str(d.get("parent_text", ""))) >= 350
        and (str(d.get("source_file", "")), int(d.get("page", 0))) not in holdout_pages
    ]
    rng.shuffle(safe_docs)
    chosen_pos = safe_docs[:pos_batches]
    chosen_neg = safe_docs[pos_batches : pos_batches + neg_batches]

    stats = {
        "raw_pos_target": pos_batches * 3,
        "raw_neg_target": neg_batches * 3,
        "gate3_fail": 0,
        "kept": 0,
    }
    kept: list[dict[str, Any]] = []

    def _synth_pos(doc: dict[str, Any]) -> list[dict[str, Any]]:
        fname = str(doc["source_file"])
        page = int(doc["page"])
        loc = str(doc.get("source_locator") or f"P.{page}")
        ctx = str(doc.get("parent_text", ""))[:2600]
        prompt = (
            f"请基于下方真实的硬件工程文档片段 [{fname} P.{page}]（定位: {loc}），"
            "设计 3 个高质量的中文嵌入式/硬件工程师实战问题，并严格依据原文给出精准中文回答。\n"
            "硬性要求：\n"
            f"1. 每个回答必须且只能带真实引用 [{fname} P.{page}]，严禁编造其他页码或原文未出现的十六进制值；\n"
            '2. 仅输出一个合法 JSON 数组：[{"question": "...", "answer": "..."}, ...]。\n\n'
            f"--- 参考片段 [{fname} P.{page}] ---\n{ctx}"
        )
        try:
            resp = gw.generate(
                prompt,
                provider="gemini",
                model="gemini-4-hydrogen",
                temperature=0.4,
                max_tokens=2048,
                disable_thinking=True,
            )
            arr = _extract_json_array(resp.text)
        except Exception:  # noqa: BLE001
            return []

        allowed_hex = _normalize_hex_set(ctx)
        out: list[dict[str, Any]] = []
        for item in arr:
            q = str(item.get("question", "")).strip()
            a = str(item.get("answer", "")).strip()
            if len(q) < 10 or len(a) < 15:
                continue
            # Gate 3: 必须包含正确引用且无假页码
            if f"[{fname} P.{page}]" not in a:
                stats["gate3_fail"] += 1
                continue
            bad_cite = any(
                (cf.strip(), int(cp)) != (fname, page) for cf, cp in CITATION_RE.findall(a)
            )
            if bad_cite or (_normalize_hex_set(a) - allowed_hex):
                stats["gate3_fail"] += 1
                continue
            rag_user = (
                f"以下是混合检索后命中的硬件文档完整参考片段：\n\n"
                f"--- 参考页 1 [{fname} P.{page}] (章节: {doc.get('section_title', '')}) ---\n"
                f"{ctx}\n\n"
                f"用户问题：{q}\n请严格按规则作答："
            )
            out.append(
                {
                    "pillar": "B_rag_grounded_qa",
                    "dedup_text": q,
                    "messages": [
                        {"role": "system", "content": RAG_SYSTEM_PROMPT},
                        {"role": "user", "content": rag_user},
                        {"role": "assistant", "content": a},
                    ],
                }
            )
        return out

    def _synth_neg(doc: dict[str, Any]) -> list[dict[str, Any]]:
        fname = str(doc["source_file"])
        page = int(doc["page"])
        ctx = str(doc.get("parent_text", ""))[:1800]
        prompt = (
            f"请看下方硬件文档片段 [{fname} P.{page}]，故意设计 3 个「文档中完全没有提及答案」的硬件对抗陷阱问题"
            "（例如张冠李戴问其他芯片/接口、问不存在的寄存器或超出规格的参数），"
            "并给出严格拒答回复（必须明确包含「参考手册中未找到相关依据」且不编造任何数值）。\n"
            '仅输出 JSON 数组：[{"question": "...", "answer": "..."}, ...]。\n\n'
            f"--- 参考片段 [{fname} P.{page}] ---\n{ctx}"
        )
        try:
            resp = gw.generate(
                prompt,
                provider="gemini",
                model="gemini-4-hydrogen",
                temperature=0.5,
                max_tokens=1536,
                disable_thinking=True,
            )
            arr = _extract_json_array(resp.text)
        except Exception:  # noqa: BLE001
            return []

        out: list[dict[str, Any]] = []
        for item in arr:
            q = str(item.get("question", "")).strip()
            a = str(item.get("answer", "")).strip()
            if len(q) < 10 or not any(m in a for m in REFUSAL_MARKERS):
                stats["gate3_fail"] += 1
                continue
            rag_user = (
                f"以下是混合检索后命中的硬件文档完整参考片段：\n\n"
                f"--- 参考页 1 [{fname} P.{page}] (章节: {doc.get('section_title', '')}) ---\n"
                f"{ctx}\n\n"
                f"用户问题：{q}\n请严格按规则作答："
            )
            out.append(
                {
                    "pillar": "B_rag_refusal_negative",
                    "dedup_text": q,
                    "messages": [
                        {"role": "system", "content": RAG_SYSTEM_PROMPT},
                        {"role": "user", "content": rag_user},
                        {"role": "assistant", "content": a},
                    ],
                }
            )
        return out

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        for batch_res in ex.map(_synth_pos, chosen_pos):
            kept.extend(batch_res)
        for batch_res in ex.map(_synth_neg, chosen_neg):
            kept.extend(batch_res)

    stats["kept"] = len(kept)
    return kept, stats


def _generate_pillar_c_register_followup(
    gw: LLMGateway,
    *,
    batches: int = 55,
    seed: int = 202,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """合成 Pillar C：基于确定性寄存器解码结果的多轮硬件排障追问与动作指导。"""
    rng = random.Random(seed)
    reg_cases = [
        ("TI_LMK04828_PLL_STATUS", ["0x1C", "0x5C", "0x21", "0x46", "0x03"]),
        ("XILINX_7SERIES_CONFIG_STAT", ["0x00000103", "0x00008100", "0x00010100", "0x00001500"]),
        ("TI_TPS546D24A_STATUS_WORD", ["0x4810", "0x8820", "0x8808", "0x0082", "0xC850"]),
        ("TI_DP83867IR_PHYSTS", ["0x0002", "0x6C82", "0xBC02", "0x4C82"]),
        ("TI_DS125DF1610_CH_STATUS", ["0xA0", "0x21", "0xA1", "0xE0"]),
        ("TI_INA226_MASK_ENABLE", ["0x8818", "0x1014", "0x2018", "0x8018"]),
        ("TI_TMP117_CONFIG", ["0xA220", "0x1220", "0x4220", "0x2220"]),
    ]

    prompts_meta: list[dict[str, Any]] = []
    for i in range(batches):
        schema_id, hexes = reg_cases[i % len(reg_cases)]
        hx = rng.choice(hexes)
        parsed = parse_register_hex(schema_id, hx)
        pjson = json.dumps(parsed.model_dump(mode="json"), ensure_ascii=False, indent=2)
        prompts_meta.append(
            {
                "schema_id": schema_id,
                "hex": hx,
                "parsed_json": pjson,
                "allowed_hex": _normalize_hex_set(pjson),
            }
        )

    kept: list[dict[str, Any]] = []
    stats = {"raw_target": batches * 3, "gate2_hex_fail": 0, "kept": 0}
    sys_msg = (
        "你是资深通信单板与嵌入式底软排障专家。请严格依据工具提供的确定性寄存器位域解码结果回答工程师的追问，"
        "给出精准的位域解释与可执行示波器/万用表/驱动排查步骤，严禁编造工具未给出的十六进制数值。"
    )

    def _synth_batch(meta: dict[str, Any]) -> list[dict[str, Any]]:
        prompt = (
            "基于下方确定性硬件寄存器位域解码结果，生成 3 组真实的一线硬件工程师追问与专业中文回答。\n"
            "要求：回答必须紧扣解码出的位域名称与异常清单，给出可落地的排查步骤，禁止编造解码结果之外的 0x 数值。\n"
            '仅输出 JSON 数组：[{"followup": "...", "reply": "..."}, ...]。\n\n'
            f"【寄存器确定性解码结果】\n{meta['parsed_json']}"
        )
        try:
            resp = gw.generate(
                prompt,
                provider="gemini",
                model="gemini-4-hydrogen",
                temperature=0.45,
                max_tokens=2048,
                disable_thinking=True,
            )
            arr = _extract_json_array(resp.text)
        except Exception:  # noqa: BLE001
            return []

        out: list[dict[str, Any]] = []
        for item in arr:
            q = str(item.get("followup", "")).strip()
            a = str(item.get("reply", "")).strip()
            if len(q) < 8 or len(a) < 20:
                continue
            if _normalize_hex_set(a) - meta["allowed_hex"]:
                stats["gate2_hex_fail"] += 1
                continue
            user_turn = f"【已解码寄存器快照】\n{meta['parsed_json']}\n\n工程师追问：{q}"
            out.append(
                {
                    "pillar": "C_register_followup",
                    "dedup_text": f"{meta['schema_id']} {meta['hex']} {q}",
                    "messages": [
                        {"role": "system", "content": sys_msg},
                        {"role": "user", "content": user_turn},
                        {"role": "assistant", "content": a},
                    ],
                }
            )
        return out

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        for res in ex.map(_synth_batch, prompts_meta):
            kept.extend(res)

    stats["kept"] = len(kept)
    return kept, stats


def _generate_pillar_d_replay_and_forgetting_eval(
    gw: LLMGateway,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """合成 Pillar D（~110 条通用中文工程/Python/Linux/JSON 防遗忘回放集）+ 20 题防遗忘测试集。"""
    topics = [
        "Python 异步编程 asyncio、信号量背压与类型注解",
        "Linux 嵌入式驱动调试、dmesg、i2c-tools 与网络排障",
        "FastAPI 后端接口设计、Pydantic 校验与 SSE 流式推送",
        "SQLite / SQL 索引优化、事务隔离与慢查询分析",
        "Docker 容器网络隔离、多阶段构建与资源限额",
        "Git 分支管理、rebase 与冲突解决最佳实践",
        "JSON Schema 结构化抽取与严格格式约束输出",
        "数据结构与算法：滑动窗口、哈希表、拓扑排序与状态机",
        "C/C++ 指针、位运算掩码、字节序与内存对齐",
        "RAG 向量检索、BM25 稀疏检索与 RRF 融合工程原理",
        "微服务熔断降级、重试退避与可观测性 Trace 设计",
        "中文技术文档摘要、故障复盘邮件撰写与逻辑推理",
    ]
    replay_sys = "你是一位严谨、专业的资深软件与系统工程师，请用清晰简洁的中文回答技术问题。"

    def _synth_topic(topic: str) -> list[dict[str, Any]]:
        prompt = (
            f"请围绕主题「{topic}」生成 10 组高质量、多样性强的中文工程问答（不要涉及任何 TI 芯片寄存器）。\n"
            '要求：问题贴近真实开发场景，回答准确精炼。仅输出 JSON 数组：[{"q": "...", "a": "..."}, ...]。'
        )
        try:
            resp = gw.generate(
                prompt,
                provider="gemini",
                model="gemini-4-hydrogen",
                temperature=0.6,
                max_tokens=3072,
                disable_thinking=True,
            )
            arr = _extract_json_array(resp.text)
        except Exception:  # noqa: BLE001
            return []
        out: list[dict[str, Any]] = []
        for it in arr:
            q = str(it.get("q", "")).strip()
            a = str(it.get("a", "")).strip()
            if len(q) >= 8 and len(a) >= 20:
                out.append(
                    {
                        "pillar": "D_general_replay",
                        "dedup_text": q,
                        "messages": [
                            {"role": "system", "content": replay_sys},
                            {"role": "user", "content": q},
                            {"role": "assistant", "content": a},
                        ],
                    }
                )
        return out

    all_general: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        for res in ex.map(_synth_topic, topics):
            all_general.extend(res)

    # 切出独立 20 题作为防灾难性遗忘评测集（严格不进训练集）
    forgetting_eval: list[dict[str, Any]] = [
        {
            "id": f"fg{i + 1:02d}",
            "question": rec["messages"][1]["content"],
            "reference_answer": rec["messages"][2]["content"],
        }
        for i, rec in enumerate(all_general[:20])
    ]
    replay_train = all_general[20:]
    return replay_train, forgetting_eval


def _zero_leakage_dedup(
    candidates: list[dict[str, Any]],
    holdout_texts: list[str],
    embedder: OllamaEmbedder,
    *,
    holdout_threshold: float = 0.85,
    intra_threshold: float = 0.96,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Gate 4：用本地 bge-m3 向量对全部 Hold-out 测试集执行零泄露过滤 + 数据集内部去重。"""
    if not candidates:
        return [], {"holdout_leaks_dropped": 0, "intra_dups_dropped": 0}

    def _l2_norm(mat: np.ndarray) -> np.ndarray:
        norms = np.linalg.norm(mat, axis=1, keepdims=True)
        norms = np.where(norms == 0, 1.0, norms)
        return mat / norms

    holdout_mat = _l2_norm(
        np.array(embedder.embed_batch(holdout_texts, batch_size=32), dtype=np.float32)
    )
    cand_texts = [str(c.get("dedup_text", ""))[:600] for c in candidates]
    cand_mat = _l2_norm(np.array(embedder.embed_batch(cand_texts, batch_size=32), dtype=np.float32))

    # 1. 与全部 150 条 Hold-out 测试样本的最大余弦相似度检测
    sim_holdout = cand_mat @ holdout_mat.T
    max_holdout_sim = sim_holdout.max(axis=1)

    kept: list[dict[str, Any]] = []
    kept_vecs: list[np.ndarray] = []
    leaks = 0
    dups = 0

    for idx, rec in enumerate(candidates):
        if float(max_holdout_sim[idx]) >= holdout_threshold:
            leaks += 1
            continue
        vec = cand_mat[idx]
        if kept_vecs:
            # 仅对同 Pillar 内部检查近似重复，避免不同任务格式误杀
            kept_arr = np.vstack(kept_vecs)
            if float((kept_arr @ vec).max()) >= intra_threshold:
                dups += 1
                continue
        kept.append(rec)
        kept_vecs.append(vec)

    return kept, {"holdout_leaks_dropped": leaks, "intra_dups_dropped": dups}


def main() -> None:
    t0 = time.perf_counter()
    settings = get_settings()
    if not settings.gemini_api_key:
        raise SystemExit("缺少 GEMINI_API_KEY，无法调用云端教师模型合成微调数据集。")

    gw = LLMGateway(settings)
    rag = HybridRAGv2(settings)
    embedder = OllamaEmbedder(base_url=settings.ollama_base_url, model=settings.local_embed_model)

    try:
        rag.bm25.ensure_loaded()
        bm25_docs = list(rag.bm25._docs)

        # 读取全部 Hold-out 测试样本（120 题 RAG + 30 组故障场景）用于物理隔离与零泄露去重
        rag_v2_items = [
            json.loads(line)
            for line in RAG_V2_EVAL_PATH.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        holdout_pages: set[tuple[str, int]] = set()
        holdout_texts: list[str] = []
        for it in rag_v2_items:
            holdout_texts.append(str(it["question"]))
            f = str(it.get("expected_file", ""))
            for p in it.get("expected_pages", []):
                if f:
                    holdout_pages.add((f, int(p)))

        scenarios = build_builtin_scenarios()
        for sc in scenarios.values():
            holdout_texts.append(f"{sc.title} {sc.description} {sc.ground_truth_root_cause}")

        print(
            f">>> 已锁定 {len(holdout_texts)} 条 Hold-out 测试样本（120 RAG + 30 场景）进入零泄露物理隔离区。"
        )

        print(">>> [1/5] 合成 Pillar A: 多子系统级联告警结构化 JSON 诊断 (target ~480)...")
        pillar_a, stats_a = _generate_pillar_a(gw, rag, count=520)
        print(f"    Pillar A 完成: {stats_a}")

        print(">>> [2/5] 合成 Pillar B: 多源硬件文档溯源问答 + 严格拒答负样本 (target ~330)...")
        pillar_b, stats_b = _generate_pillar_b_rag_qa(
            gw, bm25_docs, holdout_pages, pos_batches=95, neg_batches=32
        )
        print(f"    Pillar B 完成: {stats_b}")

        print(">>> [3/5] 合成 Pillar C: 确定性位域多轮排障追问 (target ~160)...")
        pillar_c, stats_c = _generate_pillar_c_register_followup(gw, batches=58)
        print(f"    Pillar C 完成: {stats_c}")

        print(">>> [4/5] 合成 Pillar D: 通用中文工程防遗忘回放集 (~100) + 20 题防遗忘测试集...")
        pillar_d, forgetting_eval = _generate_pillar_d_replay_and_forgetting_eval(gw)
        print(
            f"    Pillar D 完成: train_replay={len(pillar_d)}, forgetting_eval={len(forgetting_eval)}"
        )

        raw_all = [*pillar_a, *pillar_b, *pillar_c, *pillar_d]
        print(
            f">>> [5/5] 执行 Gate 4 零数据泄露语义去重（候选 {len(raw_all)} 条 vs {len(holdout_texts)} 条 Hold-out）..."
        )
        clean_all, gate4_stats = _zero_leakage_dedup(raw_all, holdout_texts, embedder)
        print(f"    Gate 4 完成: {gate4_stats} -> 最终保留 {len(clean_all)} 条零泄露高质量样本！")

        # 分层切分 90% Train / 10% Val
        rng = random.Random(2026)
        rng.shuffle(clean_all)
        val_size = max(50, int(len(clean_all) * 0.10))
        val_set = clean_all[:val_size]
        train_set = clean_all[val_size:]

        OUT_DIR.mkdir(parents=True, exist_ok=True)
        train_path = OUT_DIR / "boardops_sft_v1_train.jsonl"
        val_path = OUT_DIR / "boardops_sft_v1_val.jsonl"
        report_path = OUT_DIR / "dataset_quality_report.json"

        train_path.write_text(
            "\n".join(
                json.dumps({"pillar": r["pillar"], "messages": r["messages"]}, ensure_ascii=False)
                for r in train_set
            )
            + "\n",
            encoding="utf-8",
        )
        val_path.write_text(
            "\n".join(
                json.dumps({"pillar": r["pillar"], "messages": r["messages"]}, ensure_ascii=False)
                for r in val_set
            )
            + "\n",
            encoding="utf-8",
        )
        FORGETTING_EVAL_PATH.write_text(
            "\n".join(json.dumps(x, ensure_ascii=False) for x in forgetting_eval) + "\n",
            encoding="utf-8",
        )

        by_pillar: dict[str, int] = {}
        for r in clean_all:
            by_pillar[r["pillar"]] = by_pillar.get(r["pillar"], 0) + 1

        report = {
            "generated_at": datetime.now(UTC).isoformat(),
            "teacher_model": "gemini-4-hydrogen",
            "holdout_guard_count": len(holdout_texts),
            "holdout_similarity_threshold": 0.85,
            "intra_dedup_threshold": 0.96,
            "pillar_stats": {
                "pillar_a": stats_a,
                "pillar_b": stats_b,
                "pillar_c": stats_c,
                "pillar_d_replay_raw": len(pillar_d),
            },
            "gate4_dedup_stats": gate4_stats,
            "final_clean_total": len(clean_all),
            "train_count": len(train_set),
            "val_count": len(val_set),
            "forgetting_eval_count": len(forgetting_eval),
            "final_by_pillar": by_pillar,
            "elapsed_sec": round(time.perf_counter() - t0, 2),
        }
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(
            f"\n=== SFT 数据集与质检报告已落盘 ===\n{json.dumps(report, ensure_ascii=False, indent=2)}"
        )
    finally:
        rag.close()


if __name__ == "__main__":
    main()
