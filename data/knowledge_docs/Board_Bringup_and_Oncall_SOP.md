# 单板 Bring-up 与值班运维标准排障手册 (SOP-HW-2026)

## 1. 上电时序与电源轨排查 (UCD90120A & TPS546D24A)

### 1.1 上电顺序核查红线
单板上电由 **UCD90120A (U8, PMBus 0x34, TCA9548A CH0)** 统一编排 7 路核心电源轨：
`12V_MAIN_IN (0ms)` → `3V3_AUX_BMC (2ms)` → `0V85_FPGA_CORE (10ms, TPS546D24A U10)` → `1V0_SERDES_AVCC (20ms, U11)` → `1V8_FPGA_IO (30ms)` → `3V3_CLK_PLL (40ms)` → `2V5_ETH_PHY (45ms)`。
若 `PMBALERT#` 拉低且单板卡死在启动早期，**禁止盲目重启**，优先通过 BMC 读取 UCD90120A 黑匣子故障记录与 TPS546D24A `STATUS_WORD (79h)`。

### 1.2 TPS546D24A PMBus 故障定位步骤
1. 读取 `79h (STATUS_WORD)`：Bit 15=`VOUT`、Bit 14=`IOUT`、Bit 13=`INPUT`、Bit 11=`PGOOD`（`1` 表示输出电压**不在**正常稳压窗口内，注意极性与常规 PG 相反！）。
2. 若 Bit 15 置位，继续读取 `7Ah (STATUS_VOUT)` 区分过压 (`VOUT_OV_FAULT`) 与欠压 (`VOUT_UV_FAULT`)；若 Bit 14 置位，读取 `7Bh (STATUS_IOUT)` 核查是否触发 `42 A` 过流锁存。
3. 排查完物理短路或热异常后，通过 `CLEAR_FAULTS` 或对对应故障位写 `1b` 清除锁存状态。

## 2. 时钟失锁与 SerDes 链路联合排障 (LMK04828 / LMX2594 / DS125DF1610)

### 2.1 根因隔离原则（先电源、再参考时钟、后高速通道）
高速 SerDes Retimer（**DS125DF1610, U16, I2C 0x18 on CH1**）上报 `CDR_LOCK_LOSS_INT (Reg 0x01 Bit 5)` 时，必须按以下顺序排除上游根因：
1. 先确认 `1V0_SERDES_AVCC` 与 `3V3_CLK_PLL` 电源无欠压跌落；
2. 读取主时钟芯片 **LMK04828 (U5)** 的 `0x182`（PLL1 锁定）、`0x183`（PLL2 锁定）及 `0x184`（`RB_CLKin0_LOS` / `RB_CLKin1_LOS`）。若上游时钟本身已失锁进入 Holdover（PLL1 电荷泵高阻 TRI-STATE），则 Retimer 失锁为典型**次生级联告警**，根因在时钟子系统；
3. 若时钟锁定正常且 `SIG_DET (Reg 0x01 Bit 7) = 1`，读取通道眼图寄存器 `0x27 (HEO)` 与 `0x28 (VEO)`：当 `VEO < 150 mV` 或 `HEO < 0.40 UI` 时，判定为背板/光模块通道插损过大，按 ECN-2026-04 调整 CTLE/DFE 均衡。

## 3. I2C 总线死锁与传感器异常排障 (TCA9548A / INA226 / TMP117)

### 3.1 I2C NACK 风暴处置流程
当 BMC 日志在 100 ms 内爆发大量不同从机地址（`0x24`, `0x34`, `0x40`, `0x48`, `0x18`）的 `I2C_NACK` 或 `SDA_STUCK_LOW` 告警时：
1. **切勿误判所有传感器同时损坏**，根因通常是某个下挂支路器件拉死 SDA，透过开启状态的 **TCA9548A (U12, 0x70)** 拖垮了整条主总线；
2. 第一步：通过 BMC GPIO 对 TCA9548A `RESET` 引脚发送低电平复位脉冲（>= 10 µs，手册下限 6 ns），强行将控制寄存器复位为 `0x00` 断开全部 8 条通道；
3. 第二步：对主总线发送 9 个 SCL 恢复时钟（9-Clock Bus Clear）加 STOP 信号；
4. 第三步：逐一写入控制寄存器 `0x01, 0x02, 0x04, 0x08, 0x10` 单独打开 CH0–CH4 探测，一旦打开某通道后总线再次锁死，即可 100% 锁定故障通道与具体芯片（如 CH2 上的 `TMP117 U20`）。

### 3.2 INA226 过流与 TMP117 过温核查
- **INA226 (U18=0x40 / U19=0x41 on CH3)**：读取 `06h (Mask/Enable)` 确认 `Bit 4 AFF` 是否置位，并检查 `Bit 15 SOL`（分流过压/过流）、`Bit 11 POL`（功率超限）及 `Bit 2 OVF`（数学溢出）；
- **TMP117 (U20=0x48 / U21=0x49 on CH2)**：读取 `01h (Configuration, 默认 0220h)`，确认 `Bit 15 HIGH_Alert`（超 85°C）或 `Bit 14 LOW_Alert`，并核查 `Bit 12 EEPROM_Busy` 防止在 EEPROM 写周期内误读。

## 4. 千兆以太网 PHY 丢包与断链排障 (DP83867IR)

### 4.1 寄存器快速体检清单
1. 读取 `0x0011 (PHYSTS)`：检查 `Bit 10 LINK_STATUS`（1=Link Up）、`Bit 15:14 SPEED_SELECTION`（10=1000Mbps, 01=100Mbps, 00=10Mbps）、`Bit 13 DUPLEX_MODE`（1=Full Duplex）、`Bit 11 SPEED_DUPLEX_RESOLVED`；
2. 若 Link Up 但出现持续 RX/TX CRC 误码风暴，立即读取扩展寄存器 `0x0032 (RGMIICTL)` 与 `0x0086 (RGMIIDCTL)`，确认已按 ECN-2026-02 配置为 `0x0077`（TX/RX 均 2.00 ns 内部延时）；
3. 若 Link Down 且 `Bit 7 SPEED_OPT_STATUS = 1`，检查网线 C/D 线对是否存在开路降速（1000BASE-T 自动降级至 100BASE-TX）。
