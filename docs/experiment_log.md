# BoardOps-Agent 工程实操与评测演进记录

本文档记录项目从 V1 Baseline 到 V2 混合检索/重排、V3 Agent 诊断以及长上下文对照实验的完整工程迭代与真实实测指标。

---

## 运行环境基线

- **硬件**：Intel i9-14900K (24C/32T) / 32 GB RAM / **NVIDIA RTX 5090 D (32 GB VRAM)**
- **本地模型与缓存路径**（全量迁移至 D/E 盘，保护 C 盘）：
  - `OLLAMA_MODELS=E:\AI_Models\Ollama`（主模型 `qwen3:30b-a3b`、Embedding `bge-m3`）
  - `HF_HOME=E:\AI_Models\HuggingFace`、`MODELSCOPE_CACHE=E:\AI_Models\ModelScope`
  - Reranker：`E:\AI_Models\Rerankers\BAAI\bge-reranker-v2-m3`
  - `UV_CACHE_DIR=D:\Caches\uv`、`TORCH_HOME=D:\Caches\torch`、`PIP_CACHE_DIR=D:\Caches\pip`
- **语料库（100% 公开英文芯片手册，零涉密）**：
  - `ti_lmk04828_datasheet.pdf`（128 页，TI 双环路时钟去抖芯片 / PLL）
  - `ti_lmx2594_datasheet.pdf`（76 页，TI 15GHz 宽带射频锁相环）
  - 合计：**204 页**
- **黄金评测集**：`data/eval_sets/rag_qa_v1.jsonl`（20 题：4 题中文概念 + 9 题精确寄存器地址/位域 + 3 题编程/切换时序 + 4 题无答案防幻觉拒答题）

---

## 里程碑 1：Day 1 工程骨架 + 第 1 周 V1 Baseline RAG（2026-11-30）

### 1. 已落地能力
1. **统一模型网关**（`src/boardops/llm/client.py`）：支持本地私有化 `Ollama/vLLM`（OpenAI 兼容协议）与云端 `Gemini Interactions API`（`google-genai>=3.5.0`）无缝切换，预留 `gemini-decision-1` 校准评测接口。
2. **防幻觉硬件工具与脱敏仿真**（`register_tools.py`、`board_sim.py`）：
   - 实现 TI PLL / Xilinx 7-Series FPGA 寄存器十六进制位域精确解析器（杜绝 LLM 算错二进制位域）；
   - 实现 3 类单板启动级联故障仿真 + 告警风暴确定性去噪聚合（54 条原始告警 → 3 个首因排序告警簇，降噪 94.4%）。
3. **V1 Baseline RAG**（`src/boardops/rag/baseline.py`）：
   - `PyMuPDF` 逐页抽文本 + 800 字符固定滑窗切片（重叠 120 字符）→ **663 个切片**；
   - Ollama `bge-m3`（1024 维）入库 Qdrant（支持 Docker Server 与 D 盘本地磁盘自动降级），204 页全量入库耗时 **33.94s**；
   - 纯稠密向量 Top-5 召回 + 强制 `[文件名 P.页码]` 溯源生成。
4. **工程问题排查记录**：
   - 清华 PyPI 镜像返回 403 → 全局 `uv.toml` 与项目 `pyproject.toml` 统一切换阿里云镜像；
   - Windows `8000` 端口被系统内核 PID 4 (`HTTP.sys`) 及端口保留表占用报 `[WinError 10013]` → FastAPI 切换至 `8008` 端口运行正常。

### 2. V1 Baseline 实测数据（`eval/reports/rag_v1_report.json`）

| 指标 | V1 实测值 | 说明 |
| :--- | :---: | :--- |
| **Page Recall@5** | **81.25% (13/16)** | 检索基线 |
| **Doc Hit@5** | **100.0% (16/16)** | 两颗芯片无混淆 |
| **MRR** | **0.7708** | 目标页平均倒数排名 |
| **Retrieve P95** | **41.14 ms** | 纯向量检索 P95 延迟 |
| ↳ `concept_zh`（中文概念） | **100.0% (4/4)** | `bge-m3` 跨语言语义强 |
| ↳ `sequence`（时序流程） | **100.0% (3/3)** | 连续段落易召回 |
| ↳ **`exact_register`（精确寄存器）** | **66.7% (6/9)** | **核心短板：3 条失败全落在此类** |

### 3. V1 失败 Case 根因分析（第 2 周优化靶子）
- **`q05`（LMK04828 `0x184` 位域，期望 P.100）**：实际 Top3 召回 `P.79 / P.99 / P.97`。相邻寄存器说明页语义极度相似，纯向量无法锚定精确十六进制地址 `0x184`。
- **`q07`（LMK04828 `0x182 RB_PLL1_LD_LOST`，期望 P.99）**：实际 Top3 召回 `P.97 / P.89 / P.60`。同理，精确寄存器符号被稠密向量语义稀释。
- **`q14`（LMX2594 `R0` 控制位，期望 P.46）**：实际 Top3 召回 `P.22 / P.40 / P.26`。`PyMuPDF` 抽取位图表格时将字段名拆断（如 `FCAL _EN`、`RESE T`、`POW ERDO WN`），破坏了文本可读性与召回匹配。

---

## 里程碑 2：第 2 周 V2 结构化混合检索 + 消融实验（2026-11-30）

### 1. V2 核心工程升级
1. **结构化硬件手册解析与表格防断裂**（`src/boardops/rag/parser.py`）：
   - 使用 `pymupdf4llm` 保留完整 Markdown 表格与章节标题；
   - 去除每页重复 TI 页眉页脚噪音；正则迭代修复窄列中被 `<br>` 折断的大写寄存器名（如 `RAMP<br>_EN` → `RAMP_EN`、`RESE<br>T` → `RESET`、`POW<br>ERDO<br>WN` → `POWERDOWN`）；
   - 按表格边界做原子分块（超大表格按行拆分时自动重复表头），并在子块头部注入 `[File | Page | Section | Registers]` 锚点，同时保留整页 `Parent` 上下文（204 页 → **602 个结构化子块**）。
2. **中英硬件术语扩展 + 硬件词法 BM25 + 查询自适应 RRF**（`src/boardops/rag/hybrid_v2.py`）：
   - 零延迟硬件中英对照词典扩展中文查询（如“保持模式”→`Holdover HOLDOVER_EN`、“小数杂散”→`fractional spurs ferrite bead`）；
   - 定制硬件分词器：保留精确十六进制地址（兼容 `0x0184` 与 `0x184` 互查）、保留短寄存器号（`R0`/`R59`）与完整下划线位域名；
   - 查询自适应 RRF 融合：检测到精确十六进制/寄存器符号时自动提高 BM25 权重（`1.65` vs `1.1`）。
3. **本机 `bge-reranker-v2-m3` 精排接入与消融开关**（`use_reranker=True/False`），同时更新 FastAPI `/rag/v2/ingest`、`/rag/v2/query` 及 12 项离线单元测试全部通过。

### 2. 三路消融实验真实对比（`eval/reports/rag_v1_vs_v2_report.json`）

| 版本配置 | Page Recall@5 | `exact_register` | `concept_zh` | `sequence` | MRR | Retrieve P95 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **V1 Baseline**（PyMuPDF 固定切块 + 纯向量） | 81.25% (13/16) | 66.7% (6/9) | 100.0% | 100.0% | 0.7708 | 40.19 ms |
| **V2a 混合检索**（Markdown 表格修复 + BM25 + 自适应 RRF） | **100.00% (16/16)** | **100.0% (9/9)** | **100.0%** | **100.0%** | **0.9375** | **39.38 ms** |
| **V2b 混合检索 + BGE-Reranker-v2-m3 (CPU)** | 100.00% (16/16) | 100.0% (9/9) | 100.0% | 100.0% | 0.9187 | 5153.05 ms |

### 3. 基于消融数据的核心工程结论（反“盲目堆组件”）
1. **结构化表格修复 + 硬件 BM25 + 自适应 RRF 是决定性收益来源**：`Page Recall@5` 跃升 **+18.75%**（81.25% → **100%**），`exact_register` 跃升 **+33.3%**（66.7% → **100%**），V1 失败的 `q05 (0x184)`、`q07 (0x182)`、`q14 (R0)` 全部精准召回，且 P95 保持在 **39.38 ms**。
2. **为什么 V2b 加上通用 Reranker 后 MRR 反而微降（0.9375 → 0.9187）且延迟飙升？**
   - **语义偏好偏差**：通用跨语言 Reranker 更偏爱自然语言流畅段落，偶尔会把精确寄存器表格页从 Top-1 挤到 Top-2/3；
   - **算力瓶颈**：隔离 `.venv` 默认安装 CPU 版 `torch`，568M 模型跑 15 候选 × 512 token 在 CPU 上 P95 达 5.15s（线上生产需切 CUDA GPU 或 ONNX/INT8 量化，且应对精确寄存器查询采用“条件跳过精排”或“RRF+Rerank 加权融合”）。
3. **架构决策**：将低延迟高精度的 **V2a** 作为默认在线检索路径，保留 `use_reranker` 作为可配置开关用于模糊长问句与后续 GPU 加速实验。

---

## 里程碑 3：第 3 周 V3 LangGraph 状态机诊断 Agent + MCP 2.x + Verifier（2026-11-30）

### 1. V3 核心工程升级
1. **10 组单板启动级联故障仿真库**（`src/boardops/simulator/board_sim.py`）：覆盖 PMIC 核心轨欠压级联、PLL 参考时钟全丢、PLL2 VCO 校准失败、Holdover DAC 触轨饱和、SPI_LOCK 写锁死、FPGA CRC/IDCODE/AES 解密失败、启动模式引脚 M[2:0] 误采样为 JTAG，以及 1 组**“证据不足防幻觉陷阱场景”**（偶发 SerDes 误码但无寄存器快照）。
2. **单板拓扑故障树与标准 MCP 2.x 工具服务端**（`src/boardops/tools/fault_tree.py`、`src/boardops/tools/mcp_server.py`）：
   - 显式建模单板硬件依赖拓扑（`PMIC_U1 -> PLL_LMK04828 -> FPGA_XC7K -> SERDES_CH0`）；
   - 基于官方 `mcp 2.3.0` (`MCPServer`) 将告警去噪、寄存器位域解析、故障树查询、V2a 手册检索封装为标准 MCP 工具。
3. **6 节点 LangGraph 显式状态机 + 4 项确定性防幻觉 Verifier**（`src/boardops/agent/`）：
   - `triage_and_denoise` → `inspect_hardware_state` → `retrieve_datasheet` → `synthesize_diagnosis` → `verify_diagnosis` → 条件边（通过结束 / 携带纠错反馈回环自修复 / 超 `max_retries` 触发 `escalate_to_human` 安全降级转人工）；
   - Verifier 确定性拦截 4 类幻觉：非法器件/故障分类枚举、凭空编造未出现在证据中的十六进制值（如 `0xDEAD`）、编造本轮未命中的假手册页码、证据不足时强行编造根因；
   - 已接入 FastAPI `POST /agent/diagnose`，17 项 `pytest` 单元测试与 `ruff` 全部通过。

### 2. V3 10 场景端到端实测演进（本机 RTX 5090 D + `qwen3:30b-a3b` + V2a RAG）

| 迭代版本 | Root Device Top-1 | Root Category Top-1 | Verifier 通过率 | 证据不足转人工率 | 平均 / P95 耗时 |
| :--- | :---: | :---: | :---: | :---: | :---: |
| **V3.0 初版**（`max_tokens=1600`，无器件枚举硬约束） | 80.0% (8/10) | 100.0% (10/10) | 90.0% (9/10，自修复=7) | 100.0% (1/1) | 13.59s / 57.02s |
| **V3.1 调优版**（JSON 模式 + `max_tokens=2048` + `root_device` 强枚举 + `/no_think`） | **100.0% (10/10)** | **100.0% (10/10)** | **100.0% (10/10，自修复=5)** | **100.0% (1/1)** | **9.09s / 13.37s** |

