"""单板硬件拓扑依赖与确定性故障树规则库。

作用：
把嵌入式/底软工程师头脑里的“上电依赖链（电源 -> 时钟 PLL -> FPGA -> 高速 SerDes）”和
常见异常位域的排查方向结构化，给 Agent 提供确定性的先验知识与推荐的手册检索关键词。
"""

from __future__ import annotations

from pydantic import BaseModel, Field

# 单板硬件启动与互连依赖拓扑（覆盖 7 大核心子系统，上游故障必然级联引发下游告警）
BOARD_DEPENDENCY_GRAPH: dict[str, list[str]] = {
    "PMIC_U1": ["PLL_LMK04828", "FPGA_XC7K", "SERDES_CH0"],
    "SEQ_UCD90120A": [
        "VR_TPS546D24A_CORE",
        "VR_TPS546D24A_SERDES",
        "PLL_LMK04828",
        "FPGA_XC7K",
        "PHY_DP83867IR",
    ],
    "VR_TPS546D24A_CORE": ["FPGA_XC7K", "RETIMER_DS125DF1610"],
    "VR_TPS546D24A_SERDES": ["RETIMER_DS125DF1610", "FPGA_XC7K"],
    "PLL_LMK04828": ["FPGA_XC7K", "SERDES_CH0", "SYNTH_LMX2594", "RETIMER_DS125DF1610"],
    "SYNTH_LMX2594": [],
    "FPGA_XC7K": ["SERDES_CH0", "RETIMER_DS125DF1610"],
    "SERDES_CH0": [],
    "PHY_DP83867IR": [],
    "RETIMER_DS125DF1610": [],
    "MUX_TCA9548A": [
        "SEQ_UCD90120A",
        "VR_TPS546D24A_CORE",
        "MON_INA226_12V",
        "TEMP_TMP117_FPGA",
        "RETIMER_DS125DF1610",
    ],
    "MON_INA226_12V": ["VR_TPS546D24A_CORE", "VR_TPS546D24A_SERDES"],
    "TEMP_TMP117_FPGA": ["FPGA_XC7K"],
}

# 标准故障分类枚举（供 Agent 结构化输出、Verifier 拦截与自动化评测对齐）
VALID_ROOT_CATEGORIES: tuple[str, ...] = (
    "REF_CLOCK_LOSS",
    "BITSTREAM_CRC_ERROR",
    "PLL_VCO_CAL_FAIL",
    "FPGA_IDCODE_MISMATCH",
    "FPGA_DECRYPT_ERROR",
    "PLL_HOLDOVER_SATURATION",
    "BOOT_MODE_STRAPPING_ERROR",
    "POWER_RAIL_UNDERVOLTAGE",
    "SPI_WRITE_LOCKED",
    "POWER_SEQ_TIMEOUT",
    "PMBUS_OVERCURRENT_LATCH",
    "PMBUS_OVERVOLTAGE_FAULT",
    "PMBUS_COMM_CML_ERROR",
    "RF_SYNTH_UNLOCK",
    "ETH_LINK_DOWN",
    "RGMII_DELAY_CRC_ERROR",
    "SERDES_CDR_CHANNEL_LOSS",
    "I2C_BUS_STUCK_DEADLOCK",
    "INA226_POWER_SURGE_ALERT",
    "THERMAL_OVER_THRESHOLD",
    "EEPROM_BUSY_RACE",
    "INSUFFICIENT_EVIDENCE",
)


class FaultTreeHint(BaseModel):
    """故障树匹配结果：包含候选根因分类、上下游影响链、推荐查手册问题和硬件实测动作。"""

    matched_rule_id: str
    suspected_root_device: str
    suspected_category: str
    downstream_impacted: list[str] = Field(default_factory=list)
    recommended_datasheet_queries: list[str] = Field(default_factory=list)
    hardware_check_steps: list[str] = Field(default_factory=list)
    sufficient_evidence: bool = True


