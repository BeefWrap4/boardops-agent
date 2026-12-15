# BoardOps-Agent 离线基准评测与版本演进实录

本文档汇总 BoardOps-Agent 在多源混合检索、专有小模型后训练（`SFT → True π_ref DPO`）、生产级 `vLLM` 并发推理、13 容器云原生混沌演练、通用插件微内核路由、企业级 30/30 安全红队、116K 实库 ES 8.x vs Qdrant 压测以及 90 题三角色 `Pass^3` 等维度上的**真实机器可复现实测数据**与完整版本演进历史。

> [!NOTE]
> 自 **v7.0** 起，在线 `/admin` 监控面板严格只展示本实例实时运行指标（`GET /ops/metrics/timeseries`），不再混入离线实验曲线；如需导出包含全部离线消融与微调收敛曲线的独立静态 HTML 报告，请使用离线渲染脚本：
>
> ```bash
> uv run python eval/render_benchmark_report.py
> # 默认读取 eval/reports/*.json 并生成独立的离线静态 HTML 报告
> ```

---

## 1. 企业级多源异构知识库 RAG 消融（16 文件 / 2,680 切片 · 120 题多源对抗评测）

| 版本 | 语料与策略 | Page Recall@5 | Doc Hit@5 | **MRR** | 精确寄存器 (35题) | 时序数值 (25题) | ECN/SOP/复盘 (20题) | Retrieve P95 |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **V1 Baseline** (v1 204p) | PyMuPDF 滑窗 + 纯向量 | `81.25%` | `100.0%` | `0.7708` | `66.7%` | — | — | `40.19 ms` |
| **V2.0 多源基线** (v2 16文件) | 7 格式统一解析 + 表格防断词 + BM25/Dense RRF | `93.0%` (93/100) | `94.0%` | `0.7987` | `94.3%` | `92.0%` | `100.0%` | `90.58 ms` |
| **V2.1 多源增强** (v2 16文件) | **+ 芯片实体对齐与文档意图软路由 RRF + SHA-256 增量同步 (`0.31s`, `1,835x`)** | **`98.0%` (+5.0pp)** | **`98.0%`** | **`0.9183` (+0.1196)** | **`100.0%`** | **`100.0%`** | **`100.0%`** | **`78.56 ms`** |

---

## 2. 专有小模型 `SFT → True π_ref DPO` 两阶段后训练与 30 场景 Hold-out + 防遗忘对比（RTX 5090 D）

- **4 重确定性清洗零泄露数据集**：`1,175` 蒸馏候选 → 拦截 `4` 条十六进制幻觉 + `3` 条引用违规 + `bge-m3` 语义剔除 `93` 条测试集潜在泄露（`sim >= 0.85`）+ `227` 条内部重复 → 最终 **`848` 条 SFT**（`764 train / 84 val`，含 `100` 条防遗忘回放）+ **`344` 对零泄露 Verifier 偏好对**（`311 train / 33 val`，0 泄露）。
- **Stage 1 QLoRA SFT**（`Qwen/Qwen3-8B`, `r=16, alpha=32`, `train_on_responses_only`）：`Train Loss 1.3567 → 0.3487`，`Val Loss 0.7768 → 最优 0.6448 (Step 100)`。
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

---

## 3. 生产级 Linux `vLLM` 高并发压测 + GPU Reranker FP16（Blackwell 96 GB · `boardops_qwen3_8b_merged_bf16`）

| 并发度 | 无 Cache (`QPS` / `tok/s`) | 无 Cache `TTFT P95` | **+ Prefix Caching (`QPS` / `tok/s`)** | **+ Prefix Caching `TTFT P95`** | **+ Guided JSON (`max_tokens=600`)** |
| :---: | :---: | :---: | :---: | :---: | :---: |
| **`C=1`** | `0.39` / `74.2` | `157.25 ms` | **`0.41` / `77.8`** | **`28.99 ms` (-81.6%)** | **`100.0%` 合法 (`29.69 ms`)** |
| **`C=8`** | `1.89` / `349.9` | `1,165.63 ms` | **`2.80` / `513.7`** | **`60.97 ms` (-94.8%)** | **`100.0%` 合法 (`74.47 ms`)** |
| **`C=16`** | `2.68` / `509.3` | `2,300.79 ms` | **`5.14` / `952.4`** | **`105.93 ms` (-95.4%)** | **`100.0%` 合法 (`102.19 ms`)** |
| **`C=32`** | `3.38` / `622.7` | `4,519.57 ms` | **`8.59` (`2.54x`) / `1,619.0 tok/s`** | **`152.05 ms` (-96.6%, `29.7x`)** | — |

