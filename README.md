# BoardOps-Agent

面向硬件单板与嵌入式系统（FPGA / 锁相环 PLL / MCU）的**私有化芯片手册问答与告警根因诊断平台（RAG + Agent）**。

> **架构定位**：主干 100% 支持本地 RTX 5090 D 私有化部署（满足工业/政企/金融数据不出域要求）；同时通过统一模型网关接入 Gemini Interactions API，用于离线多模态图表增强、长上下文对照实验与独立裁判评测（LLM-as-a-Judge）。

## 项目结构

```text
boardops-agent/
├── docker-compose.yml          # Qdrant 向量库（数据挂在 D 盘当前目录）
├── pyproject.toml              # uv 依赖与工程配置
├── .env.example                # 本地 Ollama 与云端 Gemini 网关配置模板
├── data/
│   ├── datasheets/             # 放置公开英文芯片 PDF（如 TI LMK04828, Xilinx UG470）
│   └── eval_sets/              # 黄金评测集 (40 题 RAG + 20 组告警诊断)
├── src/boardops/
│   ├── config.py               # Pydantic Settings 强类型配置（类比 C 结构体）
│   ├── llm/client.py           # 统一模型网关：Local (Ollama/vLLM) ↔ Gemini Interactions API
│   ├── simulator/board_sim.py  # 单板启动与级联告警模拟器 + 告警风暴确定性去噪
│   ├── tools/register_tools.py # 十六进制寄存器位域精确解析器（防大模型算错位域）
│   └── api/main.py             # FastAPI 后端服务与 Swagger 文档
└── tests/                      # pytest 单元测试
```

## 快速启动（第 1 周）

```powershell
# 1. 创建环境并安装依赖（使用 uv，缓存已在 D:\Caches\uv）
uv sync --extra dev

# 2. 复制环境变量模板
Copy-Item .env.example .env

# 3. 跑通单元测试（验证寄存器位域解析 + 告警去噪聚合）
uv run pytest -v

# 4. 启动本地 FastAPI 服务（避开 Windows 常见被占用的 8000 端口，使用 8008）
#    启动后浏览器访问 http://127.0.0.1:8008/docs 在线调试
uv run uvicorn boardops.api.main:app --reload --port 8008

# 5. （可选）启动本地 Qdrant 向量库（准备做第 1/2 周 RAG 时开启 Docker Desktop）
docker compose up -d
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

详细实验分析见 [docs/experiment_log.md](docs/experiment_log.md)。

## 4 周演进路线

- [x] **Day 1 骨架**：统一双后端模型网关、寄存器位域解析工具、级联告警模拟器与去噪聚合、FastAPI + pytest
- [x] **Week 1**：公开芯片手册 PDF（204 页）+ 20 题真值评测集 + V1 Baseline RAG 基线跑通
- [x] **Week 2**：结构化 Markdown 表格解析与断词修复 + 父子分块 + 硬件 BM25/Dense 自适应 RRF + BGE Reranker 消融对比
- [x] **Week 3**：10 组单板级联故障场景 + 标准 MCP 2.x 工具服务端 + LangGraph 状态机诊断 Agent + 4 项确定性 Verifier 自修复闭环
- [ ] **Week 4**：本地 RAG vs 云端 RAG vs Gemini Long-Context 三路量化评测 + 多模态图表增强 + Streamlit 演示界面