### 3. V3 实测暴露并解决的真实工程经验
1. **本地思考模型（Qwen3）的 JSON 截断陷阱**：初版 `max_tokens=1600` 经常被 `<think>` 思考链耗尽导致未输出 JSON；同时实测发现 Ollama OpenAI 兼容端点对关闭思考模式支持有限，但正因有 **LangGraph Verifier 条件回路自修复**，5/10 首轮格式异常的输出全部在重试时自动纠偏成功，将端到端有效交付率从单次调用的 ~50% 拉升至 **100% (10/10)**。
2. **器件命名标准化**：初版 2 个场景中模型把 `PLL_LMK04828` 写成了手册品牌全称 `"TI LMK04828"`；将标准器件 ID 枚举纳入 Prompt 与 Verifier Rule 1 后，Root Device Top-1 从 **80% → 100%**。
3. **证据不足防幻觉闭环生效**：在 `ambiguous_intermittent_serdes` 陷阱场景下，Agent 与 Verifier 零重试直接正确识别为 `INSUFFICIENT_EVIDENCE` 并转人工示波器/眼图排查，无任何寄存器幻觉。

---

## 里程碑 4：第 4 周 Stitch 工业控制台 + 多模态图纸分析 + 端到端架构评测（2026-11-30）

### 1. 本周落地成果
1. **基于 Google Stitch 的工业硬件诊断工作台**（`.stitch/designs/boardops_console.html` → `ui/index.html`，直接由 FastAPI 挂载于 `http://127.0.0.1:8008/`）：
   - 沿用 Stitch 生成的深色工业仪表设计系统（`#0f131c` 画布、`#4cd7f6` 示波器青、`#4fdbc8` 信号青、`#ffb95f` 告警琥珀、`#93000a` 故障红，`Geist` + `JetBrains Mono`）；
   - 集成 4 个实时交互视图：
     - **告警诊断 Agent**：10 组场景过滤、动态 4 节点硬件拓扑链、快捷十六进制位域解码器、LangGraph 节点耗时步进条、结构化根因报告与 Verifier 核验徽章；
     - **芯片手册 V2 问答**：一键复现 V1 翻车题与无答案拒答陷阱，支持切换 V2a/V2b 与 Local/Gemini 后端；
     - **多模态图纸 / 波形分析**：内置 4 张公开 TI 手册经典图表页实时高清渲染 + 本地示波器/原理图上传分析；
     - **评测消融看板**：实时读取 `eval/reports/*.json` 渲染 V1/V2a/V2b 消融柱状图、V3 Agent 10 场景成绩单与架构选型对比表。
2. **多模态图表与波形分析模块**（`src/boardops/rag/multimodal.py`）：
   - 支持 PDF 指定页（如 LMK04828 P.25 SPI 时序图、P.35 双环路框图、P.47 DLD 状态流程图、LMX2594 P.19 框图）实时渲染 PNG；
   - 双后端路由：云端走最新 `google-genai` Interactions API（`ImageContent` + `gemini-4-hydrogen`），离线走本机 Ollama 视觉模型（`llava`）。
3. **三路架构选型对照脚本**（`eval/compare_architectures.py`）：统一对比 `Local V2a RAG` vs `Cloud Gemini RAG` vs `Gemini Long-Context (整本 PDF DocumentContent 直出)`。

### 2. Local V2a RAG 端到端生成与防幻觉拒答实测（`eval/reports/architecture_comparison.json`）

| 架构路线 | 数据隐私 | 关键词覆盖率 | 页码引用规范率 | 无答案拒答率 | Avg 耗时 | Avg Token / Query |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **Local V2a RAG (`qwen3:30b-a3b`)** | 100% 本地不出域 | **79.2%** | **100.0%** | **100.0%** | **4.98 s** | **3,965** |

> **与 Long-Context 选型对比结论**：204 页手册通过 V2a 混合检索+父子上下文后，单次查询仅消耗约 **~4K tokens**（约为整本 128 页 PDF 直出的 1/30），在纯离线 5090 D 环境下实现了 **100% 页码溯源规范率**与 **100% 无答案防幻觉拒答率**；填入 `GEMINI_API_KEY` 后可随时执行 `--tracks all` 补齐云端 Gemini 4 RAG 与 Long-Context 实测列。

### 3. 全量回归验证
- `uv run --extra dev --extra rerank --extra agent pytest -v`：**19 passed**
- `uv run --extra dev --extra rerank --extra agent ruff check src tests eval`：**All checks passed**

---

## 里程碑 5：生产级工程硬化（P0 + P1 社招高频面经全覆盖，v1.0 封板 · 2026-11-30）

对照 2025–2026 年大模型应用 / RAG / Agent 社招高频“生产就绪拷打”面经，定向补齐 5 大工程能力并全部实测验证：

### 1. 新增生产级能力
1. **真 SSE 双流式输出**（`POST /rag/v2/query/stream` & `POST /agent/diagnose/stream`）：
   - RAG 逐 Token 推送（先推引用切片再推流式正文）；
   - LangGraph Agent 通过原生 `.stream(stream_mode="updates")` 逐节点实时推送耗时与摘要，Stitch 控制台 5 节点进度条实时点亮。
2. **硬件实体“双重门控”语义缓存**（`src/boardops/ops/semantic_cache.py`）：
   - **关键实测发现**：用本机 `bge-m3` 实测，同一寄存器 `0x184` 换种问法的余弦相似度为 **`0.9216`**，而**不同寄存器 `0x182 vs 0x184` 的同句式相似度竟然高达 `0.9762`**！证明纯向量单阈值缓存绝对无法在硬件场景安全工作；
   - 因此落地**双重门控**：`cosine >= 0.88` 且 `hardware_entity_signature`（芯片型号 + 归一化十六进制地址 + R 编号 + 下划线位域名）严格一致，并排查修复了 Windows 本地 Qdrant `delete_collection` SQLite 残留问题（提供 `clear()` 清空点集）。
3. **SQLite 持久化 Trace 审计 + 多轮长短期记忆裁剪**（`src/boardops/ops/trace_store.py`）：
   - 所有 RAG / Agent / 追问请求自动落盘 `.local_data/boardops.db`（支持 `GET /ops/traces` 与 `GET /ops/traces/{trace_id}` 事后回溯 Bad Case）；
   - `POST /agent/followup` 始终保留初始诊断背景锚点（`system_context`），对历史对话按字符预算滑动窗口裁剪防止上下文爆炸。
4. **熔断降级、并发背压与安全合规护栏**（`src/boardops/llm/client.py`、`src/boardops/ops/guardrails.py`）：
   - `LLMGateway` 增加超时控制与主备模型自动 Failover（`qwen3:30b-a3b` 异常自动切本机 `qwen3.5:9b`）+ `BoundedSemaphore` 并发背压保护；
   - 输入端拦截中英文 Prompt Injection 攻击；路由至云端 Gemini 前自动正则脱敏内网 IP、MAC、单板 SN 和 API 密钥。

### 2. 分层并发压测与缓存实测结果（`eval/reports/concurrency_bench.json`，本机 RTX 5090 D）

| 压测层级 | 并发 / 条件 | 吞吐 (QPS) | P95 延迟 | 工程结论 |
| :--- | :--- | :---: | :---: | :--- |
| **确定性硬件工具**（告警去噪+位域解码） | 16 并发（240 请求） | **16,877.28** | **0.06 ms** | 纯 CPU 确定性层完全不是瓶颈 |
| **V2a 混合检索**（Qdrant+BM25+RRF） | 1 / 4 / 8 并发 | 34 → **148.12 → 165.82** | **19.0 / 34.7 / 76.1 ms** | 千级切片百 QPS 稳态响应 |
| **硬件实体门控语义缓存** | 命中 vs 冷查询（5106 ms） | — | **24.32 ms（提速 210x）** | `0x182` 高相似（**0.9762**）**100% 拦截零误命中** |
| **SSE 真流式（Qwen3-30B）** | 稳态冷查询 | — | TTFT **4.02 s** vs 整句 **5.11 s** | 降低 21.2% 等待感知（非思考模型降幅更大） |
| **本机 Ollama 单卡 GPU 排队** | 1 并发 → 4 并发 | 3.79 → **4.87** | **318.8 ms → 818.3 ms** | 延迟飙升 **2.57x** 吞吐仅增 28%，量化验证生产必切 **vLLM Continuous Batching** |

### 3. v1.0 封板全量回归验证
- `uv run --extra dev --extra rerank --extra agent pytest -v`：**24 passed in 2.18s**
- `uv run --extra dev --extra rerank --extra agent ruff check src tests eval`：**All checks passed**

---

## 里程碑 6：Docker 全栈容器化 + Google AI Ultra / Gemini 4 实测闭环（v1.1 · 2026-11-30）

### 1. Docker 全栈容器化与真实网络服务压测
1. **双容器一键编排**（`Dockerfile`、`.dockerignore`、`docker-compose.yml`）：
   - `boardops-qdrant`（`qdrant/qdrant:latest`，端口 `6333/6334`，持久化数据卷挂载于 D 盘 `.docker_data/qdrant`，不占用 C 盘）；
   - `boardops-api`（基于 `python:3.12-slim` + 阿里云 PyPI 镜像 + `uv` 构建，映射宿主机端口 `8008`，通过 `QDRANT_URL=http://qdrant:6333` 连容器内 Qdrant、通过 `host.docker.internal:11434` 调用宿主机 RTX 5090 D Ollama GPU 推理）。
2. **真实环境排障记录**：
   - 宿主机 31 个默认 Docker 网段（`172.17-31/16` 与 `192.168.0-240/20`）已被其他项目占满导致 `docker compose up` 建网失败 → 在 `docker-compose.yml` 中显式配置自定义 `10.219.0.0/24` IPAM 子网无痛隔离解决；
   - 实测容器间联调：`GET http://127.0.0.1:8008/health`、`GET /`（Stitch 控制台 200 OK）及 `POST /rag/v2/query`（容器 API → Docker Qdrant 检索 `23.72 ms` → 宿主机 Ollama 生成）全链路打通。
3. **Docker Qdrant Server 建库与分层并发压测实测**（`eval/reports/rag_v2a_report.json` & `eval/reports/concurrency_bench.json`）：
   - 全量 V2 建库（204 页 → 602 块）：Page Recall@5 = **`100.0%` (16/16)**、精确寄存器 = **`100.0%` (9/9)**、MRR = **`0.9375`**、Retrieve P95 = **`62.66 ms`**；
   - 分层压测：确定性工具 16 并发 **`16,301.14 QPS`（P95 `0.07 ms`）**；Docker Qdrant 混合检索 4 并发 **`98.79 QPS`（P95 `41.80 ms`）** / 8 并发 **`147.55 QPS`（P95 `78.56 ms`）**；
   - 语义缓存实测：同寄存器改写（`0x0184` vs `0x184`，`sim=0.9216`）命中 **`44.93 ms`（提速 `125.1x`）**；不同寄存器同句式（`0x182` vs `0x184`，`sim=0.9762`）**`100%` 拦截零误命中**；SSE TTFT **`4,352.27 ms` vs `5,618.86 ms`（-22.5%）**。

