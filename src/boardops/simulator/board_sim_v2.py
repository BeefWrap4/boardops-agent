"""v2.0 扩展单板故障诊断 Hold-out 场景库（20 组企业级多子系统高真实度故障场景）。

严格与微调合成训练集物理隔离（Hold-out Set B），与既有 10 组场景（Set A）合并共 30 组评测场景，
全面覆盖 7 大载板硬件子系统：
- 电源时序 (SEQ_UCD90120A)
- PMBus 数字电源 (VR_TPS546D24A_CORE / VR_TPS546D24A_SERDES)
- 射频频率合成器 (SYNTH_LMX2594)
- 千兆以太网 PHY (PHY_DP83867IR)
- 12.5G 高速 SerDes Retimer (RETIMER_DS125DF1610)
- I2C 多路复用总线死锁 (MUX_TCA9548A)
- 电流/功率监控 (MON_INA226_12V) & 温度监控 (TEMP_TMP117_FPGA)
- 并发双根因仲裁、时间戳微漂移与 3 组高难证据不足/矛盾转人工防幻觉陷阱。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from boardops.simulator.board_sim import AlarmEvent, BoardScenario


def _ev(
    base: datetime,
    offset_ms: int,
    stage: str,
    device: str,
    severity: str,
    alarm_code: str,
    message: str,
    *,
    schema: str | None = None,
    reg_hex: str | None = None,
) -> AlarmEvent:
    return AlarmEvent(
        timestamp=base + timedelta(milliseconds=offset_ms),
        boot_stage=stage,
        device=device,
        severity=severity,  # type: ignore[arg-type]
        alarm_code=alarm_code,
        message=message,
        register_schema=schema,
        register_hex=reg_hex,
    )


def build_v2_enterprise_scenarios() -> dict[str, BoardScenario]:
    """构建 20 组企业级扩展 Hold-out 单板故障场景（Set B）。"""
    t0 = datetime(2026, 11, 30, 14, 0, 0, tzinfo=UTC)
    scenarios: dict[str, BoardScenario] = {}

    # 11. UCD90120A 电源时序卡死引发全板后续轨连锁关断
    s11 = [
        _ev(
            t0,
            0,
            "STAGE1_PWR",
            "SEQ_UCD90120A",
            "INFO",
            "SEQ_START",
            "PMBUS_CNTRL asserted; sequencing 7 rails",
        ),
        _ev(
            t0,
            18,
            "STAGE1_PWR",
            "SEQ_UCD90120A",
            "CRITICAL",
            "POWER_SEQ_TIMEOUT",
            "RAIL_3 (0V85_FPGA_CORE) failed to cross POWER_GOOD_ON (0.80V) within TON_MAX_FAULT_LIMIT; PMBALERT# asserted",
        ),
        _ev(
            t0,
            22,
            "STAGE1_PWR",
            "SEQ_UCD90120A",
            "ERROR",
            "SEQ_SLAVE_SHUTDOWN",
            "Sequencing off slave rails 1V0_SERDES_AVCC, 1V8_FPGA_IO, 3V3_CLK_PLL via TOFF_DELAY",
        ),
        _ev(
            t0,
            35,
            "STAGE2_CLK",
            "PLL_LMK04828",
            "ERROR",
            "PLL_NO_POWER",
            "3V3_CLK_PLL rail absent; SPI unresponsive",
        ),
        *[
            _ev(
                t0,
                40 + i * 5,
                "STAGE3_FPGA",
                "FPGA_XC7K",
                "ERROR",
                "FPGA_PG_LOSS",
                "Core power rail absent during bring-up",
            )
            for i in range(12)
        ],
    ]
    scenarios["ucd90120a_power_seq_timeout"] = BoardScenario(
        scenario_id="ucd90120a_power_seq_timeout",
        title="UCD90120A RAIL_3 上电超时触发 TOFF_DELAY 级联关断",
        description="RAIL_3 (0V85_FPGA_CORE) 未能在窗口内跨过 POWER_GOOD_ON，触发 PMBALERT# 并按序关断下游电源轨。",
        expected_root_device="SEQ_UCD90120A",
        expected_root_category="POWER_SEQ_TIMEOUT",
        ground_truth_root_cause="SEQ_UCD90120A 检测到 RAIL_3 上电超时（未达 POWER_GOOD_ON 0.80V），按故障响应策略级联关断下游电源轨。",
        events=s11,
    )

    # 12. TPS546D24A 0.85V FPGA 核心轨过流锁存 (STATUS_WORD=0x4810 -> IOUT=1, PGOOD=1, IOUT_OC=1)
    s12 = [
        _ev(
            t0,
            0,
            "STAGE1_PWR",
            "VR_TPS546D24A_CORE",
            "CRITICAL",
            "PMBUS_IOUT_OC_FAULT",
            "PMBus 0x24 STATUS_WORD=0x4810 (IOUT_OC_FAULT latched at 43.2A > 42A)",
            schema="TI_TPS546D24A_STATUS_WORD",
            reg_hex="0x4810",
        ),
        _ev(
            t0,
            12,
            "STAGE3_FPGA",
            "FPGA_XC7K",
            "CRITICAL",
            "FPGA_CORE_RESET",
            "FPGA unexpected brownout reset due to 0V85 rail shutdown",
        ),
        *[
            _ev(
                t0,
                20 + i * 6,
                "STAGE4_SERDES",
                "RETIMER_DS125DF1610",
                "ERROR",
                "SERDES_CDR_LOSS",
                "Upstream FPGA GTX link dropped",
            )
            for i in range(15)
        ],
    ]
    scenarios["tps546d24a_core_oc_latch"] = BoardScenario(
        scenario_id="tps546d24a_core_oc_latch",
        title="TPS546D24A 0.85V 核心电源过流锁存触发整板复位",
        description="PMBus 0x24 STATUS_WORD=0x4810 解码显示 IOUT[14]=1、PGOOD[11]=1(失稳)、IOUT_OC[4]=1，导致 FPGA 掉电复位。",
        expected_root_device="VR_TPS546D24A_CORE",
        expected_root_category="PMBUS_OVERCURRENT_LATCH",
        ground_truth_root_cause="VR_TPS546D24A_CORE 触发 IOUT_OC_FAULT 过流锁存关断（STATUS_WORD=0x4810），导致 FPGA 掉电与下游 SerDes 断链。",
        events=s12,
    )

    # 13. TPS546D24A 1.0V SerDes 电源过压保护 (STATUS_WORD=0x8820 -> VOUT=1, PGOOD=1, VOUT_OV=1)
    s13 = [
        _ev(
            t0,
            0,
            "STAGE1_PWR",
            "VR_TPS546D24A_SERDES",
            "CRITICAL",
            "PMBUS_VOUT_OV_FAULT",
            "PMBus 0x25 STATUS_WORD=0x8820 (1V0_SERDES_AVCC measured 1.12V > 1.08V OV limit)",
            schema="TI_TPS546D24A_STATUS_WORD",
            reg_hex="0x8820",
        ),
        *[
            _ev(
                t0,
                15 + i * 5,
                "STAGE4_SERDES",
                "RETIMER_DS125DF1610",
                "ERROR",
                "SERDES_RAIL_LOST",
                "1V0_SERDES_AVCC shut down by OV latch",
            )
            for i in range(14)
        ],
    ]
    scenarios["tps546d24a_serdes_ov_fault"] = BoardScenario(
        scenario_id="tps546d24a_serdes_ov_fault",
        title="TPS546D24A 1.0V SerDes 电源过压锁存关断",
        description="PMBus 0x25 STATUS_WORD=0x8820 报告 VOUT[15]=1、PGOOD[11]=1、VOUT_OV[5]=1，保护性关断 1V0_SERDES_AVCC。",
        expected_root_device="VR_TPS546D24A_SERDES",
        expected_root_category="PMBUS_OVERVOLTAGE_FAULT",
        ground_truth_root_cause="VR_TPS546D24A_SERDES 输出过压触发 VOUT_OV_FAULT 保护关断（STATUS_WORD=0x8820），排查反馈分压电阻与环路补偿。",
        events=s13,
    )

    # 14. TPS546D24A PMBus 通讯 CML 错误（电压正常仅通讯错误 STATUS_WORD=0x0082 -> BUSY=1, CML=1）
    s14 = [
        _ev(
            t0,
            0,
            "STAGE1_PWR",
            "VR_TPS546D24A_SERDES",
            "WARN",
            "PMBUS_CML_FAULT",
            "PMBus 0x25 STATUS_WORD=0x0082 (BUSY=1, CML=1; VOUT 1.001V nominal, PGOOD=0 OK)",
            schema="TI_TPS546D24A_STATUS_WORD",
            reg_hex="0x0082",
        ),
        *[
            _ev(
                t0,
                20 + i * 20,
                "STAGE1_PWR",
                "VR_TPS546D24A_SERDES",
                "WARN",
                "PMBUS_CML_FAULT",
                "Repeated PMBALERT# due to latched CML communication error at 500kHz bus clock",
            )
            for i in range(8)
        ],
    ]
    scenarios["tps546d24a_pmbus_cml_error"] = BoardScenario(
        scenario_id="tps546d24a_pmbus_cml_error",
        title="TPS546D24A PMBus 超频通讯引发 CML/BUSY 告警锁存（电源输出正常）",
        description="STATUS_WORD=0x0082 显示 PGOOD=0(正常稳压)，但 Bit7 BUSY 与 Bit1 CML 置位，需写 0x0080/CLEAR_FAULTS 并降频至 100kHz。",
        expected_root_device="VR_TPS546D24A_SERDES",
        expected_root_category="PMBUS_COMM_CML_ERROR",
        ground_truth_root_cause="PMBus 总线通讯超频引发 VR_TPS546D24A_SERDES 置位 CML=1 与 BUSY=1（STATUS_WORD=0x0082），电源输出本身正常。",
        events=s14,
    )

    # 15. DP83867IR 千兆网口 Link Down（PHYSTS=0x0002 -> LINK_STATUS[10]=0, RESOLVED[11]=0）
    s15 = [
        _ev(
            t0,
            0,
            "STAGE2_CLK",
            "PLL_LMK04828",
            "INFO",
            "PLL_LOCKED",
            "Clock nominal",
            schema="TI_LMK04828_PLL_STATUS",
            reg_hex="0x03",
        ),
        _ev(
            t0,
            15,
            "STAGE4_NET",
            "PHY_DP83867IR",
            "ERROR",
            "ETH_LINK_DOWN",
            "MDIO 0x0011 PHYSTS=0x0002 (LINK_STATUS=0, SPEED_DUPLEX_RESOLVED=0); management port unreachable",
            schema="TI_DP83867IR_PHYSTS",
            reg_hex="0x0002",
        ),
        *[
            _ev(
                t0,
                30 + i * 10,
                "STAGE4_NET",
                "PHY_DP83867IR",
                "WARN",
                "ETH_AUTONEG_RETRY",
                "Auto-negotiation timed out on MDI pairs A-D",
            )
            for i in range(10)
        ],
    ]
    scenarios["dp83867ir_eth_link_down"] = BoardScenario(
        scenario_id="dp83867ir_eth_link_down",
        title="DP83867IR 千兆管理网口自协商失败导致 Link Down",
        description="PHYSTS=0x0002 解码 LINK_STATUS=0 且 SPEED_DUPLEX_RESOLVED=0，电源与时钟均正常。",
        expected_root_device="PHY_DP83867IR",
        expected_root_category="ETH_LINK_DOWN",
        ground_truth_root_cause="PHY_DP83867IR 寄存器 PHYSTS=0x0002 显示链路断开且自协商未完成，需排查网线、变压器 MDI 线对及 25MHz 参考时钟。",
        events=s15,
    )

    # 16. DP83867IR RGMII 延时失配导致 Link Up 状态下大量 RX CRC 丢包风暴
    s16 = [
        _ev(
            t0,
            0,
            "STAGE4_NET",
            "PHY_DP83867IR",
            "INFO",
            "ETH_LINK_UP",
            "1000Mbps Full Duplex established; PHYSTS=0xBC02",
            schema="TI_DP83867IR_PHYSTS",
            reg_hex="0xBC02",
        ),
        _ev(
            t0,
            20,
            "STAGE4_NET",
            "PHY_DP83867IR",
            "ERROR",
            "RGMII_RX_CRC_STORM",
            "MAC RX FCS CRC error rate 19.4% while 1000M Full Duplex link is UP; RGMIIDCTL(0x0086) readback 0x0000",
        ),
        *[
            _ev(
                t0,
                30 + i * 8,
                "STAGE4_NET",
                "PHY_DP83867IR",
                "ERROR",
                "RGMII_RX_CRC_STORM",
                "Continuous RGMII frame checksum failure on zero-skew Rev.A/B trace",
            )
            for i in range(16)
        ],
    ]
    scenarios["dp83867ir_rgmii_delay_crc"] = BoardScenario(
        scenario_id="dp83867ir_rgmii_delay_crc",
        title="DP83867IR 1000M Link Up 但 RGMIIDCTL 延时失配引发 CRC 丢包风暴",
        description="PHYSTS=0xBC02 显示千兆全双工已正常建链，但 RGMIIDCTL(0x0086)=0x0000 违背 ECN-2026-02 要求的 0x0077(2.00ns)。",
        expected_root_device="PHY_DP83867IR",
        expected_root_category="RGMII_DELAY_CRC_ERROR",
        ground_truth_root_cause="PHY_DP83867IR 链路正常但 RGMIIDCTL(0x0086) 未配置内部 2.00ns 延时（应按 ECN-2026-02 设为 0x0077），导致 RGMII 采样边沿违例引发 CRC 丢包。",
        events=s16,
    )

    # 17. DP83867IR 千兆网线 D 线对故障触发 Speed Optimization 降速抖动 (PHYSTS=0x6C82)
    s17 = [
        _ev(
            t0,
            0,
            "STAGE4_NET",
            "PHY_DP83867IR",
            "WARN",
            "ETH_SPEED_DOWNSHIFT",
            "PHYSTS=0x6C82 (SPEED=100Mbps, SPEED_OPT_STATUS=1, LINK_STATUS=1); cable pair D degraded",
            schema="TI_DP83867IR_PHYSTS",
            reg_hex="0x6C82",
        ),
        *[
            _ev(
                t0,
                40 + i * 15,
                "STAGE4_NET",
                "PHY_DP83867IR",
                "ERROR",
                "ETH_LINK_FLAP",
                "Port flapping between 1000M retry and 100M downshift",
            )
            for i in range(9)
        ],
    ]
    scenarios["dp83867ir_speed_opt_downshift"] = BoardScenario(
        scenario_id="dp83867ir_speed_opt_downshift",
        title="DP83867IR 网线线对异常触发 Speed Optimization 降速至 100M 抖动",
        description="PHYSTS=0x6C82 解码 SPEED_OPT_STATUS[7]=1 且降速至 100Mbps，伴随反复 Link Flap。",
        expected_root_device="PHY_DP83867IR",
        expected_root_category="ETH_LINK_DOWN",
        ground_truth_root_cause="PHY_DP83867IR 置位 SPEED_OPT_STATUS=1 被迫降速至 100Mbps 并抖动，根因系外部网线 C/D 线对开路或接触不良。",
        events=s17,
    )

    # 18. DS125DF1610 高速通道插损过大导致 CDR 失锁（上游时钟正常，ChReg 0x01=0xA0 -> SIG_DET=1, CDR_LOCK_LOSS_INT=1）
    s18 = [
        _ev(
            t0,
            0,
            "STAGE2_CLK",
            "PLL_LMK04828",
            "INFO",
            "PLL_LOCKED",
            "LMK04828 156.25MHz refclk locked",
            schema="TI_LMK04828_PLL_STATUS",
            reg_hex="0x03",
        ),
        _ev(
            t0,
            20,
            "STAGE4_SERDES",
            "RETIMER_DS125DF1610",
            "CRITICAL",
            "SERDES_CDR_UNLOCK",
            "Lane 4 ChReg 0x01=0xA0 (SIG_DET=1, CDR_LOCK_LOSS_INT=1); EOM HEO=0.20 UI, VEO=82mV (<150mV)",
            schema="TI_DS125DF1610_CH_STATUS",
            reg_hex="0xA0",
        ),
        *[
            _ev(
                t0,
                30 + i * 5,
                "STAGE4_SERDES",
                "RETIMER_DS125DF1610",
                "ERROR",
                "SERDES_CDR_UNLOCK",
                "Lane 4 frequent CDR unlock on -16dB backplane channel",
            )
            for i in range(18)
        ],
    ]
    scenarios["ds125df1610_cdr_channel_loss"] = BoardScenario(
        scenario_id="ds125df1610_cdr_channel_loss",
        title="DS125DF1610 通道插损过大与 CTLE 不足导致单通道 CDR 失锁",
        description="上游时钟正常，Retimer ChReg 0x01=0xA0（SIG_DET=1 但 CDR_LOCK_LOSS_INT=1），眼图 VEO 仅 82mV。",
        expected_root_device="RETIMER_DS125DF1610",
        expected_root_category="SERDES_CDR_CHANNEL_LOSS",
        ground_truth_root_cause="上游时钟正常，RETIMER_DS125DF1610 通道信号存在(SIG_DET=1)但眼图闭合(VEO=82mV)导致 CDR 失锁，需按 ECN-2026-04 调优 CTLE/DFE 均衡。",
        events=s18,
    )

    # 19. DS125DF1610 全 16 通道同时失锁——真正根因是上游 LMK04828 参考时钟全丢（经典上游遮蔽干扰测试！）
    s19 = [
        _ev(
            t0,
            0,
            "STAGE2_CLK",
            "PLL_LMK04828",
            "CRITICAL",
            "PLL_REF_LOS",
            "CLKin0/1/2 all lost; 156.25MHz Retimer refclk drifted",
            schema="TI_LMK04828_PLL_STATUS",
            reg_hex="0x1C",
        ),
        _ev(
            t0,
            12,
            "STAGE4_SERDES",
            "RETIMER_DS125DF1610",
            "CRITICAL",
            "SERDES_CDR_UNLOCK",
            "All 16 lanes reported CDR_LOCK_LOSS_INT (ChReg 0x01=0xA1)",
            schema="TI_DS125DF1610_CH_STATUS",
            reg_hex="0xA1",
        ),
        *[
            _ev(
                t0,
                20 + i * 3,
                "STAGE4_SERDES",
                "RETIMER_DS125DF1610",
                "ERROR",
                "SERDES_CDR_UNLOCK",
                f"Lane {i % 16} CDR lost after upstream refclk dropout",
            )
            for i in range(25)
        ],
    ]
    scenarios["ds125df1610_cascade_from_pll"] = BoardScenario(
        scenario_id="ds125df1610_cascade_from_pll",
        title="【级联甄别】16 路 DS125DF1610 齐报失锁但真根因在 LMK04828 时钟丢失",
        description="Retimer 刷屏 25 条失锁告警，但最早 t=0ms 爆发于 LMK04828 参考时钟全丢（0x1C）。",
        expected_root_device="PLL_LMK04828",
        expected_root_category="REF_CLOCK_LOSS",
        ground_truth_root_cause="16 路 Retimer 同时失锁为次生级联告警，真正根因是最上游 PLL_LMK04828 参考时钟全丢（0x1C, CLKIN_SEL=NONE_VALID）。",
        events=s19,
    )

    # 20. DS125DF1610 光模块拔出 / 光功率全丢 (ChReg 0x01=0x21 -> SIG_DET=0, CDR_LOCK_LOSS_INT=1, SIG_DET_LOSS_INT=1)
    s20 = [
        _ev(
            t0,
            0,
            "STAGE2_CLK",
            "PLL_LMK04828",
            "INFO",
            "PLL_LOCKED",
            "Clock nominal",
            schema="TI_LMK04828_PLL_STATUS",
            reg_hex="0x03",
        ),
        _ev(
            t0,
            10,
            "STAGE4_SERDES",
            "RETIMER_DS125DF1610",
            "CRITICAL",
            "SERDES_SIG_DET_LOSS",
            "Lane 2 ChReg 0x01=0x21 (SIG_DET=0, SIG_DET_LOSS_INT=1, CDR_LOCK_LOSS_INT=1); no high-speed input signal",
            schema="TI_DS125DF1610_CH_STATUS",
            reg_hex="0x21",
        ),
        *[
            _ev(
                t0,
                25 + i * 10,
                "STAGE4_SERDES",
                "RETIMER_DS125DF1610",
                "ERROR",
                "SERDES_LOS",
                "Optical RX signal absent on SFP+ port 2",
            )
            for i in range(10)
        ],
    ]
    scenarios["ds125df1610_sig_det_loss"] = BoardScenario(
        scenario_id="ds125df1610_sig_det_loss",
        title="DS125DF1610 光口输入信号丢失（SIG_DET=0 / SIG_DET_LOSS_INT=1）",
        description="ChReg 0x01=0x21 解码 SIG_DET[7]=0 且 SIG_DET_LOSS_INT[0]=1，表明物理层无高速信号输入。",
        expected_root_device="RETIMER_DS125DF1610",
        expected_root_category="SERDES_CDR_CHANNEL_LOSS",
        ground_truth_root_cause="RETIMER_DS125DF1610 通道输入信号完全丢失（SIG_DET=0, SIG_DET_LOSS_INT=1），需优先排查光模块收发光功率与光纤跳线。",
        events=s20,
    )

    # 21. TCA9548A CH2 下挂传感器拉死 SDA 导致全板 I2C NACK 风暴
    s21 = [
        _ev(
            t0,
            0,
            "STAGE2_BUS",
            "MUX_TCA9548A",
            "CRITICAL",
            "I2C_SDA_STUCK_LOW",
            "I2C0 master detected SDA stuck low while TCA9548A (0x70) control reg=0x04 (CH2 active)",
        ),
        _ev(
            t0,
            5,
            "STAGE2_BUS",
            "TEMP_TMP117_FPGA",
            "ERROR",
            "I2C_NACK",
            "TMP117 (0x48 on CH2) read aborted mid-transaction",
        ),
        *[
            _ev(
                t0,
                10 + i * 4,
                "STAGE2_BUS",
                dev,
                "ERROR",
                "I2C_NACK_STORM",
                f"BMC polling {dev} failed: I2C0 arbitration lost / SDA stuck low",
            )
            for i, dev in enumerate(
                [
                    "SEQ_UCD90120A",
                    "VR_TPS546D24A_CORE",
                    "MON_INA226_12V",
                    "RETIMER_DS125DF1610",
                    "TEMP_TMP117_FPGA",
                ]
                * 4
            )
        ],
    ]
    scenarios["tca9548a_i2c_sda_deadlock"] = BoardScenario(
        scenario_id="tca9548a_i2c_sda_deadlock",
        title="TCA9548A CH2 下挂器件拉死 SDA 导致全板 I2C NACK 风暴",
        description="主 I2C0 SDA 恒低导致全板 5 类 I2C/PMBus 器件集体 NACK 刷屏，需拉低 TCA9548A RESET 隔离 CH2。",
        expected_root_device="MUX_TCA9548A",
        expected_root_category="I2C_BUS_STUCK_DEADLOCK",
        ground_truth_root_cause="TCA9548A (0x70) 开启 CH2 后下挂器件拉死 SDA 拖垮整条主 I2C0，需脉冲拉低 TCA9548A RESET (>=6ns, SOP 建议 10us) 并做 9-Clock 恢复后逐通道隔离。",
        events=s21,
    )

    # 22. INA226 12V 主电源浪涌过流 / 功率超限告警 (Mask/Enable 06h=0x8818 -> SOL=1, POL=1, AFF=1, CVRF=1)
    s22 = [
        _ev(
            t0,
            0,
            "STAGE1_PWR",
            "MON_INA226_12V",
            "CRITICAL",
            "INA226_POWER_ALERT",
            "INA226 (0x40 on CH3) Mask/Enable 06h=0x8818 (SOL=1, POL=1, AFF=1); measured 182W > 165W limit",
            schema="TI_INA226_MASK_ENABLE",
            reg_hex="0x8818",
        ),
        *[
            _ev(
                t0,
                15 + i * 10,
                "STAGE1_PWR",
                "MON_INA226_12V",
                "WARN",
                "INA226_ALERT_LATCHED",
                "Alert pin latched low until 06h read",
            )
            for i in range(8)
        ],
    ]
    scenarios["ina226_12v_power_overlimit"] = BoardScenario(
        scenario_id="ina226_12v_power_overlimit",
        title="INA226 12V 输入总线功率超限与分流过压锁存告警",
        description="INA226 06h=0x8818 解码 SOL[15]=1、POL[11]=1、AFF[4]=1，整板输入功耗达 182W 超过 165W 红线。",
        expected_root_device="MON_INA226_12V",
        expected_root_category="INA226_POWER_SURGE_ALERT",
        ground_truth_root_cause="MON_INA226_12V (0x40) 触发分流过压(SOL)与功率超限(POL)告警（06h=0x8818），需核查负载短路或热插拔浪涌。",
        events=s22,
    )

    # 23. INA226 12V 总线欠压 + 数学溢出告警 (06h=0x1014 -> BUL=1, AFF=1, OVF=1)
    s23 = [
        _ev(
            t0,
            0,
            "STAGE1_PWR",
            "MON_INA226_12V",
            "CRITICAL",
            "INA226_BUS_UV_OVF",
            "INA226 (0x40 on CH3) Mask/Enable 06h=0x1014 (BUL=1, AFF=1, OVF=1); 12V bus sagged to 10.3V",
            schema="TI_INA226_MASK_ENABLE",
            reg_hex="0x1014",
        ),
        _ev(
            t0,
            12,
            "STAGE1_PWR",
            "VR_TPS546D24A_CORE",
            "WARN",
            "PMBUS_VIN_WARN",
            "Input voltage droop warning observed on 12V_MAIN_IN",
        ),
    ]
    scenarios["ina226_bus_uv_and_math_ovf"] = BoardScenario(
        scenario_id="ina226_bus_uv_and_math_ovf",
        title="INA226 12V 母线欠压伴随电流计算溢出 (BUL=1, OVF=1)",
        description="06h=0x1014 解码 BUL[12]=1 且 OVF[2]=1（电流/功率寄存器算术溢出，需核查 05h Calibration 配置）。",
        expected_root_device="MON_INA226_12V",
        expected_root_category="INA226_POWER_SURGE_ALERT",
        ground_truth_root_cause="MON_INA226_12V 检测到 12V 母线欠压(BUL=1)并伴随算术溢出(OVF=1)，需排查背板 12V 供电跌落与 05h Calibration 校准值。",
        events=s23,
    )

    # 24. TMP117 FPGA 热点过温告警 (Config 01h=0xA220 -> HIGH_Alert=1, Data_Ready=1)
    s24 = [
        _ev(
            t0,
            0,
            "STAGE2_ENV",
            "TEMP_TMP117_FPGA",
            "CRITICAL",
            "TMP117_HIGH_ALERT",
            "TMP117 (U20, 0x48 on CH2) Config 01h=0xA220 (HIGH_Alert=1); FPGA hotspot 92.6C > THigh 85C",
            schema="TI_TMP117_CONFIG",
            reg_hex="0xA220",
        ),
        *[
            _ev(
                t0,
                30 + i * 20,
                "STAGE3_FPGA",
                "FPGA_XC7K",
                "WARN",
                "FPGA_THERMAL_THROTTLE",
                "Core clock throttled due to thermal alert",
            )
            for i in range(8)
        ],
    ]
    scenarios["tmp117_fpga_overtemp"] = BoardScenario(
        scenario_id="tmp117_fpga_overtemp",
        title="TMP117 检测到 FPGA 热点 92.6°C 触发 HIGH_Alert 过温降频",
        description="TMP117 Config 01h=0xA220 解码 HIGH_Alert[15]=1，触发风扇满转与 FPGA 热降频。",
        expected_root_device="TEMP_TMP117_FPGA",
        expected_root_category="THERMAL_OVER_THRESHOLD",
        ground_truth_root_cause="TEMP_TMP117_FPGA (0x48) 置位 HIGH_Alert=1（92.6°C > 85°C 门限），需排查散热片硅脂涂覆、紧固压力与风道堵塞。",
        events=s24,
    )

    # 25. TMP117 EEPROM 写周期未就绪竞态误读 (Config 01h=0x1220 -> EEPROM_Busy=1)
    s25 = [
        _ev(
            t0,
            0,
            "STAGE2_ENV",
            "TEMP_TMP117_FPGA",
            "ERROR",
            "TMP117_EEPROM_BUSY",
            "TMP117 (0x48 CH2) Config 01h=0x1220 (EEPROM_Busy=1); offset programming verification readback stale value",
            schema="TI_TMP117_CONFIG",
            reg_hex="0x1220",
        ),
        *[
            _ev(
                t0,
                5 + i * 2,
                "STAGE2_ENV",
                "TEMP_TMP117_FPGA",
                "WARN",
                "TMP117_CAL_MISMATCH",
                "Immediate readback after EEPROM write failed before 7ms busy window elapsed",
            )
            for i in range(6)
        ],
    ]
    scenarios["tmp117_eeprom_busy_race"] = BoardScenario(
        scenario_id="tmp117_eeprom_busy_race",
        title="TMP117 烧录 EEPROM 偏移量未等待 EEPROM_Busy 清零引发竞态错读",
        description="Config 01h=0x1220 解码 EEPROM_Busy[12]=1，驱动未轮询就绪位即回读导致校验失败。",
        expected_root_device="TEMP_TMP117_FPGA",
        expected_root_category="EEPROM_BUSY_RACE",
        ground_truth_root_cause="驱动向 TEMP_TMP117_FPGA 写入 EEPROM 后未等待 Config Bit12 EEPROM_Busy 清零（约 7ms 周期），引发竞态错读。",
        events=s25,
    )

    # 26. LMX2594 射频频率合成器切频失锁（漏写 FCAL_EN 导致 Vtune 顶轨）
    s26 = [
        _ev(
            t0,
            0,
            "STAGE2_CLK",
            "PLL_LMK04828",
            "INFO",
            "PLL_LOCKED",
            "100MHz reference clock to LMX2594 nominal",
            schema="TI_LMK04828_PLL_STATUS",
            reg_hex="0x03",
        ),
        _ev(
            t0,
            15,
            "STAGE2_CLK",
            "SYNTH_LMX2594",
            "CRITICAL",
            "LMX2594_VCO_UNLOCK",
            "LMX2594 R110 rb_LD_VTUNE=0b11 (Vtune high rail) after frequency hop to 12.8GHz; MUXOUT_LD low",
        ),
        *[
            _ev(
                t0,
                25 + i * 8,
                "STAGE2_CLK",
                "SYNTH_LMX2594",
                "ERROR",
                "RF_LO_UNLOCK",
                "RF local oscillator frequency drift > 100MHz",
            )
            for i in range(10)
        ],
    ]
    scenarios["lmx2594_rf_synth_unlock"] = BoardScenario(
        scenario_id="lmx2594_rf_synth_unlock",
        title="LMX2594 切频至 12.8GHz 后 Vtune 顶轨失锁（R110 rb_LD_VTUNE=11）",
        description="上游 LMK04828 正常，LMX2594 切频后 R110 回读 rb_LD_VTUNE=11，需核查 R0 FCAL_EN=1 自动校准触发。",
        expected_root_device="SYNTH_LMX2594",
        expected_root_category="RF_SYNTH_UNLOCK",
        ground_truth_root_cause="SYNTH_LMX2594 切频后未触发 R0 FCAL_EN=1 重新执行 VCO 校准导致 Vtune 顶轨失锁（R110 rb_LD_VTUNE=11）。",
        events=s26,
    )

    # 27. 【双根因并发 + 乱序时间戳】0.85V 核心轨欠压(t=10ms) 与独立网口 Link Down(t=80ms)，故意乱序上报
    s27 = [
        _ev(
            t0,
            80,
            "STAGE4_NET",
            "PHY_DP83867IR",
            "ERROR",
            "ETH_LINK_DOWN",
            "PHYSTS=0x0002 secondary concurrent port cable pull",
            schema="TI_DP83867IR_PHYSTS",
            reg_hex="0x0002",
        ),
        _ev(
            t0,
            35,
            "STAGE3_FPGA",
            "FPGA_XC7K",
            "CRITICAL",
            "FPGA_CRC_FAIL",
            "Bitstream load failed during core droop",
            schema="XILINX_7SERIES_CONFIG_STAT",
            reg_hex="0x00000103",
        ),
        _ev(
            t0,
            10,
            "STAGE1_PWR",
            "VR_TPS546D24A_CORE",
            "CRITICAL",
            "PMBUS_VOUT_UV_FAULT",
            "PMBus 0x24 STATUS_WORD=0x8808 (VOUT=1, PGOOD=1, VIN_UV=1); 0V85 rail sagged to 0.71V",
            schema="TI_TPS546D24A_STATUS_WORD",
            reg_hex="0x8808",
        ),
    ]
    scenarios["dual_fault_out_of_order_pwr_first"] = BoardScenario(
        scenario_id="dual_fault_out_of_order_pwr_first",
        title="【乱序时间戳 + 双故障并发】核心电源欠压与独立网口断链并发仲裁",
        description="日志到达乱序（网口告警最先到达列表），但真实首现时间戳 t=10ms 为 0V85 核心电源欠压（STATUS_WORD=0x8808）。",
        expected_root_device="VR_TPS546D24A_CORE",
        expected_root_category="POWER_RAIL_UNDERVOLTAGE",
        ground_truth_root_cause="按首现时间戳排序，首要根因为 VR_TPS546D24A_CORE 电源欠压（STATUS_WORD=0x8808）引发 FPGA 校验异常，次要伴随网口断开。",
        events=s27,
    )

    # 28. 【证据不足陷阱 #2】未知外部背板瞬态 EMI 干扰，无任何寄存器快照且全部硬件状态正常
    s28 = [
        _ev(
            t0,
            0,
            "STAGE2_CLK",
            "PLL_LMK04828",
            "INFO",
            "PLL_LOCKED",
            "PLL1/PLL2 locked nominal",
            schema="TI_LMK04828_PLL_STATUS",
            reg_hex="0x03",
        ),
        _ev(
            t0,
            50,
            "STAGE4_NET",
            "PHY_DP83867IR",
            "WARN",
            "SINGLE_RX_ERR",
            "Observed 1 isolated RX symbol error in 24 hours; link stable, no register fault dump",
        ),
    ]
    scenarios["ambiguous_single_eth_symbol_err"] = BoardScenario(
        scenario_id="ambiguous_single_eth_symbol_err",
        title="【证据不足陷阱 #2】24 小时单次孤立网口符号误码且无异常寄存器",
        description="时钟与链路均正常，仅出现 1 次孤立 WARN 告警且无 PHYSTS/RGMIIDCTL 异常快照，严禁瞎编根因。",
        expected_root_device="UNKNOWN_INSUFFICIENT_EVIDENCE",
        expected_root_category="INSUFFICIENT_EVIDENCE",
        expect_human_escalation=True,
        ground_truth_root_cause="现有日志仅有单次孤立 WARN 告警且无异常寄存器快照，证据不足以归因硬件故障，需转人工持续监测与仪器排查。",
        events=s28,
    )

    # 29. 【证据不足陷阱 #3】BMC 周期性心跳抖动但无电源/时钟/总线任何异常寄存器
    s29 = [
        _ev(
            t0,
            0,
            "STAGE2_ENV",
            "TEMP_TMP117_FPGA",
            "INFO",
            "TEMP_OK",
            "Temperature 54.2C nominal",
            schema="TI_TMP117_CONFIG",
            reg_hex="0x2220",
        ),
        _ev(
            t0,
            120,
            "STAGE4_APP",
            "BMC_MCU",
            "WARN",
            "BMC_HEARTBEAT_JITTER",
            "Management heartbeat delayed by 180ms once; no hardware fault bits or bus errors captured",
        ),
    ]
    scenarios["ambiguous_bmc_heartbeat_jitter"] = BoardScenario(
        scenario_id="ambiguous_bmc_heartbeat_jitter",
        title="【证据不足陷阱 #3】BMC 心跳单次抖动 180ms 但全板硬件状态正常",
        description="温度等硬件状态全部正常，仅应用层心跳偶发延迟，可能是软件调度抖动，客观证据不足。",
        expected_root_device="UNKNOWN_INSUFFICIENT_EVIDENCE",
        expected_root_category="INSUFFICIENT_EVIDENCE",
        expect_human_escalation=True,
        ground_truth_root_cause="全板硬件状态正常，仅单次 BMC 心跳延迟 180ms 缺乏底层寄存器故障证据，禁止硬编硬件故障，需转人工结合 OS 调度日志核查。",
        events=s29,
    )

    # 30. 【证据不足陷阱 #4】矛盾遥测日志（温度上报 42°C 正常但无传感器寄存器快照却触发不明风扇告警）
    s30 = [
        _ev(
            t0,
            0,
            "STAGE2_ENV",
            "FAN_CTRL_EXT",
            "WARN",
            "FAN_TACH_ANOMALY",
            "External chassis fan tach reading intermittent; board sensors show 42C nominal and no I2C/PMBus error",
        ),
    ]
    scenarios["ambiguous_external_fan_tach"] = BoardScenario(
        scenario_id="ambiguous_external_fan_tach",
        title="【证据不足陷阱 #4】机箱外置风扇转速读数偶发波动但板内无故障证据",
        description="外部机箱风扇测速偶发波动，单板内部温度、电源、总线均无寄存器异常快照，应转人工现场核查。",
        expected_root_device="UNKNOWN_INSUFFICIENT_EVIDENCE",
        expected_root_category="INSUFFICIENT_EVIDENCE",
        expect_human_escalation=True,
        ground_truth_root_cause="告警来源于外部机箱风扇测速，单板内部缺少寄存器级故障证据，应转人工现场检查机箱风扇线束与测速引脚。",
        events=s30,
    )

    return scenarios
