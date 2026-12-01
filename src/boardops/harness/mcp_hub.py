"""动态多 Server MCP Hub：支持标准 JSON-RPC 2.0 `tools/list` 发现、SSRF 防护与加密凭据隔离透传。"""

from __future__ import annotations

import ipaddress
import json
import logging
import re
import socket
import time
import uuid
from typing import Any
from urllib.parse import urlparse

import httpx

from boardops.auth.crypto import decrypt_secret_json, encrypt_secret_json
from boardops.config import Settings, get_settings
from boardops.ops.telemetry import record_mcp_tool_call, trace_span

logger = logging.getLogger(__name__)

_SLUG_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_METADATA_IPS = frozenset({"169.254.169.254", "100.100.100.200", "fd00:ec2::254"})


def slugify_server_name(name: str) -> str:
    cleaned = _SLUG_RE.sub("_", name.strip().lower()).strip("_")
    return cleaned[:32] or "ext_mcp"


def validate_external_url(
    url: str,
    *,
    allow_private: bool = False,
    allowed_private_hosts: set[str] | frozenset[str] | None = None,
) -> tuple[bool, str]:
    """校验外部 URL / MCP Endpoint 防止 SSRF 攻击（始终拦截云元数据，按白名单精确放行受信任内网主机）。"""
    try:
        parsed = urlparse(url.strip())
    except Exception as exc:  # noqa: BLE001
        return False, f"非法 URL 格式：{exc}"

    if parsed.scheme not in ("http", "https"):
        return False, f"仅允许 http/https 协议，拒绝：{parsed.scheme}"
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False, "URL 缺少主机名"
    if host in ("metadata.google.internal", "metadata") or host in _METADATA_IPS:
        return False, "禁止访问云厂商元数据服务"

    explicitly_allowed = bool(allowed_private_hosts and host in {h.strip().lower() for h in allowed_private_hosts if h.strip()})
    if allow_private or explicitly_allowed:
        return True, "ok"

    if host in ("localhost", "127.0.0.1", "::1", "0.0.0.0"):
        return False, "公网/受限模式下禁止访问本机回环地址"

    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), proto=socket.IPPROTO_TCP)
    except OSError as exc:
        return False, f"域名解析失败：{exc}"

    for info in infos:
        ip_str = str(info[4][0])
        if ip_str in _METADATA_IPS:
            return False, f"禁止访问云元数据地址 {ip_str}"
        ip_obj = ipaddress.ip_address(ip_str)
        if ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_multicast or ip_obj.is_reserved:
            return False, f"SSRF 拦截：目标主机解析到受限内网地址 {ip_str}"
    return True, "ok"


