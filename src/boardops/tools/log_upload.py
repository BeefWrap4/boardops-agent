"""BYOD 离线日志上传与安全归档解包器（严防 Zip Slip、符号链接逃逸与压缩炸弹）。"""

from __future__ import annotations

import io
import re
import tarfile
import zipfile
from pathlib import Path

ALLOWED_LOG_TEXT_EXTS: frozenset[str] = frozenset({".log", ".txt", ".out", ".csv", ".json"})
ALLOWED_LOG_UPLOAD_EXTS: frozenset[str] = ALLOWED_LOG_TEXT_EXTS | {".zip", ".gz", ".tgz", ".tar"}

MAX_LOG_ARCHIVE_FILES = 200
MAX_SINGLE_EXTRACTED_BYTES = 4 * 1024 * 1024  # 单文件 4 MiB
MAX_TOTAL_EXTRACTED_BYTES = 32 * 1024 * 1024  # 总解压体积 32 MiB 防压缩炸弹


def _sanitize_member_filename(raw_name: str, used: set[str]) -> str:
    """严格剥离目录穿越段并规范化目标文件名，保留 run.log/alarm.log/blackbox.log/os.log 识别名。"""
    norm = raw_name.replace("\\", "/").strip()
    if not norm or norm.startswith("/") or "\x00" in norm:
        raise ValueError(f"压缩包内存在非法绝对路径或空文件名：{raw_name}")
    parts = [p for p in norm.split("/") if p and p != "."]
    if not parts or any(p == ".." for p in parts):
        raise ValueError(f"安全拦截：检测到路径穿越段（Zip Slip）：{raw_name}")
    base = re.sub(r"[^A-Za-z0-9._-]+", "_", parts[-1]).strip("._") or "log.txt"
    if not Path(base).suffix:
        base += ".log"
    if base.lower() in {"run.log", "alarm.log", "blackbox.log", "os.log"} and base.lower() not in used:
        return base.lower()
    candidate = base
    idx = 1
    while candidate.lower() in used:
        stem = Path(base).stem[:40]
        ext = Path(base).suffix
        candidate = f"{stem}_{idx}{ext}"
        idx += 1
    return candidate


def safe_extract_log_upload(
    filename: str,
    raw_bytes: bytes,
    dest_dir: Path,
) -> tuple[list[str], int]:
    """将单日志文件或 .zip/.tar.gz/.tgz 日志压缩包安全解包至隔离目录。

    Returns:
        (extracted_filenames, total_extracted_bytes)
    """
    if not raw_bytes:
        raise ValueError("上传日志文件为空。")
    dest_root = dest_dir.resolve()
    dest_root.mkdir(parents=True, exist_ok=True)
    clean_name = Path(filename or "upload.log").name
    lower_name = clean_name.lower()
    suffix = Path(lower_name).suffix

    if lower_name.endswith((".tar.gz", ".tgz")) or suffix == ".tar":
        return _extract_tar(raw_bytes, dest_root)
    if suffix == ".zip":
        return _extract_zip(raw_bytes, dest_root)
    if suffix in ALLOWED_LOG_TEXT_EXTS:
        if len(raw_bytes) > MAX_SINGLE_EXTRACTED_BYTES:
            raise ValueError("单日志文件超出 4 MiB 解析上限。")
        used: set[str] = set()
        target_name = _sanitize_member_filename(clean_name, used)
        # inspect_log_bundle 扫描 .log/.txt 文件；对 .out/.csv/.json 自动追加 .log 后缀以纳入确定性解析
        if Path(target_name).suffix.lower() not in (".log", ".txt"):
            target_name = f"{target_name}.log"
        target_path = (dest_root / target_name).resolve()
        if not target_path.is_relative_to(dest_root):
            raise ValueError("非法日志目标路径。")
        target_path.write_bytes(raw_bytes)
        return [target_name], len(raw_bytes)

    raise ValueError(
        f"不支持的日志格式 '{suffix or clean_name}'，请上传 .log / .txt / .out / .zip / .tar.gz 文件。"
    )


