"""工具超长输出落盘存储（Spill Store）：防爆窗且保留头尾关键故障证据，支持按需切片回查。

参考 DeepSeek Harness `dsh-spill` / `dsh-spill-local` 能力 seam 设计：
- 超预算输出原样持久化至当前会话隔离工作区 `spill/` 子目录（排他创建、防符号链接劫持、单文件体积封顶）；
- 返回不透明定位符 `locator` 与检索指引 `retrieval_hint`，向模型呈现「头部 + 省略统计 + 尾部（保住堆栈/最新告警）」预览；
- 落盘失败按 best-effort 降级为安全头尾截断，绝不把成功的工具调用转成失败。
"""

from __future__ import annotations

import logging
import os
import re
import secrets
from pathlib import Path

from pydantic import BaseModel

from boardops.harness.sandbox import resolve_jailed_path

logger = logging.getLogger(__name__)

_SAFE_TOKEN_RE = re.compile(r"[^A-Za-z0-9._-]+")
_MAX_SPILL_BYTES = 2 * 1024 * 1024  # 单条落盘产物硬上限 2 MiB，防磁盘 DoS


class SpillRef(BaseModel):
    """一次落盘产物的面向模型与前端定位凭证。"""

    locator: str
    bytes_len: int
    total_lines: int
    retrieval_hint: str


class SpillStore:
    """按会话隔离工作区持久化超长工具输出的落盘存储。"""

    def __init__(self, *, max_spill_bytes: int = _MAX_SPILL_BYTES) -> None:
        self.max_spill_bytes = max(4096, int(max_spill_bytes))

    @staticmethod
    def _safe_segment(raw: str, fallback: str, max_len: int = 36) -> str:
        cleaned = _SAFE_TOKEN_RE.sub("_", str(raw or "").strip()).strip("._-")
        return cleaned[:max_len] or fallback

    def save_text(
        self,
        workspace_root: Path,
        *,
        tool_name: str,
        call_id: str,
        content: str,
    ) -> SpillRef:
        """将完整文本原样排他落盘至 `<workspace_root>/spill/<safe_name>.txt`。"""
        raw_bytes = content.encode("utf-8", errors="replace")
        if len(raw_bytes) > self.max_spill_bytes:
            raw_bytes = raw_bytes[: self.max_spill_bytes]
        total_lines = content.count("\n") + (1 if content else 0)

        spill_dir = workspace_root / "spill"
        spill_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(spill_dir, 0o700)
        except OSError:
            pass

        safe_tool = self._safe_segment(tool_name, "tool", max_len=28)
        safe_call = self._safe_segment(call_id, "call", max_len=16)
        nonce = secrets.token_hex(4)
        rel_path = f"spill/{safe_tool}_{safe_call}_{nonce}.txt"
        target = resolve_jailed_path(workspace_root, rel_path)
        if target.is_symlink() or target.parent.is_symlink():
            raise ValueError(f"Refusing to spill through symlink: {rel_path}")

        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(str(target), flags, 0o600)
        try:
            os.write(fd, raw_bytes)
        finally:
            os.close(fd)

        hint = (
            f"完整原始输出已落盘至会话工作区 `{rel_path}`"
            f"（共 {total_lines} 行 / {len(raw_bytes)} 字节）。"
            f'如需回查省略部分，请调用 `read_workspace_file(path="{rel_path}", start_line=..., end_line=..., grep_pattern=...)`。'
        )
        return SpillRef(
            locator=rel_path,
            bytes_len=len(raw_bytes),
            total_lines=total_lines,
            retrieval_hint=hint,
        )


def format_spilled_preview(
    content: str,
    *,
    max_inline_chars: int,
    spill_ref: SpillRef | None,
) -> str:
    """将超长输出折叠为「头部 + 省略统计 + 尾部」预览，确保日志末尾的异常堆栈与复位现场永不丢失。"""
    budget = max(600, int(max_inline_chars))
    if len(content) <= budget:
        return content

    # 预留约 260 字符给分隔说明与 SpillLocator 指引，剩余按 48% 头部 + 52% 尾部（尾部更偏重最新故障现场）
    overhead = 280
    keep_total = max(240, budget - overhead)
    head_len = int(keep_total * 0.48)
    tail_len = max(120, keep_total - head_len)
    omitted_chars = max(0, len(content) - head_len - tail_len)
    head = content[:head_len].rstrip()
    tail = content[-tail_len:].lstrip()

    if spill_ref is not None:
        banner = (
            f"\n\n... [已省略中间 {omitted_chars} 字符 | 保留头尾关键上下文 | "
            f"SpillLocator={spill_ref.locator}] ...\n\n"
        )
        footer = f"\n\n[Spill 存储指引] {spill_ref.retrieval_hint}"
    else:
        banner = f"\n\n... [已省略中间 {omitted_chars} 字符 | PostToolUse 头尾保留预算保护] ...\n\n"
        footer = ""
    return f"{head}{banner}{tail}{footer}"


def best_effort_spill_text(
    workspace_root: Path | None,
    *,
    tool_name: str,
    call_id: str,
    content: str,
    max_inline_chars: int,
    store: SpillStore | None = None,
) -> tuple[str, SpillRef | None]:
    """当且仅当内容超阈值时尝试落盘并返回头尾预览；任何存储异常均静默降级不破坏工具结果。"""
    if len(content) <= max_inline_chars:
        return content, None
    spill_ref: SpillRef | None = None
    if workspace_root is not None:
        try:
            spill_ref = (store or SpillStore()).save_text(
                workspace_root,
                tool_name=tool_name,
                call_id=call_id,
                content=content,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("SpillStore best-effort save failed for %s: %s", tool_name, exc)
            spill_ref = None
    return format_spilled_preview(
        content, max_inline_chars=max_inline_chars, spill_ref=spill_ref
    ), spill_ref
