# ADR-11：双轨 AI 编排（Dify 低代码前置 + BoardOps 代码级微内核）与双形态前端（零构建工作台 + React/TS Studio）架构权衡

## 1. 背景与决策问题

在企业级 AI 应用落地过程中，团队长期面临两组经典架构张力：

1. **编排层张力（Low-Code Workflow vs Code-First Agent Harness）**：
   - 业务方、运维值班与外企/传统企业项目交付高度依赖 **Dify / Coze / n8n** 等可视化低代码编排平台，要求 1–2 天内快速拼装问答、表单与轻量工单流并直接交到业务团队手里；
   - 然而，一旦场景深入 **长会话溢出落盘、18 表 PostgreSQL `FORCE RLS` 多租户隔离、外源日志间接注入污点传播、跨副本断电续跑的 HITL 高危审批与通信主备区防变砖闭环**，低代码 DAG 画布无法表达代码级确定性状态机与细粒度安全护栏，且极易出现“业务各自上传 PDF 形成数据孤岛 + 绕过密级 ACL 越权泄漏”的问题。
2. **前端工程张力（零构建严格 CSP 基座 vs React + TypeScript 强类型全栈生态）**：
   - 现有主入口 `/`（`ui/index.html` + 7 个原生 ES Modules）与只读后台 `/admin` 以零运行时依赖、极低内存占用和 10+ 份硬核安全/UX 契约测试著称；
   - 同时，复杂 Harness 开发者工具（强类型 SSE 流式状态机、轨迹时间轴回放与分叉、乐观锁 `409` 插件配置冲突协调、Dify 外部知识库联调台）需要 **React + TypeScript** 的编译期契约校验与组件化测试体系（`tsc --noEmit` + `Vitest`）。

## 2. 编排层决策：Tier-1 Dify 低代码前门 + Tier-2 BoardOps 代码级微内核

我们明确拒绝“全量塞进 Dify”或“完全排斥低代码”的极端做法，拍板采用 **两层职责硬隔离架构**：

| 维度 | Tier-1：Dify 低代码工作流（敏捷只读前门） | Tier-2：BoardOps 代码级 Harness / LangGraph（强治理闭环底座） |
| :--- | :--- | :--- |
| **适用业务形态** | 线性问答、文档速查、意图分类、业务部门快速 POC（1 天上线） | 开放式多工具探索、长日志排障、C 源码/Git 追溯、主备区防变砖换包 |
| **知识库来源** | **禁止在 Dify 重复切块入库**；通过标准 `POST /integrations/dify/retrieval` 直连 BoardOps 116K ES 8.17 + Qdrant + GPU Reranker | 统一拥有 `RetrievalStorePort`、三级多模态解析与 `kb_version` 缓存失效权 |
| **身份与 ACL 隔离** | 持 BoardOps 签发的最小权限 `bops_live_*` Scoped API Key（仅 `rag` / `tools:read`），服务端强制下推 `tenant_id` + `dept` + `security_clearance`，客户端 `metadata_condition` 不可放宽 ACL | 全链路 JWT / OIDC / API Key + 18 表 PostgreSQL 16 `FORCE RLS` + 子代理权限衰减 |
| **工具与写操作红线** | 仅通过 `GET /integrations/dify/openapi.json` 暴露只读诊断接口；高危写意图在 Chatflow 分类节点**确定性拦截并输出升级指引** | 独占写权限：LangGraph `interrupt()` 跨副本恢复 + 原子 `pending -> executing` 审批抢占 + 绑参 HMAC 幂等 MCP 网关 |
| **评测与可观测** | 复用 BoardOps `TraceAndMemoryStore` 审计落盘（`endpoint="/integrations/dify/retrieval"`） | 300Q RAG 消融、90Q 三角色 `Pass^3=100%`、30/30 自动化安全红队与 OTel/Jaeger 链路 |

### 核心落地产物

- **协议适配层**（`src/boardops/integrations/dify.py`）：完全遵循 Dify 官方 External Knowledge API 契约（`knowledge_id`、`query`、`retrieval_setting.{top_k, score_threshold}`、`metadata_condition`、`records[]` 与官方错误码 `1001`/`1002`/`2001`），并对 RRF/BM25/Reranker 异构得分做单调 `[0, 1]` 归一化；
- **Fail-Closed 鉴权红线**：`POST /integrations/dify/retrieval` 严禁匿名回退 `demo_impersonate` 访客，未携带合法 Bearer Token 或已认证 Cookie 一律拒绝（`401 error_code=1001`），令牌失效或缺少 `rag` Scope 返回 `401/403 error_code=1002`，未知知识库返回 `404 error_code=2001`；
- **可导入 Chatflow DSL**（`integrations/dify/boardops_triage_chatflow.yml`）：完整编排“意图风险分流 → BoardOps External Knowledge 检索 / 只读 OAM 巡检 / 高危写确定性拦截并升级至 `/studio`”。

## 3. 前端层决策：保留 `/` 零构建轻基座 + 新增 `/studio` React/TS 强类型工程台

1. **为什么保留 `/` 与 `/admin` 的原生 ES Modules？**
   - 内网极简排障场景下零构建开销、与 10+ 份安全/UX 回归测试门禁完全向后兼容。
2. **为什么在 `web/` 引入 Vite + React 19 + TypeScript 5 构建 `/studio`？**
   - 补齐企业全栈团队标准的 **TypeScript 端到端接口类型契约**、**可单测的纯函数 SSE 帧解析器（含 `Last-Event-ID` 续传与 `AbortController` 取消）**、**声明式 HITL 审批接管与 `session_events` 轨迹回放/分叉视图**、**`expected_revision` `409` 乐观锁冲突可视化解决** 以及 **Dify 外部知识库与 DSL 实时联调台**；
   - **严格 CSP 零妥协**：`web/` 通过 Vite 编译为纯静态哈希产物输出至 `ui/static/studio/`，FastAPI 在 `/studio` 施加与 `/` 完全一致的 `_UI_CSP_HEADER`（`script-src 'self'; style-src 'self'; frame-ancestors 'none'`），零外链 CDN、零内联脚本、零 `dangerouslySetInnerHTML`，并与 Bright Studio 共享完全一致的配色与排版令牌，消除任何“外挂 demo”割裂感。

## 4. 验证门禁与演进边界

- **后端自动化门禁**：新增 Dify 桥接集成测试，覆盖 `1001`/`1002`/`2001` 错误码、Scoped API Key 权限收口、`guest_user (L0)` vs `rf_eng (L2)` 真实 ACL 零越权、`metadata_condition` 不可提权校验、只读 OpenAPI 排除写接口校验、DSL YAML 结构完整性与 `/studio` 严格 CSP 响应头；
- **前端自动化门禁**：`web/` 纳入 CI，强制执行 `tsc --noEmit` 严格类型检查、`vitest run` 单元测试（SSE 解析、Dify API 契约、409 乐观锁）及静态产物的零内联 CSP 扫描；
- **大规模演进方向**：当企业同时接入多个低代码平台（Dify / Coze / n8n / 内部 Portal）时，可在 `src/boardops/integrations/` 下沿同一只读能力契约扩展适配器，写操作始终唯一收口至 BoardOps Harness HITL 网关。
