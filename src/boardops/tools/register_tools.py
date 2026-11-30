"""硬件寄存器十六进制位域精确解析器。

设计动机（核心防幻觉思想）：
大模型直接做“十六进制转二进制并按 bit[msb:lsb] 拆位域”非常容易产生幻觉。
因此将位域解析封装为确定性 Python 工具（后续暴露为 MCP Tool），让大模型专注做综合推理。
"""

from __future__ import annotations

from pydantic import BaseModel, Field


class BitFieldSpec(BaseModel):
    """单个寄存器位域的定义（类比 C 语言中的位域结构体定义）。"""

    name: str
    msb: int = Field(ge=0, le=63)  # 最高有效位（Most Significant Bit）
    lsb: int = Field(ge=0, le=63)  # 最低有效位（Least Significant Bit）
    description: str
    value_map: dict[int, str] = Field(default_factory=dict)  # 数值到语义的映射表
    abnormal_values: set[int] = Field(default_factory=set)   # 命中该集合即视为告警异常


class RegisterSchema(BaseModel):
    """公开芯片寄存器的结构化描述（如锁相环 PLL 状态寄存器、FPGA 配置状态寄存器）。"""

    schema_id: str
    device: str
    register_name: str
    address: str
    bit_width: int = Field(default=32)  # 寄存器位宽（常见 8 / 16 / 32 bit）
    datasheet_ref: str                  # 对应公开手册出处，用于溯源引用
    fields: list[BitFieldSpec]


class DecodedBitField(BaseModel):
    """单个位域的精确解码结果。"""

    name: str
    bit_range: str      # 如 "[0]" 或 "[10:8]"
    raw_value: int      # 位移掩码提取出的十进制值
    raw_binary: str     # 补齐前导零的二进制字符串
    meaning: str        # 查表得到的可读含义
    is_abnormal: bool   # 是否命中异常状态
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
}


def list_register_schemas() -> list[dict[str, str | int]]:
    """列出系统内置的所有寄存器解析模板，方便接口与 Agent 发现可用 Schema。"""
    return [
        {
            "schema_id": s.schema_id,
            "device": s.device,
            "register_name": s.register_name,
            "address": s.address,
            "bit_width": s.bit_width,
        }
        for s in REGISTER_SCHEMAS.values()
    ]


def parse_register_hex(schema_id: str, hex_value: str) -> RegisterParseResult:
    """按位宽与位域掩码精确解析十六进制寄存器值（等价于 C 语言中的 (val >> lsb) & mask）。"""
    if schema_id not in REGISTER_SCHEMAS:
        known = ", ".join(sorted(REGISTER_SCHEMAS))
        raise ValueError(f"Unknown schema_id '{schema_id}'. Available: {known}")

    schema = REGISTER_SCHEMAS[schema_id]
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
