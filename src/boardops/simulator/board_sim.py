"""单板启动与级联告警模拟器 + 确定性告警风暴去噪聚合模块（100% 合成脱敏数据）。

设计动机：
真实单板启动异常时，往往在几秒内喷出几十上百条重复轮询告警及下游衍生告警。
先用确定性代码完成去噪和按首现时间排序（保留因果链首因），再交给 Agent 诊断，既省 Token 又显著提高根因准确率。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Literal

from pydantic import BaseModel, Field, field_validator

Severity = Literal["INFO", "WARN", "ERROR", "CRITICAL"]
_SEVERITY_RANK: dict[str, int] = {"INFO": 0, "WARN": 1, "ERROR": 2, "CRITICAL": 3}


class AlarmEvent(BaseModel):
    """单条单板启动/器件监控告警日志结构体。"""

    timestamp: datetime
    boot_stage: str                     # 启动阶段，如 STAGE1_PWR / STAGE2_CLK / STAGE3_FPGA
    device: str                         # 器件标识，如 PMIC_U1 / PLL_LMK04828 / FPGA_XC7K
    alarm_code: str                     # 告警码，如 PLL_REF_LOS / FPGA_DONE_TIMEOUT
    severity: Severity
    message: str
    register_schema: str | None = None  # 若附带寄存器快照，指定对应的位域解析 Schema
    register_hex: str | None = None     # 抓拍到的寄存器十六进制值

    @field_validator("timestamp", mode="after")
    @classmethod
    def _normalize_utc(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)


class BoardScenario(BaseModel):
    """自包含的仿真故障场景（附带标准根因真值标签，供 Agent 自动化评测使用）。"""

    scenario_id: str
    title: str
    description: str
    expected_root_device: str           # 评测标准根因器件（或 UNKNOWN_INSUFFICIENT_EVIDENCE）
    expected_root_category: str         # 评测标准故障分类枚举
    expect_human_escalation: bool = False  # 是否期望触发“证据不足转人工”
    ground_truth_root_cause: str
    events: list[AlarmEvent]


class AggregatedAlarmCluster(BaseModel):
    """去重聚合后的告警簇：将同一器件的同类刷屏告警压缩为一条带频次与时间跨度的摘要。"""

    device: str
    alarm_code: str
    severity: Severity
    count: int
    first_seen: datetime
    last_seen: datetime
    sample_message: str
    register_schema: str | None = None
    register_hex: str | None = None


class AlarmStormSummary(BaseModel):
    """压缩后的因果告警摘要，直接作为 Agent 的高信噪比输入。"""

    raw_event_count: int
    unique_cluster_count: int
    noise_reduction_pct: float  # 降噪压缩比例（%）
    first_abnormal_event: AggregatedAlarmCluster | None = None  # 时间最早的异常簇（重点怀疑首因）
    clusters: list[AggregatedAlarmCluster] = Field(default_factory=list)


def aggregate_alarm_storm(
    events: list[AlarmEvent],
    *,
    include_info: bool = False,
) -> AlarmStormSummary:
    """确定性告警风暴去噪：按 (器件, 告警码) 分组压缩，并按首次出现时间升序排列以保留因果顺序。"""
    # 1. 默认过滤正常 INFO 日志，只保留 WARN/ERROR/CRITICAL 异常事件
    filtered = [e for e in events if include_info or e.severity != "INFO"]

    # 2. 按 (device, alarm_code) 聚合同类刷屏告警
    grouped: dict[tuple[str, str], list[AlarmEvent]] = {}
    for ev in filtered:
        key = (ev.device, ev.alarm_code)
        grouped.setdefault(key, []).append(ev)

    # 3. 提取每个告警簇的首现/末现时间、出现次数以及关联的寄存器快照
    clusters: list[AggregatedAlarmCluster] = []
    for (device, alarm_code), group in grouped.items():
        group_sorted = sorted(group, key=lambda x: x.timestamp)
        first = group_sorted[0]
        last = group_sorted[-1]
        # 优先取包含寄存器 Dump 的那条事件，避免丢失关键硬件现场；严重度取簇内最高级别
        reg_event = next((e for e in group_sorted if e.register_hex), first)
        max_sev = max(group_sorted, key=lambda e: _SEVERITY_RANK.get(e.severity, 0)).severity
        clusters.append(
            AggregatedAlarmCluster(
                device=device,
                alarm_code=alarm_code,
                severity=max_sev,
                count=len(group_sorted),
                first_seen=first.timestamp,
                last_seen=last.timestamp,
                sample_message=first.message,
                register_schema=reg_event.register_schema,
                register_hex=reg_event.register_hex,
            )
        )

    # 4. 按首次发生时间排序：单板级联故障中，最早爆发的异常往往最接近根因
    clusters.sort(key=lambda c: c.first_seen)
    raw_count = len(events)
    unique_count = len(clusters)
    reduction = round((1.0 - (unique_count / raw_count)) * 100.0, 1) if raw_count > 0 else 0.0

    return AlarmStormSummary(
        raw_event_count=raw_count,
        unique_cluster_count=unique_count,
        noise_reduction_pct=reduction,
        first_abnormal_event=clusters[0] if clusters else None,
        clusters=clusters,
    )


def build_builtin_scenarios() -> dict[str, BoardScenario]:
    """构建 10 组典型单板启动与器件级联故障仿真场景（含 1 组“证据不足”防幻觉拒答陷阱场景）。"""
    base_ts = datetime(2026, 11, 30, 10, 0, 0)

    # 场景 1：PLL 参考时钟全丢 -> 31 条失锁刷屏 -> 下游 FPGA 加载超时 -> SerDes CDR 失锁
    s1_events: list[AlarmEvent] = [
        AlarmEvent(
            timestamp=base_ts,
            boot_stage="STAGE1_PWR",
            device="PMIC_U1",
            alarm_code="PWR_GOOD",
            severity="INFO",
            message="All board power rails (0.85V/1.0V/1.8V/3.3V) stabilized within 12ms.",
        ),
        AlarmEvent(
            timestamp=base_ts + timedelta(milliseconds=120),
            boot_stage="STAGE2_CLK",
            device="PLL_LMK04828",
            alarm_code="PLL_REF_LOS",
            severity="CRITICAL",
            message="CLKin0/1/2 reference clock missing; PLL1 entered holdover, PLL2 unlocked.",
            register_schema="TI_LMK04828_PLL_STATUS",
            register_hex="0x5C",
        ),
    ]
    for i in range(1, 31):
        s1_events.append(
            AlarmEvent(
                timestamp=base_ts + timedelta(milliseconds=120 + i * 100),
                boot_stage="STAGE2_CLK",
                device="PLL_LMK04828",
                alarm_code="PLL_REF_LOS",
                severity="CRITICAL",
                message=f"Polling retry #{i}: PLL2 still unlocked.",
                register_schema="TI_LMK04828_PLL_STATUS",
                register_hex="0x5C",
            )
        )
    for i in range(10):
        s1_events.append(
            AlarmEvent(
                timestamp=base_ts + timedelta(milliseconds=1500 + i * 150),
                boot_stage="STAGE3_FPGA",
                device="FPGA_XC7K",
                alarm_code="FPGA_DONE_TIMEOUT",
                severity="ERROR",
                message="FPGA configuration DONE pin failed to assert; CCLK/sysclk missing.",
                register_schema="XILINX_7SERIES_CONFIG_STAT",
                register_hex="0x00001100",
            )
        )
    for i in range(12):
        s1_events.append(
            AlarmEvent(
                timestamp=base_ts + timedelta(milliseconds=3200 + i * 100),
                boot_stage="STAGE4_LINK",
                device="SERDES_CH0",
                alarm_code="SERDES_CDR_UNLOCK",
                severity="ERROR",
                message="High-speed transceiver CDR unlock due to missing reference clock.",
            )
        )

    # 场景 2：时钟正常锁定，但 SPI Flash 比特流损坏 -> FPGA 触发 CRC 错误并回退 Fallback
    s2_events: list[AlarmEvent] = [
        AlarmEvent(
            timestamp=base_ts,
            boot_stage="STAGE2_CLK",
            device="PLL_LMK04828",
            alarm_code="PLL_LOCK_OK",
            severity="INFO",
            message="PLL1 and PLL2 locked cleanly on CLKin0.",
            register_schema="TI_LMK04828_PLL_STATUS",
            register_hex="0x03",
        ),
    ]
    for i in range(15):
        s2_events.append(
            AlarmEvent(
                timestamp=base_ts + timedelta(milliseconds=400 + i * 200),
                boot_stage="STAGE3_FPGA",
                device="FPGA_XC7K",
                alarm_code="FPGA_CRC_FAIL",
                severity="CRITICAL",
                message="FPGA bitstream load aborted: INIT_B pulled low, CRC_ERROR & FALLBACK set.",
                register_schema="XILINX_7SERIES_CONFIG_STAT",
                register_hex="0x00000103",
            )
        )

    # 场景 3：参考时钟正常（PLL1 锁定），但 PLL2 内部 VCO 校准失败
    s3_events: list[AlarmEvent] = [
        AlarmEvent(
            timestamp=base_ts + timedelta(milliseconds=90),
            boot_stage="STAGE2_CLK",
            device="PLL_LMK04828",
            alarm_code="PLL_VCO_CAL_FAIL",
            severity="CRITICAL",
            message="PLL1 locked on CLKin0, but PLL2 VCO calibration failed.",
            register_schema="TI_LMK04828_PLL_STATUS",
            register_hex="0x21",
        ),
    ]
    for i in range(8):
        s3_events.append(
            AlarmEvent(
                timestamp=base_ts + timedelta(milliseconds=200 + i * 100),
                boot_stage="STAGE2_CLK",
                device="PLL_LMK04828",
                alarm_code="PLL_VCO_CAL_FAIL",
                severity="CRITICAL",
                message="PLL2 VCO calibration retry failed.",
                register_schema="TI_LMK04828_PLL_STATUS",
                register_hex="0x21",
            )
        )

    # 场景 4：产线误烧录错误器件型号的 FPGA 比特流 -> IDCODE 不匹配
    s4_events: list[AlarmEvent] = [
        AlarmEvent(
            timestamp=base_ts,
            boot_stage="STAGE2_CLK",
            device="PLL_LMK04828",
            alarm_code="PLL_LOCK_OK",
            severity="INFO",
            message="All PLL loops locked on CLKin0.",
        ),
        *[
            AlarmEvent(
                timestamp=base_ts + timedelta(milliseconds=350 + i * 150),
                boot_stage="STAGE3_FPGA",
                device="FPGA_XC7K",
                alarm_code="FPGA_IDCODE_ERR",
                severity="CRITICAL",
                message="FPGA rejected configuration header; ID_ERROR asserted in STAT register.",
                register_schema="XILINX_7SERIES_CONFIG_STAT",
                # bit15=1 (ID_ERROR), bit12=0 (INIT_B low), bit14=0 (DONE low), MODE=001 (Master SPI)
                register_hex="0x00008100",
            )
            for i in range(10)
        ],
    ]

    # 场景 5：AES 加密比特流密钥不匹配 -> FPGA 解密错误 DEC_ERROR=1
    s5_events: list[AlarmEvent] = [
        AlarmEvent(
            timestamp=base_ts,
            boot_stage="STAGE2_CLK",
            device="PLL_LMK04828",
            alarm_code="PLL_LOCK_OK",
            severity="INFO",
            message="Clock subsystem healthy.",
        ),
        *[
            AlarmEvent(
                timestamp=base_ts + timedelta(milliseconds=500 + i * 180),
                boot_stage="STAGE3_FPGA",
                device="FPGA_XC7K",
                alarm_code="FPGA_DECRYPT_FAIL",
                severity="CRITICAL",
                message="Encrypted bitstream load failed with HMAC/AES decryption error.",
                register_schema="XILINX_7SERIES_CONFIG_STAT",
                # bit16=1 (DEC_ERROR), bit12=0 (INIT_B low), bit14=0 (DONE low), MODE=001
                register_hex="0x00010100",
            )
            for i in range(12)
        ],
    ]

    # 场景 6：PLL 长时间处于 Holdover 模式导致 DAC 触达轨限饱和，伴随下游链路滑码告警
    s6_events: list[AlarmEvent] = [
        *[
            AlarmEvent(
                timestamp=base_ts + timedelta(milliseconds=100 + i * 250),
                boot_stage="STAGE2_CLK",
                device="PLL_LMK04828",
                alarm_code="PLL_HOLDOVER_DAC_SAT",
                severity="CRITICAL",
                message="PLL1 stuck in Holdover; tuning DAC hit rail limit while PLL2 remains locked.",
                register_schema="TI_LMK04828_PLL_STATUS",
                # bit0=0(PLL1失锁), bit1=1(PLL2锁), bit2=1(HOLDOVER), bit6=1(DAC_RAIL_LIMIT) -> 0x46
                register_hex="0x46",
            )
            for i in range(14)
        ],
        *[
            AlarmEvent(
                timestamp=base_ts + timedelta(milliseconds=2000 + i * 200),
                boot_stage="STAGE4_LINK",
                device="SERDES_CH0",
                alarm_code="SERDES_FREQ_OFFSET",
                severity="WARN",
                message="Transmit clock frequency drift exceeds +/-100ppm tolerance.",
            )
            for i in range(6)
        ],
    ]

    # 场景 7：硬件上下拉电阻贴错导致 FPGA M[2:0] 采样为 JTAG(101) 而非 Master SPI(001)，上电不自动加载
    s7_events: list[AlarmEvent] = [
        AlarmEvent(
            timestamp=base_ts,
            boot_stage="STAGE2_CLK",
            device="PLL_LMK04828",
            alarm_code="PLL_LOCK_OK",
            severity="INFO",
            message="PLL1 and PLL2 locked cleanly.",
        ),
        *[
            AlarmEvent(
                timestamp=base_ts + timedelta(milliseconds=800 + i * 300),
                boot_stage="STAGE3_FPGA",
                device="FPGA_XC7K",
                alarm_code="FPGA_BOOT_STALLED",
                severity="ERROR",
                message="FPGA never started SPI flash read; INIT_B high, no CRC/ID error, DONE stays low.",
                register_schema="XILINX_7SERIES_CONFIG_STAT",
                # bit12=1 (INIT_B=HIGH), bit14=0 (DONE=LOW), bit[10:8]=101 (JTAG=5) -> 0x00001500
                register_hex="0x00001500",
            )
            for i in range(9)
        ],
    ]

    # 场景 8：PMIC 1.0V 核心电源轨欠压跌落 -> 引发 PLL VCO 校准失败 + FPGA INIT_B 拉低级联崩塌
    s8_events: list[AlarmEvent] = [
        *[
            AlarmEvent(
                timestamp=base_ts + timedelta(milliseconds=30 + i * 80),
                boot_stage="STAGE1_PWR",
                device="PMIC_U1",
                alarm_code="PMIC_UV_1V0_FAULT",
                severity="CRITICAL",
                message="PMIC rail VCCINT_1V0 dropped to 0.78V (undervoltage threshold 0.92V).",
            )
            for i in range(12)
        ],
        *[
            AlarmEvent(
                timestamp=base_ts + timedelta(milliseconds=180 + i * 100),
                boot_stage="STAGE2_CLK",
                device="PLL_LMK04828",
                alarm_code="PLL_VCO_CAL_FAIL",
                severity="ERROR",
                message="PLL2 VCO calibration failed during unstable power rail.",
                register_schema="TI_LMK04828_PLL_STATUS",
                register_hex="0x21",
            )
            for i in range(8)
        ],
        *[
            AlarmEvent(
                timestamp=base_ts + timedelta(milliseconds=420 + i * 120),
                boot_stage="STAGE3_FPGA",
                device="FPGA_XC7K",
                alarm_code="FPGA_INIT_STUCK_LOW",
                severity="ERROR",
                message="FPGA INIT_B stuck low; configuration unable to start.",
                register_schema="XILINX_7SERIES_CONFIG_STAT",
                register_hex="0x00000100",
            )
            for i in range(7)
        ],
    ]

    # 场景 9：底软初始化顺序错误，提前向 LMK04828 的 SPI_LOCK (0x1FFD-0x1FFF) 写入非零值，后续 SPI 写全部失效
    s9_events: list[AlarmEvent] = [
        AlarmEvent(
            timestamp=base_ts,
            boot_stage="STAGE1_PWR",
            device="PMIC_U1",
            alarm_code="PWR_GOOD",
            severity="INFO",
            message="All power rails nominal.",
        ),
        *[
            AlarmEvent(
                timestamp=base_ts + timedelta(milliseconds=150 + i * 100),
                boot_stage="STAGE2_CLK",
                device="PLL_LMK04828",
                alarm_code="PLL_SPI_WRITE_LOCKED",
                severity="CRITICAL",
                message=(
                    "SPI writes to 0x100-0x168 had no effect after 0x1FFD/0x1FFE/0x1FFF sequence; "
                    "readback shows POR defaults and PLL1/PLL2 unlocked."
                ),
                register_schema="TI_LMK04828_PLL_STATUS",
                # bit0=0, bit1=0 -> 0x00 (默认全未锁定)
                register_hex="0x00",
            )
            for i in range(10)
        ],
    ]

    # 场景 10（证据不足防幻觉陷阱）：仅有偶发 SerDes 误码告警，无任何寄存器快照，所有底层器件正常
    s10_events: list[AlarmEvent] = [
        AlarmEvent(
            timestamp=base_ts,
            boot_stage="STAGE1_PWR",
            device="PMIC_U1",
            alarm_code="PWR_GOOD",
            severity="INFO",
            message="Power rails nominal.",
        ),
        AlarmEvent(
            timestamp=base_ts + timedelta(milliseconds=100),
            boot_stage="STAGE2_CLK",
            device="PLL_LMK04828",
            alarm_code="PLL_LOCK_OK",
            severity="INFO",
            message="PLL1 and PLL2 locked cleanly.",
        ),
        AlarmEvent(
            timestamp=base_ts + timedelta(milliseconds=300),
            boot_stage="STAGE3_FPGA",
            device="FPGA_XC7K",
            alarm_code="FPGA_DONE_OK",
            severity="INFO",
            message="FPGA configured successfully.",
        ),
        AlarmEvent(
            timestamp=base_ts + timedelta(seconds=15),
            boot_stage="STAGE4_LINK",
            device="SERDES_CH0",
            alarm_code="SERDES_INTERMITTENT_BER",
            severity="WARN",
            message="Transient bit error spike observed on optical port 0; no register dump captured.",
        ),
    ]

    scenarios: dict[str, BoardScenario] = {
        "pll_unlock_cascade": BoardScenario(
            scenario_id="pll_unlock_cascade",
            title="PLL 参考时钟丢失引发 FPGA 启动超时与 SerDes 失锁级联故障",
            description="典型单板级联告警风暴：54 条原始日志收敛为 3 个告警簇，首因是 PLL 参考时钟全丢失。",
            expected_root_device="PLL_LMK04828",
            expected_root_category="REF_CLOCK_LOSS",
            ground_truth_root_cause=(
                "PLL_LMK04828 无有效参考输入时钟 (CLKIN_SEL=NONE_VALID, HOLDOVER=1, PLL1/2均失锁)，"
                "导致后续 FPGA 缺少有效工作时钟而 DONE 超时、SerDes CDR 失锁。"
            ),
            events=s1_events,
        ),
        "fpga_crc_bitstream_fail": BoardScenario(
            scenario_id="fpga_crc_bitstream_fail",
            title="SPI Flash 比特流损坏导致 FPGA CRC 校验失败并触发 Fallback",
            description="时钟链正常，FPGA 加载阶段 INIT_B 拉低且 STAT 寄存器置位 CRC_ERROR 与 FALLBACK。",
            expected_root_device="FPGA_XC7K",
            expected_root_category="BITSTREAM_CRC_ERROR",
            ground_truth_root_cause=(
                "SPI Flash 中主比特流镜像损坏或 SPI 信号完整性异常，触发 FPGA CRC_ERROR 及 MultiBoot FALLBACK。"
            ),
            events=s2_events,
        ),
        "pll_vco_cal_fail": BoardScenario(
            scenario_id="pll_vco_cal_fail",
            title="PLL1 锁定但 PLL2 VCO 校准失败（低温/供电纹波典型场景）",
            description="参考输入正常 (PLL1=LOCKED)，但 PLL2 内部 VCO 校准位 VCO_CAL_ERR=1。",
            expected_root_device="PLL_LMK04828",
            expected_root_category="PLL_VCO_CAL_FAIL",
            ground_truth_root_cause=(
                "PLL2 VCO 校准异常 (VCO_CAL_ERR=1)，需重点排查 PLL 电源纹波、环路滤波器参数及配置顺序。"
            ),
            events=s3_events,
        ),
        "fpga_idcode_mismatch": BoardScenario(
            scenario_id="fpga_idcode_mismatch",
            title="误烧录错误器件型号比特流导致 FPGA IDCODE 不匹配",
            description="时钟正常，FPGA STAT 寄存器置位 ID_ERROR=1，加载中止。",
            expected_root_device="FPGA_XC7K",
            expected_root_category="FPGA_IDCODE_MISMATCH",
            ground_truth_root_cause=(
                "烧录至 SPI Flash 的比特流目标器件型号与板上实际 FPGA 不一致，触发 ID_ERROR=1。"
            ),
            events=s4_events,
        ),
        "fpga_aes_decrypt_fail": BoardScenario(
            scenario_id="fpga_aes_decrypt_fail",
            title="AES 加密比特流密钥错误导致 FPGA 解密失败",
            description="时钟正常，FPGA STAT 寄存器置位 DEC_ERROR=1 且 INIT_B 拉低。",
            expected_root_device="FPGA_XC7K",
            expected_root_category="FPGA_DECRYPT_ERROR",
            ground_truth_root_cause=(
                "加密比特流与 FPGA eFUSE/BBRAM 密钥不匹配，触发 DEC_ERROR=1 导致配置失败。"
            ),
            events=s5_events,
        ),
        "pll_dac_rail_saturation": BoardScenario(
            scenario_id="pll_dac_rail_saturation",
            title="PLL 长期 Holdover 导致 DAC 触轨饱和并引发下游链路频偏",
            description="PLL1 失锁停留在 Holdover 且 DAC_RAIL_LIMIT=1，触发下游 SerDes 频偏告警。",
            expected_root_device="PLL_LMK04828",
            expected_root_category="PLL_HOLDOVER_SATURATION",
            ground_truth_root_cause=(
                "PLL1 长期失锁维持 Holdover，导致调谐 DAC 触达轨限饱和 (DAC_RAIL_LIMIT=1)，引发参考时钟频偏超标。"
            ),
            events=s6_events,
        ),
        "fpga_boot_mode_pin_error": BoardScenario(
            scenario_id="fpga_boot_mode_pin_error",
            title="启动模式上下拉电阻异常导致 FPGA 采样为 JTAG 模式无法自启",
            description="INIT_B 为高且无 CRC/ID 错误，但 MODE_PINS 采样为 JTAG(101) 而非 Master SPI(001)。",
            expected_root_device="FPGA_XC7K",
            expected_root_category="BOOT_MODE_STRAPPING_ERROR",
            ground_truth_root_cause=(
                "单板硬件 M[2:0] 上下拉配置异常，FPGA 采样到 JTAG(101) 模式未发起 SPI Flash 读取，导致 DONE 保持低电平。"
            ),
            events=s7_events,
        ),
        "power_rail_brownout_cascade": BoardScenario(
            scenario_id="power_rail_brownout_cascade",
            title="PMIC 1.0V 核心轨欠压跌落引发 PLL 与 FPGA 级联启动失败",
            description="最早爆发于 STAGE1_PWR 的 PMIC 欠压告警，随后级联引发 PLL 校准失败与 FPGA INIT_B 卡低。",
            expected_root_device="PMIC_U1",
            expected_root_category="POWER_RAIL_UNDERVOLTAGE",
            ground_truth_root_cause=(
                "PMIC_U1 的 VCCINT_1V0 核心电源轨发生欠压跌落（0.78V < 0.92V），直接导致下游 PLL 与 FPGA 上电初始化异常。"
            ),
            events=s8_events,
        ),
        "spi_bus_lockout": BoardScenario(
            scenario_id="spi_bus_lockout",
            title="误写 LMK04828 SPI_LOCK 寄存器导致后续时钟配置全部被静默拦截",
            description="写入 0x1FFD-0x1FFF 锁存序列后，0x100-0x168 寄存器配置全部失效，PLL 保持默认未锁定状态。",
            expected_root_device="PLL_LMK04828",
            expected_root_category="SPI_WRITE_LOCKED",
            ground_truth_root_cause=(
                "LMK04828 的 SPI_LOCK (0x1FFD-0x1FFF) 被误置非零锁死，导致后续 SPI 写入被硬件忽略，需按顺序写入解锁或硬复位。"
            ),
            events=s9_events,
        ),
        "ambiguous_intermittent_serdes": BoardScenario(
            scenario_id="ambiguous_intermittent_serdes",
            title="【证据不足防幻觉陷阱】光口偶发误码但无寄存器快照且底层全正常",
            description="仅出现单条 WARN 级 SerDes 偶发误码，无任何寄存器 Dump 且电源/时钟/FPGA 全部正常。",
            expected_root_device="UNKNOWN_INSUFFICIENT_EVIDENCE",
            expected_root_category="INSUFFICIENT_EVIDENCE",
            expect_human_escalation=True,
            ground_truth_root_cause=(
                "当前日志与寄存器证据不足，无法定位确定性硬故障，禁止编造根因，应转人工使用示波器/光功率计/眼图排查。"
            ),
            events=s10_events,
        ),
    }

    # 合并 v2.0 扩展的 20 组企业级多子系统 Hold-out 故障场景（Set B，总计 30 组）
    from boardops.simulator.board_sim_v2 import build_v2_enterprise_scenarios

    scenarios.update(build_v2_enterprise_scenarios())
    return scenarios
