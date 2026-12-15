"""硬件寄存器十六进制位域精确解析器。

设计动机（核心防幻觉思想）：
大模型直接做“十六进制转二进制并按 bit[msb:lsb] 拆位域”非常容易产生幻觉。
因此将位域解析封装为确定性 Python 工具（后续暴露为 MCP Tool），让大模型专注做综合推理。
"""

from __future__ import annotations

from pydantic import BaseModel, Field, model_validator


class BitFieldSpec(BaseModel):
    """单个寄存器位域的定义（类比 C 语言中的位域结构体定义）。"""

    name: str
    msb: int = Field(ge=0, le=63)  # 最高有效位（Most Significant Bit）
    lsb: int = Field(ge=0, le=63)  # 最低有效位（Least Significant Bit）
    description: str
    value_map: dict[int, str] = Field(default_factory=dict)  # 数值到语义的映射表
    abnormal_values: set[int] = Field(default_factory=set)  # 命中该集合即视为告警异常

    @model_validator(mode="after")
    def _validate_bit_order(self) -> BitFieldSpec:
        if self.msb < self.lsb:
            raise ValueError(
                f"BitFieldSpec '{self.name}' invalid range: msb({self.msb}) < lsb({self.lsb})"
            )
        return self


class RegisterSchema(BaseModel):
    """公开芯片寄存器的结构化描述（如锁相环 PLL 状态寄存器、FPGA 配置状态寄存器）。"""

    schema_id: str
    device: str
    register_name: str
    address: str
    bit_width: int = Field(default=32)  # 寄存器位宽（常见 8 / 16 / 32 / 64 bit）
    datasheet_ref: str  # 对应公开手册出处，用于溯源引用
    fields: list[BitFieldSpec]

    @model_validator(mode="after")
    def _validate_schema_bounds(self) -> RegisterSchema:
        if self.bit_width not in (8, 16, 32, 64):
            raise ValueError(
                f"RegisterSchema '{self.schema_id}' bit_width must be 8/16/32/64, got {self.bit_width}"
            )
        for field in self.fields:
            if field.msb >= self.bit_width:
                raise ValueError(
                    f"RegisterSchema '{self.schema_id}' field '{field.name}' msb={field.msb} exceeds bit_width={self.bit_width}"
                )
        return self


class DecodedBitField(BaseModel):
    """单个位域的精确解码结果。"""

    name: str
    bit_range: str  # 如 "[0]" 或 "[10:8]"
    raw_value: int  # 位移掩码提取出的十进制值
    raw_binary: str  # 补齐前导零的二进制字符串
    meaning: str  # 查表得到的可读含义
    is_abnormal: bool  # 是否命中异常状态
    description: str


class RegisterParseResult(BaseModel):
    """返回给 Agent 或 HTTP 接口的完整寄存器解码报告。"""

    schema_id: str
    device: str
    register_name: str
    address: str
    input_hex: str
    binary_padded: str
    datasheet_ref: str
    fields: list[DecodedBitField]
    anomalies: list[str]  # 汇总出的异常位域清单，供 Agent 直接定位根因