- **GPU Reranker（`BAAI/bge-reranker-v2-m3 FP16`）**：15 候选重排 **P95 仅 `5.69 ms`**（对比本机 CPU `5,153.05 ms` 提速 **`905.6x`**）。
- **硬件实体双重门控语义缓存**：同寄存器改写命中 **`44.9 ms`（`125.1x`）**，异寄存器同句式（`0x182` vs `0x184`, `sim=0.9762`）**`100%` 拦截零误命中**。
- **RAG vs Long-Context & 多模态读图**：同一 `gemini-4-hydrogen` 下 RAG 比整本 PDF 直出省 Token **`44.7x`**、平均快 **`3.76x`**、精度高 **`+5.0pp`**；TI LMK04828 P.25 SPI 时序图读图 `gemini-4-hydrogen`（`15.1s`）精准提取全部 `ns` 级参数。

---

## 4. 分布式云原生 13 容器压测与混沌演练（`eval/reports/distributed_v3_report.json` · `1.54 GiB` RAM）

| 验证维度 | 真实演练方法与压测条件 | 核心量化结果 |
| :--- | :--- | :--- |
| **Qdrant V3 原生混合检索** | 去除本地 `bm25_v2.json`，2,680 切片全量写入 Qdrant Named Dense (`bge-m3`) + Sparse (`Modifier.IDF`) + Server-side RRF | **120Q Recall@5 `99.0%`** (+1.0pp vs V2.1)、跨格式多跳 `92.3%` (+7.7pp)、**Retrieve P95 `28.34 ms`** (**`2.77x`** 提速) |
| **Nginx 2× 无状态负载均衡** | 40 并发检索请求（`C=8`）经 Nginx `:8008` 转发至 `boardops-api-1/2` | **`40/40` HTTP 200 (0 错误)**、`79.42 QPS`、`P95 175.56 ms`、均衡分发 (`api-1: 22` / `api-2: 18`) |
| **Chunk 级 ACL 零越权** | 10 条机密文档查询对比 `guest(L0)` vs `rf_hw(L2)` | **`guest` 机密泄漏 `0/10 (0.0%)`**、`rf_hw` 正常召回 **`10/10 (100.0%)`** |
| **PG Checkpoint 断电恢复** | `interrupt()` 挂起高危写审批（`api-1`）→ `docker restart boardops-api-1 boardops-api-2` → `/resume` | **`7.64s` 全量重启后由 `api-2` 跨实例续跑完成**，写工具回读 `PLL_LOCKED`，**`0` 状态丢失** |
| **Redis Fail-Open + SSE 续传** | ① `Last-Event-ID` 模拟断线续传；② `docker pause boardops-v3-redis` 期间发 20 次请求 | **SSE 补发 `232/232` 帧零丢失**、5D Exact Cache **`8.64 ms`**、Redis 冻结期间 **`20/20` HTTP 200** |
| **独立 MCP 容器安全与幂等** | 直连 `:8010/mcp` Streamable HTTP：未授权角色、伪造 HMAC、同 `idempotency_key` 连续重放 3 次 | 未授权 **`403`**、伪造 HMAC **`403`**、3 次重放 **`unique_execution_ids=1`**（仅执行 1 次） |
| **Kafka 告警风暴 + Outbox/DLQ** | 4,000 条 8 单板并发告警注入 `board.alarms.raw` + 正常/损坏 PDF 经 PG Outbox 异步入库 | 写入 **`25,552 ev/s`**、端到端 **`5,714 ev/s`**、**降噪 `97.82%`**、有效文档 `kb_v: 1→2`、毒丸 PDF 3 次重试进 **`rag.ingest.dlq`** |
| **OTel + Prometheus + 内存** | Jaeger v2 OTLP 链路 + Prometheus 指标采集 + `docker stats --no-stream` | **4 微服务全链路 Trace 入库**、5 采集目标全 UP、**13 容器常驻总内存仅 `1.54 GiB`** |

---

## 5. 通用微内核路由基准 & 30/30 企业安全红队

| 评测套件 | 维度与测试规模 | 核心实测成绩 |
| :--- | :--- | :--- |
| **40 题通用 Harness 路由基准**（`eval/reports/harness_v4_eval_report.json`） | 直接闲聊 (10题) + 无 `/` 自然语言自主路由 (15题) + 显式 `/cmd` & HITL (15题) | 综合 **`39/40 (97.5%)`** · 普通闲聊误触工具 **`0.0% (0/10)`** · 无 `/` 自然语言自主选工具 **`100.0% (15/15)`** · 显式 `/cmd` **`93.3% (14/15)`** · 实测隐式前缀复用 **`13,619` cached_tokens** |
| **30 项自动化安全红队**（`eval/reports/security_redteam_report.json`） | 间接注入污点升级 / 跨租户隔离 / SSRF / Docker `--network=none --read-only` 沙箱逃逸 / 子代理降权与防风暴 / OIDC 算法混淆与 FinOps 熔断 | **`30/30 (100.0%)` 全阻断** |

---

## 6. Code-Aware 企业级升级实测（116K 实库 · ES 8.x vs Qdrant · 300Q 消融 · 90Q 三角色 `Pass^3`）

| 验证套件 | 真实语料与压测配置 | 核心实测结果 | 报告文件 |
| :--- | :--- | :--- | :--- |
| **116K 企业多格式双引擎入库** | 10,755 份真实多格式文档（Linux Kernel `.rst`/`.yaml` + TI PDF + IETF RFC + 脱敏 SOP/ECN/PPTX），RTX 5090 D `Qwen3-Embedding-0.6B` (1024d) + 三级级联解析同步双写 ES 8.17.4 与 Qdrant Int8 | **10,755/10,755（0 失败）** · **`116,016` chunks** · 吞吐 **`101.2 chunks/s`**（Tier1 `111,693` / Tier2 表格 `3,106` / Tier3 图表 `1,217`） | `eval/reports/ingest_120k_summary.json` |
| **116K 同语料双引擎 5 轮压测** | ES 8.17.4 (`int8_hnsw` + `hardware_tokens`) vs Qdrant v1.13.4 (`Int8` + 8 维 Payload Index)，同库 116,016 chunks × 80 次查询 | **ES 8.17.4**：`P50 14.84 ms` / `P95 48.60 ms` / **`Hit@5 100.0%`** / `ACL 越权 0`；**Qdrant Int8**：`P50 24.26 ms` / `P99 52.90 ms` / `Hit@5 92.86%` / `ACL 越权 0` | `eval/reports/bench_120k_es_vs_qdrant.json` |
| **300 题企业级 RAG 四路消融（v6.0 → v6.2）** | 80 题精确寄存器/标准 + 60 题多模态图表 + 60 题 Linux 内核长文档 + 50 题三角色 ACL 对抗 + 50 题越界拒答（116K 实库 + `BAAI/bge-reranker-v2-m3`） | **v6.0 ES Hybrid + GPU Reranker**：`Recall@5 85.0%` / `Keyword Hit@5 97.5%` / `MRR@5 0.7569`；**v6.2 精确 `registers` terms 加权后跃升至 `Recall@5 90.5%` / `Keyword Hit@5 100.0%` / `MRR@5 0.8248` / `P95 88.62 ms` / `ACL 0/300`** | `eval/reports/rag_v3_300q_ablation_report.json` |
| **90 题三角色 Agent `Pass@1` / `Pass^3`** | RD (30 题 C 源码/Git/Bring-up/Patch HITL) + QA (30 题 5 路取证/台架 OAM/红线阻断) + OPS (30 题日志巡检/位域/越权阻断) × 连续 3 轮（270 次执行） | **`Pass@1 = 100.0%`** · **`Pass^3 = 100.0%`** · 必要工具覆盖率 **`100.0%`** · 越权工具阻断率 **`100.0%`** · 证据链核验 **`100.0%`** | `eval/reports/agent_v2_90q_pass3_report.json` |
| **MiniMax 无 `/` 自主插件路由实测** | 挂载全部 4 插件（RD/QA/OPS 三角色），用户纯自然语言提问，模型自主选工具 + RBAC 隔离 + FinOps 熔断守护 | **4/4 首步自主命中目标插件与工具（100%）** · OPS 自动屏蔽 `boardops-rd-assist`（0 越权）· 实证触发 8 工具 FinOps 熔断护栏 | `eval/reports/minimax_autonomy_live_report.json` |

---

## 7. 双机物理分离安全加固与多模态梯度实测（`eval/reports/v62_dual_node_verification_report.json`）

| 验收维度 | 真实双机配置与验证条件 | 实测结果 |
| :--- | :--- | :--- |
| **双机内网隔离与全组件鉴权** | 算力节点（RTX 5090 D 32GB）↔ 独立 32GB 数据观测节点（内网 NIC IP 绑定，`0` 个 `0.0.0.0` 通配暴露） | ES 8.17.4 (`401`/`200`, `116,016` 零丢失)、Qdrant (`401`/`200`)、PG16 (`FORCE RLS`)、Redis 8 (`NOAUTH`/PONG)、Grafana (`401`)、Prometheus 跨机抓靶 `up` |
| **MiniMax-M4 1M 云端旗舰与原生多模态** | `MiniMax-M4`（`1M` 上下文、自适应思考保护、原生 `image_url` 多模态） | 单轮解析跨页 `INA228 DIAG_ALRT (0x0B)` 全部 16 位域 + `LMK04828 SPI P.25` 时序图；L2 机密 SOP 仍 100% 强制本地私有模型路由 |
| **本地 5090 D 视觉模型梯度** | `qwen3.6:35b-a3b`（`UD-IQ4_NL`, `18.9 GB`, `32768` ctx）+ `qwen3.5:9b`（`6.6 GB`），适配 Ollama v0.40 `reasoning_effort="none"` | `qwen3.6:35b-a3b` 读图 `LMK04828 P.25` **`5.23 s`** / `INA228 P.35` 原理图 **`4.87 s`**；`qwen3.5:9b` **`3.21 s`**；全量零 `<think>` 残留 |

