"""MCP 2.x Streamable HTTP 远程工具客户端（支持无缝回退本地直调 + OTel Trace 透传）。"""

from __future__ import annotations

import json
import uuid
from typing import Any

import httpx

from boardops.config import get_settings
from boardops.ops.telemetry import record_mcp_tool_call, trace_span
from boardops.tools import mcp_server as local_mcp

_LOCAL_TOOL_REGISTRY: dict[str, Any] = {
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
        self._http: httpx.Client | None = None
        if self.base_url:
            self._http = httpx.Client(timeout=timeout_sec)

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
            if not self.is_remote or self._http is None:
                fn = _LOCAL_TOOL_REGISTRY.get(tool_name)
                if fn is None:
                    record_mcp_tool_call(tool_name, mode, "error")
                    raise ValueError(f"Unknown MCP tool: {tool_name}")
                res = fn(**arguments)
                record_mcp_tool_call(tool_name, mode, "ok")
                return res

            payload = {
                "jsonrpc": "2.0",
                "id": f"req_{uuid.uuid4().hex[:10]}",
                "method": "tools/call",
                "params": {
                    "name": tool_name,
                    "arguments": arguments,
                },
            }
            try:
                req_headers = {
                    "Content-Type": "application/json",
                    "Accept": "application/json, text/event-stream",
                }
                mcp_tok = get_settings().mcp_auth_token.strip()
                if mcp_tok:
                    req_headers["Authorization"] = f"Bearer {mcp_tok}"
                resp = self._http.post(
                    f"{self.base_url}/mcp",
                    json=payload,
                    headers=req_headers,
                )
                resp.raise_for_status()
                body = resp.json()
                if "error" in body:
                    record_mcp_tool_call(tool_name, mode, "rpc_error")
                    raise RuntimeError(f"MCP RPC error ({tool_name}): {body['error']}")
                result_obj = body.get("result") or {}
                if result_obj.get("isError"):
                    record_mcp_tool_call(tool_name, mode, "tool_error")
                    raise RuntimeError(f"MCP tool error ({tool_name}): {result_obj}")

                parsed = self._extract_mcp_result(result_obj)
                record_mcp_tool_call(tool_name, mode, "ok")
                return parsed
            except Exception:
                record_mcp_tool_call(tool_name, mode, "error")
                raise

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