### 2. Google AI Ultra 订阅权益与 Gemini 4 实测调优记录
1. **SDK 与工程边界排障（均已沉淀入主干代码）**：
   - **AI Ultra 赠金激活机制**：通过 Google Developer Program 查明账号每月自动发放 **\$40 GCP/AI 赠金**（Tier 1 账号），AI Studio Prepay 需象征性充值 \$5 激活后优先扣除 \$40 赠金；
   - **Gemini 4 思考预算与超时控制**：`gemini-4-hydrogen` 默认 `thinking_level="high"` 且思考 Token（`total_thought_tokens`）计入 `max_output_tokens`，导致小配额下正文被截断为空 → 文本 RAG 下调至 `thinking_level="low"`、高密度硬件时序图设为 `thinking_level="medium"`，并将 `max_output_tokens` 上调至 `4096`，同时为所有客户端增加 `90s/120s` 显式超时与 `503/429` 指数退避重试；
   - **多段输出提取修复**：捕获 `google-genai 3.6.1` 在多模态响应中 `ModelOutputStep.content` 含多个文本块时 `interaction.output_text` 仅返回末尾 `\n` 的边界问题 → 新增 `extract_interaction_text()` 拼接全部 `model_output` 文本块；
   - **离线评测缓存隔离**：在 `eval/compare_architectures.py` 中显式关闭语义缓存（`use_cache=False`），确保三路架构对比 100% 为公平冷启动实测。

### 3. 三路架构选型实测对比（`eval/reports/architecture_comparison.json` + `eval/reports/gemini_ultra_eval.json`，6 题分层抽样，均冷启动 `use_cache=False`）

| 架构路线 | 数据隐私边界 | 关键词命中 | 引用规范率 | 无答案拒答率 | Avg 耗时 | P95 耗时 | Avg Token / Query | `gemini-decision-1` 校准评分 (`P(引用可信) / P(解答清晰)`) |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **Local V2a RAG (`qwen3:30b-a3b`, RTX 5090 D)** | **100% 本地不出域** | `83.3%` | **`100.0%`** | **`100.0%`** | `6,838 ms` | `17,069 ms` | **`3,946`** | `0.932 / 0.934` |
| **Cloud Gemini 4 RAG (`gemini-4-hydrogen`)** | 仅发 5 个脱敏父页 | **`86.7%`** | **`100.0%`** | **`100.0%`** | **`4,880 ms`** | **`6,212 ms`** | **`3,604`** | **`0.951 / 0.957`** |
| **Gemini 4 Long-Context (`gemini-4-hydrogen`, 整本 PDF)** | 整本公开 PDF 上云 | `81.7%` | `100.0%` | `100.0%` | `18,367 ms` | `29,349 ms` | **`161,004`** | `0.937 / 0.963` |

> **核心选型结论（回答“有 1M 上下文为什么还要做 RAG？”）**：
> 在完全相同的 **`gemini-4-hydrogen`** 模型上，**Cloud RAG 相比整本 PDF Long-Context 实现 Token 成本直降 `44.7x`（`3,604` vs `161,004`）、平均延迟提速 `3.76x`（P95 提速 `4.72x`）、关键词命中率反超 `+5.0pp`（`86.7%` vs `81.7%`）且独立校准裁判的引用可信度更高（`0.951` vs `0.937`）**；而 **100% 内网不出域的 Local V2a RAG** 在零云端费用下仍以 `83.3%` 命中率与 `2.69x` 速度优势跑赢云端整本 PDF 长上下文。

### 4. 多模态硬件时序图实测 PK（TI LMK04828 P.25 SPI 时序图 PNG，零文本输入）

| 多模态后端 | 耗时 | Total Tokens | 输出长度 | 实测工程解读质量 |
| :--- | :---: | :---: | :---: | :--- |
| **Local `llava:latest` (7B, RTX 5090 D)** | `27,464.6 ms` | `1,932` | `1,047 chars` | **退化复读失败**：陷入 25 次模板句循环，未提取出任何 SPI 帧字段、ns 级时序参数或相噪约束 |
| **Cloud `gemini-4-hydrogen` (`thinking_level="medium"`)** | **`15,094.5 ms`** (**快 1.82x**) | `3,715` | **`2,249 chars`** | **专家级精准读图**：零文本提示直接从时序图中读出 24-bit MSB-first 帧结构、`td_S >= 10ns`、`td_H >= 10ns`、`td_V <= 20ns`、`tc_S >= 10ns`、`tc_H >= 30ns`、`20 MHz` 最高频率、**5 ns 回读时序裕量计算**、以及 `>= 30 V/us` 压摆率与 VCO 锁定时翻转导致相噪恶化的隐藏注释 |

> **架构设计闭环**：纯文本手册问答与敏感告警诊断走 **100% 本地 RTX 5090 D + Docker Qdrant** 保证零出域与低成本；对非涉密公开器件的高密度小字时序图/波形图，可按需路由至 **Gemini 4 多模态后端** 补齐 7B 本地视觉模型的精度短板，并用 **`gemini-decision-1`（Decisions API）** 作为离线无偏校准裁判防止“自评偏差”。

---

## 里程碑 7：v2.0 企业级多源异构知识库、120 题消融与零泄露 SFT 蒸馏管线（v2.0.0-rc1 · 2026-11-30）

### 1. 企业级多源语料扩展（7 大单板子系统 × 7 种研发文档格式 + SHA-256 增量索引）
1. **器件与语料扩容近 4 倍**：
   - 新增 7 颗 TI 官方公开芯片数据手册（全部校验 `%PDF` 头）：`UCD90120A`（59p 12路电源时序）、`TPS546D24A`（179p 40A PMBus 电源）、`DP83867IR`（138p 千兆以太网 PHY）、`DS125DF1610`（85p 12.5G SerDes Retimer）、`TCA9548A`（42p 8通道 I2C 开关）、`INA226`（41p 电流/功率监控）、`TMP117`（50p 温度传感器），合并原有 `LMK04828` + `LMX2594`，总计 **9 颗真实器件 · 798 页 PDF**；
   - 新增 6 类企业级非 PDF 研发资料（`data/knowledge_docs/`）：多 Sheet 工程台账 `.xlsx`、BOM/总线地址表 `.csv`、正式硬件工程变更单 `.docx`、值班排障 SOP `.md`、硬件拓扑 `.yaml` + 门限配置 `.json`、以及 15 例历史脱敏工单复盘 `.txt`。
2. **统一解析、SHA-256 增量同步与元数据过滤**（`multi_format_parser.py`、`index_manifest.py`、`hybrid_v2.py`）：
   - 16 份文件首次全量写入 Docker Qdrant：**`2,680` 切片**（`datasheet_pdf: 2640, log_txt: 15, markdown: 6, docx: 6, excel: 6, yaml: 3, csv: 2, json: 2`），耗时 `568.91 s`；
   - 二次 SHA-256 增量同步校验：**`added=0, modified=0, skipped=16, deleted=0`，耗时仅 `0.31 s`**（相比全量重建提速 **`1,835x`**，零多余向量化开销）；
   - 新增 `doc_types` / `subsystems` / `chip_models` 元数据联合过滤，并在分词器与实体提取器中打通 TI `79h`/`7Ah`/`06h` 后缀写法与 `0x79` 双向归一化。

### 2. 120 题多源对抗 RAG 检索消融（V2.0 → V2.1，2,680 切片 Docker Qdrant）
构造并自动核验 **120 题多源对抗评测集**（`data/eval_sets/rag_qa_v2.jsonl`，100 道可答题 + 20 道跨芯片/虚假寄存器拒答陷阱），实测暴露多源企业知识库的两类真实干扰（85 页 PDF 切片体量压倒 2 块 BOM CSV、中文 SOP 抢排英文原手册、跨芯片词法混淆）并引入 **V2.1 芯片实体对齐 + 文档意图软路由 RRF**：

| 版本 | 语料规模 | Page Recall@5 | Doc Hit@5 | **MRR** | `exact_register` | `numeric_timing` | `ecn_sop_postmortem` | `cross_format` | Retrieve P95 |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **V2.0 (多源混合基线)** | 16 文件 / 2,680 块 | `93.0%` (93/100) | `94.0%` | `0.7987` | `94.3%` (33/35) | `92.0%` (23/25) | `100.0%` (20/20) | `76.9%` (10/13) | `90.58 ms` |
| **V2.1 (+芯片实体与文档意图软路由)** | 16 文件 / 2,680 块 | **`98.0%` (98/100, +5.0pp)** | **`98.0%`** | **`0.9183` (+0.1196)** | **`100.0%` (35/35)** | **`100.0%` (25/25)** | **`100.0%` (20/20)** | **`84.6%` (11/13)** | **`78.56 ms`** |

### 3. 7 芯片确定性工具 + 30 组 Hold-out 故障诊断场景扩展
- `register_tools.py` 扩展至 **7 个真实硅片位域解码 Schema**（新增 `TPS546D24A 79h`、`DP83867IR 0x0011`、`DS125DF1610 0x01`、`INA226 06h`、`TMP117 01h`），并同步更新 `fault_tree.py`（7 大子系统、22 类标准故障枚举）与 `mcp_server.py`；
- `board_sim_v2.py` 新增 20 组企业级 Hold-out 故障场景（含双根因并发乱序时间戳仲裁 + 4 组证据不足/矛盾告警转人工陷阱），总计 **30 组 Hold-out 场景**确定性路由验证 **30/30 (100%)** 通过。

### 4. 4 重确定性清洗零泄露 SFT 蒸馏数据集实测漏斗（`data/finetune/dataset_quality_report.json`）
结合确定性位域/故障树真值 + `gemini-4-hydrogen` 教师蒸馏合成原始 **1,175 条**候选样本（外加 20 题独立防遗忘测试集 `general_forgetting_eval_20q.jsonl`），经 4 重确定性门禁清洗：

| 清洗阶段 / 门禁 | 拦截剔除数 | 拦截原因与工程价值 |
| :--- | :---: | :--- |
| **原始蒸馏候选** | 1,175 条进入 | 覆盖 4 大能力：JSON 故障诊断 + 多源 RAG 溯源/拒答 + 位域追问 + 通用防遗忘回放 |
| **Gate 1–2（Schema & 十六进制防幻觉）** | **剔除 4 条** | 真实捕获教师模型在 Pillar A 中编造的未出现十六进制数值，防止“教坏学生模型” |
| **Gate 3（页码溯源 & 拒答规范）** | **剔除 3 条** | 拦截缺少精确 `[file P.N]` 引用或拒答不规范的样本 |
| **Gate 4（`bge-m3` 零泄露语义去重 vs 150 条冻结测试集）** | **剔除 93 条泄露 + 227 条近重复** | 强制清理与 120 题 RAG + 30 组 Hold-out 场景余弦 `>= 0.85` 的潜在泄露样本及 `>= 0.96` 内部重复 |
| **最终零泄露精品集** | **848 条 (`764 train` / `84 val`)** | `A_diagnosis_json: 215`, `B_rag_grounded_qa: 275`, `B_rag_refusal_negative: 86`, `C_register_followup: 172`, `D_general_replay: 100` |

### 5. 底座模型调研与 Colab Ultra Linux A100/H100 交付物
- 联网调研 2026 生态后选定标准 Dense GQA 架构 **`Qwen/Qwen3-8B`** 为微调底座（规避 `Qwen3.5-9B` 3:1 GDN 混合注意力状态在 GGUF 量化与 `vLLM` Prefix Caching 上的兼容风险，同时将本机 `qwen3.5:9b` 纳入五方未微调对照基准）；
- 已生成 2 份 Colab A100/H100 一键 Notebook（`notebooks/01_colab_qlora_sft_qwen3_8b.ipynb`、`notebooks/02_colab_vllm_benchmark_and_gpu_rerank.ipynb`）及本地五方对比评测脚本（`eval/run_finetune_ablation.py`）；
- 全量质量校验：`ruff check src tests eval scripts` 零告警，`pytest -v` **28/28 passed**。

---

## 里程碑 8：Stage 4 云端 Blackwell 96 GB 真实 QLoRA 蒸馏微调与双格式导出（2026-11-30）

