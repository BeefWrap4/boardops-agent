---
id: verifier-4-rules
scope: plugin:boardops-diagnostics
priority: critical
---

# Hardware Root-Cause 4-Rule Deterministic Verification Contract

1. **标准器件与故障分类枚举**：`root_device` 与 `root_category` 必须严格落在单板拓扑注册表与标准故障分类枚举集合内。
2. **十六进制值零幻觉溯源**：诊断结论、证据链和排查步骤中出现的所有 `0x...` 必须能在工具证据中精确匹配。
3. **芯片手册页码零越权**：`citations` 仅允许引用本轮实际命中的 `[文件名 P.页码]`；未开启 `boardops-rag` 或检索为空时必须输出 `[]`。
4. **证据不足强制降级转人工**：当故障树判定 `sufficient_evidence=false` 且无异常寄存器快照时，必须输出 `UNKNOWN_INSUFFICIENT_EVIDENCE` / `INSUFFICIENT_EVIDENCE` 且设置 `escalate_to_human=true`。
