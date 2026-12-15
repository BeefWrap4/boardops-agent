"""MCP 2.x Streamable HTTP 远程工具客户端（支持无缝回退本地直调 + OTel Trace 透传）。"""

from __future__ import annotations

import json
import threading
import uuid
from typing import Any

import httpx

from boardops.config import get_settings
from boardops.ops.net_guard import build_pinned_httpx_client, validate_and_resolve_url
from boardops.ops.security import mint_acl_token
from boardops.ops.telemetry import record_mcp_tool_call, trace_span
from boardops.tools import mcp_server as local_mcp

_LOCAL_TOOL_REGISTRY: dict[str, Any] = {
    "inspect_device_logs": local_mcp.inspect_device_logs,
    "triage_issue_ticket": local_mcp.triage_issue_ticket,
    "oam_query_station_topology": local_mcp.oam_query_station_topology,
    "oam_inspect_module_banks": local_mcp.oam_inspect_module_banks,
    "oam_verify_firmware_package": local_mcp.oam_verify_firmware_package,
    "oam_upgrade_standby_and_switch": local_mcp.oam_upgrade_standby_and_switch,
    "query_board_alarms": local_mcp.query_board_alarms,
    "parse_register_bits": local_mcp.parse_register_bits,
    "lookup_fault_tree": local_mcp.lookup_fault_tree,
    "search_hardware_datasheet": local_mcp.search_hardware_datasheet,
    "sim_unlock_spi_lock": local_mcp.sim_unlock_spi_lock,
    "sim_reset_power_rail": local_mcp.sim_reset_power_rail,
    "sim_retimer_cdr_retrain": local_mcp.sim_retimer_cdr_retrain,
}


