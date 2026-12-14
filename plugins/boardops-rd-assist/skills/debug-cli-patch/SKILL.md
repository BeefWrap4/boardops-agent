---
name: debug-cli-patch
description: 按既有 REGISTER_DEBUG_CMD 规范生成测试分支调试回显命令 Unified Diff 补丁，并经 HITL 审批后写入隔离工作区。
---

# 测试分支调试回显命令 Patch 生成技能

1. 可先调用 `search_codebase_symbols` 了解现有 `cli/debug_cmd_registry.c` 中已注册的调试命令与命名规范；
2. 调用 `generate_debug_cli_patch` 生成标准 Unified Diff 补丁（受 PreToolUse HITL 审批卡保护，绝不直接改写主干源码）；
3. 审批通过后告知用户补丁文件在隔离工作区中的保存路径以及在测试分支执行 `git apply` 的命令。
