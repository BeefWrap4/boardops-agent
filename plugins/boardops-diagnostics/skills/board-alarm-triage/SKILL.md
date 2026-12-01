---
name: board-alarm-triage
description: 通信单板级联告警风暴去噪、寄存器精确位域解码、故障树拓扑溯源与多 Agent 并发双故障会诊 SOP。
triggers:
  - 排查
  - 诊断
  - 告警
  - 故障
  - 失锁
  - 死锁
  - 欠压
  - 过流
  - /diagnose
  - /multi
---

# Board Alarm Triage & Multi-Subsystem Diagnosis SOP

## 标准执行步骤
1. **告警风暴确定性去噪**：调用 `query_board_alarms` 合并重复刷屏事件，定位首现异常器件与告警码。
2. **确定性位域解码与故障树推演**：对所有附带十六进制快照的簇调用 `parse_register_bits`，随后调用 `lookup_fault_tree` 获取影响拓扑与根因先验。
3. **可选知识协同**：若当前会话同时启用了 `boardops-rag` 插件，则联动调用手册检索补充权威依据；若未启用则纯靠确定性硬件证据出结论。
4. **轻量多 Agent 并行会诊（按需触发）**：当面对跨子系统双故障（如 `dual_fault_out_of_order_pwr_first`）或“排障 + 深度手册/ECN 研报”复合请求时，并行派发独立上下文子代理（`rag-researcher` + `hw-triage-agent`），最后按时间戳因果汇总。
5. **确定性 Verifier 闭环**：输出前经 `PostResponse` 4 项确定性 Verifier Hook 核验，不通过自动携错重试，超限安全转人工。
