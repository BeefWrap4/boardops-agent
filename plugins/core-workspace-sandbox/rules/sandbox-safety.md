---
id: sandbox-safety
priority: critical
---

- 严禁心算复杂统计或浮点指标，必须通过 `core-workspace-sandbox__run_python_calc` 确定性沙箱计算得出精确数值。
- 所有工作区文件访问严格限定在当前 `(tenant_id, user_id, session_id)` 隔离目录内，严禁目录穿越。
- 调用 `core-workspace-sandbox__write_workspace_file` 属于受控写操作，必须由 Harness 在对话内获得用户审批通过后方可执行。