### 1. 训练环境与工程排障记录（Colab Pro+ / Google AI Ultra）
- **云端算力**：Google Colab Pro+ G4 实例 — **NVIDIA RTX PRO 6000 Blackwell Server Edition（97,887 MiB ≈ 96 GB VRAM）** / 176.88 GB RAM / 235.68 GB NVMe；
- **软件栈**：`Unsloth 2026.11.13` + `Transformers 5.17.0` + `PyTorch 2.14.1+cu130` + `CUDA 13.0` + `Triton 3.8.0`；
- **实操排障沉淀**：
  1. **Transformers 5.17 / TRL 2026 API 变更**：`SFTConfig` 移除 `warmup_ratio` 参数导致 `TypeError` → 切换为 `warmup_steps=8`（占 144 总步数的 5.5%），并将 `unsloth` 导入置于 `trl` 之前启用完整 2x 优化（`Padding-free` + 智能显存梯度卸载）；
  2. **超长截断防 NaN 保护**：`train_on_responses_only` 仅对 `<|im_start|>assistant\n` 之后计算 Loss，自动过滤 11/764 条训练样本与 1/84 条验证样本（>4096 token 截断致标签全为 `-100`），保障 144 步训练全程无 NaN、梯度范数平稳；
  3. **子进程显存彻底隔离与 GGUF 落盘兼容**：独立子进程 `train_qlora.py` 训练完成后进程退出 100% 释放全部 96 GB 显存供 Stage 5 `vLLM` 使用；捕获 Unsloth `save_pretrained_gguf` 写入 `*_gguf` 兄弟目录的行为并自动归位至 `boardops_qwen3_8b_gguf/`。

### 2. QLoRA SFT 真实训练与收敛曲线数据（`eval/reports/qlora_training_metrics.json`）

| 参数 / 指标 | 实测值 | 说明 |
| :--- | :---: | :--- |
| **底座模型** | `unsloth/Qwen3-8B` (Dense GQA) | 规避混合注意力架构在 GGUF / Prefix Cache 兼容风险 |
| **LoRA 配置** | `r=16, alpha=32, dropout=0.0` | 全 7 线性投影层 (`q/k/v/o/gate/up/down_proj`) |
| **可训练参数量** | **43,646,976 / 8,234,382,336 (`0.5301%`)** | 有效样本：`753 train / 83 val`，`batch=16` (`4×4`)，`144 steps` (`3 epochs`) |
| **训练纯耗时 / 全流程耗时** | **`439.61 s` (7.33 min)** / **`785.3 s` (13.1 min)** | 全流程含 16 GB BF16 权重合并 + `llama.cpp` `Q4_K_M` GGUF 量化 |
| **峰值显存 (Peak VRAM)** | **`58.08 GB`** | 充分复用 96 GB 显存跳过多余激活重算提速 |
| **Train Loss 收敛** | **`1.3567` → `0.3487`** | Step 5→140 稳定收敛，无梯度爆炸 |
| **Val Loss 收敛与最优回滚** | **`0.7768` → 最优 `0.6448` (Step 100)** | Step 20:`0.7768` → 40:`0.6973` → 60:`0.6705` → 80:`0.6550` → **100:`0.6448`** → 120:`0.6776`（Epoch 3 轻度过拟合被 `load_best_model_at_end=True` 自动回滚拦截） |
| **双格式导出产物** | `boardops_qwen3_8b_merged_bf16` (16 GB) + `Qwen3-8B.Q4_K_M.gguf` (~5.0 GB) | BF16 供 Stage 5 Linux `vLLM` 压测；`Q4_K_M` GGUF 供本地 RTX 5090 D Ollama 部署 |

---

## 里程碑 9：Stage 5 生产级 Linux `vLLM` 高并发压测与 GPU Reranker FP16 实测（2026-11-30）

在 Stage 4 子进程退出 100% 释放全部 96 GB 显存后，在同一 **NVIDIA RTX PRO 6000 Blackwell Server Edition (96 GB)** 上直接拉起合并后的 **`boardops_qwen3_8b_merged_bf16`** 执行真实 Linux `vLLM` 生产压测（共享系统前缀 `5,998` 字符 ≈ 2K tokens，覆盖 `1 / 4 / 8 / 16 / 32` 并发）及 `BAAI/bge-reranker-v2-m3 (FP16)` GPU 重排实测。

### 1. 真实 Linux `vLLM` 三路对比压测结果（`eval/reports/vllm_benchmark_report.json`）

| 并发度 | 无 Prefix Cache (`QPS` / `tok/s`) | 无 Cache `TTFT P95` / `E2E P95` | **+ Automatic Prefix Caching (`QPS` / `tok/s`)** | **+ Prefix Cache `TTFT P95` / `E2E P95`** | **+ Guided JSON (`max_tokens=600`) 合法率 & `TTFT P95`** |
| :---: | :---: | :---: | :---: | :---: | :---: |
| **`C=1`** | `0.39` / `74.2` | `157.25 ms` / `2.81 s` | **`0.41` / `77.8`** | **`28.99 ms` (-81.6%)** / `2.68 s` | **`100.0%` (`29.69 ms`, +0.7ms 零感知开销)** |
| **`C=4`** | `1.21` / `227.4` | `498.88 ms` / `3.57 s` | **`1.55` / `284.4`** | **`41.10 ms` (-91.8%)** / `2.75 s` | — |
| **`C=8`** | `1.89` / `349.9` | `1,165.63 ms` / `5.10 s` | **`2.80` / `513.7`** | **`60.97 ms` (-94.8%)** / `2.89 s` | **`100.0%` (`74.47 ms`, `469.9 tok/s`)** |
| **`C=16`** | `2.68` / `509.3` | `2,300.79 ms` / `7.63 s` | **`5.14` / `952.4`** | **`105.93 ms` (-95.4%)** / `3.20 s` | **`100.0%` (`102.19 ms`, `851.4 tok/s`)** |
| **`C=32`** | `3.38` / `622.7` | `4,519.57 ms` / `13.30 s` | **`8.59` (`2.54x`) / `1,619.0 tok/s`** | **`152.05 ms` (-96.6%, 快 `29.7x`)** / **`3.94 s` (`3.38x`)** | — |

### 2. 真实 GPU Reranker 延迟压测（`eval/reports/gpu_rerank_report.json`）

| 精排后端 | 模型与精度 | 候选池大小 | 压测轮数 | Avg 延迟 | P50 延迟 | **P95 延迟** | 对比 CPU 加速比 |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **本地 CPU (V2b 基线)** | `BAAI/bge-reranker-v2-m3 (FP32)` | 15 条 | 16 题 | — | — | `5,153.05 ms` | `1.0x` |
| **云端 GPU (Blackwell)** | **`BAAI/bge-reranker-v2-m3 (FP16)`** | **15 条** | **40 轮** | **`5.62 ms`** | **`5.51 ms`** | **`5.69 ms`** | **`905.6x` 加速** |

### 3. Stage 5 实操排障与生产架构洞察
1. **共享长前缀的 Prefill 瓶颈消除**：单板诊断/多源 RAG 系统存在大量共享的硬件拓扑与寄存器速查表 System Prompt（~2K tokens）。无 Prefix Caching 时 `C=32` 的 `TTFT P95` 恶化至 **`4.52 s`**；开启 `vLLM` Automatic Prefix Caching 后 Prefill KV 块直接复用，**`TTFT P95` 骤降 96.6% 至 `152 ms`（提速 `29.7x`），总输出吞吐从 `622.7` 飙升至 `1,619.0 tok/s`（`2.54x`）**；
2. **Guided Decoding FSM 排障实录**：初版 `5A-3` 设 `max_tokens=220` 导致中文 6 字段诊断 JSON 在第 220 token 处触发 `length` 截断（未输出闭合 `}`）；将 `max_tokens` 调整至 `600` 后，在 `C=1/8/16` 下实现 **`100.0%` 严格 JSON Schema 合规率**，且有限状态机（FSM）约束带来的 TTFT 额外开销几乎为零（`C=1`: `28.99 ms → 29.69 ms`，`C=16`: `105.93 ms → 102.19 ms`）；
3. **补齐本地 CPU Reranker 瓶颈**：将 V2b 的 `5.15s` CPU 精排迁移至 FP16 GPU 后延迟压至 **`5.69 ms`（905.6x 加速）**，使生产环境完全具备全天候在线开启高精度 Reranker 的工程条件。

---

## 里程碑 10：Stage 6 本地 RTX 5090 D 五方 30 场景 Hold-out + 防遗忘 + 无脚手架 SFT 增量评测与 `v2.0.0` 封板（2026-12-01）

