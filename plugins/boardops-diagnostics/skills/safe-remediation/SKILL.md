---
name: safe-remediation
description: 高危硬件写修复操作（SPI 解锁、电源轨软复位、Retimer CDR 重训）的模型判断触发与对话内 HITL 审批执行 SOP。
triggers:
  - 修复
  - 解锁
  - 复位
  - 重训
  - 执行写操作
  - 自愈
---

# Guarded Hardware Write Remediation SOP (In-Chat HITL)

## 触发边界（模型判断 + Hook 硬拦截）
1. **默认只读**：若用户仅询问故障原因，严格保持只读诊断，不主动发起硬件写操作。
2. **显式修复触发**：仅当用户明确提出修复意图（如“帮我解锁 SPI 锁”、“复位异常电源轨”、“诊断并修复”），且诊断结论命中高危可写修复动作时，才向 `PreToolUse` 闸门提交写操作请求。
3. **对话内人工审批**：`PreToolUse` Hook 强制通过 LangGraph `interrupt()` 挂起并在当前对话气泡内弹出审批卡片（写明风险等级、目标器件、寄存器写序列）。
4. **审批闭环**：
   - 用户点击**批准**：签发短效 HMAC-SHA256 审批令牌并携带 `idempotency_key` 调用独立 MCP 写工具，将执行回执落入当前对话；
   - 用户点击**拒绝**：记录拒绝理由并在对话内输出纯人工实验室排查替代方案。
