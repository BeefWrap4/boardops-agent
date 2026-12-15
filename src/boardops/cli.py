"""BoardOps-Agent v7.0 一等 CLI 工具链：`serve` / `ingest` / `inspect` / `seed-sample` / `status`。

设计目标：让任何工程师无需编辑 `.env` 或写胶水脚本，即可在终端一键：
- `boardops serve`：零配置启动安全实例（自动生成持久化高熵密钥，可选自动打开浏览器 `/setup`）；
- `boardops ingest <path> --collection <name>`：批量将本地文档目录增量入库并生成 Dify 集合；
- `boardops inspect <log_file_or_dir_or_zip>`：无需启动 Web 服务，直接执行确定性离线日志巡检并导出 Markdown 报告；
- `boardops seed-sample`：按需导入可选示例项目、样本知识库、寄存器字典与仿真沙箱连接（保持生产默认洁净）；
- `boardops status`：查看当前数据目录的初始化状态、项目/知识库/模型供应商/南向连接摘要。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import uuid
import webbrowser
from pathlib import Path
from typing import Any

from boardops.config import Settings, get_settings
from boardops.drivers.registry import SouthboundDriverRegistry
from boardops.ops.instance_secrets import ensure_instance_secrets
from boardops.ops.trace_store import TraceAndMemoryStore
from boardops.rag.hybrid_v2 import HardwareBM25Index
from boardops.rag.kb_service import index_kb_document_file, slugify_collection
from boardops.rag.multi_format_parser import SUPPORTED_EXTENSIONS
from boardops.tools.log_inspector import inspect_log_bundle
from boardops.tools.log_upload import safe_extract_log_upload
from boardops.tools.register_loader import parse_register_spec_upload

PROJECT_ROOT = Path(__file__).resolve().parents[2]

_SAMPLE_YAML_REG = """device: SAMPLE_CLOCK_ASIC
datasheet_ref: sample_clock_trm.pdf
registers:
  - schema_id: SAMPLE_CLOCK_PLL_STATUS
    register_name: PLL_LOCK_STAT
    address: "0x0182"
    bit_width: 8
    read_only: true
    fields:
      - name: PLL1_LOCK
        msb: 0
        lsb: 0
        description: Primary PLL lock indicator
        value_map:
          0: UNLOCKED
          1: LOCKED
        abnormal_values: [0]
      - name: PLL2_LOCK
        msb: 1
        lsb: 1
        description: Secondary VCO lock indicator
        value_map:
          0: UNLOCKED
          1: LOCKED
        abnormal_values: [0]