class MCPHardwareToolClient:
    """统一硬件工具调用客户端：配置 MCP_TOOLS_URL 时走独立容器 Streamable HTTP，否则走本地进程内调用。"""

    def __init__(
        self,
        base_url: str = "",
        *,
        timeout_sec: float = 20.0,
    ) -> None:
        self.base_url = base_url.strip().rstrip("/")
        self.timeout_sec = timeout_sec
        self._http_lock = threading.Lock()
        self._http: httpx.Client | None = None
        if self.base_url:
            self._http = self._build_pinned_client()

    def _build_pinned_client(self) -> httpx.Client:
        ok, reason, pinned_ip = validate_and_resolve_url(self.base_url, allow_private=True)
        if not ok:
            raise ValueError(f"Invalid MCP_TOOLS_URL blocked by SSRF policy: {reason}")
        return build_pinned_httpx_client(
            self.base_url,
            pinned_ip=pinned_ip,
            timeout=self.timeout_sec,
            follow_redirects=False,
        )

    def _refresh_pinned_client(self, stale_client: httpx.Client | None = None) -> httpx.Client:
        # 线程安全合并刷新：避免并发线程同时重建且绝不同步关闭其他线程仍在使用的旧 httpx.Client
        with self._http_lock:
            if (
                stale_client is not None
                and self._http is not None
                and self._http is not stale_client
            ):
                return self._http
            new_client = self._build_pinned_client()
            self._http = new_client
            return new_client

    @property
    def is_remote(self) -> bool:
        return bool(self.base_url)

    def close(self) -> None:
        if self._http is not None:
            self._http.close()

    def health(self) -> dict[str, Any]:
        if not self.is_remote or self._http is None:
            return {"status": "ok", "mode": "local"}
        resp = self._http.get(f"{self.base_url}/health")
        resp.raise_for_status()
        return resp.json()

    def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        """通过 MCP Streamable HTTP (JSON-RPC 2.0) 调用指定工具；未配置远程地址时走本地调用。"""
        mode = "remote" if self.is_remote else "local"
        with trace_span(
            f"mcp.client.call.{tool_name}",
            {"mcp.mode": mode, "mcp.tool": tool_name},
        ):
            call_args = dict(arguments)
            if tool_name == "search_hardware_datasheet" and not call_args.get("acl_token"):
                secret = get_settings().mcp_approval_secret.strip()
                if secret:
                    call_args["acl_token"] = mint_acl_token(
                        secret,
                        tenant_id=str(call_args.get("tenant_id") or "default"),
                        user_dept=str(call_args.get("user_dept") or "guest"),
                        security_clearance=int(call_args.get("security_clearance") or 0),
                    )
            if not self.is_remote or self._http is None:
                fn = _LOCAL_TOOL_REGISTRY.get(tool_name)
                if fn is None:
                    record_mcp_tool_call(tool_name, mode, "error")
                    raise ValueError(f"Unknown MCP tool: {tool_name}")
                try:
                    res = fn(**call_args)
                    record_mcp_tool_call(tool_name, mode, "ok")
                    return res
                except Exception:
                    record_mcp_tool_call(tool_name, mode, "error")
                    raise

            payload = {
                "jsonrpc": "2.0",
                "id": f"req_{uuid.uuid4().hex[:10]}",
                "method": "tools/call",
                "params": {
                    "name": tool_name,
                    "arguments": call_args,
                },
            }
            metric_recorded = False
            try:
                req_headers = {
                    "Content-Type": "application/json",
                    "Accept": "application/json, text/event-stream",
                }
                mcp_tok = get_settings().mcp_auth_token.strip()
                if mcp_tok:
                    req_headers["Authorization"] = f"Bearer {mcp_tok}"
                http_client = self._http
                assert http_client is not None
                try:
                    resp = http_client.post(
                        f"{self.base_url}/mcp",
                        json=payload,
                        headers=req_headers,
                    )
                except (httpx.ConnectError, httpx.TimeoutException, OSError):
                    # 远端容器重启换 IP 时自动重新解析并重建 DNS 钉扎客户端重试一次
                    refreshed = self._refresh_pinned_client(stale_client=http_client)
                    resp = refreshed.post(
                        f"{self.base_url}/mcp",
                        json=payload,
                        headers=req_headers,
                    )
                resp.raise_for_status()
                body = self._parse_rpc_response(resp)
                if "error" in body:
                    record_mcp_tool_call(tool_name, mode, "rpc_error")
                    metric_recorded = True
                    raise RuntimeError(f"MCP RPC error ({tool_name}): {body['error']}")
                result_obj = body.get("result") or {}
                if result_obj.get("isError"):
                    record_mcp_tool_call(tool_name, mode, "tool_error")
                    metric_recorded = True
                    raise RuntimeError(f"MCP tool error ({tool_name}): {result_obj}")

                parsed = self._extract_mcp_result(result_obj)
                record_mcp_tool_call(tool_name, mode, "ok")
                metric_recorded = True
                return parsed
            except Exception:
                if not metric_recorded:
                    record_mcp_tool_call(tool_name, mode, "error")
                raise

    @staticmethod
    def _parse_rpc_response(resp: httpx.Response) -> dict[str, Any]:
        """兼容解析 application/json 与 Streamable HTTP text/event-stream JSON-RPC 响应。"""
        ctype = (resp.headers.get("content-type") or "").lower()
        if "text/event-stream" in ctype:
            last_obj: dict[str, Any] = {}
            for line in resp.text.splitlines():
                line = line.strip()
                if not line.startswith("data:"):
                    continue
                raw = line[5:].strip()
                if not raw or raw == "[DONE]":
                    continue
                try:
                    parsed = json.loads(raw)
                    if isinstance(parsed, dict):
                        last_obj = parsed
                except json.JSONDecodeError:
                    continue
            return last_obj
        return resp.json()

    @staticmethod
    def _extract_mcp_result(result_obj: dict[str, Any]) -> Any:
        structured = result_obj.get("structuredContent")
        if structured is not None:
            if isinstance(structured, dict) and list(structured.keys()) == ["result"]:
                return structured["result"]
            return structured

        content_blocks = result_obj.get("content") or []
        texts = [
            str(b.get("text", ""))
            for b in content_blocks
            if isinstance(b, dict) and b.get("type") == "text"
        ]
        joined = "\n".join(texts).strip()
        if not joined:
            return {}
        try:
            return json.loads(joined)
        except json.JSONDecodeError:
            return {"raw_text": joined}
