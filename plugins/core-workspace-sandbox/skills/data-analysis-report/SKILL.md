---
name: data-analysis-report
description: 在受限 Python AST 沙箱中执行统计计算、数据清洗并将结构化报告安全写入隔离工作区
triggers:
  - python
  - 计算
  - 统计
  - 均值
  - 方差
  - 写文件
  - 工作区
---

# 通用沙箱计算与报告生成 SOP

1. 如需参考已有工作区文件，先调 `core-workspace-sandbox__list_workspace_files` 与 `read_workspace_file`；
2. 构造纯 Python 统计脚本（仅允许 `math/statistics/json/re/datetime/collections`），将最终摘要赋值给 `result` 并调用 `core-workspace-sandbox__run_python_calc`；
3. 如用户要求落盘报告，再调用 `core-workspace-sandbox__write_workspace_file`（会自动在对话流内触发审批卡供用户确认）。