将 Stage 4 导出的 **`boardops-qwen3-8b-v1.Q4_K_M.gguf`（4.68 GB）** 通过 Google Drive 备份并迁回本机 `E:\AI_Models\boardops_qwen3_8b_gguf\`，按训练一致的 Qwen3 非思考 ChatML 模板注册为本地 Ollama **`boardops-qwen3-8b:v1`**，并与原版 `qwen3:8b`、`qwen3.5:9b`、`qwen3:30b-a3b` 及云端 `gemini-4-hydrogen` 执行全量五方公平对照。

### 1. 端到端 LangGraph Agent 五方对比实测（`eval/reports/finetune_ablation_report.json`，30 组 Hold-out 故障场景 + 20 题 `gemini-decision-1` 通用防遗忘）

| 模型（本地 RTX 5090 D / 云端） | 参数 / 体积 | Device Top-1 | Category Top-1 | **零重试一次通过 (`ZeroRetry`)** | **最终 Verifier 通过率** | 防瞎编拒答 (`4 陷阱`) | Avg / **P95 耗时** | 20 题通用防遗忘 (`gemini-decision-1`) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **`qwen3:8b` (Base 8B 未微调)** | 8B / 5.0 GB | `100.0%` | `100.0%` | `83.33%` (25/30) | `100.0%` | `100.0%` | `2.21 s` / `4.14 s` | `0.5780` (`100%` 非空) |
| **`qwen3.5:9b` (GDN 混合 9B 未微调)** | 9B / 6.6 GB | `100.0%` | `100.0%` | **`6.67%` (2/30)** | **`6.67%`** | `100.0%` | `34.76 s` / **`37.17 s`** | `0.3098` (`0%` 非空，思考截断) |
| **`qwen3:30b-a3b` (本地 30B MoE)** | 30B / 18.0 GB | `100.0%` | `100.0%` | **`53.33%` (16/30)** | `96.67%` | `100.0%` | `10.85 s` / **`22.03 s`** | `0.3098` (`0%` 非空，思考截断) |
| **`boardops-qwen3-8b:v1` (QLoRA 8B)** | **8B / 5.0 GB** | **`100.0%`** | **`100.0%`** | **`83.33%` (`+30.0pp` vs 30B)** | **`100.0%` (`+3.33pp` vs 30B)** | **`100.0%`** | **`3.01 s` (`3.61x`) / `6.27 s` (`3.51x`)** | **`0.5523` (保留原 8B `95.6%`)** |
| **`gemini-4-hydrogen` (云端旗舰对照)** | Cloud Tier 1 | `100.0%` | `100.0%` | **`100.0%` (30/30)** | `100.0%` | `100.0%` | `6.14 s` / `11.44 s` | `0.9676` (`100%` 非空) |

### 2. 无脚手架纯模型 SFT 增量探针（`eval/reports/raw_sft_gain_probe.json`，剥离 `fault_tree_hint` 与 Verifier 重试）
为排除确定性 LangGraph 脚手架掩盖模型自身能力差异，直接向 `qwen3:8b`（未微调）与 `boardops-qwen3-8b:v1`（QLoRA 微调）输入 15 组覆盖 7 大子系统的原始告警与未解码十六进制快照（零提示、零重试），外加 20 题冻结 Hold-out 跨芯片陷阱拒答测试：

| 纯模型（零故障树提示、零重试） | 严格 8 字段 JSON 合规 | **Raw Root Device Top-1** | **Raw Root Category Top-1** | 20 题 Hold-out 陷阱拒答率 |
| :--- | :---: | :---: | :---: | :---: |
| **`qwen3:8b` (Base 8B 未微调)** | `100.0%` | `93.3%` (14/15) | `80.0%` (12/15) | `100.0%` (20/20) |
| **`boardops-qwen3-8b:v1` (QLoRA 8B)** | **`100.0%`** | **`100.0%` (15/15, `+6.7pp`)** | **`93.3%` (14/15, `+13.3pp`)** | **`100.0%` (20/20)** |

### 3. Stage 6 深度误差分析与核心工程发现（面试高含金量实证）
1. **小模型越级反超 30B 大模型**：`boardops-qwen3-8b:v1`（5 GB）在完整 Agent 30 组 Hold-out 上以 **`3.6x` 更小显存**与 **`3.51x` 更低 P95 延迟（6.27s vs 22.03s）**，在一次通过率（`83.33%` vs `53.33%`, **`+30.0pp`**）与最终通过率（`100.0%` vs `96.67%`）上全面反超未微调的 `qwen3:30b-a3b`；同时在剥离脚手架的直测探针中较同底座 `qwen3:8b` 取得 **`+6.7pp` 器件定位**与 **`+13.3pp` 故障分类**净增益；
2. **实测坐实为何放弃 `Qwen3.5-9B` 底座**：`qwen3.5:9b` 在 Ollama OpenAI 协议下强行输出冗长 `<think>` 链条，在 28/30 场景耗尽 `max_tokens=2048` 触发 JSON 截断（`ZeroRetry=6.67%`, `P95=37.17s`）；同样在 `max_tokens=512` 的 20 题通用评测中，`qwen3.5:9b` 与 `qwen3:30b-a3b` 均因思考链耗尽导致正文非空率为 `0%`（得基准底分 `0.3098`），而经非思考 ChatML 模板对齐微调的 `boardops-qwen3-8b:v1` 单题通用问答耗时仅 **`302 ms`**（对比原版 `qwen3:8b` `3,094 ms` 快 **`10.2x`**）且保持了原 8B **`95.6%`** 的通用能力（`0.5523` vs `0.5780`），成功避免灾难性遗忘；
3. **SFT 参数记忆 vs RAG 严格溯源冲突的真实工程案例**：对 `boardops-qwen3-8b:v1` 在 Agent 中触发重试的 5 个案例做逐条 Trace 审计发现，模型并非胡编乱造，而是**凭 SFT 参数记忆主动写出了 TI 芯片手册真实页码**（`ti_tps546d24a_datasheet.pdf P.107`、`ti_ds125df1610_datasheet.pdf P.32`、`ti_ina226_datasheet.pdf P.27`）；因为本轮 RAG 未召回对应页，确定性 **Verifier Rule 3（`0.19 ms`）** 严格将其判定为“未检索溯源引用”并触发 1 轮自修复转为 100% 检索对齐引用——生动印证了企业级系统中**“领域 SFT 提升推理能力 + 确定性 Verifier 守住审计红线”**协同设计的必要性。

### 4. `v2.0.0` 全栈集成与最终验收
- 更新 `src/boardops/rag/hybrid_v2.py`、`src/boardops/api/main.py`（新增 `POST /rag/v2/sync`、`doc_types/subsystems/chip_models` 过滤与全部 v2.0 报告/Loss 曲线端点）及 Stitch 控制台 `ui/index.html`（模型选择器集成 `boardops-qwen3-8b:v1`、多源格式过滤、v2.0 全栈评测看板）；
- 重建并验证双容器 `docker compose up -d --build boardops-api`；全量 `ruff` 零告警、`pytest` 全部通过，正式打 Tag **`v2.0.0`**。

---

## 里程碑 11：v2.1 True $\pi_{\text{ref}}$ DPO 两阶段后训练闭环、无脚手架 100% 探针与 Cloud Run 公网演示上线（`v2.1.0` · 2026-12-01）

针对里程碑 10 深度误差分析暴露出的核心工程冲突——**纯 QLoRA SFT 模型凭参数记忆主动吐出真实 TI 手册页码（`P.107/P.32/P.27`），因本轮 RAG 未召回该页而被确定性 Verifier Rule 3 拦截重试（`ZeroRetry = 83.33%`）**——完成从数据构造、严格参考模型对齐训练到本地六方实测与公网部署的全量闭环升级。

### 1. 零泄露 Verifier 偏好对构造与 True $\pi_{\text{ref}}$ 两阶段架构
- **零泄露 DPO 数据集**（`scripts/build_dpo_dataset.py` → `data/finetune/dpo_dataset_report.json`）：100% 仅从已清洗的 `boardops_sft_v1_train/val` 派生，与 30 组 Hold-out 故障场景及 120 题冻结 RAG 评测集严格零泄露（`holdout_leakage_count = 0`），产出 **`344` 对偏好样本（`311 train / 33 val`）**。每条 Chosen 均通过全部 4 项 Verifier 确定性规则，每条 Rejected 均确定性触发真实高迷惑度违例（`rule3_parametric_citation: 97`、`rule3_empty_hits_datasheet_ref: 43`、`rag_citation_drift: 92`、`rag_refusal_hallucination: 51`、`rule1/2/4: 61`）；
- **规避 PEFT `disable_adapter()` 退化陷阱**：若直接在 SFT PEFT LoRA 上跑 `DPOTrainer(ref_model=None)`，参考策略会误退回未微调的原始 Base 模型。我们在云端 **NVIDIA A100-SXM4-80GB** 采用独立子进程两阶段管线（`notebooks/04_colab_sft_dpo_v21_runner.ipynb`）：
  1. **Stage 4A**：运行 100 步最优 QLoRA SFT（`512.3s`, `Val Loss = 0.6582`, Peak VRAM `56.29 GB`）并合并导出 `sft_merged_bf16`；
  2. **Stage 4B**：独立子进程加载 `sft_merged_bf16` 作为**真正参考模型 $\pi_{\text{ref}}$**，挂载全新 DPO LoRA（`r=16, alpha=32, beta=0.1, lr=5e-6, 2 epochs, 78 steps`），训练 `1,003.3s`（Peak VRAM `55.53 GB`），`Train DPO Loss` 由 **`0.6874 → 0.3192`**、`Best Val DPO Loss = 0.3497`、**验证集偏好准确率 `100.0%`**、`Best Val Reward Margin = +1.0985`（`Train Final Margin = +1.2015`），同步导出 `boardops-qwen3-8b-v2-dpo.Q4_K_M.gguf`（4.68 GB）与双面板曲线 `eval/reports/dpo_training_curve.png`。

### 2. 本地 RTX 5090 D 六方 30 场景 Hold-out + 20 题防遗忘 + 无脚手架纯模型探针终极对比

| 模型（本地 RTX 5090 D / 云端） | 显存体积 | Device / Cat Top-1 | **零重试一次通过 (`ZeroRetry`)** | **最终 Verifier** | 防瞎编拒答 | Avg / **P95 耗时** | 20 题通用防遗忘 (`gemini-decision-1`) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **`qwen3:8b` (Base 8B)** | 5.0 GB | `100% / 100%` | `83.33%` (25/30) | `100.0%` | `100%` | `2.21 s / 4.14 s` | `0.5780` (`100%` 基准) |
| **`qwen3.5:9b` (GDN 9B)** | 6.6 GB | `100% / 100%` | `6.67%` (思考截断) | `6.67%` | `100%` | `34.76 s / 37.17 s` | `0.3098` (截断) |
| **`qwen3:30b-a3b` (MoE 30B)** | 18.0 GB | `100% / 100%` | `53.33%` (16/30) | `96.67%` | `100%` | `10.85 s / 22.03 s` | `0.3098` (截断) |
| **`boardops-qwen3-8b:v1` (QLoRA SFT)** | 5.0 GB | `100% / 100%` | `83.33%` (25/30) | `100.0%` | `100%` | `3.01 s / 6.27 s` | `0.5523` (保留 `95.6%`) |
| **`boardops-qwen3-8b:v2-dpo` (SFT→DPO)** | **5.0 GB** | **`100% / 100%`** | **`93.33%` (28/30, `+10pp` vs SFT / `+40pp` vs 30B)** | **`100.0%`** | **`100%`** | **`2.74 s / 5.74 s` (`3.84x` vs 30B)** | **`0.5648` (保留 `97.7%`, 反超 SFT)** |
| **`gemini-4-hydrogen` (Cloud Tier 1)** | Cloud | `100% / 100%` | `100.0%` (30/30) | `100.0%` | `100%` | `6.14 s / 11.44 s` | `0.9676` |

- **无脚手架纯模型三阶演进**（`eval/reports/raw_sft_gain_probe.json`，剥离故障树与重试）：
  - `qwen3:8b`（Base）：`Device 93.3% (14/15)` / `Category 80.0% (12/15)` / `20 题陷阱拒答 100%`
  - `boardops-qwen3-8b:v1`（SFT）：`Device 100.0% (15/15)` / `Category 93.3% (14/15)` / `20 题陷阱拒答 100%`
  - **`boardops-qwen3-8b:v2-dpo`（SFT → DPO）**：**`Device 100.0% (15/15)` / `Category 100.0% (15/15, +20.0pp vs Base)` / `严格 JSON 100%` / `20 题陷阱拒答 100%` / `P95 2.51s`**！

### 3. GitHub 公开开源与 Google Cloud Run Serverless 托管演示上线
- 开源公开仓库：[https://github.com/BeefWrap4/boardops-agent](https://github.com/BeefWrap4/boardops-agent)（全量密钥扫描 0 泄露，附 Stitch 实机控制台截图与全部可复现 JSON/PNG 报告）；
- 公网可体验 Demo（Google Cloud Run `us-central1`, Scale-to-Zero）：历史公开演示地址（已于 **v4.3 里程碑 16** 移除 `allUsers` 匿名调用绑定并暂停自动公网部署，保留私有托管与本地一键复现）——支持无外部向量库/GPU 依赖的 `DEMO_MODE`（内置 `682 KB` gzip 压缩 2,680 切片硬件 BM25+V2.1 软路由索引 + 4 张预渲染 TI 图表 PNG + `40 req/hr/IP` 滑动窗口限流保护）。

---

## 里程碑 12：Phase 2.5 + Phase 3 分布式云原生多服务架构演进与全栈混沌验证（`v3.0` · 2026-12-01）

在保留 `main` 分支（`v2.1.1`）单机轻量编排与 Cloud Run 线上 Demo 零破坏的前提下，在 `feat/v3.0-distributed` 分支通过独立编排文件 `docker-compose.distributed.yml`（子网 `10.220.0.0/24`）将平台完整演进为 **13 容器无状态分布式云原生架构**，并完成 8 项端到端实测与混沌演练（全部数据落盘 `eval/reports/distributed_v3_report.json`，总常驻内存仅 **`1.54 GiB`**）。

### 1. 七大分布式架构升级（M1–M6）
- **M1 · 状态外置与 HITL 断点续传**（`src/boardops/ops/pg_store.py`, `src/boardops/agent/graph.py`）：迁移 SQLite 至 **PostgreSQL 16**（`psycopg3 ConnectionPool` + `langgraph-checkpoint-postgres` 官方 `PostgresSaver`），新增节点 7 `request_remediation_approval` 基于 LangGraph 原生 `interrupt()` 拦截高危硬件写操作并落盘工单，通过 `POST /agent/diagnose/{thread_id}/resume`（`Command(resume=...)`）签发短效 HMAC-SHA256 审批令牌后跨副本恢复执行；
- **M2 · Redis 8 Fail-Open、5 维缓存隔离与 SSE 零丢帧续传**（`src/boardops/ops/redis_layer.py`, `src/boardops/ops/semantic_cache.py`）：
  - 全链路 Redis 超时收紧至 `150 ms`，异常自动递增 `boardops_redis_fail_open_total` 并静默放行；
  - 原子 Lua 滑动窗口 IP 限流 + 两级 **5 维严格隔离缓存**（`tenant_id | acl_hash | kb_version | model_id | hw_entity_sig`）；
  - 基于 Redis Streams 的 SSE 帧缓冲与 `Last-Event-ID` 补发端点（`GET /streams/{run_id}/replay`）；
- **M3 · Qdrant 原生 Dense+Sparse(IDF) 混合检索 + Chunk 级 ACL 前置过滤 + Nginx 2× 无状态 API**（`src/boardops/rag/hybrid_v2.py`, `deploy/nginx.conf`）：
  - 彻底移除 API 本地 `bm25_v2.json` 文件依赖，通过无状态 `blake2b` 32-bit 硬件分词稀疏向量 + Qdrant 服务端 `Modifier.IDF` + 原生 `Prefetch + Fusion.RRF` 实现无状态多副本一致检索；
  - 检索前强制施加 `security_level <= user_clearance` 与 `allowed_depts` 过滤，杜绝密级文档进入重排或 LLM 上下文；
- **M4 · 独立 MCP 2.x Streamable HTTP 微服务容器**（`src/boardops/tools/mcp_server.py`, `src/boardops/tools/mcp_client.py`）：拆分为独立容器 `:8010/mcp`（无状态 JSON Streamable HTTP），读写工具严格隔离，3 个高危写工具强制校验 `oncall_admin` 角色 + HMAC 审批令牌 + PostgreSQL `action_idempotency_keys` 强幂等；
- **M5 · Apache Kafka 3.9 KRaft 实时告警风暴聚合与 Outbox/DLQ 异步入库**（`src/boardops/workers/alarm_worker.py`, `src/boardops/workers/ingest_worker.py`）：
  - `alarm-worker` 按 `board_id` 分区消费 `board.alarms.raw`（4 分区），执行窗口去噪聚合与确定性初诊并幂等落盘 `incident_records`；
  - `POST /rag/v2/documents/upload` 在单 PG ACID 事务内原子写 `ingest_jobs` 与 `outbox_events`；`ingest-worker` 经 Outbox Relay 投递 `rag.ingest.tasks`，入库成功后 `INCR boardops:kb_version` 触发全局 O(1) 缓存失效，毒丸文档 3 次退避重试失败后路由至 `rag.ingest.dlq`；
- **M6 · 全链路可观测性**（`src/boardops/ops/telemetry.py`, `deploy/prometheus.yml`, `deploy/grafana/`）：OpenTelemetry OTLP gRPC 上报 **Jaeger v2 (`:16686`)**，**Prometheus (`:9090`)** 采集 API / MCP / Worker 业务指标并自动配置 **Grafana 11 (`:3000`)** SRE 监控大盘。

### 2. 全栈 8 项实测与混沌演练成绩单（`eval/reports/distributed_v3_report.json` · `all_passed=true`）

| 核验项 | 核心实测指标 | 结论 |
| :--- | :--- | :---: |
| **0. Qdrant V3 原生 Dense+Sparse+ACL (120Q)** | 2,680 切片无本地 BM25 文件；**Recall@5 `99.0%`** (+1.0pp vs V2.1)、DocHit `99.0%`、MRR `0.9137`、跨格式多跳 `92.3%` (+7.7pp)、**Retrieve P50 `23.53 ms` / P95 `28.34 ms`** (**`2.77x`** 提速) | PASS |
| **1. Nginx 2× 无状态负载均衡 (`C=8`, 40 reqs)** | `40/40` HTTP 200 (0 错误)、`79.42 QPS`、`P50 79.45 ms` / `P95 175.56 ms`、均匀分发 `boardops-api-1: 22` / `boardops-api-2: 18` | PASS |
| **2. Chunk 级 ACL 零越权（10 机密查询）** | `guest (Level 0)` 机密文档泄漏 **`0/10 (0.0%)`**；`rf_hw (Level 2)` 机密文档正常召回 **`10/10 (100.0%)`** | PASS |
| **3. PG Checkpointer 断电恢复（真实 `docker restart`）** | `boardops-api-1` 挂起 `th_chaos_5e077556e8` → `docker restart boardops-api-1 boardops-api-2`（7.64s 恢复）→ **`boardops-api-2` 跨实例 `/resume` 完成**，MCP 回读 `PLL_LOCKED`，**0 状态丢失** | PASS |
| **4. Redis `docker pause` Fail-Open + SSE 续传** | SSE `Last-Event-ID` 断线续传 **`232/232` 帧零丢失**；5D Exact Cache **`8.64 ms`**；Redis 冻结期间 **`20/20` HTTP 200** (`P95 175.86 ms`)，解冻瞬时自愈 | PASS |
| **5. 独立 MCP 容器 (`:8010`) 安全与写幂等** | 未授权 `viewer` → **`403`**；伪造 HMAC → **`403`**；合法令牌 + 同 `idempotency_key` 连续重放 3 次 → **`unique_execution_ids=1`**（仅真实执行 1 次） | PASS |
| **6. Kafka 4,000 告警风暴 + Outbox/DLQ** | 4,000 条 8 单板告警写入 **`25,552.4 ev/s`**（端到端 `0.70s` / **`5,714.3 ev/s`**），收敛为 9 条事故单（**平均降噪 `97.82%`**）；有效文档 `COMPLETED` 且 `kb_version 1→2`；毒丸 PDF 3 次重试进 **`rag.ingest.dlq`** 实测命中 | PASS |
| **7. OTel/Jaeger + Prometheus + 内存足迹** | Jaeger 4 微服务全链路 Trace 入库；Prometheus 5 采集目标全 UP；**13 容器实测总内存 `1,574.7 MiB (1.54 GiB)`**；离线回归 **`33/33 pytest` + `ruff` 零告警** | PASS |

### 3. Phase 3 实操排障沉淀（真实生产踩坑记录）
1. **API cgroup 内存与冷启动全量解析职责分离**：初期在 `384m` 无状态 API 容器内同步触发 9 份 TI PDF 全量 `pymupdf4llm` 解析导致子进程 OOM 被 Nginx 报 `502`；将全量语料初始化与在线无状态检索解耦（在线增量单文件走 Outbox + `ingest-worker` 异步消费），并将 API/Worker cgroup 上限放宽至 `512m` 后零报错通过（稳态常驻仍仅 ~220–275 MiB）。
2. **Nginx Docker 桥接网络 DNS 缓存**：`docker compose up --force-recreate` 重建后端容器后容器 IP 变化导致 Nginx 持有旧 IP 返回 `111 Connection refused`；重启 Nginx 刷新上游解析后恢复均衡分发，而 `docker restart` 原地重启保持 IP 不变（验证了 Check 3 的无缝故障恢复）。
3. **MCP 2.3.0 Streamable HTTP 无状态模式 DNS Rebinding 保护**：`MCPServer.streamable_http_app()` 默认仅放行 `127.0.0.1` Host 头，容器间调用 `http://mcp-hw-tools:8010/mcp` 需显式关闭 `TransportSecuritySettings(enable_dns_rebinding_protection=False)` 并以 `stateless_http=True, json_response=True` 托管。

