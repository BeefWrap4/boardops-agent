"""零硬件耦合的通用内置插件适配器：`core-web-research`（只读外部网页）与 `core-workspace-sandbox`（受控工作区与计算沙箱）。"""

from __future__ import annotations

import html
import re
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import httpx

from boardops.auth.models import Principal
from boardops.config import Settings, get_settings
from boardops.harness.mcp_hub import validate_external_url
from boardops.harness.sandbox import (
    SandboxExecutor,
    create_sandbox_executor,
    resolve_jailed_path,
    resolve_jailed_workspace_root,
)
from boardops.harness.tool_hub import ToolDescriptor, ToolHub

_SCRIPT_STYLE_RE = re.compile(r"<(script|style|noscript)[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"[ \t\r\f\v]+")
_MULTI_NL_RE = re.compile(r"\n{3,}")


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
            return Path("/tmp/boardops_workspaces")
        return cfg.workspace_sandbox_dir

    # ==================== 1. core-web-research（只读 · trust_boundary="external"） ====================

    def _fetch_webpage(args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
        _ = ctx
        url = str(args.get("url") or "").strip()
        max_bytes = 512 * 1024
        max_hops = 3
        current_url = url
        try:
            # 禁用自动跟随重定向：逐跳前置校验 Location 防止 302 Blind SSRF，并流式截断防大包 OOM
            with httpx.Client(timeout=12.0, follow_redirects=False) as client:
                for _hop in range(max_hops + 1):
                    ok, reason = validate_external_url(current_url, allow_private=False)
                    if not ok:
                        return {"ok": False, "url": current_url, "error": f"SSRF 拦截：{reason}"}
                    with client.stream(
                        "GET",
                        current_url,
                        headers={"User-Agent": "BoardOps-Universal-Harness/4.2"},
                    ) as resp:
                        if resp.status_code in (301, 302, 303, 307, 308):
                            loc = (resp.headers.get("location") or "").strip()
                            if not loc:
                                return {"ok": False, "url": current_url, "error": "重定向响应缺少 Location 头"}
                            current_url = urljoin(current_url, loc)
                            continue
                        resp.raise_for_status()
                        buf = bytearray()
                        for chunk in resp.iter_bytes(chunk_size=16384):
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
        files = [
            {"path": str(p.relative_to(root)).replace("\\", "/"), "size_bytes": p.stat().st_size}
            for p in sorted(root.rglob("*"))
            if p.is_file()
        ]
        return {"ok": True, "workspace_files": files[:100]}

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
        if not target.exists() or not target.is_file():
            return {"ok": False, "error": f"文件不存在：{rel}"}
        content = target.read_text(encoding="utf-8", errors="replace")[:8000]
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
        target = resolve_jailed_path(root, rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return {
            "ok": True,
            "path": str(target.relative_to(root)).replace("\\", "/"),
            "bytes_written": len(content.encode("utf-8")),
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
        if cfg.demo_mode and not cfg.allow_dev_defaults and sandbox.backend_name != "docker_ephemeral_container":
            return {
                "ok": False,
                "backend": sandbox.backend_name,
                "stdout": "",
                "error": "公开演示模式（无容器隔离）已禁用代码执行沙箱以保障宿主机与云端凭据安全。",
            }
        code = str(args.get("code") or "")
        ws_root = _get_root(ctx) if "principal" in ctx else None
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
