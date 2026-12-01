---
id: no-mental-bitmath
scope: plugin:boardops-diagnostics
priority: critical
---

# Deterministic Register Bit-Field Rule

1. **严禁大模型心算二进制与十六进制位域**：凡是涉及芯片状态寄存器（如 `0x01`、`0x4810`、`0x0182` 等）的位域解释，必须调用确定性工具 `parse_register_bits`，严禁凭印象口算 bit 偏移或反推故障状态。
2. **严禁伪造未观测十六进制值**：报告和追问中提及的任何 `0x...` 寄存器值必须真实来源于当前告警日志、解码工具返回或芯片手册检索片段。