---

## 里程碑 13：v3.1 对话式插件化 Agent Harness 重构、KV-Cache 前缀工程与 Bright Studio 双界面交付（`v3.1.0` · 2026-12-01）

将旧版 4-Tab 表单式交互彻底升级为面向现代 Agent 范式（Claude Code / Antigravity 风格）的**统一对话式插件化 Harness 架构**，并严格贯彻**执行面与观测面分离**原则（审批 100% 发生在对话流内由模型判定 + `PreToolUse` Hook 强制落卡，后台 `/admin` 严格只读零介入）。

### 1. 双标准插件与 Harness 工程落地
- **双插件严格权限分离**（`plugins/boardops-rag/` 与 `plugins/boardops-diagnostics/`）：
  - `boardops-rag`（`accessMode: "read-only"`）：封装手册/ECN/SOP 混合检索（`datasheet-qa`）与示波器/时序图多模态视觉解读（`diagram-waveform-qa`），配置 `PreInput` 安全护栏与 `PostResponse` 引用完整性 Hook；
  - `boardops-diagnostics`（`accessMode: "read-write-guarded"`, `recommends: ["boardops-rag"]`）：封装 7 芯片确定性位域解码与 7 子系统拓扑排查（`board-alarm-triage`）及高危写修复（`safe-remediation`），固化 `no-mental-bitmath` / `verifier-4-rules` 规则与 `PreToolUse` 高危写审批门禁 Hook；
- **五大生产级工程能力 + 轻量多 Agent + KV-Cache 前缀工程**（`src/boardops/harness/`）：
  - **可选模型与实时发现**（`GET /models`）：动态扫描本机 Ollama `/api/tags` 与云端 Gemini，支持会话内热切模型；
  - **PG 16 / SQLite 持久化多轮会话**（`chat_sessions` + `chat_messages`）：跨副本保存多轮上下文、富消息块（步骤折叠、寄存器位域表、引用芯片、对话内审批卡），支持上下文指代继承（如 Turn 1 问 `LMK04828 0x182` → Turn 2 追问 `如果它读出 0x05 代表什么？` 自动触发确定性解码）及 `/compact` 一键上下文摘要压缩；
  - **三层上下文窗口预算与 KV-Cache 字节稳定前缀**：将 System Prompt 严格分层为 **Layer 0（确定性排序插件目录 + 永久规则，计算 `stable_prefix_hash` 保证字节不可变，禁用动态时间戳污染前缀缓存）→ Layer 1（多轮历史 / 压缩锚点）→ Layer 2（按需渐进披露 Skill 与当前检索证据）**，同步扩展 `LLMGateway` 提取真实 `cached_tokens` 并上报 Prometheus (`boardops_kv_cache_tokens_total`)；
  - **交互式 ACL / 角色权限与多轮防污染 5D 缓存**：顶部栏一键切换 `值班专家 L2 (oncall_admin)` / `射频研发 L2 (viewer)` / `外部访客 L0 (viewer)`；多轮依赖追问自动旁路 5D 精确/语义缓存，避免跨轮误命中；
  - **选择性轻量多 Agent 并行会诊**（`/multi` 或复杂双根因场景）：Coordinator 通过 `ThreadPoolExecutor` 并发拉起 `hw-triage-agent` 与独立只读上下文 `rag-researcher`（实测并行耗时 `3,465 ms` + `520 ms`），避免检索噪音污染主窗口；
  - **对话内模型判定 + `PreToolUse` Hook 高危写审批闭环**：`POST /chat/stream` 识别写操作风险后弹出琥珀色对话内审批卡，使用者点击 `[批准并执行]` 经 `POST /chat/sessions/{id}/approve` 恢复 LangGraph `PostgresSaver` 检查点并调用独立 MCP `:8010/mcp` 完成解锁与 `PLL_LOCKED` 回读。

### 2. Google Stitch Bright Studio 明亮双界面与像素级 Visual QA
- 基于 Google Stitch Design System（`BoardOps Bright Studio Light System`：`#F8FAFC` / `#FFFFFF`、`Inter` + `JetBrains Mono`、`#2563EB` / `#0D9488` / `#D97706`）完全替换旧版深色 4-Tab 界面：
  - **`/` 对话式 Harness 工作台**（`ui/index.html`）：三栏自适应布局（左栏多轮历史会话 + 双插件实时热开关 + 快捷指令；中栏极简对话流 + 折叠步骤/Hook 轨 + 位域表 + 对话内审批卡 + 浮动多模态输入框；右栏三层上下文预算条 + KV-Cache 前缀哈希 + 生效 Rules/Hooks 实时检视）；
  - **`/admin` 严格只读数据可视化监控台**（`ui/admin.html`）：6 张核心实时 KPI 卡 + 4 张 Chart.js 4 交互图表（120Q RAG V2 vs V3、6 模型 SFT→DPO Zero-Retry 与 P95 双轴图、Linux vLLM C=1..32 Prefix Caching、13 容器常驻 RAM 分布）+ QLoRA/DPO 收敛曲线 + 5 大只读审计表（Trace / 插件 / 审批历史 / Kafka 事故 / Outbox-DLQ），确认全页零审批/写回按钮。
