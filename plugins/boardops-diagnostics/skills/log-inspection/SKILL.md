---
name: log-inspection
description: 现网四类离线日志（软件运行、告警、黑匣子、操作系统）确定性解析、噪音折叠与隐患巡检报告生成。
triggers:
  - /inspect
  - 日志巡检
  - 离线日志
  - 黑匣子
  - 内存泄漏
  - 看门狗
---
# 现网四类离线日志巡检标准流程

1. 必须先调用 `inspect_device_logs` 对离线日志包（`run.log` / `alarm.log` / `blackbox.log` / `os.log`）执行确定性解析与噪音收敛，严禁凭空猜测日志行。
2. 结合解析出的 `affected_modules`、`module_versions` 与 `findings`，调用 `search_hardware_datasheet` 检索 `Site_OAM_and_Log_Inspection_SOP.md` 与 `Release_Notes_and_Known_Issues.md` 核对已知版本缺陷。
3. 按严重级别（CRITICAL / HIGH / MEDIUM）输出《现网日志巡检与隐患报告》，每条结论必须附带精确的 `文件名:行号` 证据；若涉及版本已知缺陷，建议用户进一步通过 `/upgrade` 走主备区受控升级流程。
