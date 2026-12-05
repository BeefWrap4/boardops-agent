# 模块版本发布说明与历史问题单复盘库（Release Notes & Known Issues）

> 文档密级：部门研发受控（L2） | 适用部门：`rf_hw`, `baseband`, `oncall`, `admin`（脱敏示例库）

## 版本演进与已知缺陷清单

### Version `V2.3.1`（历史维护版本）
- **适用模块**：`BBU-01`、`HUB-01`、`HUB-02`、`RRU-01` ~ `RRU-03`
- **已知缺陷 `ISS-2025-0814`（RRU 侧日志上报缓冲区内存缓慢泄漏）**：
  - **触发条件**：`RRU` 模块持续运行超过 14 天且高频开启周期性射频指标采样打印时，`os.log` 中 `rf_telemetry_daemon` 进程 RSS 内存呈单调线性增长（每小时增长约 `1.5 MB ~ 3.0 MB`），最终触发看门狗复位或 OOM。
  - **日志指纹**：`os.log` 出现 `rf_telemetry_daemon rss_mb` 持续爬升；`run.log` 伴随 `ERR_POOL_ALLOC_SLOW (0x2014)`；`blackbox.log` 偶现 `WATCHDOG_TIMEOUT in task_rf_mon`。
  - **修复方案**：已于 **`V2.4.1`** 修复（释放采样上报临时缓冲区并增加环形队列上限），建议通过主备区换包流程将 `RRU` 备区升级至 `V2.4.1`。

### Version `V2.4.0`（过渡测试版本 - 存在已知回退风险）
- **已知缺陷 `ISS-2026-0109`（HUB 汇聚光口重同步引起下联 RRU 时钟瞬断）**：
  - **触发条件**：`HUB` 模块在 `V2.4.0` 中修改了 CPRI 链路弹性缓冲深度，当光口收发功率偏低（`< -12.5 dBm`）时触发反复链路重同步，引发下联 `RRU` 出现级联 `PLL_UNLOCKED` 与 `ALM_CPRI_LOS` 告警，同时 `LMK04828` 状态寄存器 `0x182` 读出 `0x05`（`PLL1_LD=0, PLL2_LD=0, SPI_LOCKED` 伴随状态异常）。
  - **日志指纹**：`alarm.log` 先出现 `HUB-01 ALM_OPT_RX_LOW` 与 `ALM_CPRI_RESYNC`，随后 200ms 内下联 `RRU-01` 上报 `ALM_CLK_HOLD_OVER`、`ALM_PLL_UNLOCK`；`run.log` 出现 `cpri_fsm: retrain timeout (rc=-110)`。
  - **排查建议**：切勿直接盲目更换 RRU 时钟芯片，应先通过 OAM 查询 `DSP OPTLINK` 核对 `HUB` 对应光口收光功率，并将 `HUB` 升级至 **`V2.4.1`**（恢复自适应弹性缓冲并修正重同步门限）。

### Version `V2.4.1`（当前推荐稳定基线版本）
- **核心修复**：
  1. 修复 `ISS-2025-0814`：`rf_telemetry_daemon` 内存泄漏问题，连续烤机 720 小时 RSS 稳定在 `48 MB ± 2 MB`。
  2. 修复 `ISS-2026-0109`：优化 `HUB` 光口弱光重同步抗抖动算法，弱光门限稳定支持至 `-14.0 dBm`。
  3. 增强 `BBU/HUB/RRU` 主备区（Active/Standby Bank）切区重启自检钩子，启动 60 秒内检测看门狗与核心进程状态，失败自动回退原 Active 区。

### Version `V2.4.2-rc1-faulty`（内部测试坏包 - 专用于自动回滚回归验证）
- **说明**：模拟研发测试分支引入的看门狗喂狗线程死锁缺陷，切区启动后 15 秒内触发 `blackbox` `BOOT_SELF_CHECK_FAIL (WATCHDOG_STALL)`，用于自动化验证主备区升级失败后的**自动回滚至原 Active 主区**能力。
