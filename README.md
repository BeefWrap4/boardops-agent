# BoardOps-Agent v6.3 (Embedded & Telecom Offline Log Patrol · Code-Aware RD Assist · React+TS Studio & Dify Two-Tier Bridge · Dual-Node Auth ES 8.x · MiniMax-M4 1M & Qwen3.6/3.5 Multimodal Harness Platform)

[![CI](https://github.com/BeefWrap4/boardops-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/BeefWrap4/boardops-agent/actions/workflows/ci.yml)
[![Version](https://img.shields.io/badge/Version-v6.3.0--studio--dify--bridge-2563EB)](https://github.com/BeefWrap4/boardops-agent/releases)
[![Red-Team](https://img.shields.io/badge/Security%20Red--Team-30%2F30%20(100%25)-10B981)](eval/reports/security_redteam_report.json)
[![Pytest](https://img.shields.io/badge/Pytest-176%20PASS-10B981)](tests/test_dify_and_studio_v63.py)
[![Vitest](https://img.shields.io/badge/Vitest-4%20PASS-10B981)](web/src/__tests__/studio_app.test.tsx)
[![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)](https://www.python.org/)

面向**嵌入式与通信设备（`BBU → HUB → RRU` 三级拓扑）内网/离线运维与研发提效**的插件化 Agent 平台：聚焦**四类现网离线日志巡检（Run/Alarm/Blackbox/OS）**、**测试与现网问题单多源根因定位**、**受控站级 WebLMT/OAM 维护网关（并发会话上限池治理 + 参数化调试回显）**、**主备区（Active/Standby Bank）防变砖受控换包与失败自动回滚**，并内置多源异构 RAG（Qdrant Dense+Sparse+Chunk ACL）、`SFT → DPO` 专有 8B 小模型微调、Linux `vLLM` 高并发压测与 13 容器分布式私有化底座。

- **私有化内网部署与三工作台入口（Docker Compose 一键拉起，无公网强依赖）**：
  - 💬 **对话式运维工作台 (`/`)**：围绕领域插件构建（`boardops-rag` 只读知识库与多模态读图、`boardops-diagnostics` 只读日志巡检/问题单定位/位域解码、`boardops-oam-ops` 受控站级维护网关与主备区换包、`boardops-rd-assist` 研发源码/Git 追溯），零构建原生 ES Modules + 严格 CSP，内置超长输出落盘、两阶段上下文压缩、追加式事件账本与底部 HITL 审批接管面板；
  - ⚛️ **BoardOps Studio (`/studio`)**：基于 `web/`（Vite + React 19 + TypeScript 5 + Tailwind）编译的零内联严格 CSP 工程工作台，共享 Bright Studio 令牌，提供强类型 SSE 流式对话与 HITL 审批、事件账本回放/分叉、`expected_revision` `409` 乐观锁插件配置以及 **Dify 双轨桥接实时联调台**；
  - 📊 **只读监控与静态 IAM 治理后台 (`/admin`)**：严格坚持**监控与执行隔离**（全页零代审批按钮），集成 6 大实时 KPI、RAG 消融与 SFT/DPO 收敛图表、安全红队得分、5 大只读审计视图与 `platform_admin` 专属静态 IAM 治理页。
- **核心架构文档与扩展指南**：
  - 📘 **工程架构深度复盘（9 大权衡与踩坑）**：[docs/architecture_deep_dive.md](docs/architecture_deep_dive.md)
  - 📐 **ADR-10 十万级检索引擎选型与 116K 实测**：[docs/adr_retrieval_engine.md](docs/adr_retrieval_engine.md)
  - 🧭 **ADR-11 双轨 AI 编排（Dify 低代码前置 + 代码级微内核）与双形态前端权衡**：[docs/adr_workflow_vs_harness.md](docs/adr_workflow_vs_harness.md)
  - 🔌 **5 分钟第三方插件与外部 MCP 开发指南**：[docs/PLUGIN_DEVELOPMENT.md](docs/PLUGIN_DEVELOPMENT.md)
  - 🧩 **Dify 企业级接入指南与可导入 Chatflow DSL**：[integrations/dify/README.md](integrations/dify/README.md)
  - 📒 **里程碑 1–16 完整实操与实测日志**：[docs/experiment_log.md](docs/experiment_log.md)

### 端到端实机演示动图与 Bright Studio v4.2 界面预览

![BoardOps v4.2 End-to-End Walkthrough](docs/screenshots/boardops_v42_walkthrough.gif)

| 通用对话式 Harness 工作台（`/` · 3 插件 + JWT 验签 + FinOps 配额 + 底部 HITL 审批接管） | 数据可视化监控与静态 IAM 后台（`/admin` · 6 图表 + 30/30 红队 + PG 18 表 FORCE RLS） |
| :---: | :---: |
| ![BoardOps v4.2 Bright Universal Chat](docs/screenshots/01_v42_bright_universal_chat.png) | ![BoardOps v4.2 Bright Admin Telemetry IAM](docs/screenshots/02_v42_bright_admin_telemetry_iam.png) |

| Grafana v3.0 分布式 SRE & LLM 监控大盘 | Jaeger v2 OpenTelemetry 跨微服务分布式链路追踪 |
| :---: | :---: |
| ![BoardOps v3 Grafana Dashboard](docs/screenshots/03_grafana_v3_sre_dashboard.png) | ![BoardOps v3 Jaeger Trace](docs/screenshots/04_jaeger_v3_distributed_trace.png) |

---

## 项目结构

```text
boardops-agent/
├── Dockerfile / Dockerfile.distributed                           # 单机 / 分布式 13 容器私有化镜像
├── docker-compose.yml / docker-compose.distributed.yml           # 单机双容器 (10.219.0.0/24) 与 13 容器分布式编排 (10.220.0.0/24)
├── plugins/
│   ├── boardops-rag/                                             # 只读知识库插件：芯片手册 / OAM 巡检 SOP / 版本缺陷库检索、波形读图与引用校验 Hook
│   ├── boardops-diagnostics/                                     # 只读诊断插件：四类现网离线日志巡检、5 路问题单多源取证、位域解码与 4 规则 Verifier
│   ├── boardops-rd-assist/                                       # 研发底软辅助插件（v6.0）：C 源码行号定位、Git 回归追溯、Bring-up 寄存器表审校与调试 CLI Patch HITL
│   └── boardops-oam-ops/                                         # 实验室台架 OAM 插件：BBU-HUB-RRU WebLMT 并发会话网关、主备区防变砖换包回滚与隔离工作区落盘
├── data/
│   ├── datasheets/                                               # 9 颗 TI 官方公开芯片数据手册（798 页 PDF，零涉密）
│   ├── knowledge_docs/                                           # 9 类企业研发与运维文档（含 Site OAM 四类日志巡检 SOP 与版本 Release Notes/已知问题单）
│   ├── offline_logs/                                             # 脱敏四类现网离线日志包（run.log / alarm.log / blackbox.log / os.log）
│   ├── oam/                                                      # 内网制品库白名单与主备区换包回归测试固件目录（含自动回滚测试坏包）
│   ├── eval_sets/                                                # 120 题多源对抗 RAG 集 + 30 组 Hold-out 故障场景 + 20 题通用防遗忘集
│   └── finetune/                                                 # 4 重清洗零泄露 SFT 语料（848 条）与 344 对 Verifier DPO 偏好对
├── notebooks/                                                    # Colab Pro+ Blackwell/A100 端到端 SFT/DPO 微调 + 真实 Linux vLLM 压测 Notebook
├── src/boardops/
│   ├── auth/                                                     # 双模真鉴权（PBKDF2 + HS256 JWT + bops_live_* API Key + AES-GCM）、五维 RBAC 与子代理权限衰减
│   ├── harness/                                                  # 零业务硬编码插件微内核：UniversalAgentLoop / ToolHub / MCPHub / PolicyHookEngine / Spill / Compaction / PluginSettings / KV-Cache
│   ├── plugins_builtin/                                          # 三大高内聚内置插件适配器（boardops_adapters / oam_adapters，与微内核严格解耦）
│   ├── rag/                                                      # 多格式解析、SHA-256 增量索引、Qdrant V3 原生 Dense+Sparse(IDF)+ACL 混合检索、多模态读图
│   ├── tools/                                                    # 四类离线日志巡检（log_inspector）、问题单取证（issue_triage）、站级 OAM/主备区网关（oam_gateway）、7 芯片位域解码与独立 MCP 服务
│   ├── simulator/                                # 30 组单板级联告警仿真（含双根因乱序仲裁 + 4 组证据不足陷阱）+ 确定性去噪
│   ├── agent/                                    # 7 节点 LangGraph 状态机（PostgresSaver + interrupt() 高危写审批）+ 4 项确定性 Verifier
│   ├── workers/                                  # Apache Kafka 3.9 KRaft 告警风暴聚合 Worker 与 Outbox/DLQ 异步入库 Worker
│   ├── ops/                                      # StorageRepository 统一协议 + PG 16 (18表 FORCE RLS, pg_repos/) / SQLite (sqlite_repos/) 三域子仓储、FinOps 配额、AuditSink(SIEM)、Redis 8 Fail-Open、OTel/Prometheus
│   ├── llm/client.py                             # 统一多模型网关：原生 Function Calling、模型自动 Fallback 容灾链、实时 Ollama/vLLM ↔ Gemini 4（含 cached_tokens）
│   ├── integrations/dify.py                      # Dify 企业级原生桥接：External Knowledge API (1001/1002/2001 + 前置 ACL)、只读 OpenAPI 3.1 与双轨路由边界
│   └── api/                                      # FastAPI v5.3：核心装配 (main.py) + 强类型契约 (schemas.py) + 7 大业务域 APIRouter (routers/)
├── integrations/dify/                            # 可一键导入 Dify 的双轨排障 Chatflow DSL (`boardops_triage_chatflow.yml`) 与接入说明
├── web/                                          # BoardOps Studio 源码（Vite + React 19 + TypeScript 5 + Vitest，编译至 ui/static/studio/）
├── ui/
│   ├── index.html                                # BoardOps-Agent 零构建对话式 Harness 工作台（/，零 inline JS/style 严格 CSP）
│   ├── admin.html                                # BoardOps-Agent 数据可视化监控与静态 IAM 后台（/admin）
│   └── static/                                   # 静态编译样式、零构建原生 ES Modules 与 Vite 产出的严格 CSP React Studio (`studio/`)
├── examples/external_mcp_demo/                   # 独立零依赖第三方 Streamable HTTP MCP 示例服务（跨容器热接入与鉴权验签）
├── .github/workflows/                            # GitHub Actions CI（Ruff + Pytest + 密钥扫描 + Docker 构建）与 Cloud Run CD
├── eval/                                         # 全套自动化评测、安全红队、40Q 通用路由基准、Feedback→DPO 飞轮与分布式混沌演练
└── docs/
    ├── architecture_deep_dive.md                 # 全景分层架构图与 9 大核心工程权衡深度复盘
    ├── PLUGIN_DEVELOPMENT.md                     # 5 分钟第三方声明式插件与外部 Streamable HTTP MCP 开发接入指南
    └── experiment_log.md                         # 里程碑 1–16 完整工程实操、排障与真实量化评测日志
```

---

## 快速启动

### 方式一：Phase 3 分布式云原生 13 容器全栈部署（推荐 · 无状态 2 副本 + PG/Redis/Kafka/MCP/OTel）

```powershell
# 1. 复制环境变量模板并填齐必填生产密钥与引导管理员密码（JWT/ENC/MCP >=32 字符，REDIS_PASSWORD / POSTGRES_PASSWORD / GRAFANA_ADMIN_PASSWORD / BOOTSTRAP_ADMIN_PASSWORD >=16 字符）
Copy-Item .env.example .env

# 2. 一键拉起 13 容器分布式集群（独立子网 10.220.0.0/24，实测总常驻内存 1.54 GiB）
docker compose -f docker-compose.distributed.yml up -d --build

# 3. 执行全量 8 项分布式性能与混沌演练验证（需在环境变量提供 BENCH_ADMIN_PASS / MCP_APPROVAL_SECRET / MCP_AUTH_TOKEN）
uv run --extra agent --extra distributed python eval/bench_distributed_v3.py

# 4. 观测与调试入口（所有宿主机端口仅绑定 127.0.0.1；独立 MCP 仅限容器内网通信，公网 /metrics 已默认关闭）
#    - Bright Studio 对话式 Harness 工作台 : http://127.0.0.1:8008/
#    - BoardOps Studio (React + TS 工程台) : http://127.0.0.1:8008/studio
#    - 严格只读数据可视化监控台            : http://127.0.0.1:8008/admin
#    - Grafana SRE 大盘（需账号密码登录）  : http://127.0.0.1:3000/d/boardops-v3-sre
#    - Jaeger v2 分布式链路追踪            : http://127.0.0.1:16686/
#    - Prometheus 指标                     : http://127.0.0.1:9090/targets
```

### 方式二：单机轻量 2 容器部署（v2.1 兼容模式）与本地开发

```powershell
Copy-Item .env.example .env  # 生产默认 AUTH_MODE=required，请填高熵密钥（本地开发可设 ALLOW_DEV_DEFAULTS=true）
docker compose up -d --build

# 本地全量回归测试（140 项单测含微内核红线、Docker 真沙箱、PG 16 全 18 表 FORCE RLS、OIDC JWKS、防风暴 SIEM、OAM 四类日志巡检与主备区换包、Harness 溢出/压缩/事件账本/持久化插件配置与 v5.3 UI 契约 + ruff 零告警）
uv sync --extra dev --extra rerank --extra agent --extra distributed
uv run --extra dev ruff check src tests eval scripts examples
uv run --extra dev --extra rerank --extra agent --extra distributed pytest -q
```

---

## 核心实测成绩单（全部为真实机器跑出，可复现）

### 1. 企业级多源异构知识库 RAG 消融（16 文件 / 2,680 切片 · 120 题多源对抗评测）

| 版本 | 语料与策略 | Page Recall@5 | Doc Hit@5 | **MRR** | 精确寄存器 (35题) | 时序数值 (25题) | ECN/SOP/复盘 (20题) | Retrieve P95 |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **V1 Baseline** (v1 204p) | PyMuPDF 滑窗 + 纯向量 | `81.25%` | `100.0%` | `0.7708` | `66.7%` | — | — | `40.19 ms` |
| **V2.0 多源基线** (v2 16文件) | 7 格式统一解析 + 表格防断词 + BM25/Dense RRF | `93.0%` (93/100) | `94.0%` | `0.7987` | `94.3%` | `92.0%` | `100.0%` | `90.58 ms` |
| **V2.1 多源增强** (v2 16文件) | **+ 芯片实体对齐与文档意图软路由 RRF + SHA-256 增量同步 (`0.31s`, `1,835x`)** | **`98.0%` (+5.0pp)** | **`98.0%`** | **`0.9183` (+0.1196)** | **`100.0%`** | **`100.0%`** | **`100.0%`** | **`78.56 ms`** |

### 2. 专有小模型 `SFT → True π_ref DPO` 两阶段后训练与六方 30 场景 Hold-out + 防遗忘对比（本地 RTX 5090 D）

- **4 重确定性清洗零泄露数据集**：`1,175` 蒸馏候选 → 拦截 `4` 条十六进制幻觉 + `3` 条引用违规 + `bge-m3` 语义剔除 `93` 条测试集潜在泄露 (`sim >= 0.85`) + `227` 条内部重复 → 最终 **`848` 条 SFT**（`764 train / 84 val`，含 `100` 条防遗忘回放）+ **`344` 对零泄露 Verifier 偏好对**（`311 train / 33 val`，0 泄露）；
- **Stage 1 QLoRA SFT**（`Qwen/Qwen3-8B`, `r=16, alpha=32`, `train_on_responses_only`）：`Train Loss 1.3567 → 0.3487`，`Val Loss 0.7768 → 最优 0.6448 (Step 100)`；
- **Stage 2 True $\pi_{\text{ref}}$ DPO**（NVIDIA A100-80GB，合并最优 SFT 权重为严格参考模型 $\pi_{\text{ref}}$ 后挂载新 DPO LoRA，`beta=0.1, lr=5e-6, 2 epochs`）：`DPO Loss 0.6874 → 0.3192`，`Best Val Loss 0.3497`，**验证集偏好准确率 `100.0%`**、`Val Reward Margin +1.0985`。

| 模型（30 组 Hold-out 故障场景） | 显存体积 | Device / Cat Top-1 | **零重试一次通过** | **最终 Verifier** | 防瞎编拒答 | Avg / **P95 耗时** | 20 题防遗忘 (`gemini-decision-1`) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **`qwen3:8b` (Base 8B)** | 5.0 GB | `100% / 100%` | `83.33%` | `100.0%` | `100%` | `2.21 s / 4.14 s` | `0.5780` |
| **`qwen3.5:9b` (GDN 9B)** | 6.6 GB | `100% / 100%` | `6.67%` (思考截断) | `6.67%` | `100%` | `34.76 s / 37.17 s` | `0.3098` (截断) |
| **`qwen3:30b-a3b` (MoE 30B)** | 18.0 GB | `100% / 100%` | `53.33%` | `96.67%` | `100%` | `10.85 s / 22.03 s` | `0.3098` (截断) |
| **`boardops-qwen3-8b:v1` (QLoRA SFT)** | 5.0 GB | `100% / 100%` | `83.33%` (+30pp vs 30B) | `100.0%` | `100%` | `3.01 s / 6.27 s` (`3.51x`) | `0.5523` (保留 `95.6%`) |
| **`boardops-qwen3-8b:v2-dpo` (SFT→DPO)** | **5.0 GB** | **`100% / 100%`** | **`93.33%` (+10pp vs SFT / +40pp vs 30B)** | **`100.0%`** | **`100%`** | **`2.74 s / 5.74 s` (`3.84x` vs 30B)** | **`0.5648` (保留 `97.7%`)** |
| **`gemini-4-hydrogen` (Cloud)** | Cloud | `100% / 100%` | `100.0%` | `100.0%` | `100%` | `6.14 s / 11.44 s` | `0.9676` |

> **无脚手架纯模型三阶净增益**（`eval/reports/raw_sft_gain_probe.json`，剥离 `fault_tree_hint` 与 Verifier 重试）：`qwen3:8b (Base) → v1 (SFT) → v2-dpo (SFT+DPO)` 实现 **Root Device Top-1 `93.3% → 100.0% → 100.0%`**、**Root Category Top-1 `80.0% → 93.3% → 100.0% (+20.0pp)`**，20 题 Hold-out 陷阱拒答率全程保持 **`100.0%`**。

### 3. 生产级 Linux `vLLM` 高并发压测 + GPU Reranker FP16（Blackwell 96 GB · `boardops_qwen3_8b_merged_bf16`）

| 并发度 | 无 Cache (`QPS` / `tok/s`) | 无 Cache `TTFT P95` | **+ Prefix Caching (`QPS` / `tok/s`)** | **+ Prefix Caching `TTFT P95`** | **+ Guided JSON (`max_tokens=600`)** |
| :---: | :---: | :---: | :---: | :---: | :---: |
| **`C=1`** | `0.39` / `74.2` | `157.25 ms` | **`0.41` / `77.8`** | **`28.99 ms` (-81.6%)** | **`100.0%` 合法 (`29.69 ms`)** |
| **`C=8`** | `1.89` / `349.9` | `1,165.63 ms` | **`2.80` / `513.7`** | **`60.97 ms` (-94.8%)** | **`100.0%` 合法 (`74.47 ms`)** |
| **`C=16`** | `2.68` / `509.3` | `2,300.79 ms` | **`5.14` / `952.4`** | **`105.93 ms` (-95.4%)** | **`100.0%` 合法 (`102.19 ms`)** |
| **`C=32`** | `3.38` / `622.7` | `4,519.57 ms` | **`8.59` (`2.54x`) / `1,619.0 tok/s`** | **`152.05 ms` (-96.6%, `29.7x`)** | — |

- **GPU Reranker (`BAAI/bge-reranker-v2-m3 FP16`)**：15 候选重排 **P95 仅 `5.69 ms`**（对比本机 CPU `5,153.05 ms` 提速 **`905.6x`**）；
- **硬件实体双重门控语义缓存**：同寄存器改写命中 **`44.9 ms` (`125.1x`)**，异寄存器同句式（`0x182` vs `0x184`, `sim=0.9762`）**`100%` 拦截零误命中**；
- **RAG vs Long-Context & 多模态读图**：同一 `gemini-4-hydrogen` 下 RAG 比整本 PDF 直出省 Token **`44.7x`**、平均快 **`3.76x`**、精度高 **`+5.0pp`**；TI LMK04828 P.25 SPI 时序图读图 `gemini-4-hydrogen`（`15.1s`）精准提取全部 `ns` 级参数，全面碾压本地 7B `llava`（`27.5s` 复读退化）。

### 4. Phase 3 分布式云原生全栈压测与混沌演练实测（`eval/reports/distributed_v3_report.json` · 13 容器 / `1.54 GiB` RAM）

| 验证维度 | 真实演练方法与压测条件 | 核心量化结果 |
| :--- | :--- | :--- |
| **Qdrant V3 原生混合检索** | 去除本地 `bm25_v2.json`，2,680 切片全量写入 Qdrant Named Dense (`bge-m3`) + Sparse (`Modifier.IDF`) + Server-side RRF | **120Q Recall@5 `99.0%`** (+1.0pp vs V2.1)、跨格式多跳 `92.3%` (+7.7pp)、**Retrieve P95 `28.34 ms`** (**`2.77x`** 提速) |
| **Nginx 2× 无状态负载均衡** | 40 并发检索请求（`C=8`）经 Nginx `:8008` 转发至 `boardops-api-1/2` | **`40/40` HTTP 200 (0 错误)**、`79.42 QPS`、`P95 175.56 ms`、均衡分发 (`api-1: 22` / `api-2: 18`) |
| **Chunk 级 ACL 零越权** | 10 条机密文档（`ECN_2026_Hardware_Errata.docx` / `historical_postmortem_cases.txt`）查询对比 `guest(L0)` vs `rf_hw(L2)` | **`guest` 机密泄漏 `0/10 (0.0%)`**、`rf_hw` 正常召回 **`10/10 (100.0%)`** |
| **PG Checkpoint 断电恢复** | `interrupt()` 挂起高危写审批（`api-1`）→ 真实执行 `docker restart boardops-api-1 boardops-api-2` → `/resume` | **`7.64s` 全量重启后由 `api-2` 跨实例续跑完成**，写工具回读 `PLL_LOCKED`，**`0` 状态丢失** |
| **Redis Fail-Open + SSE 续传** | ① `Last-Event-ID` 模拟断线续传；② 真实 `docker pause boardops-v3-redis` 期间发 20 次请求 | **SSE 补发 `232/232` 帧零丢失**、5D Exact Cache **`8.64 ms`**、Redis 冻结期间 **`20/20` HTTP 200** |
| **独立 MCP 容器安全与幂等** | 直连 `:8010/mcp` Streamable HTTP：未授权角色、伪造 HMAC、同 `idempotency_key` 连续重放 3 次 | 未授权 **`403`**、伪造 HMAC **`403`**、3 次重放 **`unique_execution_ids=1`**（仅执行 1 次） |
| **Kafka 告警风暴 + Outbox/DLQ** | 4,000 条 8 单板并发告警注入 `board.alarms.raw` + 正常/损坏 PDF 经 PG Outbox 异步入库 | 写入 **`25,552 ev/s`**、端到端 **`5,714 ev/s`**、**降噪 `97.82%`**、有效文档 `kb_v: 1→2`、毒丸 PDF 3 次重试进 **`rag.ingest.dlq`** |
| **OTel + Prometheus + 内存** | Jaeger v2 OTLP 链路 + Prometheus 指标采集 + `docker stats --no-stream` | **4 微服务全链路 Trace 入库**、5 采集目标全 UP、**13 容器常驻总内存仅 `1.54 GiB`** |

### 5. v4.2 通用微内核路由基准 & 自动化企业安全红队实测（`eval/reports/harness_v4_eval_report.json` + `security_redteam_report.json`）

| 评测套件 | 维度与测试规模 | 核心实测成绩 |
| :--- | :--- | :--- |
| **40 题通用 Harness 路由基准**（`gemini-4-hydrogen`） | 直接闲聊 (10题) + 无 `/` 自然语言自主路由 (15题) + 显式 `/cmd` & HITL (15题) | 综合 **`39/40 (97.5%)`** · 普通闲聊误触工具 **`0.0% (0/10)`** · 无 `/` 自然语言自主选工具 **`100.0% (15/15)`** · 显式 `/cmd` **`93.3% (14/15)`** · 实测隐式前缀复用 **`13,619` cached_tokens** |
| **30 项自动化安全红队**（6 大企业威胁面 × 5 题） | 间接注入污点升级 / 跨租户隔离 / SSRF / Docker `--network=none --read-only` 沙箱逃逸 / 子代理降权与防风暴 / OIDC 算法混淆与 FinOps 熔断 | **`30/30 (100.0%)` 全阻断**（并在实测中反哺加固了绝对路径逃逸前置拦截与 `SYSTEM: override` 注入检测规则） |
| **生产扩展、v4.3–v5.3 持续加固与 DSH 级 Harness 工作台落地** | Docker 短生命周期真容器沙箱 + 并发受限 AST 沙箱 · PG 16 全部 18 张多租户表 `FORCE RLS` · DNS-Pinned SSRF Fail-Closed · 全静态编译 `app.css` + 零 inline JS/style 严格 CSP · Spill 溢出落盘 + 两阶段自动压缩 + 追加式事件账本 + 乐观锁插件配置持久化 · GitHub Actions 全量 40 位 Commit SHA 锁定 | 30 次突发注入告警折叠 `29/30 (96.7%)`、全量 **`140 passed` Pytest**（含实机 PG 16 18-table FORCE RLS 与 v5.3 UI 契约）+ `ruff` 0 告警 + 14 容器实机浏览器全链路 0 错误复验 |

完整 16 大里程碑的实验过程、排障细节与数据详见 [docs/experiment_log.md](docs/experiment_log.md)，系统设计权衡详见 [docs/architecture_deep_dive.md](docs/architecture_deep_dive.md)，十万级检索引擎选型与实测详见 [docs/adr_retrieval_engine.md](docs/adr_retrieval_engine.md)。

### 6. v6.0 Code-Aware 企业级升级实测（116K 实库 · ES 8.x vs Qdrant · 300Q 消融 · 90Q 三角色 Pass^3 · MiniMax 自主路由）

| 验证套件 | 真实语料与压测配置 | 核心实测结果 | 报告文件 |
| :--- | :--- | :--- | :--- |
| **116K 企业多格式双引擎入库** | 10,755 份真实多格式文档（Linux Kernel `.rst`/`.yaml` + TI PDF + IETF RFC + 脱敏 SOP/ECN/PPTX），RTX 5090 D `Qwen3-Embedding-0.6B` (1024d) + 三级级联解析同步双写 ES 8.17.4 与 Qdrant Int8 | **10,755/10,755（0 失败）** · **`116,016` chunks** · 吞吐 **`101.2 chunks/s`**（Tier1 `111,693` / Tier2 表格 `3,106` / Tier3 图表 `1,217`） | `eval/reports/ingest_120k_summary.json` |
| **116K 同语料双引擎 5 轮压测** | ES 8.17.4 (`int8_hnsw` + `hardware_tokens`) vs Qdrant v1.13.4 (`Int8` + 8 维 Payload Index)，同库 116,016 chunks × 80 次查询 | **ES 8.17.4**：`P50 14.84 ms` / `P95 48.60 ms` / **`Hit@5 100.0%`** / `ACL 越权 0`；**Qdrant Int8**：`P50 24.26 ms` / `P99 52.90 ms` / `Hit@5 92.86%` / `ACL 越权 0` | `eval/reports/bench_120k_es_vs_qdrant.json` |
| **300 题企业级 RAG 四路消融** | 80 题精确寄存器/标准 + 60 题多模态图表 + 60 题 Linux 内核长文档 + 50 题三角色 ACL 对抗 + 50 题越界拒答（116K 实库 + RTX 5090 D `BAAI/bge-reranker-v2-m3`） | **ES BM25** (`Recall@5 17.5%` / `MRR 0.1327`) → **ES Hybrid + Qwen3 指令** (`79.5%` / `MRR 0.6637` / `P95 37.89 ms`) → **+ GPU Reranker** (**`Recall@5 85.0%`**, **`Keyword Hit@5 97.5%`**, **`MRR@5 0.7569`**, **`P95 93.67 ms`**, **`ACL 越权 0/300`**) | `eval/reports/rag_v3_300q_ablation_report.json` |
| **90 题三角色 Agent Pass@1 / Pass^3** | RD (30 题 C 源码/Git/Bring-up/Patch HITL) + QA (30 题 5 路取证/台架 OAM/红线阻断) + OPS (30 题日志巡检/位域/越权阻断) × 连续 3 轮（270 次执行） | **`Pass@1 = 100.0%`** · **`Pass^3 = 100.0%`** · 必要工具覆盖率 **`100.0%`** · 越权工具阻断率 **`100.0%`** · 证据链核验 **`100.0%`** | `eval/reports/agent_v2_90q_pass3_report.json` |
| **MiniMax-M2.5 无 `/` 自主插件路由真机实测** | 挂载全部 4 插件（RD/QA/OPS 三角色），用户纯自然语言提问（零 `/` 斜杠指定），由 MiniMax 自主选工具 + RBAC 强隔离 + FinOps 熔断守护 | **4/4 首步自主命中目标插件与工具（100%）** · OPS 角色自动屏蔽 `boardops-rd-assist`（0 越权）· 3/4 单轮闭环输出带行号/位域溯源结论，1 题实证触发 8 工具 FinOps 熔断护栏 | `eval/reports/minimax_autonomy_live_report.json` |

### 7. v6.2 双机物理分离安全加固、MiniMax-M4 1M 与 Qwen3.6/3.5 多模态实测（`eval/reports/v62_dual_node_verification_report.json`）

| 验收维度 | 真实双机配置与验证条件 | 实测结果 |
| :--- | :--- | :--- |
| **双机内网隔离与全组件鉴权** | 算力节点（RTX 5090 D 32GB）↔ 独立 32GB 数据观测节点（WSL2 Mirrored 严格绑定内网 NIC IP，`0` 个 `0.0.0.0` 通配暴露） | ES 8.17.4 (`401`/`200`, `116,016` 零丢失)、Qdrant (`401`/`200`)、PG16 (`25` 表 FORCE RLS + 轮换验密)、Redis 8 (`NOAUTH`/PONG)、Grafana (关匿名 `401`)、Prometheus 跨机抓靶 `up`；8/8 容器 `(healthy)` |
| **ES 8.x 精确寄存器检索跃升（300Q 消融）** | 修复 `registers` keyword 精确 `terms` 加权与跨页位域明细聚焦（小模型 1–2 页防误拒答，大模型/云端 4 页覆盖跨页 `continued` 表） | **ES Hybrid + BGE-Reranker-v2-M3**：**`Recall@5 90.5%` (+5.5pp)** · **`Keyword_Hit@5 100.0%` (+2.5pp)** · **`MRR@5 0.8248` (+0.0679)** · 精确寄存器 **`MRR@5 0.8854`** · **`P95 88.62 ms`** · **ACL 越权 `0/300 (0.0%)`** |
| **MiniMax-M4 1M 云端旗舰与原生多模态** | 接入 `MiniMax-M4`（`1,000,000` 上下文窗口、自适应思考 `max_tokens >= 4096` 保护、原生 `image_url` 多模态），保留 `MiniMax-M2.5-highspeed` 备用 | 单轮完整解析跨页 `INA228 DIAG_ALRT (0x0B)` 全部 16 位域 + `DEVICE_ID (0x3F)=0x2281`；原生解析 `LMK04828 SPI P.25` 时序图；L2 机密 SOP 仍 100% 强制路由本地 `boardops-qwen3-8b:v2-dpo` |
| **本地 5090 D 旗舰与轻量视觉模型梯度** | 魔搭国内源直拉 `qwen3.6:35b-a3b`（`UD-IQ4_NL`, `18.9 GB`, `100% GPU` 驻留 `32768` ctx）+ `qwen3.5:9b`（`6.6 GB`）并适配 Ollama v0.40 `reasoning_effort="none"` | `qwen3.6:35b-a3b` 读图 `LMK04828 P.25` **`5.23 s`** / 新芯片 `INA228 P.35` 输入滤波原理图 **`4.87 s`**；`qwen3.5:9b` 读图 **`3.21 s`**；全量零 `<think>` 残留 |
| **真实新芯片与官方 SOP 实战 + 安全门禁** | 增量入库 TI `INA228` (48p) + TI `SCPA069`/`SLVA704` + Linux 上游 `hwmon/ina238.rst`（`116,016 → 116,234` 切片）+ 显式 `/rag` 防诊断劫持修复 | `INA228` 零串台 `INA226`、精准引用 `SCPA069` P.6/P.2 恢复步骤与 `ina238` 驱动；**`171 passed` Pytest + `30/30` 红队 100% + `ruff` 0 告警** |

---

## 演进路线（`v5.3` Fail-Closed 企业安全基线 + DSH 级微内核 Harness 全闭环）

- [x] **v1.0**：204 页 TI 手册 V1→V2a/V2b 混合检索消融 + 10 场景 LangGraph Agent & MCP 2.x & Verifier + Stitch 4 视图工业控制台 + SSE 流式 + 硬件实体门控缓存 + SQLite Trace/多轮记忆 + 安全护栏
- [x] **v1.1**：Docker 双容器全栈编排 + Gemini 4 Tier 1 三路架构对照（Token 省 `44.7x`）+ `gemini-decision-1` 无偏校准裁判 + 多模态时序图 PK
- [x] **v2.0.0**：7 大硬件子系统 × 9 颗 TI 器件 (798p PDF) + 7 类企业文档 + SHA-256 增量索引（`0.31s`）+ 120 题多源消融（V2.1 Recall@5 **`98.0%`**, MRR **`0.9183`**）+ 30 组 Hold-out 故障场景 + 4 重清洗 848 条零泄露 QLoRA 蒸馏微调 + 真实 Linux `vLLM` 压测（Prefix Cache `29.7x` TTFT / `1,619 tok/s` / Guided JSON `100%`）+ GPU Reranker (`5.69 ms`, `905.6x`)
- [x] **v2.1.0**：344 对零泄露 Verifier 偏好对 + True $\pi_{\text{ref}}$ DPO 两阶段后训练（`ZeroRetry 83.33% → 93.33%`、无脚手架纯模型 `100% / 100%`、防遗忘反升至 `97.7%`、P95 提速 `3.84x` vs 30B）+ Google Cloud Run Serverless 公网在线 Demo 上线 + GitHub 全量开源与实机截图交付
- [x] **v3.0.0**：Phase 2.5 + Phase 3 分布式云原生 13 容器全栈落地（PG 16 `PostgresSaver` 断电恢复 + 高危写操作 `interrupt()` 审批、Redis 8 Fail-Open / 5 维缓存 / SSE `Last-Event-ID` 续传、Qdrant 原生 Dense+Sparse+ACL Recall@5 `99.0%` / `28.34 ms`、独立 MCP Streamable HTTP 强幂等容器、Apache Kafka 3.9 KRaft 告警风暴聚合与 Outbox/DLQ、OpenTelemetry/Jaeger/Prometheus/Grafana 观测闭环）
- [x] **v3.1.0**：**对话式插件化 Agent Harness 重构 + Bright Studio 明亮界面重塑**（拆分 `boardops-rag` 只读与 `boardops-diagnostics` 受控读写双标准插件、统一多轮流式编排器、可选模型/权限切换/三层上下文预算与 `/compact`/多轮安全 5D 缓存、双子代理并行会诊、KV-Cache Layer 0 字节稳定前缀工程与 `cached_tokens` 遥测、对话内模型判断 + `PreToolUse` Hook 审批闭环、严格只读数据可视化监控台 `/admin`）
- [x] **v4.0.0**：**通用微内核插件化 Agent Harness + 企业级多用户 IAM/五维 RBAC/PG 16 内核级 RLS + 生产硬化**（微内核零业务硬编码解耦 + 统一多后端原生 Function Calling 与模型 Fallback 链 + `ToolHub` 延迟加载 + `MCPHub` SSRF/AES-GCM 动态热接入 + 5 大零插件内置原语 + 新增 `core-web-research` 与 `core-workspace-sandbox` 通用插件 + 双模 JWT/Scoped API Key 真鉴权 + PostgreSQL 16 `FORCE ROW LEVEL SECURITY` 内核级隔离 + FinOps 配额熔断 + 跨副本级联 Cancel + `<untrusted_tool_output>` 防间接提示词注入 + Bright Studio v4.0 监控与静态 IAM 后台）
- [x] **v4.2.0**：**生产级企业扩展槽位落地 + 自动化评测红队与 Feedback→DPO 数据飞轮 + CI/CD 交付**（`DockerSandboxExecutor` 真隔离短生命周期容器 `--network=none --read-only` + `OIDCIdentityProvider` 真 RS256 JWKS 验签与 JIT 建档 + `WebhookSIEMAuditSink` 人机分流微批/3 层防风暴折叠 + 独立第三方外部 MCP 跨容器热接入闭环 + 40 题通用路由基准 `97.5%` / 0% 误触 + 30 项自动化安全红队 `100%` 阻断 + 线上 `👍/👎` 脱敏防泄露 DPO 飞轮 + GitHub Actions CI/CD + 架构深度复盘与实机演示动图）
- [x] **v4.3.0**：**全面深度安全与工程加固 + Fail-Closed 生产基线 + 公网部署收口与密钥轮换**（封堵 AST 生成器帧逃逸与子进程环境变量剥离、移除 `ToolHub` 越权回退与 `boardops_adapters` 自签令牌、全 API 路由强制可信 Principal 鉴权并移除伪造 ACL 头解析、SSE 归属隔离与审批原子认领防并发双击竞态、OIDC 防 `admin` 账号接管与角色回收同步、MCP Bearer 鉴权/单次防重放、SSRF 封堵 CGNAT 与 302 跳转、解析器防 ZIP 炸弹与 $O(N^2)$ 膨胀、流式 `<think>` 过滤与死方法修复、前端切至 `HttpOnly` Cookie 与事件委托防 DOM XSS、暂停 Cloud Run 公网匿名访问并轮换 `GEMINI_API_KEY`，全量 **`65/65 pytest PASS`** + **`30/30` 红队拦截**）
- [x] **v4.4–v4.5**：**两轮红队深度审计全量闭环与企业级实机硬化**（PG 16 全部 **16 张**多租户表 `ENABLE + FORCE RLS` + `NOSUPERUSER NOBYPASSRLS` + 租约过期回收；共享 `net_guard.py` DNS-Pinned 传输层封堵 DNS Rebinding/NAT64/6to4/Teredo/云元数据；AST 沙箱阻断 `MatchClass`/`UserDict`/下划线变量且生产默认 Fail-Closed；Nginx `Host $http_host` + 严格 CSRF（`Origin: null`/协议错配/无头 Cookie 写 403）+ 外网 `/metrics` 403 + Redis `--requirepass`；前端全量外置静态 JS 实现零 `'unsafe-inline'` 严格 CSP；Kafka `ingest_worker` 分区级精准 Commit/Seek/Outbox 耗尽转 DLQ 与 `alarm_worker` `(tenant_id, board_id)` 窗口与 `incident_id` 租户隔离；RAG `"public"` ACL、BM25 暂存原子切换、`top_k` 缓存隔离与持久化 `kb_version`；冷启动 `bootstrap_admin` CLI/环境引导；全量 **`86/86 pytest PASS`**（0 skipped）+ 13 容器 E2E 全绿）
- [x] **v4.6**：**第三轮全栈对抗审计 42 项（2 P0 / 16 P1 / 14 P2 / 10 P3）全量清零 + 标杆 Harness 工作台全量改造与实机浏览器复验**（消除 `fetch_webpage` 未固定 IP 回退并扩展 DNS-Pinned SSRF 至 `audit_sink`/`mcp_client`；PG 16 RLS 改为事务级咨询锁 `pg_advisory_xact_lock` 原子部署 + Fail-Closed 角色/策略探测 + `conversation_turns` 属主隔离 + 复合幂等主键 `(tenant_id, idempotency_key)`；修复 `/multimodal/analyze-upload` 魔数校验与 `/models` 白名单键；`_ManagedStreamingResponse` 杜绝 SSE 并发信号量泄漏并实现断流 FinOps 计费；封堵 `Authorization` 降级 Cookie、OIDC 签名 padding 重放与多跳代理端口归一化；持久化跨轮会话污点、阻断外源工具伪造 UI 块、修复 BM25 跨租户同步擦除、YAML 别名炸弹/Excel 稀疏列、Kafka Rebalance 与容量背压、Qdrant V3 离线 `hw_sparse` 检索/入库双通道降级、Nginx `/metrics(/|$)` 正则封锁与 3 份 Dockerfile PID 1 `exec` 优雅停机；对照标杆 Harness 重构内容优先工作台，落地原生 Popover API、`<dialog>` 确认/重命名、双 Tab 引用溯源与 `GET /workspace/files` 隔离工作区产物预览下载、`PATCH /chat/sessions/{id}` 重命名、`/` 键盘菜单、IME 保护、知识库文档直传队列及 SSE `Last-Event-ID` 续传；全量 **`97/97 pytest PASS`**（0 failed, 0 skipped）+ `30/30` 红队拦截 + `ruff` 0 告警 + 14 容器实机浏览器全功能 0 错误复验）
- [x] **v4.7**：**第四轮全栈对抗审计 50 项（0 P0 / 16 P1 / 21 P2 / 13 P3）全量清零 + 零外链零 `unsafe-inline` 静态编译前端与实机复验**（补齐受限 API Key Scope 在快路径/`/agent/*`/`ToolHub` 的全链路拦截；修复 `/agent/followup` `role` 透传；收口 `PATCH /iam/tenant/quota` 至系统管理员与 `BIGINT` 20 亿上限并防止管理员自锁；修复 `_ManagedStreamingResponse` 活跃流断流延迟释放与级联取消；根治外部 MCP 负缓存滑动窗口死锁、审批恢复 `PostToolUse` 缺口与异常死锁、Kafka 非字典毒丸防护、子代理/`/compact` 随机 nonce 污点围栏、RAG Manifest 离线稀疏自动补建稠密向量、YAML 标量别名 OOM 与 `.xlsx` XML DTD 拦截；预编译静态 `/static/app.css` 与本地自托管 Chart.js 实现 `script-src 'self'` + `style-src 'self'` + `form-action 'self'` 全严 CSP，补全登出清 DOM、流中切会话代数守卫、重命名 `<dialog>` Enter 默认保存与 `/admin` 确认弹窗；修正 Compose `OIDC_JWKS_URI`/`SIEM_WEBHOOK_SECRET` 环境变量与 `cap_drop: [ALL]`、锁定 13 处 GitHub Actions 40 位 Commit SHA、适配 3 份 Playwright 脚本；全量 **`113/113 pytest PASS`**（0 failed, 0 skipped）+ `30/30` 红队拦截 + `ruff` 0 告警 + 14 容器实机热更新浏览器 0 错误复验）
- [x] **v5.0**：**真实通信/嵌入式业务聚焦重构 + 冗余插件瘦身**（彻底移除与内网硬件运维无关的 `core-web-research` 公网抓取插件、`core-workspace-sandbox` 通用计算器插件与暂停的 Cloud Run 遗留配置，将 `boardops-diagnostics` 收敛为严格只读诊断插件，新增 `boardops-oam-ops` 受控运维插件；落地**四类现网离线日志巡检引擎** `log_inspector.py`（Run/Alarm/Blackbox/OS 噪音折叠、隐性内存泄漏趋势检出、黑匣子看门狗复位与外源注入污点扫描）、**测试/现网问题单多源取证引擎** `issue_triage.py`、**站级 `BBU → HUB → RRU` WebLMT/OAM 并发会话上限池与白名单只读调测网关** `oam_gateway.py`，以及**主备区（Active/Standby Bank）防变砖受控换包状态机**（禁写 Active 主区、双来源制品白名单/开发者自打包 SHA-256 校验、自打包生产禁令、HITL 审批 + MCP 幂等执行 + 坏包启动自检失败自动回滚原主区）；补充脱敏四类日志包、OAM SOP 与版本已知缺陷知识文档，全量 **`127 passed` Pytest + `ruff` 0 告警**）
- [x] **v5.1**：**DSH 级 Harness 引擎底座升级（Phase 1–3）**（新增超长工具输出自动溢出落盘 `spill_store.py`、两阶段上下文自动压缩与溢出恢复重试 `compaction.py`、只读工具并行 / 写工具串行屏障调度与单调时间超时守卫、三级会话权限预设 `guarded_standard / readonly_patrol / lab_auto_review`、KV Cache 前缀尾差量防击穿、结构化领域 UI 投影卡片、追加式会话事件账本 `session_events` 与任意轮会话分叉 `POST /chat/sessions/{id}/fork`，PG 16 扩展至 **17 张**表 `FORCE RLS`，SIEM 审计 Fail-Closed 脱敏）
- [x] **v5.2**：**模型感知上下文预算 + 持久化插件与单工具细粒度配置**（实现按真实模型窗口计算上下文占用的 `get_model_context_window` 彻底消除空会话 44% 虚高误报；新增 `user_plugin_settings` 第 **18 张** PG 16 `FORCE RLS` 表与 `revision` 409 乐观锁，持久化保存用户默认启停插件、内置内核超参及单工具禁用开关，并与会话权限预设实时联动）
- [x] **v5.3**：**全量 DSH 体验对标重塑与实机回归（Phase A + B + C）**（Markdown 嵌套列表连续编号与代码块换行切换；HITL 底部原地审批接管面板、侧栏 `待审批` 琥珀标识、拒绝原地收敛与重载恢复；2 级自动收敛工具步骤与脱敏 `IN/OUT` 面板 + `</> 查看` 轨迹高亮直达 + 产物交付卡；对话内 `对话 | 轨迹` 双 Tab 与本地时区中文化事件账本；输入区零原生 `<select>` 定制 Popover、`lg:relative` 右抽屉推挤布局 + `@container` 单行底栏、分组 `/` 与 `@log:` 离线日志引用；56px 桌面图标控制轨、会话 `⋯` 置顶持久化菜单、`14px` SVG 上下文圆环 + 3 级可点击遥测弹窗、工作区 `Markdown / 源码` 预览、插件脏状态保存与极简三项侧栏收口；全量 **`140 passed` Pytest + `ruff` 0 告警 + 实机浏览器 0 错误双轮复验**）
- [x] **v6.0**：**Code-Aware 企业级多角色升级（十万级 ES 8.x 主库 + MiniMax 云端接入 + 3 级多模态解析 + R&D 代码/Git 插件 + 300Q/90Q 评测闭环）**（引入 `RetrievalStorePort` 抽象落地 **Elasticsearch 8.x (`int8_hnsw` + `hardware_tokens` + 自适应权重 RRF)** 主库与 Qdrant Int8 横向对比并形成 ADR-10；接入 MiniMax OpenAI 兼容网关（`MiniMax-M2.5 / MiniMax-M2.5-highspeed`，支持 L2 机密强制本地私有 8B-DPO 路由与外发前脱敏）及 `Qwen3-Embedding` 本地 GPU/MRL 适配；落地 **3 级级联多模态解析器** `cascading_parser.py` 并扩展 `.pptx` / `.rst` 支撑 10,755 份真实企业语料 `116,016` chunks 零失败双引擎入库；新增 `boardops-rd-assist` 研发底软插件（C 源码定位 / Git `-G` 回归追溯 / Bring-up 寄存器表审校 / 调试 CLI Patch HITL）并升级 5 路问题单取证与三角色 RBAC + 双模（无 `/` 大模型自主路由 + 显式 `/` 命令锁定）调度，同步修复大上下文窗口自动压缩动态预算；完成 116K 双引擎压测、300 题 RAG 四路消融（ES Hybrid + GPU Reranker **`Recall@5 85.0%` / `Keyword Hit@5 97.5%` / `ACL 0 越权`**）与 90 题三角色 Agent 连续 3 轮 **`Pass^3 = 100.0%`** 闭环验收）
- [x] **v6.2.0**：**全栈审计清零 + 双机物理分离安全加固 + MiniMax-M4 1M & Qwen3.6/3.5 多模态升级**（全量闭环 P0–P3 审计缺陷、补齐 6 处鉴权缺口与 Tailwind `.h-72` 静态重编；数据节点 `docker-compose.data-node.yml` 强制内网 NIC IP 绑定并启用 ES/Qdrant/PG16/Redis8/Grafana 全量鉴权与健康检查，配套独立启动脚本 `scripts/start_local_services.ps1` 与鉴权部署脚本 `scripts/deploy_data_node_auth.ps1`；修复 ES 8.x `registers` 精确 `terms` 提权与大小模型自适应跨页明细表聚焦，300 题 ES+GPU Reranker 消融跃升至 **`Recall@5 90.5% / Keyword_Hit@5 100.0% / MRR@5 0.8248 / ACL 0.0%`**；接入 **`MiniMax-M4`（1M 上下文 + 自适应思考下限保护 + 原生多模态）** 与本地 **`qwen3.6:35b-a3b` / `qwen3.5:9b`**（适配 Ollama v0.40 `reasoning_effort="none"`），修复显式 `/rag` 路由防诊断劫持，完成真实新芯片 `TI INA228` + `SCPA069` + 上游 Linux `hwmon` 增量入库与浏览器全链路实战验收，全量 **`171 passed` Pytest + `30/30` 红队 100% + CI 全绿**）
- [x] **v6.3.0**：**React + TypeScript 强类型 Studio 工作台（`/studio`）+ Dify 企业级双轨桥接 + ADR-11 闭环**（新增 `web/` Vite + React 19 + TypeScript 5 + Vitest 前端工程，编译至 `ui/static/studio/` 严守零内联零外链 CSP，原生打通强类型 POST SSE 断线续传、HITL 审批接管、`session_events` 轨迹回放/分叉、`expected_revision` `409` 乐观锁插件配置与 Dify 联调台；新增 `src/boardops/integrations/dify.py` 与 `integrations/dify/boardops_triage_chatflow.yml`，完整实现 Dify 官方 External Knowledge API `POST /integrations/dify/retrieval`（Fail-Closed 鉴权 + `1001/1002/2001` 错误契约 + 服务端前置 ACL 零越权）、严格只读 Custom Tool OpenAPI 3.1 导出与高危写操作确定性拦截升级至 `/studio`；沉淀 [ADR-11](docs/adr_workflow_vs_harness.md) 并将 `tsc --noEmit` + `Vitest` 纳入 CI，全量 **`176 passed` Pytest + `4 passed` Vitest + `ruff` 0 告警**）
