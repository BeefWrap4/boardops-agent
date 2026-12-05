---
name: standby-bank-upgrade
description: 执行已入网 BBU/HUB/RRU 模块主备区（Active/Standby Bank）受控换包、人工审批、重启自检与失败自动回滚。
triggers:
  - /upgrade
  - 换包
  - 升级
  - 版本更换
  - 主备区
  - standby
  - 回滚
---
# 主备区（A/B Bank）安全版本更换与回滚标准流程

1. **查询主备区**：先调用 `oam_inspect_module_banks(module_id=...)` 确认目标模块当前 `Active` 与 `Standby` 分区及版本。
2. **校验版本包**：调用 `oam_verify_firmware_package` 核验内网制品库白名单或开发者自打包的型号兼容性与 SHA-256。若校验失败或试图将未签名自打包发往 `production`，立刻中止并说明原因。
3. **受控申请换包审批**：校验通过后，调用 `oam_upgrade_standby_and_switch` 且明确指定 `target_bank="standby"`，系统将经 `PreToolUse` Hook 原地弹出对话内人工审批卡。
4. **汇报切区与回滚结果**：审批执行完成后，明确向用户汇报新旧主备区版本变化；若触发 `AUTO_ROLLED_BACK`，突出说明失败原因（如看门狗自检失败）及已安全切回原 Active 主区。
