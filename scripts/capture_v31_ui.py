"""捕获 v3.1 Bright Studio 对话工作台 (/) 与只读数据可视化监控台 (/admin) 实机截图并做端到端交互校验。"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

from playwright.sync_api import sync_playwright

BASE_URL = os.getenv("BOARDOPS_UI_URL", "http://127.0.0.1:8008").rstrip("/")
EDGE_PATH = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
OUT_DIR = Path("docs/screenshots")


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    chat_png = OUT_DIR / "01_v31_bright_chat_harness.png"
    admin_png = OUT_DIR / "02_v31_bright_telemetry_admin.png"

    console_errors: list[str] = []
    page_errors: list[str] = []
    summary: dict[str, Any] = {}

    with sync_playwright() as p:
        browser = p.chromium.launch(
            executable_path=EDGE_PATH,
            headless=True,
            args=["--disable-gpu", "--no-sandbox"],
        )
        context = browser.new_context(
            viewport={"width": 1440, "height": 960},
            device_scale_factor=1.5,
        )
        page = context.new_page()
        page.on(
            "console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None
        )
        page.on("pageerror", lambda err: page_errors.append(str(err)))

        # 1) 打开主界面：Bright Chat-First Harness Workstation
        page.goto(f"{BASE_URL}/", wait_until="networkidle", timeout=30000)
        if page.locator("#login-modal").is_visible():
            admin_user = os.getenv("BOARDOPS_ADMIN_USER", "admin")
            admin_pass = (
                os.getenv("BOARDOPS_ADMIN_PASSWORD") or os.getenv("BOOTSTRAP_ADMIN_PASSWORD") or ""
            )
            if not admin_pass:
                raise RuntimeError("AUTH_MODE=required 下需要提供 BOARDOPS_ADMIN_PASSWORD")
            page.fill("#login-user", admin_user)
            page.fill("#login-pass", admin_pass)
            page.click("#login-form button[type='submit']")
            page.locator("#login-modal").wait_for(state="hidden", timeout=15000)
        page.wait_for_selector("#tools-menu-btn", timeout=15000)
        page.wait_for_function(
            "() => document.querySelectorAll('#plugin-list > label').length >= 4", timeout=15000
        )
        page.wait_for_function(
            "() => document.querySelectorAll('#model-picker option').length > 0", timeout=15000
        )

        # Turn 1: 确定性寄存器译码 + 上下文建立
        page.fill("#chat-input", "/decode LMK04828 0x182 0x05")
        page.click("#send-btn")
        page.wait_for_function(
            "() => document.getElementById('stop-btn').classList.contains('hidden') && document.body.innerText.includes('PLL2')",
            timeout=30000,
        )
        page.wait_for_timeout(400)

        # Turn 2: 触发诊断 + 对话内审批卡（PreToolUse Hook + interrupt()）
        page.fill(
            "#chat-input",
            "帮我排查 spi_bus_lockout 场景，如果确认是 SPI 写保护锁问题，请申请解锁修复。",
        )
        page.click("#send-btn")
        approve_btn = page.locator("button:has-text('批准并执行')").first
        approve_btn.wait_for(state="visible", timeout=90000)
        page.wait_for_function(
            "() => document.getElementById('stop-btn').classList.contains('hidden')", timeout=30000
        )
        page.wait_for_timeout(800)

        # 确保滚动到底部，使多轮对话与琥珀色对话内审批卡完整呈现在视口内
        page.evaluate(
            "() => { const s = document.getElementById('chat-scroll'); if (s) s.scrollTop = s.scrollHeight; }"
        )
        page.wait_for_timeout(400)

        page.screenshot(path=str(chat_png), full_page=False)
        summary["chat_screenshot"] = str(chat_png)
        summary["kv_hash"] = (page.locator("#kv-hash").text_content() or "").strip()
        summary["plugins_count"] = page.locator("#plugin-list > label").count()
        summary["approval_card_visible"] = approve_btn.is_visible()

        # 点击对话内 [批准并执行] 验证闭环，并为 /admin 生成真实审批审计记录
        approve_btn.click()
        page.wait_for_function(
            "() => document.body.innerText.includes('PLL_LOCKED') || document.body.innerText.includes('已批准并完成受控执行')",
            timeout=60000,
        )
        page.wait_for_timeout(600)
        summary["approval_executed_ok"] = "PLL_LOCKED" in page.inner_text(
            "body"
        ) or "已批准并完成受控执行" in page.inner_text("body")

        # 2) 打开后台：Strictly Read-Only Telemetry & Observability Admin Console
        page.goto(f"{BASE_URL}/admin", wait_until="networkidle", timeout=30000)
        page.wait_for_selector("#chart-rag-120q", timeout=15000)
        page.wait_for_function(
            "() => document.getElementById('kpi-reqs') && document.getElementById('kpi-reqs').innerText.trim() !== '--'",
            timeout=15000,
        )
        page.wait_for_timeout(1500)  # 等待 Chart.js 4 动画渲染完成

        admin_text = page.inner_text("body")
        has_approve_btn = page.locator("button:has-text('批准并执行')").count()
        summary["admin_read_only_verified"] = (has_approve_btn == 0) and (
            "只读观测视图" in admin_text or "监控与执行严格隔离" in admin_text
        )
        summary["admin_trace_rows"] = page.locator("#traces-tbody tr").count()

        page.screenshot(path=str(admin_png), full_page=True)
        summary["admin_screenshot"] = str(admin_png)

        browser.close()

    summary["console_errors"] = console_errors
    summary["page_errors"] = page_errors
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if (
        not summary.get("approval_card_visible")
        or not summary.get("approval_executed_ok")
        or not summary.get("admin_read_only_verified")
    ):
        sys.exit(1)


if __name__ == "__main__":
    main()
