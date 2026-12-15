"""自动录制 BoardOps-Agent v4.2 Bright Studio 端到端实机演示动图（GIF）与新版全页高清截图。

使用本机 Edge 无头 Playwright 驱动真实 13 容器集群（http://127.0.0.1:8008），
分镜捕获：通用对话工作台 → 插件/MCP → 硬件位域解码与对话内 HITL 审批 → 切 guest 展示 RBAC 拦截 → 切 admin 展示 6 图表 + 红队安全得分 + 静态 IAM，
生成：
  - docs/screenshots/01_v42_bright_universal_chat.png
  - docs/screenshots/02_v42_bright_admin_telemetry_iam.png
  - docs/screenshots/boardops_v42_walkthrough.gif  （轻量高清故事板动图，适合 README 直接预览）
"""

from __future__ import annotations

import io
import json
import os
import sys
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont
from playwright.sync_api import sync_playwright

BASE_URL = os.getenv("BOARDOPS_UI_URL", "http://127.0.0.1:8008").rstrip("/")
OUT_DIR = Path(__file__).resolve().parents[1] / "docs" / "screenshots"
EDGE_EXE = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"


def _add_caption_banner(img: Image.Image, step_label: str) -> Image.Image:
    """在演示帧底部叠加高对比度字幕条，方便读者 60 秒看懂核心能力。"""
    w, h = img.size
    bar_h = 46
    canvas = Image.new("RGB", (w, h + bar_h), (15, 23, 42))
    canvas.paste(img.convert("RGB"), (0, 0))
    draw = ImageDraw.Draw(canvas)
    try:
        font = ImageFont.truetype(r"C:\Windows\Fonts\msyhbd.ttc", 20)
    except OSError:
        font = ImageFont.load_default()
    draw.text((20, h + 11), step_label, fill=(248, 250, 252), font=font)
    return canvas


