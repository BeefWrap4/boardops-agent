# BoardOps-Agent v7.0

[![CI](https://github.com/BeefWrap4/boardops-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/BeefWrap4/boardops-agent/actions/workflows/ci.yml)
[![Version](https://img.shields.io/badge/Version-v7.0.0-2563EB)](pyproject.toml)
[![Red-Team](https://img.shields.io/badge/Security%20Red--Team-30%2F30%20(100%25)-10B981)](docs/benchmarks.md#5-通用微内核路由基准--3030-企业安全红队)
[![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![React 19 + TS 5](https://img.shields.io/badge/UI-React%2019%20%2B%20TS%205%20Strict%20CSP-0EA5E9)](web/package.json)

**私有化、开箱即用的企业级 AI 研发与运维智能工作台（Self-Hosted Enterprise AI R&D & Ops Agent Workbench）。**

BoardOps-Agent 围绕**项目工作区（Project）**与**零业务硬编码插件微内核（`UniversalAgentLoop`）**构建，让研发、测试与运维工程师无需手写 `.env` 或修改代码，即可在本地或内网私有化接入自己的大模型供应商、私有文档知识库、离线日志包、Git 代码仓、CMSIS-SVD/YAML 寄存器字典以及真实 SSH / HTTP 设备网关，并在严格 HITL（Human-in-the-Loop）审批与企业级多租户隔离下完成日常排障与运维工作。

- **3 分钟零配置冷启动**：自动生成持久化 CSPRNG 实例密钥，首次访问自动进入 `/setup` 初始化管理员与模型供应商；生产环境默认洁净零演示数据，可选执行 `boardops seed-sample` 导入脱敏体验包。
- **单一严格 CSP React 19 工作台**：将对话排障（`/`）、项目空间（`/projects`）、知识库（`/knowledge`）、离线日志巡检（`/logs`）、Dify/MCP 集成（`/integrations`）与只读运营监控/IAM（`/admin`）统一为一套零内联、零外链的 TypeScript 单页应用。
- **完整 BYOD（Bring Your Own Data & Infra）能力**：在 UI 或 CLI 中直接管理 AES-256-GCM 加密的 OpenAI / MiniMax / Gemini / Ollama 模型配置、自定义文档集合（自动映射 Dify `knowledge_id`）、`.zip`/`.tar.gz`/`.log` 离线日志巡检、项目级寄存器与问题单、以及真实 `SSHCommandDriver` / `HTTPWebhookDriver` 南向执行器。
- **嵌入式与通信领域的官方一等插件包**：内置 `boardops-rag`（混合检索 + 多模态读图）、`boardops-diagnostics`（四类离线日志巡检 + 问题单多源取证 + 位域解码）、`boardops-rd-assist`（C 源码行号定位 + Git 回归追溯 + 调试补丁 HITL）与 `boardops-oam-ops`（并发会话池治理 + 受控 SSH/HTTP 执行 + 主备区防变砖换包），并支持 5 分钟扩展任意第三方插件与 Streamable HTTP MCP 服务。

---

## 3 分钟快速上手（无需手写 `.env`）

### 方式一：本地 CLI 一键启动（推荐个人 / 团队内网试用）

```bash
# 1. 安装运行依赖（Python 3.12 + uv）
uv sync --extra agent

# 2. 零配置安全启动并自动打开浏览器（首次访问自动跳转 /setup 完成管理员与模型初始化）
uv run boardops serve --open

# 3. （可选）如需先体验嵌入式/通信示例项目、样本文档与虚拟仿真沙箱，按需执行：
uv run boardops seed-sample
```

> 也可以直接通过模块入口调用：`uv run python -m boardops serve --open`。

### 方式二：Docker Compose 单机生产部署（零 `.env` 启动）

```bash
# 无需手动复制或编辑 .env；容器首次启动会自动在持久化卷 local_data 中生成 0600 权限的高熵密钥
docker compose up -d --build

# 浏览器打开 http://127.0.0.1:8008/setup 创建首位管理员并配置模型供应商（如宿主机 Ollama / OpenAI / MiniMax / Gemini）
```

### 方式三：13 容器分布式企业级集群部署

需要多副本无状态 API、PostgreSQL 16（26 张表 `FORCE RLS`）、Redis 8 Fail-Open、Elasticsearch 8.x / Qdrant、Kafka 3.9 KRaft 与 OpenTelemetry/Jaeger/Grafana 全栈观测时，请使用 `docker-compose.distributed.yml`：

```bash
cp .env.example .env  # 多副本模式请通过环境变量或 Secret Manager 显式注入一致的高熵密钥
docker compose -f docker-compose.distributed.yml up -d --build
```

---

## `boardops` CLI 工具链

BoardOps-Agent 内置零外部 CLI 框架依赖的一等命令行工具，适合个人终端日常排障、CI 流水线集成与批量数据导入：

| 命令 | 用途 | 常用示例 |
| :--- | :--- | :--- |
| `boardops serve` | 零配置启动安全实例（自动持久化密钥，首次访问引导至 `/setup`） | `uv run boardops serve --host 127.0.0.1 --port 8008 --open` |
| `boardops ingest` | 批量将本地单文件或文档目录增量解析入库至指定集合（自动生成 Dify `knowledge_id`） | `uv run boardops ingest ./docs --collection product-sop --security-level 1` |
| `boardops inspect` | **免启 Web 服务**，直接对单个日志、目录或 `.zip`/`.tar.gz` 压缩包执行确定性巡检（内置 Zip Slip 防护） | `uv run boardops inspect ./site_logs.zip --out report.md` |
| `boardops seed-sample` | 按需导入脱敏嵌入式/通信示例项目、YAML 寄存器、示例问题单与可选 `SimulatedLabDriver`（幂等） | `uv run boardops seed-sample` |
| `boardops status` | 查看当前数据目录的初始化状态、用户、项目、知识库、模型供应商与南向连接数量 | `uv run boardops status --json` |

所有持久化数据默认存放在 `./.local_data`（可通过 `--data-dir <path>` 覆盖），完全与仓库源码隔离。

---

## 统一工作台导航（React 19 + TypeScript 5 · 严格 CSP）

| 路径 | 功能模块 | 核心能力 |
| :--- | :--- | :--- |
| `/setup` | 首次启动引导向导 | 创建首位 `platform_admin` 管理员账号，可选配置首个大模型供应商（Ollama / OpenAI 兼容 / MiniMax / Gemini） |
| `/`（别名 `/studio`） | 对话式 Agent 排障工作台 | 顶部全局项目选择器、强类型 SSE 流式推理、安全 Markdown + 引用高亮、原生 HITL 审批接管、事件账本回放与分叉、Markdown 会话导出、插件配置乐观锁 |
| `/projects` | 项目工作区管理 | 按项目隔离 Git 代码仓、关联知识库集合、BYOD 上传 CMSIS-SVD XML / YAML 寄存器字典、自定义问题单 CRUD、南向设备连接（SSH / HTTP Webhook / 可选仿真沙箱）管理 |
| `/knowledge` | 私有知识库管理 | 创建/删除文档集合（带 L0–L2 密级与部门 ACL）、拖拽上传 PDF/Word/Markdown/Excel/PPTX/RST、自动映射 Dify External Knowledge `knowledge_id`、实时查看切片数与检索状态 |
| `/logs` | 离线日志巡检中心 | 上传 `.log`/`.txt`/`.zip`/`.tar.gz` 日志包（Zip Slip + 炸弹防护）、一键噪音折叠、内存泄漏趋势与黑匣子异常定位、外源提示词注入污点标记、一键带入对话深挖 |
| `/integrations` | Dify 与外部 MCP 集成台 | 在线联调 Dify External Knowledge API（`POST /integrations/dify/retrieval`）、导出只读 OpenAPI 3.1 与 Chatflow DSL、管理动态 Streamable HTTP MCP 服务 |
| `/admin` | 严格只读运营监控与治理 | 实时实例运行 KPI 与纯 SVG 时序趋势图、AES-GCM 动态模型供应商热管理与连通性测试、审计日志、以及严格监控/执行分离的静态 IAM 治理（全页零代审批按钮） |

---

## Bring Your Own Data & Infra（自带数据与基础设施）

1. **动态加密模型供应商**：在 `/setup` 或 `/admin` 直接增删改测试 OpenAI 兼容、MiniMax、Gemini、Ollama/vLLM 供应商，API Key 使用实例主密钥经 AES-256-GCM 加密落盘，保存后立即热生效且支持自动 Fallback。
2. **项目级隔离（`Project`）**：在 `/projects` 为每个产品线/研发团队创建独立项目，绑定专属本地 Git 仓库路径、知识库集合、CMSIS-SVD/YAML 寄存器定义、自定义问题单与南向连接；在顶部栏切换项目后，Agent 会话自动继承该项目上下文。
3. **真实南向设备驱动（Hexagonal `SouthboundDriver` SPI）**：
   - `SSHCommandDriver`：基于非交互 `ssh` 子进程与并发会话租约池（`SessionLeasePool`），强制 `BatchMode=yes`、StrictHostKeyChecking、Shell 元字符与只读命令白名单校验，私钥仅在 `0600` 临时文件中短驻并在执行后覆写擦除。
   - `HTTPWebhookDriver`：基于共享 `net_guard` 的 DNS-Pinned SSRF Fail-Closed 校验，支持 Bearer / Basic / Header Token 加密凭据调用真实内网网管或运维 API。
   - `SimulatedLabDriver`：仅在用户显式配置或运行 `boardops seed-sample` 时挂载，彻底与生产默认路径解耦。
4. **Dify 企业级双轨桥接**：低代码团队可直接使用 Dify 编排常规问答并通过 `POST /integrations/dify/retrieval`（含服务端前置 ACL）检索本平台知识库；一旦命中高危变更或复杂跨源排障，确定性升级至 BoardOps 工作台完成 HITL 审批闭环（详见 [ADR-11](docs/adr_workflow_vs_harness.md) 与 [integrations/dify/README.md](integrations/dify/README.md)）。

---

## 企业级安全与架构保障

- **内核级多租户隔离**：统一 `StorageRepository` 协议覆盖 SQLite（单机）与 PostgreSQL 16（分布式 **26 张多租户表全部 `ENABLE + FORCE ROW LEVEL SECURITY`** + `NOSUPERUSER NOBYPASSRLS`）。
- **零信任鉴权与凭据安全**：PBKDF2 密码哈希 + `HttpOnly` Cookie / HS256 JWT / Scoped `bops_live_*` API Key + 可选 OIDC RS256 JWKS；用户支持自助修改密码；模型供应商、MCP 与南向设备凭据均以绑定租户 AAD 的 AES-256-GCM 密文存储。
- **严格前端与传输防护**：全站严格 CSP（`script-src 'self'; style-src 'self'; frame-ancestors 'none'`），前端零 `dangerouslySetInnerHTML`、零内联样式与外链 CDN；所有出站 HTTP 均经 DNS-Pinned SSRF 防护；文档/寄存器/日志上传强制魔数、反 XXE、反 YAML 别名炸弹与 Zip Slip 校验。
- **监控与执行严格隔离**：`/admin` 面板零代审批按钮；所有写/破坏性工具统一经 `PolicyHookEngine` 与 HITL 审批门控；30 项自动化企业安全红队测试 `100%` 阻断。

---

## 项目目录结构

```text
boardops-agent/
├── pyproject.toml                       # v7.0.0 包元信息与 `boardops` CLI 脚本入口
├── Dockerfile / Dockerfile.distributed  # 非 root 生产镜像（内置 git + openssh-client + uv）
├── docker-compose.yml                   # 零配置单机生产编排（.env 可选 + Qdrant + 持久化卷）
├── docker-compose.distributed.yml       # 13 容器分布式企业编排（PG16/Redis8/Kafka/MCP/OTel）
├── src/boardops/
│   ├── cli.py / __main__.py             # 一等 CLI 工具链（serve / ingest / inspect / seed-sample / status）
│   ├── api/                             # FastAPI 主装配 (main.py)、契约 (schemas.py) 与 7 业务域路由 (routers/)
│   ├── auth/                            # JWT / API Key / OIDC JWKS 鉴权、五维 RBAC 与子代理降权
│   ├── harness/                         # 零业务硬编码插件微内核（UniversalAgentLoop / ToolHub / MCPHub / Spill / Compaction）
│   ├── drivers/                         # 六边形南向设备 SPI（SSHCommandDriver / HTTPWebhookDriver / SimulatedLabDriver）
│   ├── plugins_builtin/                 # 官方内置领域插件适配器（与微内核严格解耦）
│   ├── rag/                             # 多格式/3级级联解析、BYOD 知识库服务 (kb_service.py)、ES 8.x / Qdrant / BM25 混合检索
│   ├── tools/                           # 离线日志巡检与上传防护、CMSIS-SVD/YAML 寄存器加载器、问题单取证、位域解码与 MCP 服务
│   ├── ops/                             # 自动持久化实例密钥、SQLite / PG16 (26 表 FORCE RLS) 仓储、FinOps 配额、SIEM 审计与实时指标
│   ├── llm/                             # 统一多模型客户端（原生 Function Calling、热重载动态供应商与自动 Fallback）
│   ├── integrations/                    # Dify External Knowledge API 与只读 OpenAPI 3.1 桥接
│   └── workers/                         # Kafka 告警风暴聚合与 Outbox/DLQ 异步入库 Worker
├── plugins/                             # 声明式官方领域插件包（rag / diagnostics / rd-assist / oam-ops）
├── web/                                 # 统一 React 19 + TypeScript 5 + Vitest 前端源码（构建至 ui/static/studio/）
├── integrations/dify/                   # 可直接导入 Dify 的 Chatflow DSL 与配置说明
├── eval/                                # 自动化基准评测、30 项安全红队脚本与离线报告渲染器 (render_benchmark_report.py)
├── tests/                               # 全量后端自动化测试套件（微内核、RLS、安全加固、CLI、BYOD 与产品化契约）
└── docs/                                # 架构文档、ADR 选型记录与离线基准实测报告
```

---

## 延伸文档与实测基准

- 📊 **完整离线基准实测报告与历史演进（v1.0–v7.0）**：[docs/benchmarks.md](docs/benchmarks.md)（含 116K ES 8.x vs Qdrant、300Q RAG 消融、90Q `Pass^3`、SFT→DPO、vLLM C=32 压测、13 容器混沌演练与 30/30 红队）
- 📘 **工程架构深度复盘（9 大权衡与踩坑）**：[docs/architecture_deep_dive.md](docs/architecture_deep_dive.md)
- 📐 **ADR-10：十万级检索引擎选型与 116K 实测**：[docs/adr_retrieval_engine.md](docs/adr_retrieval_engine.md)
- 🧭 **ADR-11：Dify 低代码前置与微内核双轨协同**：[docs/adr_workflow_vs_harness.md](docs/adr_workflow_vs_harness.md)
- 🔌 **5 分钟第三方插件与外部 MCP 开发指南**：[docs/PLUGIN_DEVELOPMENT.md](docs/PLUGIN_DEVELOPMENT.md)
- 🧩 **Dify 企业级接入指南与 Chatflow DSL**：[integrations/dify/README.md](integrations/dify/README.md)
- 📒 **完整工程实操与里程碑日志**：[docs/experiment_log.md](docs/experiment_log.md)

---

## 开发与验证

```bash
# 安装全部开发与可选依赖
uv sync --extra dev --extra rerank --extra agent --extra distributed

# 后端静态检查与全量回归测试
uv run ruff check src tests eval scripts examples
uv run pytest -q

# 前端类型检查、严格 CSP 产物构建与 Vitest 单测
cd web && npm run build && npm test

# 按需生成离线基准静态 HTML 报告（不依赖运行中的服务）
uv run python eval/render_benchmark_report.py
```
