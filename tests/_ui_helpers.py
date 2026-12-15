"""Shared test helpers for scanning the unified React + TypeScript product SPA sources and strict-CSP bundle."""

from __future__ import annotations

from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def read_unified_spa_html(root: Path | None = None) -> str:
    """读取构建后的唯一严格 CSP SPA 入口 HTML (`ui/static/studio/index.html`)。"""
    base = root or PROJECT_ROOT
    return (base / "ui" / "static" / "studio" / "index.html").read_text(encoding="utf-8")


def read_unified_spa_sources(root: Path | None = None) -> str:
    """读取 `web/src/` 下全部非测试 TypeScript / TSX 源码。"""
    src_dir = (root or PROJECT_ROOT) / "web" / "src"
    parts: list[str] = []
    for ext in ("*.ts", "*.tsx"):
        for fpath in sorted(src_dir.rglob(ext)):
            if "__tests__" in fpath.parts:
                continue
            parts.append(fpath.read_text(encoding="utf-8"))
    return "\n".join(parts)


def read_frontend_index_js(root: Path | None = None) -> str:
    """兼容别名：统一返回 `web/src/` 前端 TypeScript 源码全文。"""
    return read_unified_spa_sources(root)
