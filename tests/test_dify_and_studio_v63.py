"""BoardOps-Agent v6.3 · Dify 企业级双轨桥接（External Knowledge API + 只读 OpenAPI + Chatflow DSL）与 React+TS Studio 严格 CSP 契约测试。"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient

from boardops.auth.service import AuthService
from boardops.config import Settings
from boardops.integrations.dify import normalize_dify_score
from boardops.ops.security import ACLContext
from boardops.ops.trace_store import TraceAndMemoryStore
from boardops.rag.hybrid_v2 import HybridRetrievedChunk

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class _FakeAclRagEngine:
    """确定性模拟 116K RAG 引擎，严格按服务端传入 ACLContext 过滤并记录调用上下文。"""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self._corpus = [
            HybridRetrievedChunk(
                source_file="ti_ina228_datasheet.pdf",
                page=29,
                section_title="DIAG_ALRT Register (0x0B)",
                score=0.0312,
                child_text="DIAG_ALRT 0x0B alerts on bus over-voltage and conversion ready.",
                parent_text="INA228 DIAG_ALRT (0x0B) 16-bit register details: bit 15 ALATCH, bit 14 CNVR.",
                doc_type="datasheet_pdf",
                subsystem="power",
                source_locator="ti_ina228_datasheet.pdf P.29",
                security_level=0,
                parse_tier="tier2_table",
            ),
            HybridRetrievedChunk(
                source_file="ECN_2026_Hardware_Errata.docx",
                page=2,
                section_title="RRU-02 PLL Lock Errata",
                score=0.0285,
                child_text="Confidential L2 errata for rf_hw department.",
                parent_text="L2 机密勘误：RRU-02 射频单板 PLL 锁定窗偏差需同步刷新 Standby 备区固件。",
                doc_type="docx",
                subsystem="clock",
                source_locator="ECN_2026_Hardware_Errata.docx §2",
                security_level=2,
                parse_tier="tier1_text",
            ),
            HybridRetrievedChunk(
                source_file="low_relevance_note.md",
                page=1,
                section_title="Misc",
                score=0.0040,
                child_text="Low relevance note.",
                parent_text="低相关性附录说明。",
                doc_type="markdown",
                subsystem="general",
                source_locator="low_relevance_note.md P.1",
                security_level=0,
                parse_tier="tier1_text",
            ),
        ]

    def retrieve(
        self,
        question: str,
        *,
        top_k: int = 5,
        use_reranker: bool = True,
        doc_types: list[str] | None = None,
        subsystems: list[str] | None = None,
        chip_models: list[str] | None = None,
        acl_context: ACLContext | None = None,
    ) -> list[HybridRetrievedChunk]:
        self.calls.append(
            {
                "question": question,
                "top_k": top_k,
                "use_reranker": use_reranker,
                "doc_types": doc_types,
                "subsystems": subsystems,
                "chip_models": chip_models,
                "acl_context": acl_context,
            }
        )
        if acl_context is None:
            return []
        out: list[HybridRetrievedChunk] = []
        for chunk in self._corpus:
            if chunk.security_level > acl_context.security_clearance:
                continue
            if doc_types and chunk.doc_type not in doc_types:
                continue
            if subsystems and chunk.subsystem not in subsystems:
                continue
            out.append(chunk)
        return out[:top_k]


def test_normalize_dify_score_monotonic_bounds() -> None:
    """验证 RRF 小数值、标准相似度与大数值 BM25/logit 均安全单调映射至 [0.0, 1.0]。"""
    assert normalize_dify_score(-1.0) == 0.0
    assert normalize_dify_score(0.0) == 0.0
    high_rrf = normalize_dify_score(0.0312, batch_max=0.0312)
    low_rrf = normalize_dify_score(0.0040, batch_max=0.0312)
    assert 0.9 <= high_rrf <= 1.0
    assert 0.0 < low_rrf < 0.2
    assert normalize_dify_score(0.82, batch_max=0.91) == 0.82
    assert 0.5 < normalize_dify_score(4.5) < 1.0


def test_dify_external_knowledge_api_auth_error_codes_and_acl(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 Dify External Knowledge API Fail-Closed 鉴权、1001/1002/2001 错误码、ACL 零越权与 metadata 过滤。"""
    import boardops.api.main as api_main

    store = TraceAndMemoryStore(tmp_path / "dify_v63.db")
    cfg = Settings(
        auth_mode="demo_impersonate",
        seed_default_users=True,
        jwt_secret="v63-dify-test-secret-key-minimum-32-chars",
    )
    auth_svc = AuthService(store, cfg)
    fake_rag = _FakeAclRagEngine()

    monkeypatch.setattr(api_main, "get_settings", lambda: cfg)
    monkeypatch.setattr(api_main, "get_trace_store", lambda: store)
    monkeypatch.setattr(api_main, "get_auth_service", lambda: auth_svc)
    monkeypatch.setattr(api_main, "get_rag_v2_engine", lambda: fake_rag)

    client = TestClient(api_main.app)
    base_payload = {
        "knowledge_id": "boardops-all",
        "query": "INA228 0x0B 与 RRU-02 勘误",
        "retrieval_setting": {"top_k": 5, "score_threshold": 0.3},
    }

    # 1) 无 Authorization 且无 Cookie（即使 demo_impersonate 也必须 Fail-Closed 拒绝，返回 Dify 1001）
    r_no_auth = client.post("/integrations/dify/retrieval", json=base_payload)
    assert r_no_auth.status_code == 401
    assert r_no_auth.json()["error_code"] == 1001

    # 2) 非 Bearer 头格式返回 Dify 1001
    r_bad_fmt = client.post(
        "/integrations/dify/retrieval",
        json=base_payload,
        headers={"Authorization": "Basic dXNlcjpwYXNz"},
    )
    assert r_bad_fmt.status_code == 401
    assert r_bad_fmt.json()["error_code"] == 1001

    # 3) 无效 Bearer Token 返回 Dify 1002
    r_bad_tok = client.post(
        "/integrations/dify/retrieval",
        json=base_payload,
        headers={"Authorization": "Bearer bops_live_invalid_token_xyz"},
    )
    assert r_bad_tok.status_code == 401
    assert r_bad_tok.json()["error_code"] == 1002

    # 4) 签发缺少 rag Scope 的 API Key -> 返回 403 + Dify 1002
    rf_login = auth_svc.login("rf_eng", "BoardOps#Eng2026")
    assert rf_login is not None
    rf_principal, _ = rf_login
    no_rag_key = auth_svc.create_user_api_key(
        rf_principal, name="readonly-oam-only", scopes=["tools:read"]
    )["plaintext_key"]
    r_no_scope = client.post(
        "/integrations/dify/retrieval",
        json=base_payload,
        headers={"Authorization": f"Bearer {no_rag_key}"},
    )
    assert r_no_scope.status_code == 403
    assert r_no_scope.json()["error_code"] == 1002

    # 5) 签发合法最小权限 rag Scope API Key：未知 knowledge_id 返回 404 + Dify 2001
    rag_key = auth_svc.create_user_api_key(rf_principal, name="dify-rag-bridge", scopes=["rag"])[
        "plaintext_key"
    ]
    r_unknown_kb = client.post(
        "/integrations/dify/retrieval",
        json={**base_payload, "knowledge_id": "unknown-kb-999"},
        headers={"Authorization": f"Bearer {rag_key}"},
    )
    assert r_unknown_kb.status_code == 404
    assert r_unknown_kb.json()["error_code"] == 2001

    # 6) rf_eng (L2) 检索全库：命中 L0 + L2 两条高分记录，过滤低分 0.0040 附录
    r_rf = client.post(
        "/integrations/dify/retrieval",
        json=base_payload,
        headers={"Authorization": f"Bearer {rag_key}"},
    )
    assert r_rf.status_code == 200
    rf_records = r_rf.json()["records"]
    assert len(rf_records) == 2
    assert all(0.3 <= rec["score"] <= 1.0 for rec in rf_records)
    assert {rec["metadata"]["source_file"] for rec in rf_records} == {
        "ti_ina228_datasheet.pdf",
        "ECN_2026_Hardware_Errata.docx",
    }

    # 7) guest_user (L0) 即便在 metadata_condition 伪造 security_level=2，仍 0 越权
    guest_login = auth_svc.login("guest_user", "BoardOps#Guest2026")
    assert guest_login is not None
    _, guest_jwt = guest_login
    r_guest = client.post(
        "/integrations/dify/retrieval",
        json={
            **base_payload,
            "metadata_condition": {
                "logical_operator": "and",
                "conditions": [{"name": "security_level", "comparison_operator": "is", "value": 2}],
            },
        },
        headers={"Authorization": f"Bearer {guest_jwt}"},
    )
    assert r_guest.status_code == 200
    guest_records = r_guest.json()["records"]
    assert len(guest_records) == 1
    assert guest_records[0]["metadata"]["source_file"] == "ti_ina228_datasheet.pdf"
    assert guest_records[0]["metadata"]["acl_clearance"] == 0

    # 8) 指定 boardops-datasheets 虚拟知识库时仅下推 datasheet_pdf / multimodal_diagram
    r_ds = client.post(
        "/integrations/dify/retrieval",
        json={**base_payload, "knowledge_id": "boardops-datasheets"},
        headers={"Authorization": f"Bearer {rag_key}"},
    )
    assert r_ds.status_code == 200
    assert [rec["metadata"]["source_file"] for rec in r_ds.json()["records"]] == [
        "ti_ina228_datasheet.pdf"
    ]

    # 9) 验证审计 Trace 已落盘
    traces = store.list_recent_traces(limit=10, tenant_id="default")
    assert any(t.endpoint == "/integrations/dify/retrieval" for t in traces)


