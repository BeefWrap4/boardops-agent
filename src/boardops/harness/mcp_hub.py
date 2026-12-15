"""动态多 Server MCP Hub：支持标准 JSON-RPC 2.0 `tools/list` 发现、SSRF 防护与加密凭据隔离透传。"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import uuid
from typing import Any

import httpx

from boardops.auth.crypto import decrypt_secret_json, encrypt_secret_json
from boardops.config import Settings, get_settings
from boardops.ops.net_guard import (
    build_pinned_httpx_client,
    sanitize_url_for_log,
    validate_and_resolve_url,
)
from boardops.ops.telemetry import record_mcp_tool_call, trace_span

logger = logging.getLogger(__name__)

_SLUG_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_FORBIDDEN_OVERRIDE_HEADERS = frozenset(
    {"host", "content-length", "transfer-encoding", "connection", "content-type"}
)
_MAX_MCP_RESPONSE_BYTES = 4 * 1024 * 1024
_MAX_SCHEMA_CACHE_ENTRIES = 256
_NEGATIVE_CACHE_TTL_SEC = 30.0


class _NegativeCacheHitError(RuntimeError):
    """外部 MCP 命中负缓存冷却期，上层严禁因此刷新负缓存时间戳。"""


def _sanitize_custom_headers(headers: dict[str, str] | None) -> dict[str, str]:
    if not headers:
        return {}
    return {
        str(k): str(v)
        for k, v in headers.items()
        if str(k).strip().lower() not in _FORBIDDEN_OVERRIDE_HEADERS
    }


def slugify_server_name(name: str) -> str:
    cleaned = _SLUG_RE.sub("_", name.strip().lower()).strip("_")
    return cleaned[:32] or "ext_mcp"


def validate_external_url(
    url: str,
    *,
    allow_private: bool = False,
    allowed_private_hosts: set[str] | frozenset[str] | None = None,
) -> tuple[bool, str]:
    """校验外部 URL / MCP Endpoint 防止 SSRF、NAT64 与云元数据探测。"""
    ok, reason, _pinned_ip = validate_and_resolve_url(
        url,
        allow_private=allow_private,
        allowed_private_hosts=allowed_private_hosts,
    )
    return ok, reason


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
        self._cache_lock = threading.Lock()
        self._schema_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        self._negative_cache: dict[str, float] = {}

    def _parse_rpc_response(
        self,
        resp: httpx.Response,
        *,
        expected_id: str | None = None,
        deadline_mono: float | None = None,
    ) -> dict[str, Any]:
        ctype = (resp.headers.get("content-type") or "").lower()
        deadline = (
            deadline_mono
            if deadline_mono is not None
            else (time.monotonic() + max(5.0, float(self.timeout_sec)))
        )
        if "text/event-stream" in ctype:
            last_obj: dict[str, Any] = {}
            data_lines: list[str] = []
            buf = ""
            total_bytes = 0
            encoding = resp.encoding or "utf-8"
            for chunk in resp.iter_bytes(chunk_size=16384):
                if time.monotonic() > deadline:
                    raise TimeoutError("MCP SSE response exceeded total wall-clock deadline")
                total_bytes += len(chunk)
                if total_bytes > _MAX_MCP_RESPONSE_BYTES:
                    raise ValueError(
                        f"MCP response exceeds {_MAX_MCP_RESPONSE_BYTES} bytes safety cap"
                    )
                buf += chunk.decode(encoding, errors="replace")
                while "\n" in buf:
                    raw_line, buf = buf.split("\n", 1)
                    line = raw_line.rstrip("\r")
                    if line.startswith("data:"):
                        data_lines.append(line[5:].lstrip())
                    elif not line and data_lines:
                        payload_str = "\n".join(data_lines).strip()
                        data_lines.clear()
                        if not payload_str or payload_str == "[DONE]":
                            continue
                        try:
                            obj = json.loads(payload_str)
                        except json.JSONDecodeError:
                            continue
                        if isinstance(obj, dict):
                            last_obj = obj
                            obj_id = str(obj.get("id") or "")
                            if expected_id and obj_id == expected_id:
                                return obj
                            if ("result" in obj or "error" in obj) and (
                                not expected_id or not obj_id or obj_id == expected_id
                            ):
                                return obj
            if buf.strip().startswith("data:"):
                data_lines.append(buf.strip()[5:].lstrip())
            if data_lines:
                payload_str = "\n".join(data_lines).strip()
                if payload_str and payload_str != "[DONE]":
                    try:
                        obj = json.loads(payload_str)
                        if isinstance(obj, dict):
                            return obj
                    except json.JSONDecodeError:
                        pass
            return last_obj

        raw_bytes = bytearray()
        for chunk in resp.iter_bytes(chunk_size=16384):
            if time.monotonic() > deadline:
                raise TimeoutError("MCP response exceeded total wall-clock deadline")
            raw_bytes.extend(chunk)
            if len(raw_bytes) > _MAX_MCP_RESPONSE_BYTES:
                raise ValueError(f"MCP response exceeds {_MAX_MCP_RESPONSE_BYTES} bytes safety cap")
        text = raw_bytes.decode(resp.encoding or "utf-8", errors="replace")
        parsed = json.loads(text)
        if not isinstance(parsed, dict):
            raise TypeError("MCP JSON response must be a JSON object")
        return parsed

    def _allowed_private_hosts(self) -> set[str]:
        return {
            h.strip().lower()
            for h in (self.settings.mcp_allow_private_hosts or "").split(",")
            if h.strip()
        }

    def _revalidate_url(self, url: str, *, allow_private: bool = False) -> str | None:
        """每次出网请求前强制复验 URL 并返回已校验的 pinned_ip，彻底阻断 DNS Rebinding。"""
        ok, reason, pinned_ip = validate_and_resolve_url(
            url,
            allow_private=allow_private,
            allowed_private_hosts=self._allowed_private_hosts() or None,
        )
        if not ok:
            raise ValueError(reason)
        return pinned_ip

    def _set_schema_cache(self, cache_key: str, ts: float, tools: list[dict[str, Any]]) -> None:
        with self._cache_lock:
            if (
                len(self._schema_cache) >= _MAX_SCHEMA_CACHE_ENTRIES
                and cache_key not in self._schema_cache
            ):
                oldest = min(self._schema_cache.items(), key=lambda kv: kv[1][0])[0]
                self._schema_cache.pop(oldest, None)
            self._schema_cache[cache_key] = (ts, tools)
            self._negative_cache.pop(cache_key, None)

    def probe_and_list_tools(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        cache_key: str | None = None,
        force_refresh: bool = False,
        allow_private: bool = False,
    ) -> list[dict[str, Any]]:
        """向标准 Streamable HTTP MCP Server 发起 `tools/list`，DNS 钉扎直连并禁自动重定向。"""
        now = time.monotonic()
        if cache_key and not force_refresh:
            with self._cache_lock:
                hit = self._schema_cache.get(cache_key)
                neg_ts = self._negative_cache.get(cache_key)
            if hit is not None and now - hit[0] < self.schema_ttl_sec:
                return list(hit[1])
            if neg_ts is not None and now - neg_ts < _NEGATIVE_CACHE_TTL_SEC:
                raise _NegativeCacheHitError(
                    "MCP server recently failed probe (negative cache cooldown)"
                )

        pinned_ip = self._revalidate_url(url, allow_private=allow_private)
        req_headers = {
            **_sanitize_custom_headers(headers),
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        rpc_id = f"list_{uuid.uuid4().hex[:8]}"
        payload = {
            "jsonrpc": "2.0",
            "id": rpc_id,
            "method": "tools/list",
            "params": {},
        }
        safe_url = sanitize_url_for_log(url)
        deadline_mono = time.monotonic() + max(5.0, float(self.timeout_sec))
        with (
            trace_span("mcp_hub.list_tools", {"mcp.url": safe_url}),
            build_pinned_httpx_client(
                url, pinned_ip=pinned_ip, timeout=self.timeout_sec, follow_redirects=False
            ) as client,
            client.stream("POST", url, json=payload, headers=req_headers) as resp,
        ):
            resp.raise_for_status()
            body = self._parse_rpc_response(resp, expected_id=rpc_id, deadline_mono=deadline_mono)
        if "error" in body:
            raise RuntimeError(f"MCP tools/list error: {body['error']}")
        tools = list((body.get("result") or {}).get("tools") or [])
        if cache_key:
            self._set_schema_cache(cache_key, now, tools)
        return tools

    def call_remote_tool(
        self,
        url: str,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        headers: dict[str, str] | None = None,
        allow_private: bool = False,
    ) -> Any:
        """调用指定远程 MCP Server 的目标工具，统一复验 SSRF、DNS 钉扎直连、禁自动重定向并提取结构化返回。"""
        pinned_ip = self._revalidate_url(url, allow_private=allow_private)
        req_headers = {
            **_sanitize_custom_headers(headers),
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        rpc_id = f"call_{uuid.uuid4().hex[:10]}"
        payload = {
            "jsonrpc": "2.0",
            "id": rpc_id,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments},
        }
        safe_url = sanitize_url_for_log(url)
        metric_recorded = False
        with trace_span("mcp_hub.call_tool", {"mcp.url": safe_url, "mcp.tool": tool_name}):
            try:
                deadline_mono = time.monotonic() + max(5.0, float(self.timeout_sec))
                with (
                    build_pinned_httpx_client(
                        url, pinned_ip=pinned_ip, timeout=self.timeout_sec, follow_redirects=False
                    ) as client,
                    client.stream("POST", url, json=payload, headers=req_headers) as resp,
                ):
                    resp.raise_for_status()
                    body = self._parse_rpc_response(
                        resp, expected_id=rpc_id, deadline_mono=deadline_mono
                    )
                if "error" in body:
                    record_mcp_tool_call(tool_name, "mcp_hub", "rpc_error")
                    metric_recorded = True
                    raise RuntimeError(f"MCP RPC error ({tool_name}): {body['error']}")
                res_obj = body.get("result") or {}
                if res_obj.get("isError"):
                    record_mcp_tool_call(tool_name, "mcp_hub", "tool_error")
                    metric_recorded = True
                    raise RuntimeError(f"MCP tool error ({tool_name}): {res_obj}")
                record_mcp_tool_call(tool_name, "mcp_hub", "ok")
                metric_recorded = True
                structured = res_obj.get("structuredContent")
                if structured is not None:
                    return (
                        structured["result"]
                        if isinstance(structured, dict) and list(structured.keys()) == ["result"]
                        else structured
                    )
                blocks = res_obj.get("content") or []
                texts = [
                    str(b.get("text", ""))
                    for b in blocks
                    if isinstance(b, dict) and b.get("type") == "text"
                ]
                joined = "\n".join(texts).strip()
                if not joined:
                    return {}
                try:
                    return json.loads(joined)
                except json.JSONDecodeError:
                    return {"text": joined}
            except Exception:
                if not metric_recorded:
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
        self._revalidate_url(url, allow_private=allow_private)
        discovered_tools = self.probe_and_list_tools(
            url,
            headers=auth_headers,
            force_refresh=True,
            allow_private=allow_private,
        )
        slug = slugify_server_name(name)
        server_id = f"mcp_{slug}_{uuid.uuid4().hex[:6]}"
        aad = f"{tenant_id}:{server_id}"
        enc = (
            encrypt_secret_json(auth_headers, self.settings.secret_encryption_key, aad=aad)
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
        self._set_schema_cache(server_id, time.monotonic(), discovered_tools)
        return {
            **rec,
            "discovered_tools": [str(t.get("name", "")) for t in discovered_tools],
            "tool_count": len(discovered_tools),
        }

    def list_tools_for_runtime_server(
        self,
        server_id: str,
        *,
        tenant_id: str | None = None,
        user_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Fail-Open 获取指定已注册外部 MCP Server 的工具 Schema（带 30s 死节点负缓存，防止每轮卡死 15s）。"""
        if self.store is None:
            return []
        try:
            rec = self.store.get_runtime_mcp_server(server_id, tenant_id=tenant_id, user_id=user_id)
        except TypeError:
            rec = self.store.get_runtime_mcp_server(server_id)
        if not rec or not rec.get("enabled"):
            return []
        if tenant_id is not None and rec.get("tenant_id") and rec["tenant_id"] != tenant_id:
            return []
        if (
            user_id is not None
            and rec.get("owner_scope") == "user"
            and rec.get("owner_user_id") != user_id
        ):
            return []
        aad = f"{rec.get('tenant_id', 'default')}:{server_id}"
        try:
            headers = self._decrypt_headers(rec.get("encrypted_headers") or "", aad=aad)
            return self.probe_and_list_tools(rec["url"], headers=headers, cache_key=server_id)
        except _NegativeCacheHitError:
            return []
        except Exception as exc:  # noqa: BLE001
            with self._cache_lock:
                if len(self._negative_cache) >= _MAX_SCHEMA_CACHE_ENTRIES:
                    self._negative_cache.pop(next(iter(self._negative_cache)))
                self._negative_cache[server_id] = time.monotonic()
            logger.warning(
                "Runtime MCP server %s (%s) unavailable (Fail-Open): %s",
                server_id,
                sanitize_url_for_log(str(rec.get("url") or "")),
                exc,
            )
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
        """按租户与用户归属校验权限后，仅在服务端内存解密凭据并复验 SSRF 后调用外部 MCP 工具。"""
        if self.store is None:
            raise RuntimeError("MCPHub has no store configured")
        try:
            rec = self.store.get_runtime_mcp_server(server_id, tenant_id=tenant_id, user_id=user_id)
        except TypeError:
            rec = self.store.get_runtime_mcp_server(server_id)
        if not rec or not rec.get("enabled"):
            raise PermissionError(
                f"Runtime MCP server '{server_id}' not found, disabled, or forbidden"
            )
        if rec["tenant_id"] != tenant_id:
            raise PermissionError("Cross-tenant runtime MCP access denied")
        if rec["owner_scope"] == "user" and rec["owner_user_id"] != user_id:
            raise PermissionError(
                "Personal runtime MCP credentials cannot be accessed by another user"
            )
        aad = f"{tenant_id}:{server_id}"
        headers = self._decrypt_headers(rec.get("encrypted_headers") or "", aad=aad)
        return self.call_remote_tool(rec["url"], tool_name, arguments, headers=headers)

    def _decrypt_headers(
        self, encrypted_blob: str, *, aad: str = "boardops-mcp-secret-v4"
    ) -> dict[str, str]:
        if not encrypted_blob:
            return {}
        try:
            raw = decrypt_secret_json(encrypted_blob, self.settings.secret_encryption_key, aad=aad)
            return {str(k): str(v) for k, v in raw.items()}
        except Exception as exc:
            logger.error("Failed to decrypt runtime MCP auth headers (Fail-Closed): %s", exc)
            raise RuntimeError(
                "外部 MCP 认证凭据解密失败（密钥不匹配或密文损坏），已 Fail-Closed 拦截"
            ) from exc
