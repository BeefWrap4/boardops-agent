# BoardOps-Agent v2.1

[![Live Demo](https://img.shields.io/badge/Live%20Demo-Google%20Cloud%20Run-4285F4?logo=googlecloud&logoColor=white)](https://boardops-agent-996595544232.us-central1.run.app)
[![GitHub Release](https://img.shields.io/badge/Release-v2.1.0-0f766e)](https://github.com/BeefWrap4/boardops-agent)
[![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)](https://www.python.org/)

面向企业级硬件单板与嵌入式系统（**7 大子系统**：电源时序/PMBus、双环路时钟 PLL & RF、FPGA、千兆以太网 PHY、12.5G SerDes Retimer、I2C 多路复用、电流/温度传感）的**多源私有化知识库 RAG + `SFT → DPO` 两阶段微调小模型 + LangGraph 告警根因诊断平台**。

- **在线可体验托管 Demo（Google Cloud Run · Scale-to-Zero）**：[https://boardops-agent-996595544232.us-central1.run.app](https://boardops-agent-996595544232.us-central1.run.app)（实时体验 SSE 状态机诊断、2,680 切片 V2.1 检索、多模态时序图分析与全量评测看板）
- **架构定位**：主干 100% 支持本地 RTX 5090 D + Docker Qdrant 私有化部署（满足工业/通信/政企数据不出域要求），提供两阶段后训练落地的 8B 专有模型 **`boardops-qwen3-8b:v2-dpo`**（5 GB 显存越级反超 30B MoE：`ZeroRetry 93.33%` vs `53.33%`、`P95 提速 3.84x`、无脚手架纯模型 `100%/100%`）；同时集成云端 Gemini 4 多模态读图、`gemini-decision-1` 无偏校准裁判与真实 Linux `vLLM` 高并发压测。

### 实机控制台预览（Stitch 工业诊断台 · `boardops-qwen3-8b:v2-dpo`）

| 实时 SSE 告警根因诊断与 Verifier 闭环 | v2.1 全栈消融看板（120Q RAG + SFT/DPO 曲线 + vLLM） |
| :---: | :---: |
| ![BoardOps Agent Console](docs/screenshots/01_agent_diagnose_console.png) | ![BoardOps v2.1 Ablation Dashboard](docs/screenshots/02_v21_ablation_dashboard.png) |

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

### 方式一：Docker 全栈一键部署（推荐 · 向量库 + API + Stitch 控制台）

```powershell
# 1. 复制环境变量模板（可选填入 GEMINI_API_KEY 启用云端 Gemini 4 多模态与校准裁判）
Copy-Item .env.example .env

# 2. 一键构建并启动 Docker Qdrant (6333) + BoardOps API (8008，自动连宿主机 Ollama GPU)
docker compose up -d --build

# 3. 执行 SHA-256 多源知识库增量同步（16 份异构文档 -> 2,680 切片；二次无变更同步仅 0.31s）
Invoke-RestMethod -Method Post http://127.0.0.1:8008/rag/v2/sync

# 4. 访问 Stitch 工业控制台与 Swagger 文档
#    - Stitch 控制台 : http://127.0.0.1:8008/
#    - Swagger 文档  : http://127.0.0.1:8008/docs
```

### 方式二：本地开发与全量测试（`uv`）

```powershell
uv sync --extra dev --extra rerank --extra agent
uv run --extra dev --extra rerank --extra agent ruff check src tests eval scripts
uv run --extra dev --extra rerank --extra agent pytest -v
uv run --extra agent uvicorn boardops.api.main:app --reload --port 8008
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

完整 10 大里程碑的实验过程、排障细节与数据详见 [docs/experiment_log.md](docs/experiment_log.md)。

---

## 演进路线（`v2.1.0` 企业级全栈 + `SFT → DPO` + 公网 Demo 闭环）

- [x] **v1.0**：204 页 TI 手册 V1→V2a/V2b 混合检索消融 + 10 场景 LangGraph Agent & MCP 2.x & Verifier + Stitch 4 视图工业控制台 + SSE 流式 + 硬件实体门控缓存 + SQLite Trace/多轮记忆 + 安全护栏
- [x] **v1.1**：Docker 双容器全栈编排 + Gemini 4 Tier 1 三路架构对照（Token 省 `44.7x`）+ `gemini-decision-1` 无偏校准裁判 + 多模态时序图 PK
- [x] **v2.0.0**：7 大硬件子系统 × 9 颗 TI 器件 (798p PDF) + 7 类企业文档 + SHA-256 增量索引（`0.31s`）+ 120 题多源消融（V2.1 Recall@5 **`98.0%`**, MRR **`0.9183`**）+ 30 组 Hold-out 故障场景 + 4 重清洗 848 条零泄露 QLoRA 蒸馏微调 + 真实 Linux `vLLM` 压测（Prefix Cache `29.7x` TTFT / `1,619 tok/s` / Guided JSON `100%`）+ GPU Reranker (`5.69 ms`, `905.6x`)
- [x] **v2.1.0**：344 对零泄露 Verifier 偏好对 + True $\pi_{\text{ref}}$ DPO 两阶段后训练（`ZeroRetry 83.33% → 93.33%`、无脚手架纯模型 `100% / 100%`、防遗忘反升至 `97.7%`、P95 提速 `3.84x` vs 30B）+ Google Cloud Run Serverless 公网在线 Demo 上线 + GitHub 全量开源与实机截图交付
