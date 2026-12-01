---
name: datasheet-qa
description: 面向硬件单板 7 大子系统的多源异构知识库检索问答 SOP（TI PDF 芯片手册、ECN 勘误、值班 SOP、BOM/拓扑、历史复盘），支持精确寄存器检索与防幻觉溯源。
triggers:
  - 寄存器
  - 位域
  - 手册
  - ECN
  - SOP
  - BOM
  - 时序
  - datasheet
  - /rag
---

# Hardware Datasheet & Enterprise Knowledge Q&A SOP

## 何时启用
当工程师询问芯片寄存器定义、电气门限、上电时序、硬件勘误（ECN）、单板 BOM/总线拓扑、值班排障 SOP 或历史复盘工单时加载本技能。

## 标准执行步骤
1. **实体识别与词法对齐**：提取问题中的芯片型号（如 `LMK04828`、`UCD90120A`、`TPS546D24A`、`DP83867IR`、`DS125DF1610`、`TCA9548A`、`INA226`、`TMP117`、`LMX2594`）及十六进制寄存器地址（统一 `0x` 格式）。
2. **带 ACL 前置过滤的原生混合检索**：调用 `search_hardware_datasheet`（底层走 Qdrant Native Dense + Sparse IDF + Chunk 级 ACL 前置过滤），优先使用完整父页上下文核对表格表头与位域偏移。
3. **严格溯源回答**：
   - 先给清晰结论与精确位域/数值表；
   - 每条关键结论后附真实命中的 `[source_file P.page]`；
   - 若命中为空或问题超出手册范围，明确拒答并建议补充文档或核对权限密级。