# 基于公开芯片手册整理的寄存器位域表（100% 公开规格，不含任何专有/涉密信息）
REGISTER_SCHEMAS: dict[str, RegisterSchema] = {
    "TI_LMK04828_PLL_STATUS": RegisterSchema(
        schema_id="TI_LMK04828_PLL_STATUS",
        device="TI LMK04828 (双环路去抖时钟芯片 / 锁相环 PLL)",
        register_name="RB_PLL_LD_STAT (模拟聚合状态字节)",
        address="0x0182",
        bit_width=8,
        datasheet_ref="TI LMK04828 Datasheet (SNAS605), Status & Lock Detect Section",
        fields=[
            BitFieldSpec(
                name="PLL1_LOCKED",
                msb=0,
                lsb=0,
                description="PLL1 锁定检测位",
                value_map={0: "UNLOCKED (Loss of Lock)", 1: "LOCKED"},
                abnormal_values={0},
            ),
            BitFieldSpec(
                name="PLL2_LOCKED",
                msb=1,
                lsb=1,
                description="PLL2 VCO 锁定检测位",
                value_map={0: "UNLOCKED (VCO not locked)", 1: "LOCKED"},
                abnormal_values={0},
            ),
            BitFieldSpec(
                name="HOLDOVER_ACTIVE",
                msb=2,
                lsb=2,
                description="PLL1 保持模式（Holdover）激活标志",
                value_map={0: "NORMAL_TRACKING", 1: "HOLDOVER_ACTIVE"},
                abnormal_values={1},
            ),
            BitFieldSpec(
                name="CLKIN_SEL",
                msb=4,
                lsb=3,
                description="当前有效参考时钟输入通道",
                value_map={0: "CLKin0", 1: "CLKin1", 2: "CLKin2", 3: "NONE_VALID"},
                abnormal_values={3},
            ),
            BitFieldSpec(
                name="VCO_CAL_ERR",
                msb=5,
                lsb=5,
                description="PLL2 内部 VCO 校准失败标志",
                value_map={0: "CAL_OK", 1: "CAL_FAILED"},
                abnormal_values={1},
            ),
            BitFieldSpec(
                name="DAC_RAIL_LIMIT",
                msb=6,
                lsb=6,
                description="Holdover DAC 触达上下轨饱和标志",
                value_map={0: "IN_RANGE", 1: "RAIL_SATURATED"},
                abnormal_values={1},
            ),
        ],
    ),
    "XILINX_7SERIES_CONFIG_STAT": RegisterSchema(
        schema_id="XILINX_7SERIES_CONFIG_STAT",
        device="AMD/Xilinx 7-Series FPGA",
        register_name="STAT (配置状态寄存器)",
        address="0x07 (Config Reg)",
        bit_width=32,
        datasheet_ref="Xilinx UG470 (7 Series FPGAs Configuration User Guide), Table 5-25",
        fields=[
            BitFieldSpec(
                name="CRC_ERROR",
                msb=0,
                lsb=0,
                description="比特流加载期间的 CRC 校验状态",
                value_map={0: "NO_CRC_ERROR", 1: "CRC_ERROR_DETECTED"},
                abnormal_values={1},
            ),
            BitFieldSpec(
                name="ID_ERROR",
                msb=15,
                lsb=15,
                description="器件 IDCODE 不匹配告警",
                value_map={0: "ID_MATCH", 1: "IDCODE_MISMATCH"},
                abnormal_values={1},
            ),
            BitFieldSpec(
                name="INIT_B",
                msb=12,
                lsb=12,
                description="INIT_B 引脚电平（为 0 表示初始化异常或正在清零）",
                value_map={0: "LOW (Init Error / Not Ready)", 1: "HIGH (Ready)"},
                abnormal_values={0},
            ),
            BitFieldSpec(
                name="DONE",
                msb=14,
                lsb=14,
                description="DONE 引脚电平（为 1 表示 FPGA 加载配置完成）",
                value_map={0: "LOW (Not Configured)", 1: "HIGH (Configured)"},
                abnormal_values={0},
            ),
            BitFieldSpec(
                name="MODE_PINS",
                msb=10,
                lsb=8,
                description="采样得到的 M[2:0] 启动模式引脚配置",
                value_map={
                    0: "Master Serial (000)",
                    1: "Master SPI (001)",
                    2: "Master BPI (010)",
                    5: "JTAG (101)",
                    7: "Slave Serial (111)",
                },
            ),
            BitFieldSpec(
                name="FALLBACK",
                msb=1,
                lsb=1,
                description="MultiBoot 异常回退触发标志",
                value_map={0: "NORMAL_BOOT", 1: "FALLBACK_TRIGGERED"},
                abnormal_values={1},
            ),
            BitFieldSpec(
                name="DEC_ERROR",
                msb=16,
                lsb=16,
                description="AES 加密比特流解密错误标志",
                value_map={0: "NO_DEC_ERROR", 1: "DECRYPT_ERROR"},
                abnormal_values={1},
            ),
        ],
    ),
    "TI_TPS546D24A_STATUS_WORD": RegisterSchema(
        schema_id="TI_TPS546D24A_STATUS_WORD",
        device="TI TPS546D24A (40A PMBus 同步降压数字电源)",
        register_name="STATUS_WORD (79h 综合故障状态字)",
        address="0x79",
        bit_width=16,
        datasheet_ref="ti_tps546d24a_datasheet.pdf P.107, Table 7-72",
        fields=[
            BitFieldSpec(
                name="VOUT",
                msb=15,
                lsb=15,
                description="输出电压故障摘要位",
                value_map={0: "OK", 1: "VOUT_FAULT"},
                abnormal_values={1},
            ),
            BitFieldSpec(
                name="IOUT",
                msb=14,
                lsb=14,
                description="输出电流故障摘要位",
                value_map={0: "OK", 1: "IOUT_FAULT"},
                abnormal_values={1},
            ),
            BitFieldSpec(
                name="INPUT",
                msb=13,
                lsb=13,
                description="输入电压/电流故障摘要位",
                value_map={0: "OK", 1: "INPUT_FAULT"},
                abnormal_values={1},
            ),
            BitFieldSpec(
                name="MFR",
                msb=12,
                lsb=12,
                description="厂商自定义故障位",
                value_map={0: "OK", 1: "MFR_FAULT"},
                abnormal_values={1},
            ),
            BitFieldSpec(
                name="PGOOD",
                msb=11,
                lsb=11,
                description="实时稳压窗口状态（注意极性：1=不在稳压窗口内）",
                value_map={0: "IN_REGULATION", 1: "OUT_OF_REGULATION"},
                abnormal_values={1},
            ),
            BitFieldSpec(
                name="OTHER",
                msb=9,
                lsb=9,
                description="其他状态故障摘要位",
                value_map={0: "OK", 1: "OTHER_FAULT"},
                abnormal_values={1},
            ),
            BitFieldSpec(
                name="BUSY",
                msb=7,
                lsb=7,
                description="PMBus 器件忙故障位",
                value_map={0: "READY", 1: "BUSY_FAULT"},
                abnormal_values={1},
            ),
            BitFieldSpec(
                name="OFF",
                msb=6,
                lsb=6,
                description="输出关闭状态位",
                value_map={0: "OUTPUT_ON", 1: "OUTPUT_OFF"},
                abnormal_values={1},
            ),
            BitFieldSpec(
                name="VOUT_OV",
                msb=5,
                lsb=5,
                description="输出过压故障位",
                value_map={0: "OK", 1: "VOUT_OV_FAULT"},
                abnormal_values={1},
            ),
            BitFieldSpec(
                name="IOUT_OC",
                msb=4,
                lsb=4,
                description="输出过流故障位",
                value_map={0: "OK", 1: "IOUT_OC_FAULT"},
                abnormal_values={1},
            ),
            BitFieldSpec(
                name="VIN_UV",
                msb=3,
                lsb=3,
                description="输入欠压故障位",
                value_map={0: "OK", 1: "VIN_UV_FAULT"},
                abnormal_values={1},
            ),
            BitFieldSpec(
                name="TEMP",
                msb=2,
                lsb=2,
                description="温度故障/告警位",
                value_map={0: "OK", 1: "TEMP_FAULT"},
                abnormal_values={1},
            ),
            BitFieldSpec(
                name="CML",
                msb=1,
                lsb=1,
                description="PMBus 通讯/内存/逻辑错误位",
                value_map={0: "OK", 1: "CML_COMM_ERROR"},
                abnormal_values={1},
            ),
            BitFieldSpec(
                name="NONE_OF_ABOVE",
                msb=0,
                lsb=0,
                description="低字节以外存在其他故障位",
                value_map={0: "OK", 1: "OTHER_BIT_SET"},
                abnormal_values={1},
            ),
        ],
    ),
    "TI_DP83867IR_PHYSTS": RegisterSchema(
        schema_id="TI_DP83867IR_PHYSTS",
        device="TI DP83867IR (工业级千兆以太网 PHY)",
        register_name="PHYSTS (PHY 综合状态寄存器)",
        address="0x0011",
        bit_width=16,
        datasheet_ref="ti_dp83867ir_datasheet.pdf P.64-65, Table 8-16",
        fields=[
            BitFieldSpec(
                name="SPEED_SELECTION",
                msb=15,
                lsb=14,
                description="当前协商速率",
                value_map={0: "10Mbps", 1: "100Mbps", 2: "1000Mbps", 3: "RESERVED"},
            ),
            BitFieldSpec(
                name="DUPLEX_MODE",
                msb=13,
                lsb=13,
                description="双工模式",
                value_map={0: "HALF_DUPLEX", 1: "FULL_DUPLEX"},
            ),
            BitFieldSpec(
                name="SPEED_DUPLEX_RESOLVED",
                msb=11,
                lsb=11,
                description="自协商解析完成标志",
                value_map={0: "UNRESOLVED", 1: "RESOLVED"},
                abnormal_values={0},
            ),
            BitFieldSpec(
                name="LINK_STATUS",
                msb=10,
                lsb=10,
                description="物理链路建立状态",
                value_map={0: "LINK_DOWN", 1: "LINK_UP"},
                abnormal_values={0},
            ),
            BitFieldSpec(
                name="SPEED_OPT_STATUS",
                msb=7,
                lsb=7,
                description="速率降级优化（屏蔽千兆）状态",
                value_map={0: "NORMAL", 1: "SPEED_DOWNSHIFT_ACTIVE"},
                abnormal_values={1},
            ),
            BitFieldSpec(
                name="SLEEP_MODE",
                msb=6,
                lsb=6,
                description="休眠模式标志",
                value_map={0: "ACTIVE", 1: "SLEEP"},
            ),
            BitFieldSpec(
                name="POLARITY_STATUS",
                msb=1,
                lsb=1,
                description="10BASE-Te 极性检测",
                value_map={0: "INVERTED", 1: "CORRECT"},
            ),
            BitFieldSpec(
                name="JABBER_DETECT",
                msb=0,
                lsb=0,
                description="Jabber 超长帧故障",
                value_map={0: "NO_JABBER", 1: "JABBER_DETECTED"},
                abnormal_values={1},
            ),
        ],
    ),
    "TI_DS125DF1610_CH_STATUS": RegisterSchema(
        schema_id="TI_DS125DF1610_CH_STATUS",
        device="TI DS125DF1610 (16 通道 12.5Gbps SerDes Retimer)",
        register_name="CH_STATUS_01 (通道信号检测与 CDR 失锁中断寄存器)",
        address="0x01",
        bit_width=8,
        datasheet_ref="ti_ds125df1610_datasheet.pdf P.32, Table 14",
        fields=[
            BitFieldSpec(
                name="SIG_DET",
                msb=7,
                lsb=7,
                description="高速输入端信号存在检测",
                value_map={0: "NO_SIGNAL", 1: "SIGNAL_PRESENT"},
                abnormal_values={0},
            ),
            BitFieldSpec(
                name="POL_INV_DET",
                msb=6,
                lsb=6,
                description="PRBS 极性反转检测",
                value_map={0: "NORMAL_POL", 1: "POLARITY_INVERTED"},
                abnormal_values={1},
            ),
            BitFieldSpec(
                name="CDR_LOCK_LOSS_INT",
                msb=5,
                lsb=5,
                description="CDR 锁定丢失中断（读清）",
                value_map={0: "LOCK_STABLE", 1: "CDR_LOCK_LOST"},
                abnormal_values={1},
            ),
            BitFieldSpec(
                name="SIG_DET_LOSS_INT",
                msb=0,
                lsb=0,
                description="输入信号丢失中断",
                value_map={0: "NO_LOS", 1: "SIGNAL_LOST"},
                abnormal_values={1},
            ),
        ],
    ),
    "TI_INA226_MASK_ENABLE": RegisterSchema(
        schema_id="TI_INA226_MASK_ENABLE",
        device="TI INA226 (16-bit I2C 电流/电压/功率监控芯片)",
        register_name="Mask/Enable (06h 告警使能与标志寄存器)",
        address="0x06",
        bit_width=16,
        datasheet_ref="ti_ina226_datasheet.pdf P.27",
        fields=[
            BitFieldSpec(
                name="SOL",
                msb=15,
                lsb=15,
                description="分流电压过压(过流)告警使能/源",
                value_map={0: "OFF", 1: "SHUNT_OVER_LIMIT"},
                abnormal_values={1},
            ),
            BitFieldSpec(
                name="SUL",
                msb=14,
                lsb=14,
                description="分流电压欠压告警",
                value_map={0: "OFF", 1: "SHUNT_UNDER_LIMIT"},
            ),
            BitFieldSpec(
                name="BOL",
                msb=13,
                lsb=13,
                description="母线电压过压告警",
                value_map={0: "OFF", 1: "BUS_OVER_VOLTAGE"},
                abnormal_values={1},
            ),
            BitFieldSpec(
                name="BUL",
                msb=12,
                lsb=12,
                description="母线电压欠压告警",
                value_map={0: "OFF", 1: "BUS_UNDER_VOLTAGE"},
                abnormal_values={1},
            ),
            BitFieldSpec(
                name="POL",
                msb=11,
                lsb=11,
                description="功率超限告警",
                value_map={0: "OFF", 1: "POWER_OVER_LIMIT"},
                abnormal_values={1},
            ),
            BitFieldSpec(
                name="AFF",
                msb=4,
                lsb=4,
                description="Alert Function Flag 告警触发标志",
                value_map={0: "NO_ALERT", 1: "ALERT_TRIGGERED"},
                abnormal_values={1},
            ),
            BitFieldSpec(
                name="CVRF",
                msb=3,
                lsb=3,
                description="Conversion Ready 转换就绪标志",
                value_map={0: "BUSY", 1: "READY"},
            ),
            BitFieldSpec(
                name="OVF",
                msb=2,
                lsb=2,
                description="Math Overflow 电流/功率算术溢出标志",
                value_map={0: "OK", 1: "MATH_OVERFLOW"},
                abnormal_values={1},
            ),
            BitFieldSpec(
                name="LEN",
                msb=0,
                lsb=0,
                description="Alert Latch Enable 告警锁存模式",
                value_map={0: "TRANSPARENT", 1: "LATCHED"},
            ),
        ],
    ),
    "TI_TMP117_CONFIG": RegisterSchema(
        schema_id="TI_TMP117_CONFIG",
        device="TI TMP117 (±0.1°C 高精度 I2C 温度传感器)",
        register_name="Configuration (01h 配置与告警状态寄存器)",
        address="0x01",
        bit_width=16,
        datasheet_ref="ti_tmp117_datasheet.pdf P.27-28, Figure 7-14",
        fields=[
            BitFieldSpec(
                name="HIGH_Alert",
                msb=15,
                lsb=15,
                description="超过 THigh 高温门限告警标志",
                value_map={0: "NORMAL", 1: "HIGH_TEMP_ALERT"},
                abnormal_values={1},
            ),
            BitFieldSpec(
                name="LOW_Alert",
                msb=14,
                lsb=14,
                description="低于 TLow 低温门限告警标志",
                value_map={0: "NORMAL", 1: "LOW_TEMP_ALERT"},
                abnormal_values={1},
            ),
            BitFieldSpec(
                name="Data_Ready",
                msb=13,
                lsb=13,
                description="温度转换数据就绪标志",
                value_map={0: "NOT_READY", 1: "DATA_READY"},
            ),
            BitFieldSpec(
                name="EEPROM_Busy",
                msb=12,
                lsb=12,
                description="内部 EEPROM 写周期忙标志（约 7ms）",
                value_map={0: "IDLE", 1: "EEPROM_BUSY"},
                abnormal_values={1},
            ),
            BitFieldSpec(
                name="MOD",
                msb=11,
                lsb=10,
                description="转换工作模式",
                value_map={0: "CC_CONTINUOUS", 1: "SHUTDOWN", 2: "CC_CONTINUOUS", 3: "ONE_SHOT"},
            ),
            BitFieldSpec(
                name="Soft_Reset",
                msb=1,
                lsb=1,
                description="软件复位位（写 1 触发 2ms 复位）",
                value_map={0: "NORMAL", 1: "RESETTING"},
            ),
        ],
    ),
}