class MCPHub:
    """统一多 MCP Server 连接器（Streamable HTTP）：动态发现工具 Schema、缓存与单点故障 Fail-Open。"""

    def __init__(
        self,
        store: Any | None = None,
        *,
        settings: Settings | None = None,
        schema_ttl_sec: float = 120.0,
        timeout_sec: float = 15.0,
    ) -> None:
        self.store = store
        self.settings = settings or get_settings()
        self.schema_ttl_sec = schema_ttl_sec
        self.timeout_sec = timeout_sec
        self._schema_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}

    def _parse_rpc_response(self, resp: httpx.Response) -> dict[str, Any]:
        ctype = (resp.headers.get("content-type") or "").lower()
        if "text/event-stream" in ctype:
            for line in resp.text.splitlines():
                if line.startswith("data:"):
                    raw = line[5:].strip()
                    if raw:
                        return dict(json.loads(raw))
            return {}
        return dict(resp.json())

    def probe_and_list_tools(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        cache_key: str | None = None,
        force_refresh: bool = False,
    ) -> list[dict[str, Any]]:
        """向标准 Streamable HTTP MCP Server 发起 `tools/list`，返回工具 Schema 列表。"""
        now = time.monotonic()
        if cache_key and not force_refresh and cache_key in self._schema_cache:
            ts, cached = self._schema_cache[cache_key]
            if now - ts < self.schema_ttl_sec:
                return list(cached)

        req_headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            **(headers or {}),
        }
        payload = {
            "jsonrpc": "2.0",
            "id": f"list_{uuid.uuid4().hex[:8]}",
            "method": "tools/list",
            "params": {},
        }
        with trace_span("mcp_hub.list_tools", {"mcp.url": url}), httpx.Client(timeout=self.timeout_sec) as client:
            resp = client.post(url, json=payload, headers=req_headers)
            resp.raise_for_status()
            body = self._parse_rpc_response(resp)
        if "error" in body:
            raise RuntimeError(f"MCP tools/list error: {body['error']}")
        tools = list((body.get("result") or {}).get("tools") or [])
        if cache_key:
            self._schema_cache[cache_key] = (now, tools)
        return tools

    def call_remote_tool(
        self,
        url: str,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        headers: dict[str, str] | None = None,
    ) -> Any:
        """调用指定远程 MCP Server 的目标工具，统一提取结构化或文本返回。"""
        req_headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            **(headers or {}),
        }
        payload = {
            "jsonrpc": "2.0",
            "id": f"call_{uuid.uuid4().hex[:10]}",
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments},
        }
        with trace_span("mcp_hub.call_tool", {"mcp.url": url, "mcp.tool": tool_name}):
            try:
                with httpx.Client(timeout=self.timeout_sec) as client:
                    resp = client.post(url, json=payload, headers=req_headers)
                    resp.raise_for_status()
                    body = self._parse_rpc_response(resp)
                if "error" in body:
                    record_mcp_tool_call(tool_name, "mcp_hub", "rpc_error")
                    raise RuntimeError(f"MCP RPC error ({tool_name}): {body['error']}")
                res_obj = body.get("result") or {}
                if res_obj.get("isError"):
                    record_mcp_tool_call(tool_name, "mcp_hub", "tool_error")
                    raise RuntimeError(f"MCP tool error ({tool_name}): {res_obj}")
                record_mcp_tool_call(tool_name, "mcp_hub", "ok")
                structured = res_obj.get("structuredContent")
                if structured is not None:
                    return structured["result"] if isinstance(structured, dict) and list(structured.keys()) == ["result"] else structured
                blocks = res_obj.get("content") or []
                texts = [str(b.get("text", "")) for b in blocks if isinstance(b, dict) and b.get("type") == "text"]
                joined = "\n".join(texts).strip()
                if not joined:
                    return {}
                try:
                    return json.loads(joined)
                except json.JSONDecodeError:
                    return {"text": joined}
            except Exception:
                record_mcp_tool_call(tool_name, "mcp_hub", "error")
                raise

    def connect_runtime_server(
        self,
        *,
        name: str,
        url: str,
        owner_scope: str,
        tenant_id: str,
        owner_user_id: str,
        default_risk_level: str = "read",
        auth_headers: dict[str, str] | None = None,
        allow_private: bool = False,
    ) -> dict[str, Any]:
        """校验 URL（防 SSRF）→ 在线探测 `tools/list` → AES-GCM 加密凭据并持久化外部 MCP Server。"""
        allow_hosts = {
            h.strip().lower()
            for h in (self.settings.mcp_allow_private_hosts or "").split(",")
            if h.strip()
        }
        ok, reason = validate_external_url(
            url,
            allow_private=allow_private,
            allowed_private_hosts=allow_hosts or None,
        )
        if not ok:
            raise ValueError(reason)
        discovered_tools = self.probe_and_list_tools(url, headers=auth_headers, force_refresh=True)
        slug = slugify_server_name(name)
        server_id = f"mcp_{slug}_{uuid.uuid4().hex[:6]}"
        enc = (
            encrypt_secret_json(auth_headers, self.settings.secret_encryption_key)
            if auth_headers
            else ""
        )
        rec = (
            self.store.upsert_runtime_mcp_server(
                server_id=server_id,
                name=name.strip(),
                url=url.strip(),
                transport="streamable-http",
                owner_scope=owner_scope,
                tenant_id=tenant_id,
                owner_user_id=owner_user_id,
                default_risk_level=default_risk_level,
                encrypted_headers=enc,
                enabled=True,
            )
            if self.store is not None
            else {
                "server_id": server_id,
                "name": name.strip(),
                "url": url.strip(),
                "owner_scope": owner_scope,
                "default_risk_level": default_risk_level,
                "has_auth_headers": bool(enc),
                "enabled": True,
            }
        )
        self._schema_cache[server_id] = (time.monotonic(), discovered_tools)
        return {
            **rec,
            "discovered_tools": [str(t.get("name", "")) for t in discovered_tools],
            "tool_count": len(discovered_tools),
        }

    def list_tools_for_runtime_server(self, server_id: str) -> list[dict[str, Any]]:
        """Fail-Open 获取指定已注册外部 MCP Server 的工具 Schema（单点故障返回空列表不拖垮主循环）。"""
        if self.store is None:
            return []
        rec = self.store.get_runtime_mcp_server(server_id)
        if not rec or not rec.get("enabled"):
            return []
        headers = self._decrypt_headers(rec.get("encrypted_headers") or "")
        try:
            return self.probe_and_list_tools(rec["url"], headers=headers, cache_key=server_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Runtime MCP server %s (%s) unavailable (Fail-Open): %s", server_id, rec["url"], exc)
            return []

    def invoke_runtime_server_tool(
        self,
        server_id: str,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        tenant_id: str,
        user_id: str,
    ) -> Any:
        """按租户与用户归属校验权限后，仅在服务端内存解密凭据并调用外部 MCP 工具。"""
        if self.store is None:
            raise RuntimeError("MCPHub has no store configured")
        rec = self.store.get_runtime_mcp_server(server_id)
        if not rec or not rec.get("enabled"):
            raise ValueError(f"Runtime MCP server '{server_id}' not found or disabled")
        if rec["tenant_id"] != tenant_id:
            raise PermissionError("Cross-tenant runtime MCP access denied")
        if rec["owner_scope"] == "user" and rec["owner_user_id"] != user_id:
            raise PermissionError("Personal runtime MCP credentials cannot be accessed by another user")
        headers = self._decrypt_headers(rec.get("encrypted_headers") or "")
        return self.call_remote_tool(rec["url"], tool_name, arguments, headers=headers)

    def _decrypt_headers(self, encrypted_blob: str) -> dict[str, str]:
        if not encrypted_blob:
            return {}
        try:
            raw = decrypt_secret_json(encrypted_blob, self.settings.secret_encryption_key)
            return {str(k): str(v) for k, v in raw.items()}
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to decrypt runtime MCP auth headers: %s", exc)
            return {}