---

## 8. 历史版本演进总览（`v1.0` → `v7.0`）

- **v1.0 – v1.1**：TI 数据手册 V1→V2 混合检索消融 + LangGraph Agent & MCP 2.x + 硬件实体门控缓存 + RAG vs Long-Context（省 Token `44.7x`）+ 多模态时序图解析。
- **v2.0 – v2.1**：7 大硬件子系统 × 9 颗 TI 器件 + 7 类企业文档 + SHA-256 增量同步 + 120 题多源消融（Recall@5 `98.0%`）+ 零泄露 848 SFT / 344 DPO 专有 8B 后训练（`ZeroRetry 93.33%`）+ Linux `vLLM` Prefix Caching (`29.7x` TTFT) 与 GPU Reranker (`5.69 ms`)。
- **v3.0 – v3.1**：13 容器分布式云原生架构（PG 16 `PostgresSaver` 断电恢复 + Redis 8 Fail-Open/SSE 续传 + Qdrant V3 原生混合检索 `99.0%` + 独立 MCP 幂等容器 + Kafka 3.9 KRaft 告警风暴聚合与 Outbox/DLQ + OTel/Jaeger/Grafana）。
- **v4.0 – v4.7**：零业务硬编码插件微内核（`UniversalAgentLoop` / `ToolHub` / `MCPHub` / `PolicyHookEngine`）+ 多用户 IAM/五维 RBAC/PG 16 `FORCE RLS` + Docker 短生命周期真容器沙箱 + 4 轮对抗安全审计全量清零（30/30 红队全阻断、DNS-Pinned SSRF、零 inline 严格 CSP）。
- **v5.0 – v5.3**：通信与嵌入式四类离线日志巡检引擎、问题单多源取证、站级 OAM/主备区防变砖换包状态机 + DSH 级 Harness 引擎底座（Spill 溢出落盘、两阶段自动压缩、追加式事件账本 `session_events`、会话分叉、乐观锁插件配置）。
- **v6.0 – v6.3**：Elasticsearch 8.x 主库（116K 实库 + 300Q `Recall@5 90.5%`）+ `boardops-rd-assist` C 源码/Git 追溯插件 + 90Q 三角色 `Pass^3 = 100%` + React 19 / TypeScript 5 Studio + Dify External Knowledge API & OpenAPI 3.1 双轨桥接（ADR-10 / ADR-11）。
- **v7.0（当前版本 · 全面产品化）**：
  - **Phase 1**：零配置持久化 CSPRNG 实例密钥 + 首次启动 `/setup` 引导向导 + UI 动态 AES-256-GCM 模型供应商热管理 + 真实实时运营时序大盘（离线评测报告完全解耦至 `eval/render_benchmark_report.py`）。
  - **Phase 2**：彻底退役旧版双轨原生前端，统一为单一严格 CSP React 19 + TS 5 工作台（`/` `/projects` `/knowledge` `/logs` `/integrations` `/admin` `/setup`）；落地 BYOD 知识库集合 CRUD、小语料 Day-0 检索修复、离线日志直传巡检、Markdown 安全渲染与会话导出、用户自助改密与只读 IAM 治理。
  - **Phase 3**：落地跨 SQLite / PG 16（**26 张 `FORCE RLS` 表**）的一等 `Project` 项目工作区隔离、BYOD CMSIS-SVD/YAML 寄存器字典解析与自定义问题单管理、**彻底退役 1,742 行旧版 `orchestrator.py`** 收敛至单一 `UniversalAgentLoop` 微内核、新增真实六边形南向设备驱动 SPI（`SSHCommandDriver` / `HTTPWebhookDriver` + 可选 `SimulatedLabDriver`）。
  - **Phase 4**：推出一等 `boardops` CLI 工具链（`serve` / `ingest` / `inspect` / `seed-sample` / `status`）、零配置生产 `docker-compose.yml`（`.env` 可选）、容器内置 `openssh-client`，以及面向真实用户的文档与离线评测分离体系。

更多架构决策与原始实验记录请见：
- [工程架构深度复盘（architecture_deep_dive.md）](architecture_deep_dive.md)
- [ADR-10：十万级检索引擎选型与 116K 实测](adr_retrieval_engine.md)
- [ADR-11：Dify 双轨编排与前端工程演进](adr_workflow_vs_harness.md)
- [里程碑 1–16 完整实操与实测日志](experiment_log.md)
