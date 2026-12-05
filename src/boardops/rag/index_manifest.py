"""企业级 SHA-256 增量索引清单管理模块。

用于追踪知识库每个源文件的内容指纹，实现：
1. 未变更文件直接跳过（避免重复调用 bge-m3 向量化浪费算力）；
2. 已修改文件先按 source_file 精准删除旧切片再增量写入；
3. 已移除文件自动从 Qdrant 与 BM25 清理孤儿切片，杜绝脏数据残留。
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from pydantic import BaseModel, Field


class IndexedFileRecord(BaseModel):
    """单个已入库文件的版本指纹记录。"""

    source_file: str
    sha256: str
    doc_type: str
    subsystem: str
    page_or_section_count: int
    chunk_count: int
    updated_at: str
    index_mode: str = "dense+hw_sparse"


class ManifestDiff(BaseModel):
    """增量扫描差异结果。"""

    added: list[Path] = Field(default_factory=list)
    modified: list[Path] = Field(default_factory=list)
    unchanged: list[Path] = Field(default_factory=list)
    deleted: list[str] = Field(default_factory=list)


def compute_file_sha256(path: Path) -> str:
    """流式计算文件的 SHA-256 十六进制摘要（内存占用恒定，适合大 PDF）。"""
    hasher = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(65536):
            hasher.update(chunk)
    return hasher.hexdigest()


class IndexManifestStore:
    """JSON 持久化的知识库增量同步清单。"""

    def __init__(self, manifest_path: Path) -> None:
        self.manifest_path = manifest_path
        self._records: dict[str, IndexedFileRecord] = {}
        self.load()

    def load(self) -> None:
        """从磁盘加载既有清单（首次运行文件不存在则视为空清单）。"""
        if not self.manifest_path.exists():
            self._records = {}
            return
        raw = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        self._records = {
            k: IndexedFileRecord.model_validate(v)
            for k, v in (raw.get("files") or {}).items()
        }

    def save(self) -> None:
        """原子写回清单文件（临时文件 + fsync + os.replace，防进程中断导致半截 JSON）。"""
        self.manifest_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": "2.0",
            "updated_at": datetime.now(UTC).isoformat(),
            "files": {k: v.model_dump() for k, v in sorted(self._records.items())},
        }
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(self.manifest_path.parent),
                prefix=f".{self.manifest_path.name}.",
                suffix=".tmp",
                delete=False,
            ) as fh:
                tmp_path = Path(fh.name)
                fh.write(json.dumps(payload, ensure_ascii=False, indent=2))
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, self.manifest_path)
            tmp_path = None
        finally:
            if tmp_path is not None and tmp_path.exists():
                tmp_path.unlink(missing_ok=True)

    def clear(self) -> None:
        """清空内存与磁盘清单（全量重建时调用）。"""
        self._records = {}
        if self.manifest_path.exists():
            self.manifest_path.unlink()

    def diff_files(self, current_files: list[Path], *, want_dense: bool = True) -> ManifestDiff:
        """对比磁盘当前文件集合与历史清单，计算新增/修改/未变/删除四类集合；曾降级为 hw_sparse_only 的文档在稠密在线后自动补建。"""
        diff = ManifestDiff()
        current_names: set[str] = set()
        for path in current_files:
            name = path.name
            current_names.add(name)
            digest = compute_file_sha256(path)
            prev = self._records.get(name)
            if prev is None:
                diff.added.append(path)
            elif prev.sha256 != digest or (want_dense and prev.index_mode == "hw_sparse_only"):
                diff.modified.append(path)
            else:
                diff.unchanged.append(path)

        for old_name in sorted(self._records.keys()):
            if old_name not in current_names:
                diff.deleted.append(old_name)
        return diff

    def upsert_record(
        self,
        path: Path,
        *,
        doc_type: str,
        subsystem: str,
        page_or_section_count: int,
        chunk_count: int,
        index_mode: str = "dense+hw_sparse",
    ) -> None:
        """更新或插入单个文件的最新指纹与索引模式记录。"""
        self._records[path.name] = IndexedFileRecord(
            source_file=path.name,
            sha256=compute_file_sha256(path),
            doc_type=doc_type,
            subsystem=subsystem,
            page_or_section_count=page_or_section_count,
            chunk_count=chunk_count,
            updated_at=datetime.now(UTC).isoformat(),
            index_mode=index_mode,
        )

    def remove_record(self, source_file: str) -> None:
        """移除已删除文件的清单条目。"""
        self._records.pop(source_file, None)

    def list_records(self) -> list[IndexedFileRecord]:
        return [self._records[k] for k in sorted(self._records.keys())]