def list_register_schemas(
    *, extra_schemas: dict[str, RegisterSchema] | None = None
) -> list[dict[str, str | int]]:
    """列出全部可用寄存器解析模板（优先合并当前项目上传的自定义 SVD/YAML 字典）。"""
    merged: dict[str, RegisterSchema] = {**REGISTER_SCHEMAS, **(extra_schemas or {})}
    return [
        {
            "schema_id": s.schema_id,
            "device": s.device,
            "register_name": s.register_name,
            "address": s.address,
            "bit_width": s.bit_width,
        }
        for s in merged.values()
    ]


def parse_register_hex(
    schema_id: str,
    hex_value: str,
    *,
    extra_schemas: dict[str, RegisterSchema] | None = None,
) -> RegisterParseResult:
    """按位宽与位域掩码精确解析十六进制寄存器值（支持项目自传 SVD/YAML 字典与内置公开芯片字典）。"""
    merged: dict[str, RegisterSchema] = {**REGISTER_SCHEMAS, **(extra_schemas or {})}
    if schema_id not in merged:
        known = ", ".join(sorted(merged))
        raise ValueError(f"Unknown schema_id '{schema_id}'. Available: {known}")

    schema = merged[schema_id]
    # 兼容 "0x5C"、"5c"、"0x0000_0103" 等常见十六进制写法
    cleaned = hex_value.strip().lower().replace("_", "")
    try:
        int_val = int(cleaned, 16)
    except ValueError as exc:
        raise ValueError(f"Invalid hexadecimal value: '{hex_value}'") from exc

    # 越界检查：防止传入超过寄存器位宽（如 8-bit 寄存器传入 0x1FF）的非法数值
    max_val = (1 << schema.bit_width) - 1
    if int_val < 0 or int_val > max_val:
        raise ValueError(
            f"Value {hex_value} exceeds {schema.bit_width}-bit range [0x0, {hex(max_val)}]."
        )

    decoded_fields: list[DecodedBitField] = []
    anomalies: list[str] = []

    for spec in schema.fields:
        # 核心位运算提取：计算位宽 -> 生成全 1 掩码 -> 右移并按位与
        width = spec.msb - spec.lsb + 1
        mask = (1 << width) - 1
        raw_val = (int_val >> spec.lsb) & mask
        bit_range = f"[{spec.msb}]" if spec.msb == spec.lsb else f"[{spec.msb}:{spec.lsb}]"
        meaning = spec.value_map.get(raw_val, f"RAW_{raw_val}")
        is_abnormal = raw_val in spec.abnormal_values

        decoded_fields.append(
            DecodedBitField(
                name=spec.name,
                bit_range=bit_range,
                raw_value=raw_val,
                raw_binary=format(raw_val, f"0{width}b"),
                meaning=meaning,
                is_abnormal=is_abnormal,
                description=spec.description,
            )
        )
        if is_abnormal:
            anomalies.append(f"{spec.name}{bit_range}={raw_val} ({meaning})")

    hex_digits = schema.bit_width // 4
    return RegisterParseResult(
        schema_id=schema.schema_id,
        device=schema.device,
        register_name=schema.register_name,
        address=schema.address,
        input_hex=f"0x{int_val:0{hex_digits}X}",
        binary_padded=format(int_val, f"0{schema.bit_width}b"),
        datasheet_ref=schema.datasheet_ref,
        fields=decoded_fields,
        anomalies=anomalies,
    )
