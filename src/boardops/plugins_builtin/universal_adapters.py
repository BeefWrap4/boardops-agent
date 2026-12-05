"""零硬件耦合的通用内置插件适配器：`core-web-research`（只读外部网页）与 `core-workspace-sandbox`（受控工作区与计算沙箱）。"""

from __future__ import annotations

import html
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

from boardops.auth.models import Principal
from boardops.config import Settings, get_settings
from boardops.harness.sandbox import (
    SandboxExecutor,
    create_sandbox_executor,
    resolve_jailed_path,
    resolve_jailed_workspace_root,
)
from boardops.harness.tool_hub import ToolDescriptor, ToolHub
from boardops.ops.net_guard import build_pinned_httpx_client, validate_and_resolve_url

_SCRIPT_STYLE_RE = re.compile(r"<(script|style|noscript)[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"[ \t\r\f\v]+")
_MULTI_NL_RE = re.compile(r"\n{3,}")
_MAX_WORKSPACE_FILE_BYTES = 1 * 1024 * 1024
_MAX_WORKSPACE_TOTAL_BYTES = 10 * 1024 * 1024
_MAX_WORKSPACE_FILE_COUNT = 100
_MAX_WORKSPACE_READ_BYTES = 16 * 1024


def _html_to_clean_text(raw_html: str) -> str:
    cleaned = _SCRIPT_STYLE_RE.sub(" ", raw_html)
    cleaned = _TAG_RE.sub("\n", cleaned)
    cleaned = html.unescape(cleaned)
    cleaned = _WS_RE.sub(" ", cleaned)
    cleaned = _MULTI_NL_RE.sub("\n\n", cleaned)
    return cleaned.strip()


def register_universal_plugins(
    tool_hub: ToolHub,
    *,
    settings: Settings | None = None,
    sandbox_executor: SandboxExecutor | None = None,
) -> None:
    """注册 2 个完全领域无关的通用插件，证明 Harness 微内核无需改动即可热插拔任意插件。"""
    cfg = settings or get_settings()
    sandbox = sandbox_executor or create_sandbox_executor(cfg)

    def _workspace_base() -> Path:
        if cfg.demo_mode:
            return Path(tempfile.gettempdir()) / "boardops_workspaces"
        return cfg.workspace_sandbox_dir

    # ==================== 1. core-web-research（只读 · trust_boundary="external"） ====================

    def _fetch_webpage(args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
        _ = ctx
        url = str(args.get("url") or "").strip()
        max_bytes = 512 * 1024
        max_hops = 3
        current_url = url
        try:
            # 禁用自动跟随重定向：单次解析完成 SSRF 校验并强制 DNS 钉扎直连（Fail-Closed，严禁无钉扎回退），并施加总墙钟截止时间防 Slowloris
            wall_deadline = time.monotonic() + 18.0
            for _hop in range(max_hops + 1):
                remaining = wall_deadline - time.monotonic()
                if remaining <= 0.2:
                    return {"ok": False, "url": current_url, "error": "网页抓取超过总耗时上限 (18s)"}
                ok, reason, pinned_ip = validate_and_resolve_url(current_url, allow_private=False)
                if not ok or not pinned_ip:
                    return {"ok": False, "url": current_url, "error": f"SSRF 拦截：{reason}"}
                with (
                    build_pinned_httpx_client(
                        current_url,
                        pinned_ip=pinned_ip,
                        timeout=min(12.0, remaining),
                        follow_redirects=False,
                    ) as client,
                    client.stream(
                        "GET",
                        current_url,
                        headers={"User-Agent": "BoardOps-Universal-Harness/4.3"},
                    ) as resp,
                ):
                    if resp.status_code in (301, 302, 303, 307, 308):
                        loc = (resp.headers.get("location") or "").strip()
                        if not loc:
                            return {"ok": False, "url": current_url, "error": "重定向响应缺少 Location 头"}
                        current_url = urljoin(current_url, loc)
                        continue
                    resp.raise_for_status()
                    buf = bytearray()
                    for chunk in resp.iter_bytes(chunk_size=16384):
                        if time.monotonic() > wall_deadline:
                            return {"ok": False, "url": current_url, "error": "网页读取超过总耗时上限 (18s)"}
                        buf.extend(chunk)
                        if len(buf) >= max_bytes:
                            break
                    raw_bytes = bytes(buf[:max_bytes])
                    text = _html_to_clean_text(raw_bytes.decode(resp.encoding or "utf-8", errors="replace"))
                    return {
                        "ok": True,
                        "url": str(resp.url),
                        "status_code": resp.status_code,
                        "chars": len(text),
                        "content": text[:6000],
                    }
            return {"ok": False, "url": current_url, "error": f"重定向次数超过上限 ({max_hops})"}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "url": current_url, "error": f"网页抓取失败：{exc}"}

    tool_hub.register(
        ToolDescriptor(
            full_name="core-web-research__fetch_webpage",
            plugin="core-web-research",
            short_name="fetch_webpage",
            description="安全抓取公开 http/https 网页纯文本（内置 SSRF 防护与外部不可信输出隔离边界）。",
            input_schema={
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "目标公开网页 URL（http:// 或 https://）"},
                },
                "required": ["url"],
            },
            risk_level="read",
            trust_boundary="external",
            source_kind="local_adapter",
        ),
        _fetch_webpage,
    )

    def _extract_structured_table(args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
        _ = ctx
        raw = str(args.get("text") or "")
        rows: list[dict[str, str]] = []
        for line in raw.splitlines():
            clean = line.strip()
            if ":" in clean and len(clean) < 200:
                k, v = clean.split(":", 1)
                if k.strip() and v.strip():
                    rows.append({"key": k.strip(), "value": v.strip()})
            elif "：" in clean and len(clean) < 200:
                k, v = clean.split("：", 1)
                if k.strip() and v.strip():
                    rows.append({"key": k.strip(), "value": v.strip()})
        return {"ok": True, "extracted_count": len(rows), "pairs": rows[:40]}

    tool_hub.register(
        ToolDescriptor(
            full_name="core-web-research__extract_structured_table",
            plugin="core-web-research",
            short_name="extract_structured_table",
            description="从非结构化文本或网页摘录中抽取键值对列表以便生成对照表。",
            input_schema={
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "待抽取的原始文本"},
                },
                "required": ["text"],
            },
            risk_level="read",
            trust_boundary="external",
            source_kind="local_adapter",
        ),
        _extract_structured_table,
    )

    # ==================== 2. core-workspace-sandbox（受控读写 · 写文件强制 HITL 审批） ====================

    def _get_root(ctx: dict[str, Any]) -> Path:
        principal: Principal = ctx["principal"]
        sid = str(ctx.get("session_id") or "default")
        return resolve_jailed_workspace_root(
            _workspace_base(),
            tenant_id=principal.tenant_id,
            user_id=principal.user_id,
            session_id=sid,
        )

    def _list_files(args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
        _ = args
        root = _get_root(ctx)
        files: list[dict[str, Any]] = []
        visited = 0
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            dirnames[:] = sorted(d for d in dirnames if not (Path(dirpath) / d).is_symlink())
            for fname in sorted(filenames):
                visited += 1
                if visited > 500 or len(files) >= 100:
                    break
                p = Path(dirpath) / fname
                if p.is_symlink() or not p.is_file():
                    continue
                files.append({"path": str(p.relative_to(root)).replace("\\", "/"), "size_bytes": p.stat().st_size})
            if visited > 500 or len(files) >= 100:
                break
        return {"ok": True, "workspace_files": files}

    tool_hub.register(
        ToolDescriptor(
            full_name="core-workspace-sandbox__list_workspace_files",
            plugin="core-workspace-sandbox",
            short_name="list_workspace_files",
            description="列出当前租户与用户隔离工作区中的全部文件（严格限定在本人会话沙箱目录内）。",
            input_schema={"type": "object", "properties": {}},
            risk_level="read",
            source_kind="local_adapter",
        ),
        _list_files,
    )

    def _read_file(args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
        root = _get_root(ctx)
        rel = str(args.get("path") or "")
        target = resolve_jailed_path(root, rel)
        if target.is_symlink() or not target.exists() or not target.is_file():
            return {"ok": False, "error": f"文件不存在：{rel}"}
        with target.open("rb") as fh:
            raw = fh.read(_MAX_WORKSPACE_READ_BYTES)
        content = raw.decode("utf-8", errors="replace")[:8000]
        return {"ok": True, "path": rel, "content": content}

    tool_hub.register(
        ToolDescriptor(
            full_name="core-workspace-sandbox__read_workspace_file",
            plugin="core-workspace-sandbox",
            short_name="read_workspace_file",
            description="读取当前隔离工作区内的指定文本文件内容。",
            input_schema={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "工作区相对路径，如 stats_report.md"},
                },
                "required": ["path"],
            },
            risk_level="read",
            source_kind="local_adapter",
        ),
        _read_file,
    )

    def _write_file(args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
        root = _get_root(ctx)
        rel = str(args.get("path") or "")
        content = str(args.get("content") or "")
        raw_bytes = content.encode("utf-8")
        if len(raw_bytes) > _MAX_WORKSPACE_FILE_BYTES:
            return {"ok": False, "error": f"单文件超出工作区安全上限（{_MAX_WORKSPACE_FILE_BYTES // 1024} KiB）"}
        target = resolve_jailed_path(root, rel)
        existing_files = [p for p in root.rglob("*") if not p.is_symlink() and p.is_file()]
        if not target.exists() and len(existing_files) >= _MAX_WORKSPACE_FILE_COUNT:
            return {"ok": False, "error": f"工作区文件数已达上限（{_MAX_WORKSPACE_FILE_COUNT}）"}
        cur_total = sum(p.stat().st_size for p in existing_files if p != target)
        if cur_total + len(raw_bytes) > _MAX_WORKSPACE_TOTAL_BYTES:
            return {"ok": False, "error": f"工作区总容量超出上限（{_MAX_WORKSPACE_TOTAL_BYTES // (1024 * 1024)} MiB）"}
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw_bytes)
        return {
            "ok": True,
            "path": str(target.relative_to(root)).replace("\\", "/"),
            "bytes_written": len(raw_bytes),
            "approved_by": ctx.get("approved_by", ""),
        }

    tool_hub.register(
        ToolDescriptor(
            full_name="core-workspace-sandbox__write_workspace_file",
            plugin="core-workspace-sandbox",
            short_name="write_workspace_file",
            description="向当前用户隔离工作区写入或覆写文件（属于受控写操作，自动触发对话内人工审批卡）。",
            input_schema={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "相对文件路径，如 stats_report.md"},
                    "content": {"type": "string", "description": "要写入的文件内容"},
                },
                "required": ["path", "content"],
            },
            risk_level="write",
            source_kind="local_adapter",
        ),
        _write_file,
    )

    def _run_python_calc(args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
        is_docker_ready = sandbox.backend_name == "docker_ephemeral_container" and (
            not hasattr(sandbox, "is_available") or bool(sandbox.is_available())
        )
        if cfg.demo_mode and not cfg.allow_dev_defaults and not is_docker_ready:
            return {
                "ok": False,
                "backend": sandbox.backend_name,
                "stdout": "",
                "error": "公开演示模式（无容器隔离）已禁用代码执行沙箱以保障宿主机与云端凭据安全。",
            }
        if ctx.get("tainted_by_external") and not is_docker_ready:
            return {
                "ok": False,
                "backend": sandbox.backend_name,
                "stdout": "",
                "error": "本轮已接触外部不可信内容且未启用 Docker 真容器隔离，已阻断在宿主机 AST 沙箱执行代码。",
            }
        code = str(args.get("code") or "")
        ws_root = _get_root(ctx) if "principal" in ctx else None
        allow_fb = not bool(ctx.get("tainted_by_external"))
        try:
            return sandbox.run_python(code, timeout_sec=5.0, workspace_dir=ws_root, allow_fallback=allow_fb)
        except TypeError:
            return sandbox.run_python(code, timeout_sec=5.0, workspace_dir=ws_root)

    tool_hub.register(
        ToolDescriptor(
            full_name="core-workspace-sandbox__run_python_calc",
            plugin="core-workspace-sandbox",
            short_name="run_python_calc",
            description="在 AST 白名单 + 5秒硬超时的受限 Python 沙箱中执行确定性数学/统计/JSON 数据计算（将结果赋给 `result` 变量或 `print` 输出）。",
            input_schema={
                "type": "object",
                "properties": {
                    "code": {"type": "string", "description": "待执行的纯 Python 计算脚本"},
                },
                "required": ["code"],
            },
            risk_level="read",
            source_kind="local_adapter",
        ),
        _run_python_calc,
    )
