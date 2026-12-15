"""捕获 v4.0 Bright Studio 通用微内核对话工作台 (/) 与监控 + 静态 IAM 后台 (/admin) 实机截图并做端到端交互校验。"""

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


def _login_if_prompted(page: Any, username: str, password: str) -> None:
    """在 AUTH_MODE=required 集群下自动完成前端登录表单认证。"""
    modal = page.locator("#login-modal")
    if modal.is_visible():
        if not password:
            raise RuntimeError(
                "AUTH_MODE=required 下需要通过 BOARDOPS_ADMIN_PASSWORD 环境变量提供登录密码"
            )
        page.fill("#login-user", username)
        page.fill("#login-pass", password)
        page.click("#login-form button[type='submit']")
        modal.wait_for(state="hidden", timeout=15000)


def _login_via_api(page: Any, username: str, password: str) -> None:
    """在浏览器同源上下文内通过 /auth/login 切换为指定角色（设置 HttpOnly Cookie）。"""
    if not password:
        return
    page.evaluate(
        """async ([u, p]) => {
            await fetch('/auth/login', {
                method: 'POST',
                credentials: 'same-origin',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ username: u, password: p }),
            });
        }""",
        [username, password],
    )


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    chat_png = OUT_DIR / "01_v40_bright_universal_chat.png"
    admin_png = OUT_DIR / "02_v40_bright_admin_telemetry_iam.png"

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

        # 1) 打开主界面：v4.3 Universal Microkernel Chat Workstation
        admin_user = os.getenv("BOARDOPS_ADMIN_USER", "admin")
        admin_pass = (
            os.getenv("BOARDOPS_ADMIN_PASSWORD") or os.getenv("BOOTSTRAP_ADMIN_PASSWORD") or ""
        )
        page.goto(f"{BASE_URL}/", wait_until="networkidle", timeout=30000)
        _login_if_prompted(page, admin_user, admin_pass)
        page.wait_for_selector("#tools-menu-btn", timeout=15000)
        page.wait_for_function(
            "() => document.querySelectorAll('#plugin-list > label').length >= 4", timeout=15000
        )
        page.wait_for_function(
            "() => document.querySelectorAll('#model-picker option').length > 0", timeout=15000
        )
        # 展开插件 Popover 验证渲染后自动收起
        page.click("#tools-menu-btn")
        page.wait_for_selector("#plugin-list > label", state="visible", timeout=10000)
        page.keyboard.press("Escape")

        # Turn 1: 通用对话 /decode 确定性寄存器解码建立上下文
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

        page.evaluate(
            "() => { const s = document.getElementById('chat-scroll'); if (s) s.scrollTop = s.scrollHeight; }"
        )
        page.wait_for_timeout(400)

        page.screenshot(path=str(chat_png), full_page=False)
        summary["chat_screenshot"] = str(chat_png)
        page.click("#toggle-inspector-btn")
        page.click("#drawer-tab-telemetry")
        page.wait_for_selector("#kv-hash", state="visible", timeout=5000)
        summary["kv_hash"] = (page.locator("#kv-hash").text_content() or "").strip()
        summary["plugins_count"] = page.locator("#plugin-list > label").count()
        summary["approval_card_visible"] = approve_btn.is_visible()

        # 点击对话内 [批准并执行] 验证 JWT 审批闭环
        approve_btn.click()
        page.wait_for_function(
            "() => document.body.innerText.includes('PLL_LOCKED') || document.body.innerText.includes('已批准并完成受控执行')",
            timeout=60000,
        )
        page.wait_for_timeout(500)
        summary["approval_executed_ok"] = "PLL_LOCKED" in page.inner_text(
            "body"
        ) or "已批准并完成受控执行" in page.inner_text("body")

        # 通过真实 /auth/login 切为 platform_admin（不依赖 demo_impersonate 下拉框）以验签态访问 /admin
        _login_via_api(page, admin_user, admin_pass)
        page.wait_for_timeout(500)

        # 2) 打开后台：Telemetry & Static IAM Console
        page.goto(f"{BASE_URL}/admin", wait_until="networkidle", timeout=30000)
        page.wait_for_selector("#chart-rag-120q", timeout=15000)
        page.wait_for_function(
            "() => document.getElementById('kpi-reqs') && document.getElementById('kpi-reqs').innerText.trim() !== '--'",
            timeout=15000,
        )
        # 点开静态 IAM Tab 验证用户与审计日志渲染，再切回默认 Trace 视图或保留 IAM 展示
        page.click("#tab-btn-iam")
        page.wait_for_function(
            "() => document.querySelectorAll('#iam-users-tbody tr').length >= 1", timeout=10000
        )
        summary["iam_users_rendered"] = page.locator("#iam-users-tbody tr").count()
        page.wait_for_timeout(1200)

        admin_text = page.inner_text("body")
        has_approve_btn = page.locator("button:has-text('批准并执行')").count()
        summary["admin_zero_approval_buttons"] = (has_approve_btn == 0) and (
            "监控与执行严格隔离" in admin_text
        )
        summary["pg_rls_shown"] = "RLS" in admin_text

        # 滚回页面顶部，防止 sticky top-0 导航栏在 full_page 截图时悬停覆盖中段图表
        page.evaluate("() => window.scrollTo(0, 0)")
        page.wait_for_timeout(250)
        page.screenshot(path=str(admin_png), full_page=True)
        summary["admin_screenshot"] = str(admin_png)

        browser.close()

    summary["console_errors"] = console_errors
    summary["page_errors"] = page_errors
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if (
        not summary.get("approval_card_visible")
        or not summary.get("approval_executed_ok")
        or not summary.get("admin_zero_approval_buttons")
        or summary.get("iam_users_rendered", 0) < 4
        or console_errors
        or page_errors
    ):
        sys.exit(1)


if __name__ == "__main__":
    main()
