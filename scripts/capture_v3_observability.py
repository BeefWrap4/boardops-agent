"""采集 Phase 3 真实 Grafana SRE 监控面板与 Jaeger OpenTelemetry 分布式链路火焰图截图。

使用宿主机自带 Microsoft Edge 无头模式（无需下载 Playwright 内置 Chromium），
输出至 `docs/screenshots/03_grafana_v3_sre_dashboard.png` 与 `04_jaeger_v3_distributed_trace.png`。
"""

from __future__ import annotations

import os
import time
from pathlib import Path

import httpx
from playwright.sync_api import sync_playwright

EDGE_PATH = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
OUT_DIR = Path(__file__).resolve().parents[1] / "docs" / "screenshots"
GRAFANA_URL = os.getenv(
    "GRAFANA_DASHBOARD_URL",
    "http://127.0.0.1:3000/d/boardops-v3-sre?orgId=1&from=now-30m&to=now&kiosk",
)
JAEGER_API = os.getenv("JAEGER_API_URL", "http://127.0.0.1:16686").rstrip("/")


def _pick_richest_trace_id() -> str | None:
    """从 Jaeger 挑出跨多服务（boardops-api + boardops-mcp-hw-tools）且包含 Agent 诊断节点的代表性 Trace ID。"""
    with httpx.Client(timeout=10.0) as client:
        r = client.get(f"{JAEGER_API}/api/traces", params={"service": "boardops-api", "limit": 200})
        r.raise_for_status()
        traces = r.json().get("data") or []
    if not traces:
        return None

    def _score(trace: dict) -> tuple[int, int, int]:
        spans = trace.get("spans") or []
        op_names = {str(s.get("operationName", "")) for s in spans}
        has_agent = int(any("agent." in op or "/agent/diagnose" in op for op in op_names))
        svc_count = len(trace.get("processes") or {})
        return (has_agent, svc_count, len(spans))

    best = max(traces, key=_score)
    print(
        f"Selected trace {best['traceID']} "
        f"(services={len(best.get('processes') or {})}, spans={len(best.get('spans') or [])})"
    )
    return str(best["traceID"])


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    trace_id = _pick_richest_trace_id()
    jaeger_url = (
        f"{JAEGER_API}/trace/{trace_id}"
        if trace_id
        else f"{JAEGER_API}/search?service=boardops-api"
    )
    print(f"Grafana target: {GRAFANA_URL}")
    print(f"Jaeger target : {jaeger_url}")

    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=EDGE_PATH, headless=True)
        context = browser.new_context(
            viewport={"width": 1440, "height": 960}, device_scale_factor=1.5
        )
        page = context.new_page()

        # 1. Grafana SRE Dashboard（自动兼容 GF_AUTH_ANONYMOUS_ENABLED=false 登录页）
        page.goto(GRAFANA_URL, wait_until="networkidle", timeout=45000)
        if "/login" in page.url:
            g_user = os.getenv("GRAFANA_ADMIN_USER", "admin")
            g_pass = os.getenv("GRAFANA_ADMIN_PASSWORD", "")
            if not g_pass:
                raise RuntimeError("Grafana 已关闭匿名访问，请设置 GRAFANA_ADMIN_PASSWORD 环境变量")
            page.fill("input[name='user']", g_user)
            page.fill("input[name='password']", g_pass)
            page.click("button[type='submit']")
            page.wait_for_load_state("networkidle", timeout=30000)
            page.goto(GRAFANA_URL, wait_until="networkidle", timeout=45000)
        time.sleep(4.0)
        grafana_out = OUT_DIR / "03_grafana_v3_sre_dashboard.png"
        page.screenshot(path=str(grafana_out), full_page=True)
        print(f"Saved {grafana_out}")

        # 2. Jaeger Distributed Trace Flamegraph
        page.goto(jaeger_url, wait_until="networkidle", timeout=45000)
        time.sleep(3.5)
        jaeger_out = OUT_DIR / "04_jaeger_v3_distributed_trace.png"
        page.screenshot(path=str(jaeger_out), full_page=True)
        print(f"Saved {jaeger_out}")

        browser.close()


if __name__ == "__main__":
    main()
