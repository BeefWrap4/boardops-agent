# BoardOps-Agent v3.0 (Distributed Cloud-Native)

[![Live Demo](https://img.shields.io/badge/Live%20Demo-Google%20Cloud%20Run-4285F4?logo=googlecloud&logoColor=white)](https://boardops-agent-996595544232.us-central1.run.app)
[![Branch](https://img.shields.io/badge/Version-v3.0--distributed-0f766e)](https://github.com/BeefWrap4/boardops-agent)
[![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)](https://www.python.org/)

面向企业级硬件单板与嵌入式系统（**7 大子系统**：电源时序/PMBus、双环路时钟 PLL & RF、FPGA、千兆以太网 PHY、12.5G SerDes Retimer、I2C 多路复用、电流/温度传感）的**分布式云原生多源私有化知识库 RAG + `SFT → DPO` 两阶段微调小模型 + LangGraph 持久化状态机告警根因诊断平台**。

- **在线可体验托管 Demo（Google Cloud Run · Scale-to-Zero · `v2.1.1`）**：[https://boardops-agent-996595544232.us-central1.run.app](https://boardops-agent-996595544232.us-central1.run.app)（实时体验 SSE 状态机诊断、2,680 切片 V2.1 检索、多模态时序图分析与全量评测看板）
- **v3.0 分布式云原生架构定位（13 容器总常驻内存仅 `1.54 GiB`）**：在保留 `v2.1` 单机轻量编排与本地 RTX 5090 D 私有化推理（`boardops-qwen3-8b:v2-dpo` 5 GB 显存越级反超 30B MoE）的基础上，通过 `docker-compose.distributed.yml` 演进为无状态水平扩展架构：**Nginx (:8008) → 2× 无状态 API 副本 + PostgreSQL 16 (`PostgresSaver` 断点续传与高危写操作 `interrupt()` 审批) + Redis 8 (Fail-Open / 5 维缓存隔离 / SSE `Last-Event-ID` 零丢帧重连) + Qdrant 原生 Dense+Sparse(IDF)+Chunk 级 ACL 前置过滤 + 独立 MCP 2.x Streamable HTTP 工具容器 + Apache Kafka 3.9 KRaft 告警风暴流式聚合与 Outbox/DLQ 异步入库 + OpenTelemetry/Jaeger/Prometheus/Grafana 全链路观测**。

### 实机控制台与分布式观测预览

| 实时 SSE 告警根因诊断与 Verifier 闭环 | v2.1 全栈消融看板（120Q RAG + SFT/DPO 曲线 + vLLM） |
| :---: | :---: |
| ![BoardOps Agent Console](docs/screenshots/01_agent_diagnose_console.png) | ![BoardOps v2.1 Ablation Dashboard](docs/screenshots/02_v21_ablation_dashboard.png) |

| Grafana v3.0 分布式 SRE & LLM 监控大盘 | Jaeger v2 OpenTelemetry 跨微服务分布式链路追踪 |
| :---: | :---: |
| ![BoardOps v3 Grafana Dashboard](docs/screenshots/03_grafana_v3_sre_dashboard.png) | ![BoardOps v3 Jaeger Trace](docs/screenshots/04_jaeger_v3_distributed_trace.png) |

---

## 项目结构

```text
boardops-agent/
├── Dockerfile                                    # BoardOps API 生产镜像（Python 3.12 + uv + 阿里云源）
├── docker-compose.yml                            # 全栈一键编排：Qdrant (6333) + BoardOps API (8008, 独立子网 10.219.0.0/24)
├── data/
│   ├── datasheets/                               # 9 颗 TI 官方公开芯片数据手册（798 页 PDF，零涉密）
│   ├── knowledge_docs/                           # 7 类企业级研发文档（.xlsx/.csv/.docx/.md/.yaml/.json/.txt）
│   ├── eval_sets/                                # 120 题多源对抗 RAG 集 + 30 组 Hold-out 故障场景 + 20 题通用防遗忘集
│   └── finetune/                                 # 4 重清洗零泄露 SFT 语料（848 条：764 train / 84 val）与质量漏斗报告
├── notebooks/                                    # Colab Pro+ Blackwell/A100 端到端微调 + 真实 Linux vLLM 压测 Notebook
├── src/boardops/
│   ├── rag/                                      # 多格式解析、SHA-256 增量索引、V2.1 芯片实体/意图软路由混合 RAG、多模态读图
│   ├── tools/                                    # 7 颗真实硅片十六进制位域解码器、7 子系统拓扑故障树、标准 MCP 2.x 服务端
│   ├── simulator/                                # 30 组单板级联告警仿真（含双根因乱序仲裁 + 4 组证据不足陷阱）+ 确定性去噪
│   ├── agent/                                    # 6 节点 LangGraph 显式状态机 + 4 项确定性防幻觉 Verifier 自修复闭环
│   ├── ops/                                      # 硬件实体双重门控语义缓存、SQLite Trace 审计与多轮记忆裁剪、安全护栏
│   ├── llm/client.py                             # 统一双后端网关：Local (Ollama/vLLM) ↔ Gemini 4 Interactions / Decisions API
│   └── api/main.py                               # FastAPI + SSE 双流式 + 评测看板 API + 挂载 Stitch 工业控制台
├── ui/index.html                                 # Google Stitch 工业深色诊断控制台（4 视图 + v2.0 全栈消融看板）
├── eval/                                         # 全套自动化评测、蒸馏合成、并发压测与五方消融脚本（含真实报告 JSON/PNG）
└── docs/experiment_log.md                        # 里程碑 1–10 完整工程实操、排障与真实量化评测日志
```

---

## 快速启动

### 方式一：Phase 3 分布式云原生 13 容器全栈部署（推荐 · 无状态 2 副本 + PG/Redis/Kafka/MCP/OTel）

```powershell
# 1. 一键拉起 13 容器分布式集群（独立子网 10.220.0.0/24，实测总常驻内存 1.54 GiB）
docker compose -f docker-compose.distributed.yml up -d --build

# 2. 执行全量 8 项分布式性能与混沌演练验证（Qdrant V3 原生混合检索 120Q、ACL、重启恢复、Redis Fail-Open、Kafka 4000 告警压测）
uv run --extra agent --extra distributed python eval/bench_distributed_v3.py

# 3. 观测与调试入口
#    - Nginx 2x API & Stitch 控制台 : http://127.0.0.1:8008/
#    - 独立 MCP Streamable HTTP     : http://127.0.0.1:8010/health
#    - Grafana SRE 大盘             : http://127.0.0.1:3000/d/boardops-v3-sre
#    - Jaeger v2 分布式链路追踪      : http://127.0.0.1:16686/
#    - Prometheus 指标              : http://127.0.0.1:9090/targets
```

### 方式二：单机轻量 2 容器部署（v2.1 兼容模式）与本地开发

```powershell
Copy-Item .env.example .env
docker compose up -d --build

# 本地全量离线回归测试（33 项单测 + ruff 零告警，无需启动外部 Docker）
uv sync --extra dev --extra rerank --extra agent --extra distributed
uv run --extra dev ruff check src tests eval scripts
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

完整 12 大里程碑的实验过程、排障细节与数据详见 [docs/experiment_log.md](docs/experiment_log.md)。

---

## 演进路线（`v3.0` 分布式云原生闭环）

- [x] **v1.0**：204 页 TI 手册 V1→V2a/V2b 混合检索消融 + 10 场景 LangGraph Agent & MCP 2.x & Verifier + Stitch 4 视图工业控制台 + SSE 流式 + 硬件实体门控缓存 + SQLite Trace/多轮记忆 + 安全护栏
- [x] **v1.1**：Docker 双容器全栈编排 + Gemini 4 Tier 1 三路架构对照（Token 省 `44.7x`）+ `gemini-decision-1` 无偏校准裁判 + 多模态时序图 PK
- [x] **v2.0.0**：7 大硬件子系统 × 9 颗 TI 器件 (798p PDF) + 7 类企业文档 + SHA-256 增量索引（`0.31s`）+ 120 题多源消融（V2.1 Recall@5 **`98.0%`**, MRR **`0.9183`**）+ 30 组 Hold-out 故障场景 + 4 重清洗 848 条零泄露 QLoRA 蒸馏微调 + 真实 Linux `vLLM` 压测（Prefix Cache `29.7x` TTFT / `1,619 tok/s` / Guided JSON `100%`）+ GPU Reranker (`5.69 ms`, `905.6x`)
- [x] **v2.1.0**：344 对零泄露 Verifier 偏好对 + True $\pi_{\text{ref}}$ DPO 两阶段后训练（`ZeroRetry 83.33% → 93.33%`、无脚手架纯模型 `100% / 100%`、防遗忘反升至 `97.7%`、P95 提速 `3.84x` vs 30B）+ Google Cloud Run Serverless 公网在线 Demo 上线 + GitHub 全量开源与实机截图交付
- [x] **v3.0.0（`feat/v3.0-distributed`）**：Phase 2.5 + Phase 3 分布式云原生 13 容器全栈落地（PG 16 `PostgresSaver` 断电恢复 + 高危写操作 `interrupt()` 审批、Redis 8 Fail-Open / 5 维缓存 / SSE `Last-Event-ID` 续传、Qdrant 原生 Dense+Sparse+ACL Recall@5 `99.0%` / `28.34 ms`、独立 MCP Streamable HTTP 强幂等容器、Apache Kafka 3.9 KRaft 告警风暴聚合与 Outbox/DLQ、OpenTelemetry/Jaeger/Prometheus/Grafana 观测闭环）