def query_fault_tree(
    primary_device: str,
    primary_alarm_code: str,
    decoded_anomalies: list[str] | None = None,
    *,
    mode_pin_meaning: str = "",
) -> FaultTreeHint:
    """根据首因器件、告警码及精确解码出的异常位域，匹配确定性单板故障树规则。"""
    downstream = BOARD_DEPENDENCY_GRAPH.get(primary_device, [])
    anom_joined = " ".join(decoded_anomalies or []).upper()
    code_up = primary_alarm_code.upper()

    # 规则 1：最上游电源轨欠压（PMIC 异常优先于一切下游时钟/FPGA 告警）
    if primary_device == "PMIC_U1" or "PMIC_UV" in code_up:
        return FaultTreeHint(
            matched_rule_id="FT_PWR_UV_CASCADE",
            suspected_root_device="PMIC_U1",
            suspected_category="POWER_RAIL_UNDERVOLTAGE",
            downstream_impacted=BOARD_DEPENDENCY_GRAPH["PMIC_U1"],
            recommended_datasheet_queries=[
                "LMK04828 电源去耦与 VCC 供电建议",
                "LMX2594 电源供电 LDO 抗噪声设计建议",
            ],
            hardware_check_steps=[
                "用示波器抓取 PMIC VCCINT_1V0 上电斜率与负载跌落波形，检查是否存在限流保护",
                "排查 1.0V 电源轨对地阻抗及下游 FPGA/PLL 去耦电容是否短路或虚焊",
            ],
        )

    # 规则 2：LMK04828 SPI_LOCK 写保护锁死
    if "SPI_WRITE_LOCKED" in code_up:
        return FaultTreeHint(
            matched_rule_id="FT_PLL_SPI_LOCK",
            suspected_root_device="PLL_LMK04828",
            suspected_category="SPI_WRITE_LOCKED",
            downstream_impacted=downstream,
            recommended_datasheet_queries=[
                "LMK04828 SPI_LOCK 寄存器 0x1FFD 0x1FFE 0x1FFF 写入顺序与解锁要求",
            ],
            hardware_check_steps=[
                "核查底软初始化序列，确认是否在全部寄存器配置完成前误写了 0x1FFD/0x1FFE/0x1FFF",
                "按顺序向 0x1FFD->0x1FFE->0x1FFF 写入 0x00 解锁或触发硬件 RESET 引脚重新初始化",
            ],
        )

    # 规则 3：PLL 参考时钟全丢（CLKIN_SEL=NONE_VALID）
    if "NONE_VALID" in anom_joined or "PLL_REF_LOS" in code_up:
        return FaultTreeHint(
            matched_rule_id="FT_PLL_REF_CLOCK_LOSS",
            suspected_root_device="PLL_LMK04828",
            suspected_category="REF_CLOCK_LOSS",
            downstream_impacted=downstream,
            recommended_datasheet_queries=[
                "LMK04828 进入 Holdover 保持模式时 PLL1 电荷泵状态及使能方式",
                "LMK04828 自动输入时钟切换 Automatic Mode CLKin_SEL_MODE 顺序",
                "LMK04828 寄存器 0x14B LOS_TIMEOUT 位域超时时间定义",
            ],
            hardware_check_steps=[
                "用示波器检查 LMK04828 CLKin0/1/2 差分输入端是否存在有效参考时钟及幅值是否达标",
                "核对寄存器 0x14B (LOS_EN/LOS_TIMEOUT) 与 0x184 (RB_CLKinX_LOS) 确认参考源切换配置",
            ],
        )

    # 规则 4：PLL 长期 Holdover 导致 DAC 触轨饱和（PLL2 仍锁定但 PLL1 长期失锁）
    if "DAC_RAIL_LIMIT" in anom_joined and "PLL2_LOCKED" not in anom_joined:
        return FaultTreeHint(
            matched_rule_id="FT_PLL_HOLDOVER_DAC_SAT",
            suspected_root_device="PLL_LMK04828",
            suspected_category="PLL_HOLDOVER_SATURATION",
            downstream_impacted=downstream,
            recommended_datasheet_queries=[
                "LMK04828 Holdover 保持模式与 DAC 调谐电压 CPout1 工作机制",
                "LMK04828 寄存器 0x184 RB_DAC_VALUE 回读位域说明",
            ],
            hardware_check_steps=[
                "检查上游参考时钟频率偏差是否超出 VCXO 牵引范围（Pull Range）",
                "读取 0x184/0x185 确认 RB_DAC_VALUE 是否长期卡在 0 或 1023 极限值并检查外置 VCXO 控制电压",
            ],
        )

    # 规则 5：PLL2 VCO 校准失败
    if "VCO_CAL_ERR" in anom_joined or "VCO_CAL_FAIL" in code_up:
        return FaultTreeHint(
            matched_rule_id="FT_PLL_VCO_CAL_FAIL",
            suspected_root_device="PLL_LMK04828",
            suspected_category="PLL_VCO_CAL_FAIL",
            downstream_impacted=downstream,
            recommended_datasheet_queries=[
                "LMK04828 寄存器 0x17D OPT_REG_2 与 VCO1 写入顺序要求",
                "LMX2594 VCO calibration 锁定检测与电源 LDO 建议",
            ],
            hardware_check_steps=[
                "检查 PLL2 VCO 供电轨纹波及环路滤波器元件焊接值是否符合设计",
                "核对底软 VCO 分频比配置及 0x17D 等关键优化寄存器写入顺序，在室温/高低温下复测 VCO 校准",
            ],
        )

    # 规则 6：FPGA CRC 校验失败
    if "CRC_ERROR" in anom_joined or "FPGA_CRC" in code_up:
        return FaultTreeHint(
            matched_rule_id="FT_FPGA_CRC_ERROR",
            suspected_root_device="FPGA_XC7K",
            suspected_category="BITSTREAM_CRC_ERROR",
            downstream_impacted=downstream,
            recommended_datasheet_queries=[
                "LMK04828 24-bit SPI 时序采样边沿要求",
            ],
            hardware_check_steps=[
                "通过 JTAG 回读 SPI Flash 镜像并校验 SHA256/CRC，确认主区比特流是否损坏",
                "用示波器测 SPI CCLK/MOSI/MISO 信号完整性与建立保持时间，排查 Flash 供电或时钟速率过高问题",
            ],
        )

    # 规则 7：FPGA IDCODE 不匹配
    if "ID_ERROR" in anom_joined or "IDCODE" in code_up:
        return FaultTreeHint(
            matched_rule_id="FT_FPGA_IDCODE_MISMATCH",
            suspected_root_device="FPGA_XC7K",
            suspected_category="FPGA_IDCODE_MISMATCH",
            downstream_impacted=downstream,
            recommended_datasheet_queries=[],
            hardware_check_steps=[
                "通过 JTAG 读取板上 FPGA 实际 IDCODE，与编译工程目标器件及 Flash 内比特流头部比对",
                "重新生成匹配目标型号的比特流镜像并烧录验证",
            ],
        )

    # 规则 8：FPGA AES 比特流解密失败
    if "DEC_ERROR" in anom_joined or "DECRYPT" in code_up:
        return FaultTreeHint(
            matched_rule_id="FT_FPGA_AES_DECRYPT_FAIL",
            suspected_root_device="FPGA_XC7K",
            suspected_category="FPGA_DECRYPT_ERROR",
            downstream_impacted=downstream,
            recommended_datasheet_queries=[],
            hardware_check_steps=[
                "核对编译加密比特流使用的 .nky 密钥文件与单板 eFUSE/BBRAM 烧录密钥是否一致",
                "若使用 BBRAM 存储密钥，测量后备电池电压确认未因掉电导致密钥丢失",
            ],
        )

    # 规则 9：FPGA 启动模式引脚采样错误（INIT_B=1、无 CRC/ID/DEC 错，但 MODE_PINS 为 JTAG 且 DONE=0）
    if (
        primary_device == "FPGA_XC7K"
        and "DONE" in anom_joined
        and "INIT_B" not in anom_joined
        and "JTAG" in mode_pin_meaning.upper()
    ):
        return FaultTreeHint(
            matched_rule_id="FT_FPGA_BOOT_MODE_PIN",
            suspected_root_device="FPGA_XC7K",
            suspected_category="BOOT_MODE_STRAPPING_ERROR",
            downstream_impacted=downstream,
            recommended_datasheet_queries=[],
            hardware_check_steps=[
                "万用表实测 FPGA M[2:0] 引脚上电电平，确认是否因上下拉电阻漏贴/错贴被拉成 JTAG(101) 模式",
                "按原理图恢复 Master SPI(001) 上下拉配置后重新上电验证 DONE 拉高",
            ],
        )

    # 规则 10：UCD90120A 电源时序超时级联关断
    if primary_device == "SEQ_UCD90120A" or "POWER_SEQ_TIMEOUT" in code_up:
        return FaultTreeHint(
            matched_rule_id="FT_UCD90120A_SEQ_TIMEOUT",
            suspected_root_device="SEQ_UCD90120A",
            suspected_category="POWER_SEQ_TIMEOUT",
            downstream_impacted=BOARD_DEPENDENCY_GRAPH["SEQ_UCD90120A"],
            recommended_datasheet_queries=[
                "UCD90120A POWER_GOOD_ON TOFF_DELAY fault response sequencing",
                "UCD90120A RAIL_3 0V85_FPGA_CORE 上电时序",
            ],
            hardware_check_steps=[
                "通过 PMBus 0x34 导出 UCD90120A 黑匣子故障记录，确认卡死在哪一路 POWER_GOOD_ON",
                "示波器抓取 0V85_FPGA_CORE 上电斜率并检查输出滤波电容是否微裂纹漏电",
            ],
        )

    # 规则 11：TPS546D24A PMBus 过流/过压/欠压/CML 通讯错误
    if primary_device in ("VR_TPS546D24A_CORE", "VR_TPS546D24A_SERDES") or "PMBUS_" in code_up:
        dev = primary_device if primary_device in BOARD_DEPENDENCY_GRAPH else "VR_TPS546D24A_CORE"
        if "IOUT_OC" in anom_joined or "IOUT_OC" in code_up:
            return FaultTreeHint(
                matched_rule_id="FT_TPS546D24A_OC_LATCH",
                suspected_root_device=dev,
                suspected_category="PMBUS_OVERCURRENT_LATCH",
                downstream_impacted=BOARD_DEPENDENCY_GRAPH[dev],
                recommended_datasheet_queries=[
                    "TPS546D24A 79h STATUS_WORD 7Bh STATUS_IOUT IOUT_OC_FAULT",
                    "ECN-2026-04 TPS546D24A IOUT_OC_FAULT_LIMIT 42A",
                ],
                hardware_check_steps=[
                    "读取 PMBus 79h (STATUS_WORD) 与 7Bh (STATUS_IOUT)，核对负载是否触发 42A 过流锁存",
                    "检查下游 FPGA/SerDes 电源轨对地阻抗与 INA226 实时电流读数，排除短路后发 CLEAR_FAULTS",
                ],
            )
        if "VOUT_OV" in anom_joined or "VOUT_OV" in code_up:
            return FaultTreeHint(
                matched_rule_id="FT_TPS546D24A_OV_FAULT",
                suspected_root_device=dev,
                suspected_category="PMBUS_OVERVOLTAGE_FAULT",
                downstream_impacted=BOARD_DEPENDENCY_GRAPH[dev],
                recommended_datasheet_queries=[
                    "TPS546D24A 79h STATUS_WORD 7Ah STATUS_VOUT VOUT_OV_FAULT",
                ],
                hardware_check_steps=[
                    "读取 7Ah (STATUS_VOUT) 确认过压标志，检查 FB 反馈网络电阻焊接与远端采样走线",
                    "禁止带载强行复电，先隔离下游负载空载测量输出电压与环路稳定性",
                ],
            )
        if "CML" in anom_joined or "CML" in code_up:
            return FaultTreeHint(
                matched_rule_id="FT_TPS546D24A_CML_ERR",
                suspected_root_device=dev,
                suspected_category="PMBUS_COMM_CML_ERROR",
                downstream_impacted=[],
                recommended_datasheet_queries=[
                    "TPS546D24A STATUS_WORD BUSY 0080h 0180h CLEAR_FAULTS",
                ],
                hardware_check_steps=[
                    "核查电源输出电压正常(PGOOD=0)，按手册 P.108 写 0180h 或发 CLEAR_FAULTS 清除 BUSY/CML 锁存",
                    "将 BMC PMBus 时钟频率降至 100kHz 并检查 SCL/SDA 波形上升沿",
                ],
            )
        if "VOUT_UV" in code_up or "VIN_UV" in anom_joined or "OUT_OF_REGULATION" in anom_joined:
            return FaultTreeHint(
                matched_rule_id="FT_TPS546D24A_UV_FAULT",
                suspected_root_device=dev,
                suspected_category="POWER_RAIL_UNDERVOLTAGE",
                downstream_impacted=BOARD_DEPENDENCY_GRAPH[dev],
                recommended_datasheet_queries=[
                    "TPS546D24A 79h STATUS_WORD PGOOD 7Ah STATUS_VOUT",
                ],
                hardware_check_steps=[
                    "抓取 12V 输入与 0.85V 输出瞬态跌落波形，确认系前端输入欠压还是后级过载跌落",
                    "读取 7Ah (STATUS_VOUT) 核实 VOUT_UV_FAULT 并排查负载异常",
                ],
            )

    # 规则 12：DP83867IR RGMII 延时失配 CRC 丢包 vs Link Down / 降速抖动
    if primary_device == "PHY_DP83867IR":
        if "RGMII" in code_up or "CRC" in code_up:
            return FaultTreeHint(
                matched_rule_id="FT_DP83867_RGMII_DELAY",
                suspected_root_device="PHY_DP83867IR",
                suspected_category="RGMII_DELAY_CRC_ERROR",
                downstream_impacted=[],
                recommended_datasheet_queries=[
                    "DP83867IR RGMIIDCTL 0x0086 RGMII_TX_DELAY_CTRL 2.00ns",
                    "ECN-2026-02 DP83867IR 0x0086 0x0077",
                ],
                hardware_check_steps=[
                    "读取扩展寄存器 0x0032 (RGMIICTL) 与 0x0086 (RGMIIDCTL)，确认按 ECN-2026-02 固化为 0x0077 (TX/RX 2.00ns)",
                    "使用示波器测量 RGMII RX_CLK 与 RXD 建立保持相位关系，验证 CRC 误码归零",
                ],
            )
        if (
            "LINK_DOWN" in anom_joined
            or "SPEED_DOWNSHIFT" in anom_joined
            or "ETH_LINK_DOWN" in code_up
        ):
            return FaultTreeHint(
                matched_rule_id="FT_DP83867_LINK_DOWN",
                suspected_root_device="PHY_DP83867IR",
                suspected_category="ETH_LINK_DOWN",
                downstream_impacted=[],
                recommended_datasheet_queries=[
                    "DP83867IR PHYSTS 0x0011 LINK_STATUS SPEED_OPT_STATUS",
                ],
                hardware_check_steps=[
                    "核查网线 A/B/C/D 四对差分线通断与网络变压器中心抽头供电，排查 C/D 线对开路引发降速",
                    "读取 BMSR (0x0001) 与 PHYSTS (0x0011) 并确认 25MHz 参考时钟与 2.5V/1.0V 电源正常",
                ],
            )

    # 规则 13：DS125DF1610 高速通道插损 / 光信号丢失
    if primary_device == "RETIMER_DS125DF1610" and (
        "CDR_LOCK_LOST" in anom_joined or "NO_SIGNAL" in anom_joined or "SERDES_" in code_up
    ):
        return FaultTreeHint(
            matched_rule_id="FT_DS125DF1610_CHANNEL_LOSS",
            suspected_root_device="RETIMER_DS125DF1610",
            suspected_category="SERDES_CDR_CHANNEL_LOSS",
            downstream_impacted=[],
            recommended_datasheet_queries=[
                "DS125DF1610 0x01 SIG_DET CDR_LOCK_LOSS_INT 0x27 HEO 0x28 VEO",
                "ECN-2026-04 DS125DF1610 CTLE DFE VEO 150mV",
            ],
            hardware_check_steps=[
                "先确认上游 LMK04828 156.25MHz 参考时钟锁定无异常，再区分 SIG_DET=0（查光模块/光纤）与 SIG_DET=1（查眼图）",
                "读取 EOM 眼图寄存器 0x27 (HEO) 与 0x28 (VEO)，按 ECN-2026-04 调优 CTLE/DFE 确保 VEO >= 150mV",
            ],
        )

    # 规则 14：TCA9548A I2C 总线死锁 NACK 风暴
    if primary_device == "MUX_TCA9548A" or "I2C_SDA_STUCK" in code_up:
        return FaultTreeHint(
            matched_rule_id="FT_TCA9548A_I2C_DEADLOCK",
            suspected_root_device="MUX_TCA9548A",
            suspected_category="I2C_BUS_STUCK_DEADLOCK",
            downstream_impacted=BOARD_DEPENDENCY_GRAPH["MUX_TCA9548A"],
            recommended_datasheet_queries=[
                "TCA9548A Control Register RESET channel isolate",
                "ECN-2026-03 TCA9548A RESET 9-Clock I2C 总线死锁",
            ],
            hardware_check_steps=[
                "通过 BMC GPIO 拉低 TCA9548A (0x70) RESET 引脚 >= 10us（手册最小 6ns）强制清空控制寄存器至 0x00 隔离支路",
                "在主 I2C0 发送 9 个 SCL 时钟加 STOP 释放总线，随后逐通道写 0x01/0x02/0x04/0x08 定位拉死 SDA 的故障器件",
            ],
        )

    # 规则 15：INA226 12V 功率超限 / 母线欠压 / 数学溢出告警
    if primary_device == "MON_INA226_12V" or "INA226_" in code_up:
        return FaultTreeHint(
            matched_rule_id="FT_INA226_POWER_SURGE",
            suspected_root_device="MON_INA226_12V",
            suspected_category="INA226_POWER_SURGE_ALERT",
            downstream_impacted=BOARD_DEPENDENCY_GRAPH["MON_INA226_12V"],
            recommended_datasheet_queries=[
                "INA226 06h Mask/Enable SOL POL BUL AFF OVF",
            ],
            hardware_check_steps=[
                "读取 INA226 06h (Mask/Enable) 区分 SOL(过流)/POL(过功率)/BUL(母线欠压)/OVF(溢出) 并同步读 01h/02h/03h 实测值",
                "核查热插拔浪涌电容与 05h Calibration 校准寄存器配置，排除下游 12V 负载短路",
            ],
        )

    # 规则 16：TMP117 热点过温 vs EEPROM_Busy 竞态误读
    if primary_device == "TEMP_TMP117_FPGA":
        if "EEPROM_BUSY" in anom_joined or "EEPROM_BUSY" in code_up:
            return FaultTreeHint(
                matched_rule_id="FT_TMP117_EEPROM_BUSY",
                suspected_root_device="TEMP_TMP117_FPGA",
                suspected_category="EEPROM_BUSY_RACE",
                downstream_impacted=[],
                recommended_datasheet_queries=[
                    "TMP117 01h Configuration EEPROM_Busy",
                ],
                hardware_check_steps=[
                    "驱动写完 TMP117 EEPROM 后必须轮询 Config (01h) Bit12 EEPROM_Busy 清零（典型 7ms 写周期）再发起读校验",
                ],
            )
        if "HIGH_TEMP_ALERT" in anom_joined or "HIGH_ALERT" in code_up:
            return FaultTreeHint(
                matched_rule_id="FT_TMP117_OVERTEMP",
                suspected_root_device="TEMP_TMP117_FPGA",
                suspected_category="THERMAL_OVER_THRESHOLD",
                downstream_impacted=BOARD_DEPENDENCY_GRAPH["TEMP_TMP117_FPGA"],
                recommended_datasheet_queries=[
                    "TMP117 01h Configuration HIGH_Alert THigh",
                ],
                hardware_check_steps=[
                    "立即拉满机箱风扇 PWM，检查 FPGA 散热片导热硅脂涂覆、紧固螺钉扭矩与进出风道是否堵塞",
                    "读取 TMP117 02h (THigh_Limit) 确认门限 85C 配置正确并核查整板实时功耗",
                ],
            )

    # 规则 17：LMX2594 射频频率合成器切频失锁
    if primary_device == "SYNTH_LMX2594" or "LMX2594" in code_up:
        return FaultTreeHint(
            matched_rule_id="FT_LMX2594_UNLOCK",
            suspected_root_device="SYNTH_LMX2594",
            suspected_category="RF_SYNTH_UNLOCK",
            downstream_impacted=[],
            recommended_datasheet_queries=[
                "LMX2594 R110 rb_LD_VTUNE R0 FCAL_EN VCO calibration",
            ],
            hardware_check_steps=[
                "读取 R110 确认 rb_LD_VTUNE (0b10=Locked, 0b00/0b11=轨限)，核查驱动切频后是否置位 R0 FCAL_EN=1",
                "测量 LMX2594 3.3V 低噪 LDO 供电与 100MHz 参考输入幅度",
            ],
        )

    # 默认兜底：证据不足，明确标记 sufficient_evidence=False 触发人工排查降级
    return FaultTreeHint(
        matched_rule_id="FT_INSUFFICIENT_EVIDENCE",
        suspected_root_device="UNKNOWN_INSUFFICIENT_EVIDENCE",
        suspected_category="INSUFFICIENT_EVIDENCE",
        downstream_impacted=[],
        recommended_datasheet_queries=[],
        hardware_check_steps=[
            "抓取故障瞬间的完整器件寄存器快照（电源 PMBus 79h + PLL 0x182 + FPGA STAT + PHY 0x0011 + Retimer 0x01）",
            "使用示波器/光功率计实测物理层眼图与电源纹波，排除外部线缆、机箱风扇或软件调度抖动",
        ],
        sufficient_evidence=False,
    )