def test_dify_readonly_openapi_dsl_and_adr11_contracts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证只读 OpenAPI 3.1 严禁暴露写接口、Dify Chatflow DSL YAML 可解析且含高危拦截分支、ADR-11 完整。"""
    import boardops.api.main as api_main

    store = TraceAndMemoryStore(tmp_path / "dify_meta_v63.db")
    auth_svc = AuthService(
        store,
        Settings(seed_default_users=True, jwt_secret="v63-meta-secret-key-minimum-32-chars"),
    )
    monkeypatch.setattr(api_main, "get_trace_store", lambda: store)
    monkeypatch.setattr(api_main, "get_auth_service", lambda: auth_svc)

    login = auth_svc.login("oncall_lead", "BoardOps#Oncall2026")
    assert login is not None
    _, tok = login
    hdr = {"Authorization": f"Bearer {tok}"}
    client = TestClient(api_main.app)

    r_kbs = client.get("/integrations/dify/knowledge-bases", headers=hdr)
    assert r_kbs.status_code == 200
    kb_ids = {kb["knowledge_id"] for kb in r_kbs.json()["knowledge_bases"]}
    assert {"boardops-all", "boardops-datasheets", "boardops-oam-sop", "boardops-rd-docs"} == kb_ids

    r_oa = client.get("/integrations/dify/openapi.json", headers=hdr)
    assert r_oa.status_code == 200
    schema = r_oa.json()
    assert schema["openapi"] == "3.1.0"
    assert schema["x-boardops-governance"]["write_endpoints_excluded"] is True
    paths = set(schema["paths"].keys())
    assert "/integrations/dify/retrieval" in paths
    assert "/oam/topology" in paths
    assert "/tools/parse-register" in paths
    for forbidden_substr in ("/approve", "/upgrade", "/iam/", "/mcp/connect", "/ingest"):
        assert not any(forbidden_substr in p for p in paths), f"Write path leaked: {paths}"

    r_dsl = client.get("/integrations/dify/workflow-dsl", headers=hdr)
    assert r_dsl.status_code == 200
    dsl_body = r_dsl.json()
    assert dsl_body["available"] is True
    parsed_dsl = yaml.safe_load(dsl_body["yaml"])
    assert parsed_dsl["kind"] == "app"
    assert parsed_dsl["app"]["mode"] == "advanced-chat"
    node_ids = {n["id"] for n in parsed_dsl["workflow"]["graph"]["nodes"]}
    assert {"node_start", "node_classifier", "node_ext_kb_http", "node_write_escalation_tpl"} <= node_ids
    assert len(dsl_body["routing_boundary"]) >= 4

    adr11 = (PROJECT_ROOT / "docs" / "adr_workflow_vs_harness.md").read_text(encoding="utf-8")
    assert "ADR-11" in adr11 and "Dify" in adr11 and "/studio" in adr11

    for df_name in ("Dockerfile", "Dockerfile.distributed"):
        assert "COPY integrations ./integrations" in (PROJECT_ROOT / df_name).read_text(
            encoding="utf-8"
        )


def test_react_ts_studio_strict_csp_and_static_bundle_contracts() -> None:
    """验证 React + TypeScript Studio (/studio) 严格 CSP、零内联零外链静态产物与前端源码安全红线。"""
    import boardops.api.main as api_main

    studio_html_path = PROJECT_ROOT / "ui" / "static" / "studio" / "index.html"
    assert studio_html_path.exists(), "Built React+TS Studio bundle missing at ui/static/studio/index.html"
    html_text = studio_html_path.read_text(encoding="utf-8")

    # 1) 严格 CSP 静态扫描：零 inline style=、零 inline <script> 代码体、零外部 http(s) CDN 资源引用
    assert 'style="' not in html_text
    assert not re.search(r'(?:src|href)=["\']https?://', html_text, re.IGNORECASE)
    inline_scripts = re.findall(
        r"<script(?![^>]*\bsrc=)[^>]*>([\s\S]*?)</script>", html_text, re.IGNORECASE
    )
    assert not any(s.strip() for s in inline_scripts), "Studio index.html must not contain inline scripts"

    # 2) FastAPI /studio 路由响应头与静态资源加载验证
    client = TestClient(api_main.app)
    r_studio = client.get("/studio")
    assert r_studio.status_code == 200
    csp = r_studio.headers.get("content-security-policy", "")
    assert "script-src 'self'" in csp and "style-src 'self'" in csp and "frame-ancestors 'none'" in csp
    assert r_studio.headers.get("x-frame-options") == "DENY"
    assert r_studio.headers.get("x-content-type-options") == "nosniff"

    asset_urls = re.findall(r'(?:src|href)="(/static/studio/assets/[^"]+)"', html_text)
    assert len(asset_urls) >= 2, f"Expected compiled JS & CSS assets in studio HTML, got {asset_urls}"
    for asset_url in asset_urls:
        r_asset = client.get(asset_url)
        assert r_asset.status_code == 200, f"Studio asset unreachable: {asset_url}"

    # 3) web/src 源码安全红线（零 dangerouslySetInnerHTML、零 innerHTML、零内联 JSX style）
    ts_files = list((PROJECT_ROOT / "web" / "src").rglob("*.ts")) + list(
        (PROJECT_ROOT / "web" / "src").rglob("*.tsx")
    )
    assert len(ts_files) >= 10
    for fpath in ts_files:
        if "__tests__" in fpath.parts:
            continue
        code = fpath.read_text(encoding="utf-8")
        assert "dangerouslySetInnerHTML" not in code, f"Forbidden DOM XSS sink in {fpath}"
        assert ".innerHTML" not in code, f"Forbidden innerHTML in {fpath}"
        assert "style={{" not in code, f"Avoid inline JSX style in {fpath}"

    # 4) 统一 SPA 接管全部一级路由，旧版双前端文件彻底退役
    for spa_route in ("/", "/admin", "/studio", "/knowledge", "/logs", "/integrations"):
        r_route = client.get(spa_route)
        assert r_route.status_code == 200, f"Unified SPA route failed: {spa_route}"
        assert "script-src 'self'" in r_route.headers.get("content-security-policy", "")
    assert not (PROJECT_ROOT / "ui" / "admin.html").exists()
    assert not (PROJECT_ROOT / "ui" / "index.html").exists()
