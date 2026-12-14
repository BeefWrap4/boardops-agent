# ADR-10：十万级企业检索底座选型（Elasticsearch 8.x 主库 + Qdrant 对比，为何不引入 Milvus）

## 1. 背景与决策问题

BoardOps-Agent v2.0 面向无线基站研发（RD）、测试（QA）与运维（OPS）三类角色，语料规模由 v1.0 的 9 份 PDF（2,680 切片）扩展至 4,000+ 份多格式真实技术文档（Linux Kernel `Documentation/`、TI 芯片手册、IETF/3GPP 通信标准、基站脱敏 SOP/ECN/PPTX），实库规模达到 **10 万～12 万 Chunk**。

需要在 **Elasticsearch 8.x**、**Qdrant** 与 **Milvus 2.5+** 三套主流引擎之间做出工程权衡。

## 2. 候选方案对比（10 万～100 万 Chunk 区间 · 通信硬件领域）

| 评估维度 | Elasticsearch 8.x（选定主库） | Qdrant（保留做横向对比） | Milvus 2.5+（当前量级明确不引入） |
| :--- | :--- | :--- | :--- |
| **最佳甜点量级** | 十万～数千万文档，强词法 + 混合检索 | 十万～数千万向量，低内存强 Payload 过滤 | **千万～十亿级**向量，存算分离水平扩缩 |
| **硬件/通信精确词法** | **最强**：BM25 + `analysis-ik` 自定义词典 + 独立 `hardware_tokens` 字段精确保留 `0x182` / `79h` / `ALM_PLL_UNLOCK` | 需应用层自配 `hardware_tokenize` 映射 Sparse IDF | 2.5+ 内置 Tantivy BM25，但中文自定义通信词典灵活度不如 ES |
| **混合检索与许可约束** | 原生 RRF 受 ES 商业许可限制，采用**单次 `_msearch` 并发 BM25 + 前置 ACL `int8_hnsw` kNN + 应用层自适应权重 RRF** 彻底规避 | 服务端原生 `Prefetch + Fusion.RRF` 开箱即用 | 原生 Hybrid Search |
| **部署与运维复杂度** | 单节点轻量（堆内存 1–2 GB），与企业存量 ES 运维栈天然对齐 | 最轻（单二进制 Rust，开 Int8 量化 < 500 MB RAM） | 偏重：起步依赖 **Milvus + etcd + MinIO** 三组件，12 万切片下属典型过度设计 |

## 3. 最终拍板决策

1. **主检索后端选定 Elasticsearch 8.x**（`src/boardops/rag/es_store.py`）：
   - 借助 `dense_vector (index_options.type = int8_hnsw)` + `hardware_tokens` + 可选 `analysis-ik` 通信词典（`deploy/es/telecom_dict.txt`）满足十六进制寄存器、告警码与中英混合术语高精度召回；
   - 严格将 `tenant_id`、`allowed_depts`、`security_level` 下推至 ES `bool.filter` 与 HNSW `knn.filter`，并在应用层做 `chunk_allowed_for_acl` 二次纵深校验，保障 0 越权。
2. **保留 Qdrant 适配器作为同语料对照与单机极轻形态**（`src/boardops/rag/qdrant_store.py`）：
   - 通过统一端口 `RetrievalStorePort`（`src/boardops/rag/store_port.py`）实现业务层与引擎解耦；
   - 补齐 `Int8` 标量量化与 8 维 ACL/元数据 `Payload Index`，支撑 12 万切片横向对比压测（`eval/bench_120k_retrieval.py`）。
3. **明确不叠加引入 Milvus**：
   - 同一套 12 万切片系统同时运行 ES + Qdrant + Milvus 会引入无意义的运维复杂度；
   - 基于 `RetrievalStorePort` 抽象，若未来跨多产品线语料突破千万级且需要独立扩缩 QueryNode/IndexNode，可在不改动上层 RAG/Agent 业务代码的前提下平滑新增 `MilvusRetrievalStore`。

## 4. 同语料 116,016 Chunk 真机实测数据（RTX 5090 D · `Qwen/Qwen3-Embedding-0.6B` 1024d）

