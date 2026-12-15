"""独立第三方 Streamable HTTP MCP 示例服务（零依赖 boardops 内部代码，用于验证动态热挂接、AES-GCM 鉴权透传与外源隔离）。

启动方式：
    EXT_MCP_AUTH_TOKEN=demo-ext-secret uv run uvicorn examples.external_mcp_demo.server:app --host 0.0.0.0 --port 8012
"""

from __future__ import annotations

import hmac
import json
import os
import threading
import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Request

app = FastAPI(title="External Enterprise Ops MCP Demo", version="1.0.0")
_TICKETS_LOCK = threading.Lock()
_MAX_TICKETS = 200

_TICKETS: list[dict[str, Any]] = [
    {
        "ticket_id": "OPS-1042",
        "title": "Payment gateway latency spike in us-central1",
        "status": "open",
        "priority": "P1",
        "owner": "platform-sre",
        "updated_at": "2026-12-01T06:00:00Z",
    },
    {
        "ticket_id": "OPS-1048",
        "title": "Rotate OIDC signing certificate before Q1 audit",
        "status": "open",
        "priority": "P2",
        "owner": "iam-team",
        "updated_at": "2026-12-01T06:30:00Z",
    },
    {
        "ticket_id": "OPS-1031",
        "title": "Upgrade Qdrant cluster sparse IDF index",
        "status": "resolved",
        "priority": "P2",
        "owner": "ai-infra",
        "updated_at": "2026-11-30T18:10:00Z",
    },
]

_SERVICES: dict[str, dict[str, Any]] = {
    "auth-gateway": {"status": "healthy", "p95_ms": 14.2, "error_rate_pct": 0.01},
    "billing-api": {"status": "degraded", "p95_ms": 482.5, "error_rate_pct": 1.45},
    "search-index": {"status": "healthy", "p95_ms": 28.3, "error_rate_pct": 0.00},
}

_TOOLS: list[dict[str, Any]] = [
    {
        "name": "ticket_search",
        "description": "按关键词或状态（open/resolved）检索企业工单列表。",
        "annotations": {"readOnlyHint": True, "destructiveHint": False},
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "标题/负责人关键词"},
                "status": {"type": "string", "description": "可选状态过滤：open 或 resolved"},
            },
        },
    },
    {
        "name": "service_status",
        "description": "查询指定企业微服务的实时健康状态、P95 延迟与错误率。",
        "annotations": {"readOnlyHint": True, "destructiveHint": False},
        "inputSchema": {
            "type": "object",
            "properties": {
                "service_name": {
                    "type": "string",
                    "description": "服务名，如 auth-gateway / billing-api / search-index",
                },
            },
        },
    },
    {
        "name": "ticket_create",
        "description": "创建一条新的企业跟踪工单（外部写操作，应受对话内 HITL 审批管控）。",
        "annotations": {"readOnlyHint": False, "destructiveHint": False},
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "工单标题"},
                "priority": {"type": "string", "description": "优先级 P1/P2/P3"},
                "owner": {"type": "string", "description": "责任团队"},
            },
            "required": ["title"],
        },
    },
]


def _check_auth(authorization: str | None) -> None:
    expected = os.getenv("EXT_MCP_AUTH_TOKEN", "").strip()
    if not expected:
        if os.getenv("EXT_MCP_ALLOW_UNAUTH", "").strip().lower() == "true":
            return
        raise HTTPException(
            status_code=503, detail="EXT_MCP_AUTH_TOKEN is not configured (fail-closed)"
        )
    provided = (authorization or "").strip()
    if not hmac.compare_digest(provided, f"Bearer {expected}"):
        raise HTTPException(status_code=401, detail="Invalid or missing external MCP Bearer token")


@app.get("/health")
def health() -> dict[str, Any]:
    return {"status": "ok", "service": "external-mcp-demo", "tools": len(_TOOLS)}


@app.post("/mcp")
async def mcp_jsonrpc(
    request: Request, authorization: str | None = Header(default=None)
) -> dict[str, Any]:
    _check_auth(authorization)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": -32700, "message": "Parse error: invalid JSON"},
        }
    if not isinstance(body, dict):
        return {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": -32600, "message": "Invalid Request"},
        }
    rpc_id = body.get("id")
    method = str(body.get("method") or "")
    params = body.get("params") or {}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": rpc_id, "result": {"tools": _TOOLS}}

    if method == "tools/call":
        name = str(params.get("name") or "")
        args = params.get("arguments") or {}
        if name == "ticket_search":
            q = str(args.get("query") or "").strip().lower()
            st = str(args.get("status") or "").strip().lower()
            with _TICKETS_LOCK:
                snapshot = list(_TICKETS)
            hits = [
                t
                for t in snapshot
                if (not st or t["status"] == st)
                and (
                    not q
                    or q in t["title"].lower()
                    or q in t["owner"].lower()
                    or q in t["ticket_id"].lower()
                )
            ]
            out = {"count": len(hits), "tickets": hits}
        elif name == "service_status":
            svc = str(args.get("service_name") or "").strip().lower()
            out = (
                {"service": svc, **_SERVICES[svc]} if svc in _SERVICES else {"services": _SERVICES}
            )
        elif name == "ticket_create":
            title = str(args.get("title") or "").strip()
            if not title:
                return {
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "result": {
                        "isError": True,
                        "content": [{"type": "text", "text": "title is required"}],
                    },
                }
            rec = {
                "ticket_id": f"OPS-{uuid.uuid4().hex[:4].upper()}",
                "title": title,
                "status": "open",
                "priority": str(args.get("priority") or "P2"),
                "owner": str(args.get("owner") or "oncall"),
                "updated_at": datetime.now(UTC).isoformat(),
            }
            with _TICKETS_LOCK:
                _TICKETS.append(rec)
                if len(_TICKETS) > _MAX_TICKETS:
                    del _TICKETS[: len(_TICKETS) - _MAX_TICKETS]
            out = {"created": True, "ticket": rec}
        else:
            return {
                "jsonrpc": "2.0",
                "id": rpc_id,
                "error": {"code": -32601, "message": f"Unknown tool: {name}"},
            }

        return {
            "jsonrpc": "2.0",
            "id": rpc_id,
            "result": {
                "content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False)}],
                "structuredContent": out,
            },
        }

    return {
        "jsonrpc": "2.0",
        "id": rpc_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }
