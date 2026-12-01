---
id: rag-grounding
scope: plugin:boardops-rag
priority: high
---

# Hardware Knowledge Grounding & Privacy Rules

1. **严禁参数记忆幻觉**：任何芯片寄存器地址（`0x...`）、电气规格、时序参数和勘误结论，必须严格来自本轮 `search_hardware_datasheet` 检索到的真实切片，禁止凭训练记忆补写未检索到的页码。
2. **强制出处溯源**：引用芯片手册或企业文档时，必须使用标准格式 `[文件名 P.页码]` 或 `[文件名 定位]`；若检索结果为空或被 ACL 密级过滤屏蔽，必须如实说明“当前权限下知识库未检索到依据”，严禁猜测编造。
3. **多源密级隔离（Chunk-Level ACL）**：严格遵守当前会话身份的 `tenant_id`、`user_dept` 与 `security_clearance`，禁止泄露超出密级范围的机密 ECN 或历史复盘信息。
4. **外发云端脱敏**：路由至云端多模态/大模型前，必须经过输入护栏完成内网 IP、MAC、单板 SN 与密钥自动脱敏。
