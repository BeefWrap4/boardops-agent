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
    assert "/static/studio/assets/" in home.text

    admin = client.get("/admin")
    assert admin.status_code == 200
    assert "BoardOps-Agent" in admin.text

    # AUTH_MODE=required 下 /eval/reports 要求认证（匿名返回 401）
    assert client.get("/eval/reports").status_code == 401

    import boardops.api.main as api_main
    from boardops.auth import AuthService
    from boardops.config import Settings, get_settings

    seeded = AuthService(
        api_main.get_trace_store(),
        Settings(seed_default_users=True, jwt_secret=get_settings().jwt_secret),
    )
    login = seeded.login("oncall_lead", "BoardOps#Oncall2026")
    assert login is not None
    reports = client.get("/eval/reports", headers={"Authorization": f"Bearer {login[1]}"})
    assert reports.status_code == 200
    data = reports.json()
    assert "rag_ablation" in data
    assert "agent_v3" in data
    assert "distributed_v3" in data


def test_multimodal_presets_and_real_pdf_diagram_rendering() -> None:
    import boardops.api.main as api_main
    from boardops.auth import AuthService
    from boardops.config import Settings, get_settings

    client = TestClient(app)

    # AUTH_MODE=required 下 /multimodal/presets* 均要求认证防未授权 PDF 渲染 DoS
    assert client.get("/multimodal/presets").status_code == 401
    assert client.get("/multimodal/presets/lmk_spi_timing/image").status_code == 401

    seeded = AuthService(
        api_main.get_trace_store(),
        Settings(seed_default_users=True, jwt_secret=get_settings().jwt_secret),
    )
    login = seeded.login("oncall_lead", "BoardOps#Oncall2026")
    assert login is not None
    hdr = {"Authorization": f"Bearer {login[1]}"}

    presets = client.get("/multimodal/presets", headers=hdr)
    assert presets.status_code == 200
    items = presets.json()
    assert len(items) == len(DATASHEET_DIAGRAM_PRESETS) == 4

    # 校验公开 TI 手册 P.25 SPI 时序图可实时渲染为合法 PNG（魔数 \x89PNG）
    img_resp = client.get("/multimodal/presets/lmk_spi_timing/image", headers=hdr)
    assert img_resp.status_code == 200
    assert img_resp.headers["content-type"] == "image/png"
    assert img_resp.content.startswith(b"\x89PNG")


def test_multimodal_analyze_upload_magic_bytes_and_success(monkeypatch) -> None:
    """回归覆盖 POST /multimodal/analyze-upload：合法 PNG 经魔数校验返回 200，伪造载荷返回 400（而非 500 TypeError）。"""
    import boardops.api.main as api_main
    from boardops.auth import AuthService
    from boardops.config import Settings, get_settings
    from boardops.rag.multimodal import MultimodalAnalysisResult, MultimodalHardwareAnalyzer

    client = TestClient(app)
    seeded = AuthService(
        api_main.get_trace_store(),
        Settings(seed_default_users=True, jwt_secret=get_settings().jwt_secret),
    )
    login = seeded.login("oncall_lead", "BoardOps#Oncall2026")
    assert login is not None
    hdr = {"Authorization": f"Bearer {login[1]}"}

    def _fake_analyze(
        self, image_bytes, *, mime_type, question, provider=None, model=None, source_label=""
    ):
        return MultimodalAnalysisResult(
            provider=provider or "local",
            model=model or "mock-vision",
            source=source_label,
            question=question,
            analysis_markdown="Mock waveform OK: t_SU >= 10ns",
            latency_ms=12.3,
            total_tokens=128,
        )

    monkeypatch.setattr(MultimodalHardwareAnalyzer, "analyze_image_bytes", _fake_analyze)

    # 1) 合法 1x1 PNG + 带 charset 参数的 Content-Type -> 200
    png_bytes = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00"
        b"\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    r_ok = client.post(
        "/multimodal/analyze-upload",
        files={"file": ("scope.png", png_bytes, "image/png; charset=binary")},
        data={"question": "检查 SPI 时序"},
        headers=hdr,
    )
    assert r_ok.status_code == 200
    assert "Mock waveform OK" in r_ok.json()["analysis_markdown"]

    # 2) 伪造魔数（文本冒充 PNG）-> 400
    r_bad = client.post(
        "/multimodal/analyze-upload",
        files={"file": ("fake.png", b"NOT_A_PNG_FILE", "image/png")},
        data={"question": "检查"},
        headers=hdr,
    )
    assert r_bad.status_code == 400