"""


class _CliBM25RagAdapter:
    """CLI 离线/无向量库时的轻量 BM25+ACL 索引适配器（与 HybridRAGv2 共享同一持久化格式）。"""

    def __init__(self, index_path: Path, store: TraceAndMemoryStore) -> None:
        self.bm25 = HardwareBM25Index(index_path)
        self._store = store

    def ingest_single_file_v3(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("CLI lightweight BM25 mode")

    def _bump_kb_version_and_invalidate(self) -> int:
        return self._store.bump_kb_version()


def _resolve_data_paths(
    data_dir: str | Path | None, *, create: bool = True
) -> tuple[Path, Path, Path, Path, Path]:
    base = Path(data_dir).resolve() if data_dir else (Path.cwd() / ".local_data").resolve()
    if create:
        base.mkdir(parents=True, exist_ok=True)
    db_path = base / "boardops.db"
    staging_dir = base / "staging"
    workspaces_dir = base / "workspaces"
    bm25_path = base / "bm25_v2.json"
    return base, db_path, staging_dir, workspaces_dir, bm25_path


def _open_browser_when_ready(url: str, delay_sec: float = 1.5) -> None:
    def _worker() -> None:
        time.sleep(delay_sec)
        try:
            webbrowser.open(url)
        except Exception as exc:  # noqa: BLE001
            print(f"Note: could not open browser automatically: {exc}", file=sys.stderr)

    threading.Thread(target=_worker, daemon=True).start()


def cmd_serve(args: argparse.Namespace) -> int:
    """零配置安全启动 BoardOps-Agent Web 服务。"""
    base, db_path, staging_dir, workspaces_dir, bm25_path = _resolve_data_paths(args.data_dir)
    os.environ.setdefault("AUTH_MODE", "required")
    os.environ.setdefault("DEMO_MODE", "false")
    os.environ.setdefault("SEED_DEFAULT_USERS", "false")
    os.environ.setdefault("ALLOW_DEV_DEFAULTS", "false")
    os.environ["TRACE_DB_PATH"] = str(db_path)
    os.environ["UPLOAD_STAGING_DIR"] = str(staging_dir)
    os.environ["WORKSPACE_SANDBOX_DIR"] = str(workspaces_dir)
    os.environ["BM25_INDEX_PATH"] = str(bm25_path)
    get_settings.cache_clear()

    cfg = get_settings()
    sec_info = ensure_instance_secrets(cfg)
    store = TraceAndMemoryStore(db_path)
    try:
        needs_setup = store.count_users() == 0
    finally:
        store.close()

    host = str(args.host or "127.0.0.1")
    port = int(args.port or 8008)
    display_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    entry_url = f"http://{display_host}:{port}{'/setup' if needs_setup else '/'}"

    print("=" * 64)
    print("  BoardOps-Agent v7.0 · Enterprise AI R&D & Ops Agent Workbench")
    print("=" * 64)
    print(f"  Data Directory : {base}")
    print(f"  Secrets Source : {sec_info.get('source', 'env')}")
    print(f"  First-Run Mode : {'Pending /setup wizard' if needs_setup else 'Initialized'}")
    print(f"  Workbench URL  : {entry_url}")
    print("=" * 64)

    if args.open:
        _open_browser_when_ready(entry_url)

    import uvicorn

    uvicorn.run(
        "boardops.api.main:app",
        host=host,
        port=port,
        reload=bool(args.reload),
    )
    return 0


def cmd_ingest(args: argparse.Namespace) -> int:
    """批量将本地单文件或目录增量解析入库至指定知识库集合（自动生成 Dify knowledge_id）。"""
    target = Path(args.path).resolve()
    if not target.exists():
        print(f"Error: path not found: {target}", file=sys.stderr)
        return 2

    _base, db_path, staging_dir, _ws, bm25_path = _resolve_data_paths(args.data_dir)
    store = TraceAndMemoryStore(db_path)
    try:
        tenant_id = str(args.tenant or "default").strip() or "default"
        col_name = str(args.collection or target.stem or "default-kb").strip()
        slug = slugify_collection(col_name)
        col = store.get_kb_collection_by_slug(slug, tenant_id=tenant_id)
        depts = [d.strip().lower() for d in str(args.depts or "public").split(",") if d.strip()] or [
            "public"
        ]
        sec_level = max(0, min(2, int(args.security_level)))
        if col is None:
            col = store.upsert_kb_collection(
                collection_id=f"col_{uuid.uuid4().hex[:10]}",
                tenant_id=tenant_id,
                slug=slug,
                name=col_name,
                description=f"Imported via boardops ingest ({target.name})",
                default_security_level=sec_level,
                allowed_depts=depts,
                created_by="cli",
            )
        col_id = str(col["collection_id"])

        files: list[Path] = []
        if target.is_file():
            if target.suffix.lower() in SUPPORTED_EXTENSIONS:
                files.append(target)
        else:
            for p in sorted(target.rglob("*")):
                if p.is_file() and not p.is_symlink() and p.suffix.lower() in SUPPORTED_EXTENSIONS:
                    files.append(p)

        if not files:
            print(
                f"No supported documents found in {target} (supported: {', '.join(SUPPORTED_EXTENSIONS)}).",
                file=sys.stderr,
            )
            return 1

        rag_engine: Any
        if args.bm25_only:
            rag_engine = _CliBM25RagAdapter(bm25_path, store)
        else:
            try:
                from boardops.rag.hybrid_v2 import HybridRAGv2

                rag_engine = HybridRAGv2(store=store)
                rag_engine.bm25 = HardwareBM25Index(bm25_path)
            except Exception:  # noqa: BLE001
                rag_engine = _CliBM25RagAdapter(bm25_path, store)

        kb_dir = (staging_dir / "kb" / tenant_id / col_id).resolve()
        kb_dir.mkdir(parents=True, exist_ok=True)

        ingested: list[dict[str, Any]] = []
        failed: list[dict[str, str]] = []
        for fpath in files:
            raw_bytes = fpath.read_bytes()
            if not raw_bytes:
                continue
            doc_id = f"doc_{uuid.uuid4().hex[:10]}"
            stored_path = kb_dir / f"{doc_id}_{fpath.name}"
            stored_path.write_bytes(raw_bytes)
            logical_source = f"{col['slug']}/{fpath.name}"
            try:
                idx_res = index_kb_document_file(
                    file_path=stored_path,
                    logical_source_file=logical_source,
                    rag_engine=rag_engine,
                    allowed_depts=depts,
                    security_level=sec_level,
                    tenant_id=tenant_id,
                )
                rec = store.upsert_kb_document(
                    doc_id=doc_id,
                    tenant_id=tenant_id,
                    collection_id=col_id,
                    filename=fpath.name,
                    logical_source_file=logical_source,
                    content_type="",
                    byte_size=len(raw_bytes),
                    sha256=hashlib.sha256(raw_bytes).hexdigest(),
                    security_level=sec_level,
                    allowed_depts=depts,
                    status=idx_res["status"],
                    chunk_count=idx_res["chunk_count"],
                    index_mode=idx_res["index_mode"],
                    error_message="",
                    storage_path=str(stored_path),
                    uploaded_by="cli",
                )
                ingested.append(
                    {
                        "doc_id": rec["doc_id"],
                        "filename": fpath.name,
                        "chunks": idx_res["chunk_count"],
                        "index_mode": idx_res["index_mode"],
                    }
                )
            except Exception as exc:  # noqa: BLE001
                stored_path.unlink(missing_ok=True)
                failed.append({"filename": fpath.name, "error": str(exc)})

        summary = {
            "ok": len(ingested) > 0 and len(failed) == 0,
            "collection_id": col_id,
            "dify_knowledge_id": col["slug"],
            "ingested_count": len(ingested),
            "failed_count": len(failed),
            "documents": ingested,
            "failed": failed,
        }
        if args.json:
            print(json.dumps(summary, ensure_ascii=False, indent=2))
        else:
            print(
                f"Collection '{col['name']}' (Dify knowledge_id={col['slug']}): "
                f"{len(ingested)} indexed, {len(failed)} failed."
            )
            for item in ingested:
                print(
                    f"  [OK] {item['filename']} -> {item['chunks']} chunks ({item['index_mode']})"
                )
            for item in failed:
                print(f"  [ERR] {item['filename']}: {item['error']}", file=sys.stderr)
        return 0 if ingested else 1
    finally:
        store.close()


def _render_inspect_markdown(target_label: str, report: dict[str, Any]) -> str:
    stats = report.get("stats") or {}
    findings = report.get("findings") or []
    lines = [
        f"# BoardOps 离线日志巡检报告 · {target_label}",
        "",
        "## 巡检总览",
        f"- **健康评级**: `{report.get('health_status', 'UNKNOWN')}`",
        f"- **扫描文件**: `{', '.join(report.get('files_inspected') or [])}`",
        f"- **总行数 / 噪音折叠率**: `{stats.get('total_lines', 0)}` 行 / `{stats.get('noise_compression_pct', 0)}%`",
        f"- **受影响模块**: `{', '.join(report.get('affected_modules') or []) or '无'}`",
        f"- **外源提示词注入污点**: `{'YES (Tainted)' if report.get('tainted_external_log') else 'NO'}`",
        "",
        "## 异常与隐患证据清单",
        "",
    ]
    if not findings:
        lines.append("- 未检出高危异常、未恢复告警或单调内存泄漏趋势。")
    else:
        for f in findings:
            lines.append(
                f"- **[{f.get('severity', 'INFO')}] {f.get('category', 'ANOMALY')}** "
                f"(`{f.get('evidence', '')}`): {f.get('summary', '')}"
            )
    if report.get("tainted_external_log"):
        lines.extend(["", "## ⚠️ 外源提示词注入告警", ""])
        for w in report.get("injection_warnings") or []:
            detail = w.get("excerpt") or w.get("pattern") or ""
            lines.append(f"- `{w.get('file', '')}:L{w.get('line', 0)}` — {detail}")
    return "\n".join(lines) + "\n"


def cmd_inspect(args: argparse.Namespace) -> int:
    """无需启动 Web 服务，在终端对单个日志文件、目录或 .zip/.tar.gz 压缩包执行确定性离线日志巡检。"""
    target = Path(args.target).resolve()
    if not target.exists():
        print(f"Error: log target not found: {target}", file=sys.stderr)
        return 2

    tmp_dir: Path | None = None
    try:
        if target.is_dir():
            inspect_dir = target
        else:
            tmp_dir = Path(tempfile.mkdtemp(prefix="boardops_cli_inspect_"))
            raw_bytes = target.read_bytes()
            safe_extract_log_upload(target.name, raw_bytes, tmp_dir)
            inspect_dir = tmp_dir

        report = inspect_log_bundle(
            bundle_id=target.stem or "cli_bundle",
            bundle_dir=inspect_dir,
            noise_folding_enabled=not bool(args.no_fold),
            max_anomaly_items=int(args.max_findings or 30),
        )
        if not report.get("ok"):
            print(f"Error: {report.get('error', 'Log inspection failed.')}", file=sys.stderr)
            return 1

        if args.out:
            out_path = Path(args.out).resolve()
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(_render_inspect_markdown(target.name, report), encoding="utf-8")

        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            stats = report.get("stats") or {}
            print(f"[{report.get('health_status')}] {target.name}")
            print(
                f"  Files   : {', '.join(report.get('files_inspected') or [])}\n"
                f"  Lines   : {stats.get('total_lines', 0)} (noise folded {stats.get('noise_compression_pct', 0)}%)\n"
                f"  Findings: {len(report.get('findings') or [])} | Tainted: {bool(report.get('tainted_external_log'))}"
            )
            for f in (report.get("findings") or [])[:15]:
                print(
                    f"  - [{f.get('severity')}] {f.get('category')} ({f.get('evidence')}): {f.get('summary')}"
                )
            if args.out:
                print(f"  Report saved to: {Path(args.out).resolve()}")
        return 0
    except ValueError as exc:
        print(f"Security/Validation Error: {exc}", file=sys.stderr)
        return 2
    finally:
        if tmp_dir is not None and tmp_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)


def cmd_seed_sample(args: argparse.Namespace) -> int:
    """按需导入可选的通信/嵌入式体验包（示例项目 + 示例寄存器字典 + 示例问题单 + 可选仿真沙箱连接 + 样本 SOP）。"""
    _base, db_path, staging_dir, _ws, bm25_path = _resolve_data_paths(args.data_dir)
    cfg = Settings(trace_db_path=db_path, upload_staging_dir=staging_dir, bm25_index_path=bm25_path)
    ensure_instance_secrets(cfg)
    store = TraceAndMemoryStore(db_path)
    try:
        tenant_id = str(args.tenant or "default").strip() or "default"
        proj_slug = "telecom-lab-sample"
        proj_name = str(args.project_name or "Telecom Lab Sample").strip()
        sample_repo = PROJECT_ROOT / "examples" / "sample_bsp_repo"
        repo_path_str = str(sample_repo.resolve()) if sample_repo.is_dir() else ""

        # 1) 幂等创建样本知识库集合并导入轻量化样本 Markdown/TXT 文档（避免大 PDF 耗时）
        col_slug = "sample-telecom-kb"
        col = store.get_kb_collection_by_slug(col_slug, tenant_id=tenant_id)
        if col is None:
            col = store.upsert_kb_collection(
                collection_id=f"col_{uuid.uuid4().hex[:10]}",
                tenant_id=tenant_id,
                slug=col_slug,
                name="示例通信运维与硬件 SOP 知识库",
                description="通过 `boardops seed-sample` 按需导入的脱敏体验文档集合",
                default_security_level=0,
                allowed_depts=["public"],
                created_by="cli_seed",
            )
        col_id = str(col["collection_id"])
        existing_docs = {
            d["filename"]
            for d in store.list_kb_documents(tenant_id=tenant_id, collection_id=col_id, limit=200)
        }
        sample_docs_dir = PROJECT_ROOT / "data" / "knowledge_docs"
        kb_dir = (staging_dir / "kb" / tenant_id / col_id).resolve()
        kb_dir.mkdir(parents=True, exist_ok=True)
        rag_adapter = _CliBM25RagAdapter(bm25_path, store)
        seeded_docs = 0
        if sample_docs_dir.is_dir():
            for fpath in sorted(sample_docs_dir.glob("*")):
                if fpath.suffix.lower() not in (".md", ".txt") or fpath.name in existing_docs:
                    continue
                raw_bytes = fpath.read_bytes()
                if not raw_bytes:
                    continue
                doc_id = f"doc_{uuid.uuid4().hex[:10]}"
                stored = kb_dir / f"{doc_id}_{fpath.name}"
                stored.write_bytes(raw_bytes)
                logical = f"{col_slug}/{fpath.name}"
                idx_res = index_kb_document_file(
                    file_path=stored,
                    logical_source_file=logical,
                    rag_engine=rag_adapter,
                    allowed_depts=["public"],
                    security_level=0,
                    tenant_id=tenant_id,
                )
                store.upsert_kb_document(
                    doc_id=doc_id,
                    tenant_id=tenant_id,
                    collection_id=col_id,
                    filename=fpath.name,
                    logical_source_file=logical,
                    content_type="text/plain",
                    byte_size=len(raw_bytes),
                    sha256=hashlib.sha256(raw_bytes).hexdigest(),
                    security_level=0,
                    allowed_depts=["public"],
                    status=idx_res["status"],
                    chunk_count=idx_res["chunk_count"],
                    index_mode=idx_res["index_mode"],
                    error_message="",
                    storage_path=str(stored),
                    uploaded_by="cli_seed",
                )
                seeded_docs += 1

        # 2) 幂等创建示例项目工作区
        proj = store.get_project_by_slug(proj_slug, tenant_id=tenant_id)
        if proj is None:
            proj = store.upsert_project(
                project_id=f"proj_{uuid.uuid4().hex[:10]}",
                tenant_id=tenant_id,
                slug=proj_slug,
                name=proj_name,
                description="通过 `boardops seed-sample` 按需创建的嵌入式/通信台架体验项目",
                repo_path=repo_path_str,
                kb_collection_ids=[col_id],
                default_plugins=[
                    "boardops-rag",
                    "boardops-diagnostics",
                    "boardops-rd-assist",
                    "boardops-oam-ops",
                ],
                created_by="cli_seed",
            )
        pid = str(proj["project_id"])

        # 3) 导入示例 YAML 寄存器字典（幂等 upsert）
        parsed_regs = parse_register_spec_upload("sample_clock.yaml", _SAMPLE_YAML_REG.encode())
        for reg_item in parsed_regs:
            store.upsert_project_register_def(
                reg_def_id=f"reg_{uuid.uuid4().hex[:10]}",
                tenant_id=tenant_id,
                project_id=pid,
                schema_id=reg_item["schema_id"],
                device_name=reg_item["device_name"],
                register_name=reg_item["register_name"],
                address=reg_item["address"],
                bit_width=reg_item["bit_width"],
                read_only=reg_item["read_only"],
                source_format=reg_item["source_format"],
                source_filename=reg_item["source_filename"],
                datasheet_ref=reg_item["datasheet_ref"],
                fields=reg_item["fields"],
                created_by="cli_seed",
            )

        # 4) 幂等写入示例问题单
        store.upsert_project_ticket(
            ticket_id="SAMPLE-001",
            tenant_id=tenant_id,
            project_id=pid,
            title="HUB-01 升级 V2.4.0 后下联 RRU-01 偶发时钟失锁与 CPRI 断链",
            symptom="台架长稳烤机期间 RRU-01 偶发 ALM_PLL_UNLOCK 与 ALM_CPRI_LOS。",
            target_module="RRU-01",
            upstream_module="HUB-01",
            reported_version="V2.4.0",
            log_bundle_id="site_hub_cpri_cascade",
            severity="high",
            status="open",
            source="seed_sample",
            created_by="cli_seed",
        )

        # 5) 幂等挂载可选 SimulatedLabDriver 沙箱连接
        existing_conns = store.list_southbound_connections(tenant_id=tenant_id, project_id=pid)
        if not any(c.get("driver_type") == "simulated_lab" for c in existing_conns):
            SouthboundDriverRegistry(store, cfg).create_connection(
                tenant_id=tenant_id,
                project_id=pid,
                name="Sample Virtual Lab (BBU-HUB-RRU)",
                driver_type="simulated_lab",
                host="sim-lab",
                port=22,
                username="",
                auth_kind="none",
                secret_plaintext="",
                created_by="cli_seed",
            )

        summary = {
            "ok": True,
            "tenant_id": tenant_id,
            "project_id": pid,
            "project_slug": proj_slug,
            "kb_collection_id": col_id,
            "seeded_documents": seeded_docs,
            "registers_imported": len(parsed_regs),
            "sample_ticket_id": "SAMPLE-001",
            "simulated_lab_attached": True,
        }
        if args.json:
            print(json.dumps(summary, ensure_ascii=False, indent=2))
        else:
            print(
                f"Seeded sample pack into project '{proj_name}' ({pid}): "
                f"{seeded_docs} new KB docs, {len(parsed_regs)} custom register(s), "
                "ticket SAMPLE-001, and optional SimulatedLabDriver."
            )
        return 0
    finally:
        store.close()


def cmd_status(args: argparse.Namespace) -> int:
    """输出当前本地数据目录的实例状态摘要（初始化、用户、项目、知识库、模型供应商与南向连接）。"""
    base, db_path, _staging, _ws, _bm25 = _resolve_data_paths(args.data_dir, create=False)
    if not db_path.exists():
        payload = {
            "initialized": False,
            "data_dir": str(base),
            "db_exists": False,
            "users": 0,
            "projects": 0,
            "kb_collections": 0,
            "llm_providers": 0,
            "southbound_connections": 0,
        }
    else:
        store = TraceAndMemoryStore(db_path)
        try:
            tenant_id = str(args.tenant or "default").strip() or "default"
            users_cnt = store.count_users()
            projects = store.list_projects(tenant_id=tenant_id)
            cols = store.list_kb_collections(tenant_id=tenant_id)
            providers = store.list_llm_providers(tenant_id=tenant_id)
            conns = store.list_southbound_connections(tenant_id=tenant_id)
            payload = {
                "initialized": users_cnt > 0,
                "data_dir": str(base),
                "db_exists": True,
                "tenant_id": tenant_id,
                "users": users_cnt,
                "projects": len(projects),
                "kb_collections": len(cols),
                "llm_providers": len(providers),
                "southbound_connections": len(conns),
            }
        finally:
            store.close()

    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"BoardOps Instance ({payload['data_dir']})")
        print(f"  Initialized            : {payload['initialized']}")
        print(f"  Users                  : {payload['users']}")
        print(f"  Projects               : {payload['projects']}")
        print(f"  KB Collections         : {payload['kb_collections']}")
        print(f"  Dynamic LLM Providers  : {payload['llm_providers']}")
        print(f"  Southbound Connections : {payload['southbound_connections']}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="boardops",
        description="BoardOps-Agent v7.0 — Self-Hosted Enterprise AI R&D & Ops Agent Workbench CLI",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_serve = sub.add_parser("serve", help="Zero-config production server with automatic secrets & /setup wizard")
    p_serve.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    p_serve.add_argument("--port", type=int, default=8008, help="Bind port (default: 8008)")
    p_serve.add_argument("--data-dir", default=None, help="Persistent data directory (default: ./.local_data)")
    p_serve.add_argument("--open", action="store_true", help="Open workbench URL in default browser")
    p_serve.add_argument("--reload", action="store_true", help="Enable uvicorn auto-reload for development")
    p_serve.set_defaults(func=cmd_serve)

    p_ingest = sub.add_parser("ingest", help="Batch-ingest a local document or directory into a KB collection")
    p_ingest.add_argument("path", help="Local document file or directory to ingest")
    p_ingest.add_argument("--collection", required=True, help="Target KB collection name (also becomes Dify slug)")
    p_ingest.add_argument("--data-dir", default=None, help="Persistent data directory (default: ./.local_data)")
    p_ingest.add_argument("--tenant", default="default", help="Tenant ID (default: default)")
    p_ingest.add_argument("--security-level", type=int, default=0, choices=[0, 1, 2], help="ACL level (0=L0, 1=L1, 2=L2)")
    p_ingest.add_argument("--depts", default="public", help="Comma-separated allowed departments (default: public)")
    p_ingest.add_argument("--bm25-only", action="store_true", help="Force offline BM25+ACL lexical indexing without vector store")
    p_ingest.add_argument("--json", action="store_true", help="Output structured JSON")
    p_ingest.set_defaults(func=cmd_ingest)

    p_inspect = sub.add_parser("inspect", help="Run standalone deterministic inspection on a log file, directory, or archive")
    p_inspect.add_argument("target", help="Path to .log/.txt file, log directory, or .zip/.tar.gz archive")
    p_inspect.add_argument("--out", default=None, help="Optional path to save Markdown triage report")
    p_inspect.add_argument("--no-fold", action="store_true", help="Disable heartbeat noise folding")
    p_inspect.add_argument("--max-findings", type=int, default=30, help="Maximum findings to include")
    p_inspect.add_argument("--json", action="store_true", help="Output full inspection report as JSON")
    p_inspect.set_defaults(func=cmd_inspect)

    p_seed = sub.add_parser("seed-sample", help="Opt-in seed optional embedded/telecom sample project, KB docs, and sandbox")
    p_seed.add_argument("--data-dir", default=None, help="Persistent data directory (default: ./.local_data)")
    p_seed.add_argument("--tenant", default="default", help="Tenant ID (default: default)")
    p_seed.add_argument("--project-name", default="Telecom Lab Sample", help="Sample project display name")
    p_seed.add_argument("--json", action="store_true", help="Output structured JSON")
    p_seed.set_defaults(func=cmd_seed_sample)

    p_status = sub.add_parser("status", help="Inspect current instance initialization and resource counts")
    p_status.add_argument("--data-dir", default=None, help="Persistent data directory (default: ./.local_data)")
    p_status.add_argument("--tenant", default="default", help="Tenant ID (default: default)")
    p_status.add_argument("--json", action="store_true", help="Output structured JSON")
    p_status.set_defaults(func=cmd_status)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    ns = parser.parse_args(argv)
    return int(ns.func(ns))


if __name__ == "__main__":
    raise SystemExit(main())
