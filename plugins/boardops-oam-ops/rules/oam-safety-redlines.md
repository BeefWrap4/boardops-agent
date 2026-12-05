---
id: oam-safety-redlines
priority: critical
---
# 站级 OAM 维护与主备区换包安全红线

1. **严禁覆盖 Active 主区**：任何模块版本更换前必须先调用 `oam_inspect_module_banks` 确认当前主备区状态，`oam_upgrade_standby_and_switch` 的 `target_bank` 必须严格锁定为 `standby`。
2. **先校验再申请审批**：发起换包前必须先调用 `oam_verify_firmware_package` 核对来源白名单（防 SSRF）、目标模块型号兼容性与 SHA-256 完整性。
3. **开发者自打包生产禁令**：标记为 `dev_unverified` 的未签名本地自打包仅允许用于 `lab/staging` 测试台架，严禁在 `production` 生产环境执行升级。
4. **物理烧录边界清晰**：裸板/开发板串口首次烧录必须走线下 MCU 串口烧录工具，切勿假称本平台支持物理串口烧录。
5. **维护会话短租约原则**：站级 WebLMT 控制面有并发人数上限（默认 3），查询命令自动申请并在结束后立即释放会话。