def _extract_zip(raw_bytes: bytes, dest_root: Path) -> tuple[list[str], int]:
    extracted: list[str] = []
    used: set[str] = set()
    total_bytes = 0
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw_bytes))
    except zipfile.BadZipFile as exc:
        raise ValueError("无法解析 ZIP 压缩包（文件损坏或格式不合法）。") from exc

    with zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            # 检测 UNIX 符号链接位 (0o120000)
            unix_mode = (info.external_attr >> 16) & 0o170000
            if unix_mode == 0o120000:
                raise ValueError(f"安全拦截：ZIP 归档包含禁止的符号链接条目：{info.filename}")
            if len(extracted) >= MAX_LOG_ARCHIVE_FILES:
                raise ValueError(f"ZIP 压缩包内文件数量超过上限（{MAX_LOG_ARCHIVE_FILES}）。")
            if info.file_size > MAX_SINGLE_EXTRACTED_BYTES:
                raise ValueError(f"归档内文件 '{info.filename}' 解压体积超出 4 MiB 上限。")

            # 先做路径穿越检查（即便扩展名非日志也不允许恶意路径静默放行）
            target_name = _sanitize_member_filename(info.filename, used)
            ext = Path(target_name).suffix.lower()
            if ext not in ALLOWED_LOG_TEXT_EXTS:
                continue
            if ext not in (".log", ".txt"):
                target_name = f"{target_name}.log"

            with zf.open(info, "r") as member_fh:
                data = member_fh.read(MAX_SINGLE_EXTRACTED_BYTES + 1)
            if len(data) > MAX_SINGLE_EXTRACTED_BYTES:
                raise ValueError(f"安全拦截：检测到疑似压缩炸弹文件 '{info.filename}'。")
            total_bytes += len(data)
            if total_bytes > MAX_TOTAL_EXTRACTED_BYTES:
                raise ValueError("安全拦截：日志压缩包解压总大小超出 32 MiB 上限（防压缩炸弹）。")

            target_path = (dest_root / target_name).resolve()
            if not target_path.is_relative_to(dest_root):
                raise ValueError(f"安全拦截：非法解压目标路径：{info.filename}")
            target_path.write_bytes(data)
            used.add(target_name.lower())
            extracted.append(target_name)

    if not extracted:
        raise ValueError("ZIP 压缩包内未发现可解析的 .log / .txt / .out 日志文件。")
    return extracted, total_bytes


def _extract_tar(raw_bytes: bytes, dest_root: Path) -> tuple[list[str], int]:
    extracted: list[str] = []
    used: set[str] = set()
    total_bytes = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(raw_bytes), mode="r:*") as tf:
            for member in tf.getmembers():
                if member.isdir():
                    continue
                if member.issym() or member.islnk() or not member.isfile():
                    raise ValueError(f"安全拦截：TAR 归档包含禁止的链接或设备节点：{member.name}")
                if len(extracted) >= MAX_LOG_ARCHIVE_FILES:
                    raise ValueError(f"TAR 压缩包内文件数量超过上限（{MAX_LOG_ARCHIVE_FILES}）。")
                if member.size > MAX_SINGLE_EXTRACTED_BYTES:
                    raise ValueError(f"归档内文件 '{member.name}' 解压体积超出 4 MiB 上限。")

                target_name = _sanitize_member_filename(member.name, used)
                ext = Path(target_name).suffix.lower()
                if ext not in ALLOWED_LOG_TEXT_EXTS:
                    continue
                if ext not in (".log", ".txt"):
                    target_name = f"{target_name}.log"

                member_fh = tf.extractfile(member)
                if member_fh is None:
                    continue
                data = member_fh.read(MAX_SINGLE_EXTRACTED_BYTES + 1)
                if len(data) > MAX_SINGLE_EXTRACTED_BYTES:
                    raise ValueError(f"安全拦截：检测到疑似压缩炸弹文件 '{member.name}'。")
                total_bytes += len(data)
                if total_bytes > MAX_TOTAL_EXTRACTED_BYTES:
                    raise ValueError("安全拦截：日志压缩包解压总大小超出 32 MiB 上限（防压缩炸弹）。")

                target_path = (dest_root / target_name).resolve()
                if not target_path.is_relative_to(dest_root):
                    raise ValueError(f"安全拦截：非法解压目标路径：{member.name}")
                target_path.write_bytes(data)
                used.add(target_name.lower())
                extracted.append(target_name)
    except tarfile.TarError as exc:
        raise ValueError("无法解析 TAR/TAR.GZ 压缩包（文件损坏或格式不合法）。") from exc

    if not extracted:
        raise ValueError("TAR 压缩包内未发现可解析的 .log / .txt / .out 日志文件。")
    return extracted, total_bytes
