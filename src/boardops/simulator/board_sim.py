"""单板启动与级联告警模拟器 + 确定性告警风暴去噪聚合模块（100% 合成脱敏数据）。

设计动机：
真实单板启动异常时，往往在几秒内喷出几十上百条重复轮询告警及下游衍生告警。
先用确定性代码完成去噪和按首现时间排序（保留因果链首因），再交给 Agent 诊断，既省 Token 又显著提高根因准确率。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Literal

from pydantic import BaseModel, Field

Severity = Literal["INFO", "WARN", "ERROR", "CRITICAL"]


class AlarmEvent(BaseModel):
    """单条单板启动/器件监控告警日志结构体。"""

    timestamp: datetime
    boot_stage: str                     # 启动阶段，如 STAGE1_PWR / STAGE2_CLK / STAGE3_FPGA
    device: str                         # 器件标识，如 PLL_LMK04828 / FPGA_XC7K
    alarm_code: str                     # 告警码，如 PLL_REF_LOS / FPGA_DONE_TIMEOUT
    severity: Severity
    message: str
    register_schema: str | None = None  # 若附带寄存器快照，指定对应的位域解析 Schema
    register_hex: str | None = None     # 抓拍到的寄存器十六进制值


class BoardScenario(BaseModel):
    """自包含的仿真故障场景（附带标准根因答案，供后续 Agent 自动化评测使用）。"""

    scenario_id: str
    title: str
    description: str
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
        # 优先取包含寄存器 Dump 的那条事件，避免丢失关键硬件现场
        reg_event = next((e for e in group_sorted if e.register_hex), first)
        clusters.append(
            AggregatedAlarmCluster(
                device=device,
                alarm_code=alarm_code,
                severity=first.severity,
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
    """构建 3 个典型单板启动级联故障仿真场景（第 3 周会扩展到 20 组评测场景）。"""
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
            # 0x5C = 0b0101_1100：PLL1/2 失锁 + HOLDOVER=1 + CLKIN_SEL=NONE + DAC 饱和
            register_hex="0x5C",
        ),
    ]
    # 模拟底软轮询产生的 30 条重复 PLL 失锁刷屏告警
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
    # 模拟下游级联影响：FPGA 加载超时 + SerDes 失锁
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
                # 0x00001100：INIT_B=1，DONE=0，MODE=Master SPI(001)，无 CRC 错误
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
            register_hex="0x03",  # bit0=1, bit1=1 -> PLL1 & PLL2 均正常锁定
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
                # 0x00000103：CRC_ERROR=1, FALLBACK=1, INIT_B=0, DONE=0, MODE=Master SPI
                register_hex="0x00000103",
            )
        )

    # 场景 3：参考时钟正常（PLL1 锁定），但 PLL2 内部 VCO 校准失败（常见于电源纹波/高低温异常）
    s3_events: list[AlarmEvent] = [
        AlarmEvent(
            timestamp=base_ts + timedelta(milliseconds=90),
            boot_stage="STAGE2_CLK",
            device="PLL_LMK04828",
            alarm_code="PLL_VCO_CAL_FAIL",
            severity="CRITICAL",
            message="PLL1 locked on CLKin0, but PLL2 VCO calibration failed.",
            register_schema="TI_LMK04828_PLL_STATUS",
            register_hex="0x21",  # bit0=1 (PLL1锁), bit1=0 (PLL2失锁), bit5=1 (VCO_CAL_ERR)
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

    return {
        "pll_unlock_cascade": BoardScenario(
            scenario_id="pll_unlock_cascade",
            title="PLL 参考时钟丢失引发 FPGA 启动超时与 SerDes 失锁级联故障",
            description="典型单板级联告警风暴：54 条原始日志收敛为 3 个告警簇，首因是 PLL 参考时钟全丢失。",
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
            ground_truth_root_cause=(
                "SPI Flash 中主比特流镜像损坏或 SPI 信号完整性异常，触发 FPGA CRC_ERROR 及 MultiBoot FALLBACK。"
            ),
            events=s2_events,
        ),
        "pll_vco_cal_fail": BoardScenario(
            scenario_id="pll_vco_cal_fail",
            title="PLL1 锁定但 PLL2 VCO 校准失败（低温/供电纹波典型场景）",
            description="参考输入正常 (PLL1=LOCKED)，但 PLL2 内部 VCO 校准位 VCO_CAL_ERR=1。",
            ground_truth_root_cause=(
                "PLL2 VCO 校准异常 (VCO_CAL_ERR=1)，需重点排查 PLL 电源纹波、环路滤波器参数及配置顺序。"
            ),
            events=s3_events,
        ),
    }
