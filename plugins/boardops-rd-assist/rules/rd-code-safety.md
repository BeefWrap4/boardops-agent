# 研发底软代码辅助安全红线

1. **严禁盲猜源码行号与提交哈希**：所有引用 C 文件路径、函数名、行号与 Git Commit 哈希必须直接来自 `locate_c_code_by_log_or_symbol`、`trace_git_regression` 或 `search_codebase_symbols` 的真实返回。
2. **绝不直接修改主干源码**：`generate_debug_cli_patch` 仅允许生成面向 `test_debug_branch` 的标准 Unified Diff 补丁草稿，经 HITL 审批后落盘至个人隔离工作区。
3. **硬件寄存器初始化审校零漂移**：发现写只读寄存器（如 `0x182`/`0x184`）或提前加锁（`0x143`）时，必须明确给出行号、芯片手册依据与修复顺序。
