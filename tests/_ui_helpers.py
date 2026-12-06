"""Shared test helpers for scanning modularized native ES Module frontend assets."""

from __future__ import annotations

from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def read_frontend_index_js(root: Path | None = None) -> str:
    """读取对话工作台 ES Module 入口 `ui/static/index.js` 及 `ui/static/app/*.js` 全部模块源码。"""
    base = (root or PROJECT_ROOT) / "ui" / "static"
    parts: list[str] = [(base / "index.js").read_text(encoding="utf-8")]
    app_dir = base / "app"
    if app_dir.is_dir():
        for mod in sorted(app_dir.glob("*.js")):
            parts.append(mod.read_text(encoding="utf-8"))
    return "\n".join(parts)
