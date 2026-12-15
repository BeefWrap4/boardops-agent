"""M1.4 企业级 10万~12万切片双后端批量入库管线（支持 Elasticsearch 8.x 主库 & Qdrant 对比库）。

核心能力：
1. 递归扫描 .local_data/enterprise_corpus/ 中全部 12 类格式文档（.pdf/.rst/.md/.docx/.pptx/.xlsx/.csv/.yaml/.json/.txt/.log）；
2. PDF 支持开启三阶多模态解析漏斗（Tier 1 文本 / Tier 2 复杂表格 / Tier 3 图表裁剪与可选 VLM 描述）；
3. 支持 `--backend elasticsearch|qdrant|both` 同语料双写，支持 `--embed-mode dense|lexical` 与 `--max-chunks` 规模控制；
4. 自动产出三阶路由统计、分领域切片分布与入库吞吐报告（eval/reports/ingest_120k_summary.json）。

示例：
  uv run python scripts/batch_ingest_corpus.py --backend both --embed-mode dense --cascading-pdf --max-chunks 120000
"""

from __future__ import annotations

import argparse
import json
import time
import uuid
from collections import Counter
from pathlib import Path
from typing import Any

from qdrant_client import QdrantClient

from boardops.config import Settings, get_settings
from boardops.rag.cascading_parser import OpenAICompatVLMDescriber
from boardops.rag.embedders import create_embedder
from boardops.rag.es_store import ElasticsearchRetrievalStore
from boardops.rag.multi_format_parser import discover_knowledge_files, parse_file_to_chunks
from boardops.rag.parser import StructuredChunk
from boardops.rag.qdrant_store import QdrantRetrievalStore
from boardops.rag.store_port import RetrievalStorePort

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CORPUS_DIR = PROJECT_ROOT / ".local_data" / "enterprise_corpus"
DEFAULT_REPORT_PATH = PROJECT_ROOT / "eval" / "reports" / "ingest_120k_summary.json"


def _infer_corpus_acl(path: Path) -> tuple[list[str], int, str]:
    """按目录/文件名自动标注企业三角色 ACL（rd / qa / ops）与密级（L0/L1/L2）。"""
    low = path.as_posix().lower()
    if "ecn_" in low or "errata" in low or "postmortem" in low or "sop_rd_" in low:
        return ["rd", "rf_hw", "baseband", "admin"], 2, "default"
    if "sop_qa_" in low or "release_notes" in low or "known_issues" in low:
        return ["qa", "hw_qa", "rd", "rf_hw", "oncall", "admin"], 1, "default"
    if "sop_ops_" in low or "oam" in low or "sop" in low:
        return ["ops", "oncall", "qa", "rd", "rf_hw", "admin"], 1, "default"
    # Linux Kernel / TI Datasheets / IETF RFCs 为 L0 公开共享技术资料
    return (
        ["public", "guest", "rd", "qa", "ops", "rf_hw", "baseband", "hw_qa", "oncall", "admin"],
        0,
        "__shared__",
    )


def _build_stores(
    settings: Settings,
    *,
    backend: str,
    recreate: bool,
    qdrant_int8: bool,
    es_index: str,
    qdrant_collection: str,
) -> list[RetrievalStorePort]:
    stores: list[RetrievalStorePort] = []
    if backend in ("elasticsearch", "both"):
        es_store = ElasticsearchRetrievalStore(
            base_url=settings.es_url,
            index_name=es_index,
            username=settings.es_username,
            password=settings.es_password,
            api_key=settings.es_api_key,
            use_ik_analyzer=settings.es_use_ik_analyzer,
            timeout_sec=max(30.0, settings.es_timeout_sec),
            refresh_on_write="",  # 批量灌库关闭逐批强制 refresh，收尾统一刷新提速 5x
        )
        if recreate:
            es_store.delete_index()
        stores.append(es_store)

    if backend in ("qdrant", "both"):
        q_client = QdrantClient(url=settings.qdrant_url, timeout=60.0, check_compatibility=False)
        q_store = QdrantRetrievalStore(
            q_client,
            qdrant_collection,
            use_native_hybrid=True,
            enable_int8_quantization=qdrant_int8,
            on_disk_vectors=qdrant_int8,
            enable_payload_indexes=True,
            owns_client=True,
        )
        if recreate:
            q_store.delete_index()
        stores.append(q_store)
    return stores


