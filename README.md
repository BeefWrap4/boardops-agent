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

## 4 周演进路线

- [x] **Day 1 骨架**：统一双后端模型网关、寄存器位域解析工具、级联告警模拟器与去噪聚合、FastAPI + pytest
- [ ] **Week 1**：下载 3 份公开芯片手册 PDF + 构建 40 题评测集 + 跑通 V1 Baseline RAG
- [ ] **Week 2**：接入 MinerU/Docling 保留寄存器表格 + Qdrant 混合检索（BGE-M3 + BGE-Reranker-v2-m3）+ 中英 Query 改写 + 离线图表多模态增强
- [ ] **Week 3**：LangGraph 状态机诊断 Agent + MCP 工具层 + Verifier 证据核验 + 20 组级联告警评测
- [ ] **Week 4**：本地 RAG vs 云端 RAG vs Gemini Long-Context 三路量化评测 + Streamlit 演示界面 + 录屏包装
