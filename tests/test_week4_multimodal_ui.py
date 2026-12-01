"""第 4 周多模态图表渲染、Stitch 控制台界面挂载与评测看板接口离线单元测试。"""

from __future__ import annotations

from fastapi.testclient import TestClient

from boardops.api.main import app
from boardops.rag.multimodal import DATASHEET_DIAGRAM_PRESETS


def test_stitch_console_ui_and_eval_reports_served() -> None:
    client = TestClient(app)

    home = client.get("/")
    assert home.status_code == 200
    assert "BoardOps-Agent" in home.text
    assert "Harness" in home.text

    admin = client.get("/admin")
    assert admin.status_code == 200
    assert "BoardOps-Agent" in admin.text

    reports = client.get("/eval/reports")
    assert reports.status_code == 200
    data = reports.json()
    assert "rag_ablation" in data
    assert "agent_v3" in data
    assert "distributed_v3" in data


def test_multimodal_presets_and_real_pdf_diagram_rendering() -> None:
    client = TestClient(app)

    presets = client.get("/multimodal/presets")
    assert presets.status_code == 200
    items = presets.json()
    assert len(items) == len(DATASHEET_DIAGRAM_PRESETS) == 4

    # 校验公开 TI 手册 P.25 SPI 时序图可实时渲染为合法 PNG（魔数 \x89PNG）
    img_resp = client.get("/multimodal/presets/lmk_spi_timing/image")
    assert img_resp.status_code == 200
    assert img_resp.headers["content-type"] == "image/png"
    assert img_resp.content.startswith(b"\x89PNG")