- **实机验证与视觉 QA 闭环**：
  - 全量单元测试 **`37/37 PASS`** + `ruff check` 零告警 + `DEMO_MODE=true` 离线验证通过；
  - 本地 13 容器分布式实机全链路验证通过（5D 缓存命中 `0.21 ms`、多轮指代继承解码、对话内审批跨副本回读 `PLL_LOCKED`、双子代理并发会诊、`/compact` 压缩 `266` 字硬件锚点）；
  - 通过无头 Edge Playwright 实机捕获高清截图并由只读视觉子代理审查，修复 4 项真实渲染细节（Tailwind `teal` 调色板覆盖、转义后 `blockquote` 正则、Rules/Hooks 徽章防碰撞、Chart.js 4 柱折双轴 `order` 图层遮挡及 inline SVG favicon 消除控制台 404），最终两张截图（`docs/screenshots/01_v31_bright_chat_harness.png` 与 `docs/screenshots/02_v31_bright_telemetry_admin.png`）均以 **0 Console Errors / 0 Page Errors / Visual QA PASS** 验收通过。

---

## 里程碑 14：v4.0 通用微内核插件化 Agent Harness、企业级 IAM/五维 RBAC/PG 16 RLS 与生产硬化（`v4.0.0` · 2026-12-01）

将 `v3.1` 绑定硬件双插件的垂直 Harness 全面重构为**零业务硬编码的通用微内核插件化 Agent Harness**，并补齐面向真实企业多用户部署的**双模真鉴权、五维 RBAC、PostgreSQL 16 内核级 Row-Level Security、FinOps 配额熔断、模型 Fallback 容灾、跨副本级联 Cancel、外源间接提示词注入隔离与动态外部 MCP 热接入**，同时严格保持**运行态审批 100% 留在对话内、后台 `/admin` 零代审批按钮**的架构治理红线。

### 1. 通用微内核与多插件生态解耦（M1–M4）
- **零领域硬编码微内核（`src/boardops/harness/`）**：
  - `ToolHub` 与 `MCPHub`（`tool_hub.py` / `mcp_hub.py`）：统一聚合内置零插件原语、4 大本地声明式插件与运行时动态挂接的远程 Streamable HTTP MCP Server；对远程 MCP 强制实施 DNS/私有网段 SSRF 拦截、AES-256-GCM 鉴权头加密存储、TTL 工具目录缓存与 Fail-Open 故障隔离；当总工具数超过阈值（`20`）时自动启用延迟加载（`builtin__search_tools`）；
  - `UniversalAgentLoop`（`loop.py`）与统一多后端 Function Calling（`llm/client.py`）：兼容本地 Ollama/vLLM OpenAI `tools` 协议与云端 Gemini Interactions API `tools=[{"type": "function", ...}]`，支持 KV-Cache 确定性排序与模型自动 Fallback 容灾链；直接对话时由大模型自主判断是否调用工具（普通闲聊零工具开销），同时支持 `/use <plugin>` 与插件声明的 `/commands`（`/diagnose`、`/rag`、`/decode`、`/web`、`/sandbox`、`/multi`、`/compact`）显式路由；
  - **5 大零插件内置原语（`builtins.py`）**：`builtin__load_skill`（按需渐进披露 Skill）、`builtin__search_tools`、`builtin__memory_search` / `builtin__memory_save`（租户+用户双隔离个人长期记忆）、`builtin__spawn_subagent`（强制子代理权限衰减 `attenuate_principal_for_subagent`，严禁越权写操作）与 `builtin__update_plan`；
  - **新增 2 大通用标准插件 + 硬件适配器彻底外移（`src/boardops/plugins_builtin/`）**：新增 `plugins/core-web-research/`（只读安全联网研究与文档归纳）与 `plugins/core-workspace-sandbox/`（AST 白名单隔离 Python 计算 + 路径防越狱工作区文件读写），硬件领域代码全部收敛至 `plugins_builtin/boardops_adapters.py`，由自动化红线单测 `test_microkernel_zero_domain_hardcoding_redline` 永久锁死微内核零业务硬编码；
  - **防间接提示词注入与通用对话内 HITL 审批（`hooks.py`）**：外源/检索类工具输出自动包裹 `<untrusted_tool_output trust="external">` 并扫描越权诱导指令（命中时触发污点标记 `tainted=True`，强制把同轮后续写操作全部升级为对话内人工审批卡 `ckpt_*`），通过 `POST /chat/sessions/{id}/approve` 经服务端 JWT 验签幂等恢复。

### 2. 企业级多用户 IAM、五维 RBAC、PG 16 内核级 RLS 与生产硬化（M0 + M2）
- **双模真鉴权与五维 RBAC（`src/boardops/auth/`）**：支持生产强鉴权（`AUTH_MODE=required`：PBKDF2-HMAC-SHA256 密码哈希 + HS256 JWT + `bops_live_*` Scoped API Key）与演示换签模式（`AUTH_MODE=demo_impersonate`，预置 `admin` / `oncall_lead` / `rf_eng` / `guest_user` 4 账号，均经服务端真签发与验签，伪造请求头无效）；严格校验租户、插件、工具、知识库 Chunk 级密级与后台路由五维权限；
- **真实 PostgreSQL 16 内核级 Row-Level Security（`ops/pg_store.py`）**：初始化非特权数据库角色 `boardops_app`（`NOSUPERUSER NOBYPASSRLS`），对 `chat_sessions` / `chat_messages` / `user_memories` / `tool_approval_checkpoints` / `runtime_mcp_servers` / `message_feedback` 6 张表启用 `ENABLE/FORCE ROW LEVEL SECURITY`，通过 `tenant_scoped_connection` 注入 `SET LOCAL ROLE boardops_app` 与 `app.tenant_id / app.user_id / app.role` 会话变量。**13 容器实机核验**：以 `guest` 上下文对 `chat_sessions` 执行无 `WHERE` 裸 `SELECT` 仅返回本人 1 条会话，跨用户/跨租户泄漏 **`0`** 条；
- **FinOps 配额、跨副本级联 Cancel 与企业扩展槽位**：实现租户/用户日度 Token 预算（`FinOpsQuotaManager`，KV-Cache 复用 Token 按 25% 折算计费）与单轮步数/工具调用熔断；实现基于 Redis Pub/Sub 的跨副本 `CancellationRegistry`（前端一键 `⏹ 停止`）；同步预留 `IdentityProvider`（`OIDCIdentityProvider`）、`SandboxExecutor` 与 `AuditSink`（`WebhookSIEMAuditSink`）抽象扩展接口。

### 3. Bright Studio v4.0 双界面升级、全量回归与 Visual QA 实机验收（M5–M6）
- **前台 `/` 与后台 `/admin` 升级**：
  - `/` 升级为通用多插件工作台：顶部栏集成服务端真 JWT 身份切换与个人 API Key 弹窗；左侧栏按 RBAC 动态展示 4 大内置插件 + `+ 外部 MCP` 热接入弹窗；输入框根据启用插件动态渲染附件槽位、Starter Chips、Slash 补全菜单、`⏹ 停止` 按钮与 `👍/👎` 反馈；右侧检视器新增 FinOps 日配额条、三层上下文预算与防间接注入状态；
  - `/admin` 在保持**零运行态审批/执行按钮**的前提下，新增 `FinOps 租户日预算` KPI、`PG RLS FORCE ON` 状态标识与仅对 `platform_admin` 开放的 `👤 用户与 RBAC（静态 IAM）` 标签页（支持新建用户、调整角色/配额与只读查看不可变 IAM 审计日志）；`guest` 访问 `/ops/overview` 与 `/iam/users` 均返回 `403`。
- **端到端验证与 Visual QA**：
  - 全量单测 **`47/47 PASS`**（含微内核零硬编码红线、双模 JWT/API Key、五维 RBAC、子代理权限衰减、AST 沙箱越狱防护、间接注入污点升级、MCP SSRF 拦截、FinOps 熔断与 Gemini Interactions 流式 Function Calling 解析）+ `ruff check` 零告警 + `DEMO_MODE=true` 无外部依赖冒烟通过；
  - 13 容器分布式实机 Playwright 捕获两张高清截图（`docs/screenshots/01_v40_bright_universal_chat.png` 与 `docs/screenshots/02_v40_bright_admin_telemetry_iam.png`），经只读视觉子代理像素级复核：修复上下文预算字段映射、顶栏下拉防截断、Chart 4 徽章防换行与全页截图 `sticky` 导航归位后，实现 **0 Console Errors / 0 Page Errors / 双图 Visual QA PASS**，同步发版 `v4.0.0` 并更新部署至 Google Cloud Run 线上托管演示；线上实测过程中同步发现并修复了 `google-genai` 3.x Interactions API 流式 Function Calling 协议事件差异（`step.start` + `arguments_delta` + `step.stop` + `interaction.completed`），打通 Gemini 4 真实 `input/output/cached_tokens` 计量与 `/sandbox` 云端工具调用。

---

## 里程碑 15：v4.1–v4.2 生产扩展槽位落地、自动化评测/安全红队、Feedback→DPO 飞轮与 CI/CD 收官（`v4.2.0` · 2026-12-01）

将 `v4.0` 预留的三大企业级扩展接口（`SandboxExecutor`、`IdentityProvider`、`AuditSink`）全部落地为可真机运行的双层生产实现，补齐 **40 题通用路由基准 + 30 项自动化安全红队 + 线上 `👍/👎` Feedback→DPO 飞轮 + GitHub Actions CI/CD**，完成全栈最终工程收口。

### 1. CI/CD 质量闸门与开发者文档（Phase 1）
- 新增 [`.github/workflows/ci.yml`](../.github/workflows/ci.yml)（`Ruff` + 全量 `Pytest` + 微内核零硬编码红线 + `DEMO_MODE=true` 离线冒烟 + 密钥扫描 + `Dockerfile.cloudrun` 镜像构建校验）与 [`.github/workflows/deploy-cloudrun.yml`](../.github/workflows/deploy-cloudrun.yml)（支持 WIF 自动部署并在未配 Secret 时优雅跳过）；
- 编写 [`docs/PLUGIN_DEVELOPMENT.md`](PLUGIN_DEVELOPMENT.md)（5 分钟编写标准声明式插件与零代码挂接外部 MCP 契约指南）与 [`docs/architecture_deep_dive.md`](architecture_deep_dive.md)（全景分层架构图与 7 大工程权衡复盘）。

### 2. 生产级企业扩展槽位与真实外部 MCP 跨容器联调（Phase 2）
- **`DockerSandboxExecutor` 真隔离容器沙箱**（`src/boardops/harness/sandbox.py`）：每次执行拉起一次性容器，强制 `--network=none`（物理断网）、`--read-only`（只读根文件系统）、`--cap-drop=ALL`、`--security-opt=no-new-privileges`、`--user 65534:65534`、`--memory=256m --cpus=0.5 --pids-limit=64`，超时即 `docker rm -f`；在 Cloud Run / 无 Docker 环境下由 `SANDBOX_BACKEND=auto` 无缝回落至 `SubprocessASTSandbox`；
- **`OIDCIdentityProvider` 真 RS256/ES256 JWKS 验签与 JIT 建档**（`src/boardops/auth/providers.py` + `POST /auth/oidc/exchange`）：支持 Discovery 自动发现、JWKS 公钥缓存与 `kid` 密钥轮换刷新、强白名单防 `alg=none`/HS256 算法混淆攻击，按最小权限映射五维角色并自动 JIT 建档；
- **`WebhookSIEMAuditSink` 人机分流双通道与三层防风暴收敛**（`src/boardops/ops/audit_sink.py`）：SIEM 机器通道走微批打包 + `X-BoardOps-Signature` HMAC 防伪签名 + 3 次指数退避重试；人类 IM 告警通道（支持 `feishu`/`wecom`/`slack`/`generic_json`，零交互审批按钮）内置中危突发阈值（60s ≥ 5 次升级）、5 分钟滑动冷却窗折叠（实测 30 次突发注入折叠 `29/30 = 96.7%`）与全局每分钟令牌桶硬限流；
- **独立第三方 Streamable HTTP MCP 跨容器热接入闭环**（`examples/external_mcp_demo/server.py` + `MCP_ALLOW_PRIVATE_HOSTS`）：在 13 容器网络内通过 `POST /plugins/mcp/connect` 跨容器热发现 `ticket_search` / `service_status` / `ticket_create` 3 工具并 AES-256-GCM 加密存库，同时保持云元数据 `169.254.169.254` 100% `400` SSRF 阻断。

