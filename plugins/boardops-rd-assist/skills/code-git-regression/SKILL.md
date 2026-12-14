---
name: code-git-regression
description: 根据日志关键字、告警宏或函数名定位 C 源码行号并追溯引入缺陷的 Git 回归提交。
---

# C 源码定位与 Git 回归归因技能

1. 先调用 `locate_c_code_by_log_or_symbol` 锁定报错日志、告警宏或寄存器常量所在的具体 `文件:行号` 与所属 C 函数；
2. 再调用 `trace_git_regression` 追溯该文件或符号最近的 Git 提交记录与精简 Diff，识别引入回归的具体 Commit；
3. 若涉及芯片寄存器或硬件时序约束，联合调用 `search_hardware_datasheet` 核对手册页码，输出「故障现象 → 代码行号 → 回归 Commit → 修复建议」四段闭环结论。