> 全部数据均由本机真实语料（10,755 / 10,755 份文件 0 失败入库，吞吐 `101.2 chunks/s`，三级级联解析：`tier1_text 111,693` / `tier2_table_ocr 3,106` / `tier3_vlm_diagram 1,217`）与真实运行中的 `Elasticsearch 8.17.4` + `Qdrant v1.13.4` 容器实测产出，完整报告见 `eval/reports/ingest_120k_summary.json`、`eval/reports/bench_120k_es_vs_qdrant.json` 与 `eval/reports/rag_v3_300q_ablation_report.json`。

### 4.1 116K 切片双引擎 5 轮检索延迟与吞吐压测（`bench_120k_retrieval.py --rounds 5`）

| 引擎（同库 `116,016` chunks） | P50 延迟 | P95 延迟 | P99 延迟 | QPS | 硬件基准 Hit@5 | ACL 越权数 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **Elasticsearch 8.17.4 (`int8_hnsw` + `hardware_tokens` BM25)** | **`14.84 ms`** | `48.60 ms` | `274.17 ms` | `43.92` | **`100.0%`** | **`0`** |
| **Qdrant v1.13.4 (`Int8` 标量量化 + 8 维 Payload Index)** | `24.26 ms` | **`45.26 ms`** | **`52.90 ms`** | **`45.42`** | `92.86%` | **`0`** |

### 4.2 300 题企业级四路消融评测（`eval_rag_v3_ablation.py` · 含 RTX 5090 D `BAAI/bge-reranker-v2-m3`）

| 检索方案（116,016 chunks · 300 题） | 精确源文件 Recall@5 | 关键实体 Keyword Hit@5 | **MRR@5** | 精确寄存器/标准 (80Q) | 多模态图表/表格 (60Q) | Linux 内核长文档 (60Q) | 跨角色/密级 ACL 越权 (300Q) | P50 / **P95** |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **ES 8.x 纯 BM25 (`hardware_tokens`)** | `17.5%` | `63.5%` | `0.1327` | `27.5%` / `57.5%` | `16.7%` / `66.7%` | `5.0%` / `68.3%` | **`0 (0.0%)`** | `29.07` / `37.80 ms` |
| **Qdrant Int8 原生混合 (等权 RRF)** | `28.5%` | `75.5%` | `0.1766` | `38.8%` / `72.5%` | `31.7%` / `81.7%` | `11.7%` / `73.3%` | **`0 (0.0%)`** | **`6.35` / `35.83 ms`** |
| **ES 8.x 混合 (BM25 + `int8_hnsw` + Qwen3 查询指令 + 自适应权重 RRF)** | **`79.5%` (+62.0pp)** | **`94.5%` (+31.0pp)** | **`0.6637` (5.0×)** | `73.8%` / `93.8%` | `78.3%` / `95.0%` | `88.3%` / `95.0%` | **`0 (0.0%)`** | `26.99` / `37.89 ms` |
| **ES 8.x 混合 + GPU `BGE-Reranker-v2-M3` (Top-25 精排)** | **`85.0%` (+67.5pp)** | **`97.5%` (+34.0pp)** | **`0.7569` (5.7×)** | **`77.5%` / `97.5%`** | **`90.0%` / `95.0%`** | **`90.0%` / `100.0%`** | **`0 (0.0%)`** | `82.92` / **`93.67 ms`** |

> **关键工程发现**：实测表明，对 `Qwen3-Embedding` 开启非对称查询指令（`format_qwen3_query`）并利用 ES 应用层 RRF 按“是否含精确寄存器”动态倾斜 `dense_weight / bm25_weight`，可将 116K 实库精确源文件 Recall@5 从 `24.0%` 一举拉升至 **`79.5%`**（再叠加 GPU Reranker 至 **`85.0%`**、Keyword Hit@5 **`97.5%`**、P95 **`93.67 ms`**）；而 Qdrant 服务端原生等权 `Fusion.RRF` 在 116K 噪声语料下缺乏按意图动态调权能力（Recall@5 `28.5%`），但保持了极低 P50（`6.35 ms`）与 P99 尾延迟稳定性（`52.90 ms`）。这从实测数据层面彻底印证了 **ES 8.x 主库 + Qdrant 轻量化对照** 的架构决策。
