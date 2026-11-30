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

## 里程碑 2：第 2 周 V2 混合检索 + 表格修复 + 重排升级（进行中）

**优化假设与目标**：
1. 针对 `q05 / q07`（精确寄存器地址丢失）：引入 **硬件标识符友好的 BM25 稀疏检索 + Qdrant 稠密向量双路召回 + RRF 融合**，显式保留 `0x184`、`0x182`、`R0`、`RB_PLL1_LD_LOST` 等精确词项权重。
2. 针对 `q14`（PDF 寄存器表格字段断裂）：使用 **结构化 Markdown 表格抽取 + 表格行清洗/寄存器字段修复 + Parent-Child 父子上下文**。
3. 引入 **中英硬件术语 Query 扩展** + 本机 **`bge-reranker-v2-m3` 交叉编码器精排**，目标将 `exact_register` 从 **66.7%** 提升至 **95%–100%**，整体 `Page Recall@5` 和 `MRR` 显著跃升。
