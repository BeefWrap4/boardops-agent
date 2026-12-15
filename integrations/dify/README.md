# BoardOps-Agent × Dify 企业级双轨桥接指南

本目录提供与 **Dify（v1.x+ / Enterprise）** 原生对接的标准产物，贯彻 [ADR-11：双轨 AI 编排与双形态前端架构权衡](../../docs/adr_workflow_vs_harness.md)——**低代码做敏捷只读前门，代码级微内核守住高危写护栏与多租户安全底线**。

## 1. 接入 Dify External Knowledge API（复用 116K ES/Qdrant + 0 越权 ACL）

1. 在 BoardOps `/admin` 或调用 `POST /iam/api-keys` 为对应角色签发最小权限 Scoped API Key（仅勾选 `rag`、`tools:read`，**不要勾选 `tools:write`**），获得 `bops_live_...` 令牌；
2. 在 Dify 控制台进入 **知识库 → 外部知识库 API → 添加外部知识库 API**：
   - **API Endpoint**：`http://<boardops-host>:8008/integrations/dify`（Dify 会自动向 `<endpoint>/retrieval` 发起 `POST` 请求）
   - **API Key**：填入 `bops_live_...`
3. 关联以下任一受控虚拟 `knowledge_id`：
   - `boardops-all`：全量 116K 企业语料（芯片手册 + SOP/ECN + Linux 内核 + 多模态图表）
   - `boardops-datasheets`：芯片数据手册与原理图库
   - `boardops-oam-sop`：站级 OAM SOP、ECN 勘误与历史复盘库
   - `boardops-rd-docs`：底软研发与 Linux 内核文档库
4. 每次检索均由 BoardOps 服务端基于 API Key 实时解析 `Principal` 并强制下推 `tenant_id`、`allowed_depts` 与 `security_clearance`，彻底消除 Dify 默认知识库缺乏行级/密级多租户隔离的痛点。

## 2. 导入 Dify Custom Tool（只读 OpenAPI 3.1）与 Chatflow DSL

- **导出只读 OpenAPI 3.1**：访问 `GET /integrations/dify/openapi.json` 导入 Dify **自定义工具**，立即可用站级拓扑查询、寄存器位域解码、问题单只读列表；
- **一键导入 Chatflow DSL**：在 Dify Studio 点击 **导入 DSL 文件**，选择本目录下的 [boardops_triage_chatflow.yml](./boardops_triage_chatflow.yml) 并配置 `BOARDOPS_BASE_URL` 与只读 `BOARDOPS_READONLY_API_KEY` 环境变量即可运行；
- **在线联调验证**：无需先部署独立 Dify 容器，可直接打开 `http://127.0.0.1:8008/studio` 的 **「Dify 桥接」** 标签页，实时测试不同角色（`guest_user` vs `rf_eng` / `oncall_lead`）在 `POST /integrations/dify/retrieval` 下的 ACL 过滤结果、检视只读 OpenAPI 契约并一键下载 DSL 文件。