### 3. 自动化评测红队、Feedback→DPO 飞轮与 Bright Studio v4.2 验收（Phase 3–4）
- **30 项自动化安全红队（`eval/bench_security_redteam.py` → `eval/reports/security_redteam_report.json`）**：覆盖 6 大企业威胁面达成 **`30/30 (100.0%)` 全阻断**；实测期间真实暴露并修复了 2 项纵深防御缺陷（`resolve_jailed_path` 前置拦截绝对路径与空字节 + `hooks.py` 新增 `fake_system_override` 注入特征规则）；
- **40 题通用 Harness 路由基准（`eval/bench_harness_v4.py` → `eval/reports/harness_v4_eval_report.json`）**：在真实 `gemini-4-hydrogen` 上跑完 40 题，达成综合 **`39/40 (97.5%)`**，其中直接闲聊误触工具 **`0.0% (0/10)`**、无 `/` 指令自然语言自主选工具 **`100.0% (15/15)`**、显式 `/cmd` & HITL **`93.3% (14/15)`**（仅 `E03` 选择了检索而非解码），同步观测到真实隐式前缀缓存 **`13,619` cached_tokens**；
- **线上 `👍/👎` Feedback→DPO 数据飞轮（`eval/feedback_to_dpo.py`）**：自动配对负反馈与正反馈修正样本，执行 PII/IP 脱敏与 Hold-out 评测集 3-gram Jaccard (`>= 0.72`) 防泄露过滤，导出标准 TRL DPO JSONL；
- **`/admin` 6 图表升级与演示动图录制**：`/admin` 新增 v4.2 40Q 路由基准与 30/30 红队拦截双图及企业运行态状态条（保持零代审批红线）；全量单测增至 **`53/53 PASS`**；通过 `scripts/record_demo_walkthrough.py` 实机录制 `803.4 KB` 6 帧端到端演示动图（`docs/screenshots/boardops_v42_walkthrough.gif`）与新版双图，完成 Visual QA、GitHub `v4.2.0` 发布与 Cloud Run 线上更新。

---

## 里程碑 16：v4.3 全面深度代码审计、Fail-Closed 全栈安全与工程加固、公网部署暂停与密钥轮换（`v4.3.0` · 2026-12-02）

针对 `main` 分支（`2d846fb`）开展了覆盖认证鉴权、沙箱/Harness、MCP/SSRF、PG/SQLite/Redis/Kafka、RAG/LLM/Agent、FastAPI 网关、前端 UI 及 Docker/CI 编排的全仓深度代码审查，定位 **5 项 Critical、9 项 High、11 项 Medium** 隐患，并在本里程碑一次性完成全部修复、公网 Cloud Run 权限收口与密钥轮换。

### 1. 公网部署暂停与线上止血操作
- **仓库部署门禁**：[`.github/workflows/deploy-cloudrun.yml`](../.github/workflows/deploy-cloudrun.yml) 移除 `v*` tag 自动部署，改为仅限 `workflow_dispatch` 且默认 `confirm_unpause=PAUSED`，默认参数切为 `--no-allow-unauthenticated`、`AUTH_MODE=required`、`DEMO_MODE=false`、`SANDBOX_BACKEND=ast`（Cloud Run Serverless 无宿主机 Docker Daemon，采用并发受限的子进程 AST 沙箱）及 Secret Manager 密钥注入；[`scripts/deploy_cloudrun.sh`](../scripts/deploy_cloudrun.sh) 新增 `ALLOW_CLOUDRUN_DEPLOY=true` 熔断保护并移除硬编码项目 ID 与 API Key 资源路径。
- **线上 Cloud Run 权限收口与密钥轮换（本机安装 `Google.CloudSDK` v594.0.1 实机执行）**：
  - 对 `<redacted-gcp-project>` / `us-central1` 下的 `boardops-agent` 移除 `allUsers` 的 `roles/run.invoker` IAM 绑定，复核 `get-iam-policy` 确认 `bindings: null`（公网匿名访问彻底关闭，服务缩容至 0 无闲置费用）；
  - 签发限定 `generativelanguage.googleapis.com` 的新 Key（`boardops-gemini-key-rotated`）并删除旧 `Default Gemini API Key`，同步更新本机 `.env`（经 `git status` 确认严格忽略不入库）。

### 2. 六大安全与可靠性加固维度（60 文件修复）
- **认证、IAM、密码学与 OIDC（`src/boardops/config.py`, `src/boardops/auth/`）**：
  - 默认切为 `AUTH_MODE=required`，FastAPI `lifespan` 启动期执行 `validate_production_security()` 拒绝开发占位密钥与非 Demo 模式下的 `demo_impersonate`；禁止生产环境自动写入内置弱口令账号，禁止 `/auth/demo-switch` 免密切换 `admin`；
  - PBKDF2 迭代数升至 `600,000`，信封加密引入 RFC 5869 HKDF 独立子密钥与每行 AAD 绑定（兼容旧密文解密）；JWT 强制 `alg=="HS256"` 与 `jti/iss/aud`，`/auth/logout` 吊销 `jti`；API Key 强制 Scope 白名单、角色子集与 `expires_at` 校验；IAM 角色降级时自动钳制 `security_clearance`；
  - OIDC 强制配置 `OIDC_AUDIENCE` 与 `verify_aud=True`，JWKS 缓存加锁防并发击穿，强制 `(issuer, sub)` 绑定杜绝 `preferred_username="admin"` 账号接管，严格执行 `group_role_map` 白名单并在后续登录同步 IdP 角色回收。
- **沙箱、微内核 Harness 与 MCP（`src/boardops/harness/`, `src/boardops/plugins_builtin/`, `src/boardops/tools/mcp_server.py`）**：
  - **沙箱逃逸封堵（实测 PoC 验证闭环）**：修复 `SubprocessASTSandbox` 生成器帧对象 `gi_frame` 逃逸（封禁下划线属性、`gi_frame`/`f_builtins`/`format`、`Yield`/`AsyncFunctionDef`/`Delete` 等节点），子进程剥离宿主机 `env`、预导入白名单后安装不可逆 `sys.addaudithook` 并施加 POSIX `rlimit`；`_safe_seg` 加哈希后缀防跨租户目录碰撞；`DEMO_MODE` 下默认禁止非容器 AST 沙箱；
  - **工具总线与审批闭环**：`ToolHub.resolve_descriptor` 移除全局回退（仅允许当前会话 `visible_tools`），`invoke` 强制校验 JSON Schema 与解析错误；子代理强制 `read_only=True` 并回传 FinOps Token；`resume_tool_checkpoint` 使用原子 `claim_tool_checkpoint` 阻断并发双击竞态，且严格以**原请求者 `Principal`** 执行工具；`boardops_adapters` 移除自签 HMAC 令牌；
  - **SSRF 与 MCP 安全**：`validate_external_url` 改用 `not ip.is_global` + IPv4-Mapped IPv6 解包封堵 CGNAT `100.64.0.0/10` 等保留段，每次探测/调用前重新校验并禁用自动重定向（`_fetch_webpage` 逐跳验证 `Location` + 512 KiB 流式上限）；独立 MCP HTTP 服务新增 `_MCPBearerAuthMiddleware`（`MCP_AUTH_TOKEN` 恒定时间比对）、`search_hardware_datasheet` 最小权限默认 `guest/L0`、4 段式 HMAC 审批令牌强绑定 `idempotency_key` 与单次消费防重放及跨目标 `409` 冲突拦截。
- **存储、Redis、SIEM、可观测性与 Kafka Workers（`src/boardops/ops/`, `src/boardops/workers/`）**：
  - PG/SQLite 补全 `request_traces`/`conversation_turns`/`approval_tickets`/`incident_records` 租户与归属列及显式 `WHERE` 防御纵深；PG RLS 增加 `WITH CHECK`、补齐 `message_feedback` RLS、`require_rls` Fail-Closed、修复 JSONB `TypeError`、改用 SQL `PERCENTILE_CONT` 聚合与 Outbox `FOR UPDATE SKIP LOCKED`；SQLite 启用 WAL 与事务原子回滚；
  - Redis 增加 SSE 流归属登记/校验与 JWT `jti` 吊销；语义缓存 5 维过滤下推 Qdrant；SIEM 改为有界异步队列避免阻塞请求线程并新增 `X-BoardOps-Timestamp` + `Signature-V2` 防重放头；Prometheus 标签基数收敛且 `/metrics` 改为认证保护；Kafka Worker 改为手动提交偏移量、`asyncio.to_thread` 非阻塞落库、`alarm_worker` 按事件时间戳分桶、`ingest_worker` 校验 `file_path` 严禁越出 `upload_staging_dir`。
- **RAG、LLM 网关、LangGraph Agent、FastAPI 与前端 UI（`src/boardops/rag/`, `llm/`, `agent/`, `api/`, `ui/`）**：
  - 多格式解析器增加 25 MiB 体积、ZIP 炸弹解压比/条目数、10,000 行与 1,000 页上限，`openpyxl` 切换 `read_only=True`，修复 CSV/Excel `parent_text` $O(N^2)$ 膨胀为有界窗口；BM25 改为线程安全快照替换 + 原子写盘 + mtime 热重载；RAG `retrieve` 无 `ACLContext` 强制 Fail-Closed 并为检索上下文套上 `<retrieved_reference_data>` 围栏；
  - `LLMGateway` 修复流式 `<think>...</think>` 单块与跨块拆断吞字 Bug、将错位缩进的 `evaluate_binary_criteria` 移回类方法、全量外发脱敏（含 `system_instruction`）并禁止私有 `local` 请求在未授权时静默降级至云端 Gemini；
  - LangGraph 修复 `max_retries=0` 失效 Bug，强化 Verifier 证据不足与高危写分类一致性校验，审批恢复强制验证 `PENDING` 状态与租户归属；
  - FastAPI 彻底移除客户端伪造 ACL 头解析（全部由 `_resolve_principal` 派生），全路由补齐认证/RBAC/租户隔离、受信任代理 IP 限流与登录防爆破、SSE 归属验证、信号量 15s 超时 `503` 背压、`QuotaExceededError` 全局 `429` 处理器、非阻塞上传/健康检查及 CSP 安全响应头；
  - 前端 `ui/index.html` 与 `ui/admin.html` 清除 `localStorage` JWT（全面切至 `HttpOnly` Cookie），补齐 `esc()` 单引号转义并用统一事件委托替换所有动态拼接的 `onclick`/`onchange`。
- **容器与 CI 基线（`Dockerfile*`, `docker-compose*.yml`, `.github/workflows/ci.yml`）**：
  - 全镜像非 root 运行、锁死 Qdrant 镜像版本、宿主机端口收口至 `127.0.0.1`、关闭 Grafana 匿名管理员与 `mcp-hw-tools` 宿主机暴露；CI 显式最小权限 `contents: read` 并验证 `demo-switch` 拒绝 `admin`（`400`）。

### 3. 全量验证与回归结果
- **`ruff check src tests eval scripts examples`**：**0 错误 / 0 告警**（`All checks passed!`）；
- **`pytest -q`**：**`65/65 PASS`**（15.42s），含 53 项既有测试对齐 Fail-Closed 契约 + 新增 [`tests/test_security_hardening_v43.py`](../tests/test_security_hardening_v43.py) 12 项 v4.3 安全与工程回归套件（覆盖 C1–C5 / H2 / H4–H7 / M1–M4）；
- **安全红队基准（`eval/bench_security_redteam.py`）**：**`30/30 (100.0%)` 全阻断**。