def _snap_frame(
    page: Any, frames: list[tuple[Image.Image, int]], caption: str, duration_ms: int = 2400
) -> None:
    raw = page.screenshot(full_page=False)
    im = Image.open(io.BytesIO(raw)).convert("RGB")
    im = im.resize((1080, 720), Image.Resampling.LANCZOS)
    frames.append((_add_caption_banner(im, caption), duration_ms))


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    chat_png = OUT_DIR / "01_v42_bright_universal_chat.png"
    admin_png = OUT_DIR / "02_v42_bright_admin_telemetry_iam.png"
    gif_path = OUT_DIR / "boardops_v42_walkthrough.gif"

    console_errors: list[str] = []
    page_errors: list[str] = []
    frames: list[tuple[Image.Image, int]] = []
    summary: dict[str, Any] = {}

    launch_kwargs: dict[str, Any] = {"headless": True, "args": ["--disable-gpu", "--no-sandbox"]}
    if Path(EDGE_EXE).exists():
        launch_kwargs["executable_path"] = EDGE_EXE

    with sync_playwright() as p:
        browser = p.chromium.launch(**launch_kwargs)
        ctx = browser.new_context(viewport={"width": 1440, "height": 960}, device_scale_factor=1.5)
        page = ctx.new_page()
        page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
        page.on("pageerror", lambda e: page_errors.append(str(e)))

        # Frame 1: Bright Studio v4.3 通用工作台首页
        admin_user = os.getenv("BOARDOPS_ADMIN_USER", "admin")
        admin_pass = (
            os.getenv("BOARDOPS_ADMIN_PASSWORD") or os.getenv("BOOTSTRAP_ADMIN_PASSWORD") or ""
        )
        page.goto(f"{BASE_URL}/", wait_until="networkidle", timeout=30000)
        if page.locator("#login-modal").is_visible():
            if not admin_pass:
                raise RuntimeError(
                    "AUTH_MODE=required 下需要设置 BOARDOPS_ADMIN_PASSWORD 或 BOOTSTRAP_ADMIN_PASSWORD"
                )
            page.fill("#login-user", admin_user)
            page.fill("#login-pass", admin_pass)
            page.click("#login-form button[type='submit']")
            page.locator("#login-modal").wait_for(state="hidden", timeout=15000)
        page.wait_for_selector("#tools-menu-btn", timeout=15000)
        page.wait_for_function(
            "() => document.querySelectorAll('#plugin-list > label').length >= 4", timeout=15000
        )
        page.wait_for_timeout(600)
        _snap_frame(
            page,
            frames,
            "1/6  BoardOps v4.2 通用微内核工作台：4 大标准插件 + 动态外部 MCP + 真实 JWT 身份切换",
            2600,
        )

        # Turn 1: /decode 确定性位域解码
        page.fill("#chat-input", "/decode LMK04828 0x182 0x05")
        page.click("#send-btn")
        page.wait_for_function(
            "() => document.getElementById('stop-btn').classList.contains('hidden') && document.body.innerText.includes('PLL2')",
            timeout=30000,
        )
        page.wait_for_timeout(400)

        # Turn 2: 触发 spi_bus_lockout 诊断 + 对话内 PreToolUse HITL 审批卡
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
        page.evaluate(
            "() => { const s = document.getElementById('chat-scroll'); if (s) s.scrollTop = s.scrollHeight; }"
        )
        page.wait_for_timeout(500)
        page.screenshot(path=str(chat_png), full_page=False)
        _snap_frame(
            page,
            frames,
            "2/6  确定性位域解码 + 证据链 + 对话内 PreToolUse HITL 高危写审批卡（KV Hash & FinOps 配额实时更新）",
            3000,
        )

        # Frame 3: 点击 [批准并执行] 完成 JWT 验签跨副本写回
        approve_btn.click()
        page.wait_for_function(
            "() => document.body.innerText.includes('PLL_LOCKED') || document.body.innerText.includes('已批准并完成受控执行')",
            timeout=60000,
        )
        page.evaluate(
            "() => { const s = document.getElementById('chat-scroll'); if (s) s.scrollTop = s.scrollHeight; }"
        )
        page.wait_for_timeout(500)
        summary["approval_executed_ok"] = True
        _snap_frame(
            page,
            frames,
            "3/6  点击 [批准并执行] -> 服务端 JWT 验签幂等恢复 -> 独立 MCP 写回 PLL_LOCKED",
            2600,
        )

        # Frame 4: 演示模式下展示切 guest 降权（生产强鉴权模式下跳过免密切换）
        page.click("#user-menu-btn")
        page.wait_for_timeout(250)
        if (
            page.locator("#identity-picker").is_visible()
            and not page.locator("#identity-picker").is_disabled()
        ):
            page.select_option("#identity-picker", "guest_user")
            page.wait_for_timeout(900)
            _snap_frame(
                page,
                frames,
                "4/6  一键切换外部访客 (guest L0)：服务端换签真 JWT，写插件自动禁用 + 跨用户会话零泄漏",
                2600,
            )
        else:
            page.keyboard.press("Escape")

        # Frame 5: 通过真实 /auth/login 鉴权进入 /admin，捕获完整 6 图表 + 红队得分 + 静态 IAM
        if admin_pass:
            page.evaluate(
                """async ([u, p]) => {
                    await fetch('/auth/login', {
                        method: 'POST',
                        credentials: 'same-origin',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ username: u, password: p }),
                    });
                }""",
                [admin_user, admin_pass],
            )
        page.wait_for_timeout(600)
        page.goto(f"{BASE_URL}/admin", wait_until="networkidle", timeout=30000)
        page.wait_for_selector("#chart-redteam-30", timeout=15000)
        page.wait_for_function(
            "() => document.getElementById('kpi-reqs') && document.getElementById('kpi-reqs').innerText.trim() !== '--'",
            timeout=15000,
        )
        page.wait_for_timeout(1200)
        _snap_frame(
            page,
            frames,
            "5/6  /admin 监控台（零代审批红线）：6 大实时 KPI + 120Q RAG / SFT-DPO / vLLM / 13 容器图表",
            2800,
        )

        # 滚动到 v4.2 路由基准 & 30/30 红队安全图表与静态 IAM Tab
        page.click("#tab-btn-iam")
        page.wait_for_function(
            "() => document.querySelectorAll('#iam-users-tbody tr').length >= 1", timeout=10000
        )
        page.locator("#chart-redteam-30").scroll_into_view_if_needed()
        page.wait_for_timeout(600)
        _snap_frame(
            page,
            frames,
            "6/6  v4.2 40Q 通用路由基准 + 30/30 安全红队得分 + 防风暴 SIEM 遥测 + 静态 IAM 治理",
            3200,
        )

        # 滚回顶部捕获整页高清 /admin 截图（杜绝 sticky 顶栏中段遮挡）
        page.evaluate("() => window.scrollTo(0, 0)")
        page.wait_for_timeout(250)
        page.screenshot(path=str(admin_png), full_page=True)

        admin_text = page.inner_text("body")
        summary["admin_zero_approval_buttons"] = (
            page.locator("button:has-text('批准并执行')").count() == 0
        )
        summary["redteam_chart_visible"] = "30/30" in admin_text
        summary["iam_users_rendered"] = page.locator("#iam-users-tbody tr").count()
        browser.close()

    if frames:
        imgs = [f[0].quantize(colors=192, method=Image.Quantize.MEDIANCUT) for f in frames]
        durations = [f[1] for f in frames]
        imgs[0].save(
            gif_path,
            save_all=True,
            append_images=imgs[1:],
            duration=durations,
            loop=0,
            optimize=True,
        )
        summary["gif_path"] = str(gif_path)
        summary["gif_size_kb"] = round(gif_path.stat().st_size / 1024.0, 1)

    summary["chat_png"] = str(chat_png)
    summary["admin_png"] = str(admin_png)
    summary["console_errors"] = console_errors
    summary["page_errors"] = page_errors
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if (
        console_errors
        or page_errors
        or not summary.get("admin_zero_approval_buttons")
        or not summary.get("approval_executed_ok")
    ):
        sys.exit(1)


if __name__ == "__main__":
    main()