def main() -> None:
    parser = argparse.ArgumentParser(
        description="批量将 4,000+ 公开语料按三阶多模态管线灌入 ES 8.x / Qdrant"
    )
    parser.add_argument("--corpus-dir", type=Path, default=DEFAULT_CORPUS_DIR)
    parser.add_argument("--backend", choices=["elasticsearch", "qdrant", "both"], default="both")
    parser.add_argument("--embed-mode", choices=["dense", "lexical"], default="dense")
    parser.add_argument(
        "--cascading-pdf", action="store_true", help="对 PDF 启用三阶多模态解析漏斗"
    )
    parser.add_argument(
        "--vlm-model",
        type=str,
        default="",
        help="可选：启用 Tier 3 本地 VLM 模型名（如 qwen3-vl:8b）",
    )
    parser.add_argument("--recreate", action="store_true", help="重建目标索引/集合")
    parser.add_argument(
        "--qdrant-int8", action="store_true", help="为 Qdrant 开启 Int8 标量量化与 on_disk"
    )
    parser.add_argument("--es-index", type=str, default="boardops_kb_120k")
    parser.add_argument("--qdrant-collection", type=str, default="boardops_kb_120k")
    parser.add_argument("--batch-size", type=int, default=64, help="Embedding 与批量写入批次大小")
    parser.add_argument(
        "--embed-max-len", type=int, default=512, help="本地 HF Embedder 最大截断 token 长度"
    )
    parser.add_argument("--max-chunks", type=int, default=120_000, help="目标最大入库切片数")
    parser.add_argument("--report-out", type=Path, default=DEFAULT_REPORT_PATH)
    args = parser.parse_args()

    settings = get_settings()
    files = discover_knowledge_files([args.corpus_dir], recursive=True)
    if not files:
        raise FileNotFoundError(
            f"语料目录为空，请先运行 fetch_enterprise_corpus.py: {args.corpus_dir}"
        )

    # 优先入库高价值核心语料（TI 芯片手册 -> 三角色基站 SOP/ECN/PPTX -> IETF 通信标准 -> Linux Kernel 文档）
    def _priority_key(p: Path) -> tuple[int, str]:
        rel = p.relative_to(args.corpus_dir).as_posix().lower()
        if rel.startswith("datasheets/"):
            return (0, rel)
        if rel.startswith("telecom_sops/"):
            return (1, rel)
        if rel.startswith("standards/"):
            return (2, rel)
        return (3, rel)

    files.sort(key=_priority_key)

    print(
        f"[ingest] 扫描到 {len(files)} 份文件，目标后端={args.backend}，模式={args.embed_mode}，上限={args.max_chunks}",
        flush=True,
    )
    stores = _build_stores(
        settings,
        backend=args.backend,
        recreate=args.recreate,
        qdrant_int8=args.qdrant_int8,
        es_index=args.es_index,
        qdrant_collection=args.qdrant_collection,
    )
    embedder = create_embedder(settings) if args.embed_mode == "dense" else None
    if embedder is not None and hasattr(embedder, "max_length"):
        embedder.max_length = int(args.embed_max_len)
    vlm = (
        OpenAICompatVLMDescriber(
            settings.local_llm_base_url, args.vlm_model, api_key=settings.local_llm_api_key
        )
        if args.vlm_model.strip()
        else None
    )

    t0 = time.perf_counter()
    batch_id = f"corp_{uuid.uuid4().hex[:8]}"
    total_chunks = 0
    files_ok = 0
    files_failed = 0
    by_doc_type: Counter[str] = Counter()
    by_domain: Counter[str] = Counter()
    by_tier: Counter[str] = Counter()
    index_initialized = False

    pending_chunks: list[tuple[StructuredChunk, list[str], int, str]] = []

    def _flush_pending() -> None:
        nonlocal index_initialized
        if not pending_chunks:
            return
        chunks_only = [item[0] for item in pending_chunks]
        if embedder is not None:
            raw_vecs = embedder.embed_batch(
                [c.child_text for c in chunks_only], batch_size=args.batch_size
            )
            vecs: list[list[float] | None] = list(raw_vecs)
            vec_dim = len(raw_vecs[0])
        else:
            vecs = [None] * len(chunks_only)
            vec_dim = int(settings.embed_mrl_dim or settings.embed_vector_dim or 1024)

        if not index_initialized:
            for st in stores:
                st.ensure_index(vec_dim)
            index_initialized = True

        # 按 (allowed_depts, security_level, tenant_id) 分组批量写入以保持精确 ACL 元数据
        grouped: dict[
            tuple[tuple[str, ...], int, str], tuple[list[StructuredChunk], list[list[float] | None]]
        ] = {}
        for (chk, depts, sec_lvl, tid), v in zip(pending_chunks, vecs, strict=True):
            key = (tuple(depts), sec_lvl, tid)
            bucket = grouped.setdefault(key, ([], []))
            bucket[0].append(chk)
            bucket[1].append(v)

        for (depts_t, sec_lvl, tid), (g_chunks, g_vecs) in grouped.items():
            for st in stores:
                st.upsert_chunks(
                    g_chunks,
                    g_vecs,
                    allowed_depts=list(depts_t),
                    security_level=sec_lvl,
                    tenant_id=tid,
                    ingest_batch_id=batch_id,
                    batch_size=max(128, args.batch_size),
                )
        pending_chunks.clear()

    try:
        for idx, fpath in enumerate(files, start=1):
            if total_chunks >= args.max_chunks:
                break
            rel_name = fpath.relative_to(args.corpus_dir).as_posix()
            try:
                _pages, chunks = parse_file_to_chunks(
                    fpath,
                    logical_source_file=rel_name,
                    enable_cascading_pdf=args.cascading_pdf,
                    vlm_describer=vlm,
                    image_output_dir=settings.multimodal_crops_dir,
                )
            except Exception as exc:  # noqa: BLE001
                files_failed += 1
                if files_failed <= 15:
                    print(f"  [skip-err] {rel_name}: {exc}")
                continue

            if not chunks:
                continue
            files_ok += 1
            depts, sec_lvl, tid = _infer_corpus_acl(fpath)
            remaining = args.max_chunks - total_chunks
            selected = chunks[:remaining]
            for c in selected:
                c.chunk_id = str(
                    uuid.uuid5(
                        uuid.NAMESPACE_URL,
                        f"boardops-120k:{tid}:{rel_name}:{c.source_locator}:{c.chunk_index}",
                    )
                )
                by_doc_type[c.doc_type] += 1
                by_domain[c.doc_domain or "general"] += 1
                by_tier[c.parse_tier] += 1
                pending_chunks.append((c, depts, sec_lvl, tid))
            total_chunks += len(selected)

            if len(pending_chunks) >= max(1024, args.batch_size * 8):
                _flush_pending()
                elapsed = time.perf_counter() - t0
                print(
                    f"  [progress] files={idx}/{len(files)} ok={files_ok} chunks={total_chunks}/{args.max_chunks} "
                    f"({total_chunks / max(elapsed, 0.1):.1f} chunks/s)",
                    flush=True,
                )

        _flush_pending()
        # 若含 ES 后端，结束时触发一次显式 _refresh 确保立即可查
        for st in stores:
            if isinstance(st, ElasticsearchRetrievalStore):
                st._client.post(f"/{st.collection_name}/_refresh")
    finally:
        if embedder is not None and hasattr(embedder, "close"):
            embedder.close()
        for st in stores:
            st.close()

    elapsed_sec = round(time.perf_counter() - t0, 2)
    report: dict[str, Any] = {
        "batch_id": batch_id,
        "backend": args.backend,
        "embed_mode": args.embed_mode,
        "cascading_pdf": args.cascading_pdf,
        "qdrant_int8": args.qdrant_int8,
        "files_scanned": len(files),
        "files_succeeded": files_ok,
        "files_failed": files_failed,
        "total_chunks_ingested": total_chunks,
        "throughput_chunks_per_sec": round(total_chunks / max(elapsed_sec, 0.1), 2),
        "elapsed_sec": elapsed_sec,
        "by_doc_type": dict(by_doc_type),
        "by_domain": dict(by_domain),
        "by_parse_tier": dict(by_tier),
    }
    args.report_out.parent.mkdir(parents=True, exist_ok=True)
    args.report_out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        f"\n[DONE] 批量入库完成：{total_chunks} chunks（耗时 {elapsed_sec}s）-> {args.report_out}"
    )


if __name__ == "__main__":
    main()
