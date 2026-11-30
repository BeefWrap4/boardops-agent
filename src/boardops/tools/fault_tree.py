"""单板硬件拓扑依赖与确定性故障树规则库。

作用：
把嵌入式/底软工程师头脑里的“上电依赖链（电源 -> 时钟 PLL -> FPGA -> 高速 SerDes）”和
常见异常位域的排查方向结构化，给 Agent 提供确定性的先验知识与推荐的手册检索关键词。
"""

from __future__ import annotations

from pydantic import BaseModel, Field

# 单板硬件启动依赖拓扑（上游器件故障必然级联引发下游告警）
BOARD_DEPENDENCY_GRAPH: dict[str, list[str]] = {
    "PMIC_U1": ["PLL_LMK04828", "FPGA_XC7K", "SERDES_CH0"],
    "PLL_LMK04828": ["FPGA_XC7K", "SERDES_CH0"],
    "FPGA_XC7K": ["SERDES_CH0"],
    "SERDES_CH0": [],
}

# 标准故障分类枚举（供 Agent 结构化输出与自动化评测对齐）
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
    decoded_anomalies: list[str],
    *,
    mode_pin_meaning: str = "",
) -> FaultTreeHint:
    """根据首因器件、告警码及精确解码出的异常位域，匹配确定性单板故障树规则。"""
    downstream = BOARD_DEPENDENCY_GRAPH.get(primary_device, [])
    anom_joined = " ".join(decoded_anomalies).upper()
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

    # 默认兜底：证据不足，明确标记 sufficient_evidence=False 触发人工排查降级
    return FaultTreeHint(
        matched_rule_id="FT_INSUFFICIENT_EVIDENCE",
        suspected_root_device="UNKNOWN_INSUFFICIENT_EVIDENCE",
        suspected_category="INSUFFICIENT_EVIDENCE",
        downstream_impacted=[],
        recommended_datasheet_queries=[],
        hardware_check_steps=[
            "抓取故障瞬间的完整器件寄存器快照（PLL 状态寄存器 + FPGA STAT + SerDes PCS/PMA 状态）",
            "使用示波器/光功率计实测物理层眼图与光模块收发功率，排除外部线缆或光模块偶发接触不良",
        ],
        sufficient_evidence=False,
    )
