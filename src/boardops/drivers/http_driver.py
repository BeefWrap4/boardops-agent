"""企业网管 / 运维 HTTP Webhook 南向驱动（HTTPWebhookDriver）：DNS 钉扎防 SSRF、只读 GET 白名单与 HITL 审批 POST。"""

from __future__ import annotations

import time
from typing import Any
from urllib.parse import urljoin

from boardops.drivers.base import (
    DEFAULT_HTTP_READONLY_PATHS,
    DriverCommandResult,
    DriverHealthResult,
    SessionLeasePool,
)
from boardops.ops.net_guard import (
    build_pinned_httpx_client,
    sanitize_url_for_log,
    validate_and_resolve_all_ips,
)


class HTTPWebhookDriver:
    """对接企业既有网管、CMDB、Prometheus Alertmanager 或自研设备 HTTP API 的南向驱动。"""

    driver_type = "http_webhook"

    def __init__(
        self,
        *,
        base_url: str,
        bearer_token: str = "",
        readonly_paths: list[str] | None = None,
        max_sessions: int = 4,
        timeout_sec: float = 12.0,
        allow_private: bool = False,
    ) -> None:
        clean_url = (base_url or "").strip().rstrip("/")
        if not clean_url.startswith(("http://", "https://")):
            raise ValueError("HTTP Webhook 南向驱动地址必须以 http:// 或 https:// 开头。")
        self.base_url = clean_url
        self._bearer_token = (bearer_token or "").strip()
        self.readonly_paths = [
            p.strip() for p in (readonly_paths or DEFAULT_HTTP_READONLY_PATHS) if p.strip()
        ]
        self.timeout_sec = max(2.0, min(float(timeout_sec), 60.0))
        self.allow_private = bool(allow_private)
        self.lease_pool = SessionLeasePool(
            max_sessions=max_sessions, lease_ttl_sec=self.timeout_sec + 5.0
        )

    def _headers(self) -> dict[str, str]:
        hdrs = {"Accept": "application/json, text/plain"}
        if self._bearer_token:
            hdrs["Authorization"] = f"Bearer {self._bearer_token}"
        return hdrs

    def _validate_target_path(self, path: str, *, enforce_whitelist: bool) -> str:
        clean = (path or "").strip()
        if not clean.startswith("/") or ".." in clean or "://" in clean or "\n" in clean or "\r" in clean:
            raise ValueError(f"非法 HTTP API 相对路径：'{path}'")
        if enforce_whitelist and not any(
            clean == p or clean.startswith((f"{p}?", f"{p}/")) for p in self.readonly_paths
        ):
            raise ValueError(
                f"安全拦截：路径 '{clean}' 不在只读路径白名单内（允许：{', '.join(self.readonly_paths[:8])}）。"
            )
        return clean

    def _request(
        self,
        method: str,
        rel_path: str,
        *,
        json_body: dict[str, Any] | None = None,
        owner: str = "agent",
    ) -> DriverCommandResult:
        t0 = time.perf_counter()
        full_url = urljoin(f"{self.base_url}/", rel_path.lstrip("/"))
        ok, reason, ips = validate_and_resolve_all_ips(
            full_url, allow_private=self.allow_private
        )
        if not ok or not ips:
            raise ValueError(f"SSRF 安全拦截：{reason}")

        safe_label = sanitize_url_for_log(full_url)
        with self.lease_pool.acquire(owner), build_pinned_httpx_client(
            full_url, pinned_ip=ips, timeout=self.timeout_sec, follow_redirects=False
        ) as client:
            resp = client.request(method, full_url, headers=self._headers(), json=json_body)
            latency_ms = (time.perf_counter() - t0) * 1000.0
            ok_status = 200 <= resp.status_code < 300
            return DriverCommandResult(
                ok=ok_status,
                driver_type=self.driver_type,
                target=safe_label,
                command=f"{method} {rel_path}",
                stdout=resp.text[:16384],
                stderr="" if ok_status else f"HTTP {resp.status_code}",
                exit_code=0 if ok_status else resp.status_code,
                latency_ms=latency_ms,
                error="" if ok_status else f"HTTP {resp.status_code}: {resp.text[:300]}",
                metadata={"status_code": resp.status_code},
            )

    def health_check(self) -> DriverHealthResult:
        probe_path = self.readonly_paths[0] if self.readonly_paths else "/health"
        try:
            res = self._request("GET", probe_path, owner="health_probe")
            return DriverHealthResult(
                ok=res.ok,
                driver_type=self.driver_type,
                target=res.target,
                latency_ms=res.latency_ms,
                message=f"HTTP {res.metadata.get('status_code', 200)} OK" if res.ok else "",
                error=res.error,
                details={"probe_path": probe_path},
            )
        except Exception as exc:  # noqa: BLE001
            return DriverHealthResult(
                ok=False,
                driver_type=self.driver_type,
                target=sanitize_url_for_log(self.base_url),
                latency_ms=0.0,
                error=str(exc)[:400],
            )

    def query_status(self, target: str | None = None) -> dict[str, Any]:
        rel = self._validate_target_path(target or self.readonly_paths[0], enforce_whitelist=True)
        res = self._request("GET", rel, owner="status_query")
        return res.to_dict()

    def run_readonly_cmd(
        self, command: str, target: str | None = None, *, owner: str = "agent"
    ) -> DriverCommandResult:
        rel = self._validate_target_path(target or command, enforce_whitelist=True)
        return self._request("GET", rel, owner=owner)

    def execute_approved_action(
        self,
        action: str,
        params: dict[str, Any],
        *,
        approver: str,
        comment: str = "",
    ) -> DriverCommandResult:
        clean_approver = (approver or "").strip()
        if not clean_approver:
            raise PermissionError("安全红线拦截：HTTP Webhook 写动作必须携带经审批的 approver 身份。")
        rel = self._validate_target_path(
            action if action.startswith("/") else f"/actions/{action.strip().lstrip('/')}",
            enforce_whitelist=False,
        )
        payload = {
            "action": action,
            "params": params or {},
            "approver": clean_approver,
            "comment": (comment or "")[:200],
        }
        return self._request("POST", rel, json_body=payload, owner=f"approved:{clean_approver}")
