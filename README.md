# BoardOps-Agent

面向硬件单板与嵌入式系统（FPGA / 锁相环 PLL / MCU）的**私有化芯片手册问答与告警根因诊断平台（RAG + Agent）**。

> **架构定位**：主干 100% 支持本地 RTX 5090 D 私有化部署（满足工业/政企/金融数据不出域要求）；同时通过统一模型网关接入 Gemini Interactions API，用于离线多模态图表增强、长上下文对照实验与独立裁判评测（LLM-as-a-Judge）。

## 项目结构

```text
boardops-agent/
├── Dockerfile                  # BoardOps API 生产镜像（Python 3.12 + uv + 阿里云源）
├── docker-compose.yml          # 全栈一键编排：Qdrant 向量库 + BoardOps API（独立子网 10.219.0.0/24）
├── pyproject.toml              # uv 依赖与工程配置
├── .env.example                # 本地 Ollama 与云端 Gemini 4 网关配置模板
├── data/
│   ├── datasheets/             # 放置公开英文芯片 PDF（TI LMK04828 + LMX2594，共 204 页）
│   └── eval_sets/              # 黄金评测集（20 题 RAG + 10 组级联告警诊断）
├── src/boardops/
│   ├── config.py               # Pydantic Settings 强类型配置（类比 C 结构体）
│   ├── llm/client.py           # 统一模型网关：Local (Ollama/vLLM) ↔ Gemini Interactions API
│   ├── simulator/board_sim.py  # 单板启动与级联告警模拟器 + 告警风暴确定性去噪
│   ├── tools/register_tools.py # 十六进制寄存器位域精确解析器（防大模型算错位域）
│   └── api/main.py             # FastAPI 后端服务与 Swagger 文档
└── tests/                      # pytest 单元测试
```

## 快速启动

### 方式一：Docker 全栈一键部署（推荐 · 向量库 + API + Stitch 控制台）

```powershell
# 1. 复制环境变量模板（可选填入 GEMINI_API_KEY 启用云端 Gemini 4 多模态与架构对照）
Copy-Item .env.example .env

# 2. 一键构建并启动 Docker Qdrant (6333) + BoardOps API (8008，自动连宿主机 Ollama GPU)
docker compose up -d --build

# 3. 首次启动后向 Docker Qdrant 导入 204 页公开 TI 芯片手册 V2 索引
uv run --extra agent python eval/run_rag_eval.py --version v2a --ingest

# 4. 打开浏览器访问 Stitch 工业控制台与 Swagger 文档
#    - Stitch 工业控制台界面 : http://127.0.0.1:8008/
#    - FastAPI Swagger 文档  : http://127.0.0.1:8008/docs
```

### 方式二：本地开发与测试（`uv`）

```powershell
# 1. 安装依赖（缓存已隔离在 D:\Caches\uv）
uv sync --extra dev --extra rerank --extra agent

# 2. 跑通全部 24 项单元测试（寄存器位域、告警去噪、V1/V2 RAG、LangGraph Verifier、语义缓存、安全护栏、Trace/记忆、多模态与 UI）
uv run --extra dev --extra rerank --extra agent pytest -v

# 3. 启动开发热重载服务（避开 Windows 8000 保留端口，使用 8008）
uv run --extra agent uvicorn boardops.api.main:app --reload --port 8008

# 4. （可选）启动标准 MCP 2.x 工具服务端（供外部 Agent / IDE 客户端接入）
uv run --extra agent python -m boardops.tools.mcp_server
```

## 实测评测演进（TI LMK04828 + LMX2594，共 204 页）

| 版本 | 核心方案 | Page Recall@5 | 精确寄存器召回 | MRR | Retrieve P95 |
| :--- | :--- | :---: | :---: | :---: | :---: |
| **V1 Baseline** | PyMuPDF 固定切块 + `bge-m3` 纯向量 | 81.25% (13/16) | 66.7% (6/9) | 0.7708 | 40.19 ms |
| **V2a 混合检索** | Markdown 表格断词修复 + 父子分块 + 硬件 BM25 + 自适应 RRF | **100.00% (16/16)** | **100.0% (9/9)** | **0.9375** | **39.38 ms** |
| **V2b + Reranker** | V2a + 本地 `bge-reranker-v2-m3` (CPU 消融对照) | 100.00% (16/16) | 100.0% (9/9) | 0.9187 | 5153.05 ms |

### LangGraph 单板告警诊断 Agent 实测（10 组级联故障场景，本地 `qwen3:30b-a3b` + V2a RAG）

| 版本 | Root Device Top-1 | Root Category Top-1 | Verifier 防幻觉通过率 | 证据不足转人工 | P95 耗时 |
| :--- | :---: | :---: | :---: | :---: | :---: |
| **V3.0 初版** | 80.0% (8/10) | 100.0% (10/10) | 90.0% (9/10) | 100% (1/1) | 57.02 s |
| **V3.1 调优版** | **100.0% (10/10)** | **100.0% (10/10)** | **100.0% (10/10，自修复=5)** | **100% (1/1)** | **13.37 s** |

### 三路端到端架构选型实测（`eval/reports/architecture_comparison.json` + `gemini-decision-1` 校准裁判）

| 架构路线 | 数据隐私 | 关键词命中率 | 页码引用规范率 | 无答案拒答率 | Avg 耗时 | Avg Token | `gemini-decision-1` (`P(引用)/P(清晰)`) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **Local V2a RAG (`qwen3:30b-a3b`)** | **100% 本地不出域** | `83.3%` | **`100.0%`** | **`100.0%`** | `6.84 s` | **`3,946`** | `0.932 / 0.934` |
| **Cloud Gemini 4 RAG (`gemini-4-hydrogen`)** | 仅发 5 个脱敏父页 | **`86.7%`** | **`100.0%`** | **`100.0%`** | **`4.88 s`** | **`3,604`** | **`0.951 / 0.957`** |
| **Gemini 4 Long-Context (整本 PDF 直出)** | 整本公开 PDF 上云 | `81.7%` | `100.0%` | `100.0%` | `18.37 s` | **`161,004`** | `0.937 / 0.963` |

> **关键量化结论**：同一 `gemini-4-hydrogen` 模型下，**RAG 比整本 PDF Long-Context 省 Token `44.7x`、平均提速 `3.76x`（P95 `4.72x`）、关键词命中反超 `+5.0pp`**；在 TI LMK04828 P.25 SPI 时序图多模态 PK 中，本地 `llava:latest`（27.5s）陷入复读失败，而 **`gemini-4-hydrogen`（15.1s，`thinking_level="medium"`）** 零文本提示精准读出全部 `ns` 级建立/保持时间、5 ns 回读裕量与 `>= 30 V/us` 压摆率/相噪约束。

### Docker 全栈分层并发压测与生产级护栏实测（`eval/reports/concurrency_bench.json`，Docker Qdrant + RTX 5090 D）

| 压测层级 | 关键条件 | 实测指标 |
| :--- | :--- | :--- |
| **确定性硬件工具层** | 16 并发 | **16,301 QPS** · P95 **0.07 ms** |
| **V2a 混合检索层（Docker Qdrant）** | 4 / 8 并发 | **98.8–147.6 QPS** · P95 **41.8–78.6 ms** |
| **硬件实体双重门控语义缓存** | 同义命中 (`sim=0.9216`) vs `0x182`/`0x184` (`sim=0.9762`) | 命中 **44.9 ms（提速 125.1x）** · 异寄存器 **100% 拦截零误命中** |
| **Ollama 单卡 GPU 排队拐点** | 1 并发 → 4 并发 | P95 **344.7 ms → 818.1 ms**（延迟 2.37x，吞吐仅 +36%，量化验证生产切 vLLM） |

详细实验分析见 [docs/experiment_log.md](docs/experiment_log.md)。

## 演进路线（v1.1 全栈容器化 + Gemini 4 实测闭环）

- [x] **Day 1 骨架**：统一双后端模型网关、寄存器位域解析工具、级联告警模拟器与去噪聚合、FastAPI + pytest
- [x] **Week 1**：公开芯片手册 PDF（204 页）+ 20 题真值评测集 + V1 Baseline RAG 基线跑通
- [x] **Week 2**：结构化 Markdown 表格解析与断词修复 + 父子分块 + 硬件 BM25/Dense 自适应 RRF + BGE Reranker 消融对比
- [x] **Week 3**：10 组单板级联故障场景 + 标准 MCP 2.x 工具服务端 + LangGraph 状态机诊断 Agent + 4 项确定性 Verifier 自修复闭环
- [x] **Week 4**：Google Stitch 设计并落地的 4 视图工业硬件控制台 + 多模态图纸/波形分析 + 三路架构对照框架
- [x] **v1.0 生产硬化**：SSE 双流式输出 + 硬件实体防误命中语义缓存 + SQLite Trace 审计与多轮记忆裁剪 + 主备降级/安全脱敏护栏 + 分层并发压测
- [x] **v1.1 Docker 全栈 & Gemini 4 实测**：`Dockerfile` + `docker-compose.yml` 双容器联调 + 三路架构真云端对照（Token 降 44.7x）+ `gemini-decision-1` 校准裁判 + `llava` vs `gemini-4-hydrogen` 时序图多模态 PK
