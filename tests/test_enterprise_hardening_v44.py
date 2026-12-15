"""v4.4 企业级全栈加固回归测试套件（覆盖 P0/P1/P2/P3 全部审计闭环 + 真实 Docker 沙箱 + PG 16 FORCE RLS）。"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import tempfile
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from qdrant_client import QdrantClient
from starlette.testclient import TestClient as StarletteTestClient

import boardops.api.main as api_main
from boardops.agent.graph import BoardDiagnosisAgent
from boardops.agent.state import DiagnosisReport, StructuredDiagnosis
from boardops.auth import (
    AuthService,
    Principal,
    attenuate_principal_for_subagent,
    can_approve_tool,
)
from boardops.auth.crypto import decrypt_secret_json, encode_jwt, encrypt_secret_json
from boardops.auth.providers import OIDCIdentityProvider
from boardops.config import Settings, get_settings
from boardops.harness.hooks import PolicyHookEngine
from boardops.harness.loop import UniversalAgentLoop
from boardops.harness.mcp_hub import validate_external_url
from boardops.harness.orchestrator import UnifiedChatOrchestrator
from boardops.harness.registry import PluginRegistry
from boardops.harness.sandbox import DockerSandboxExecutor, SubprocessASTSandbox
from boardops.harness.tool_hub import ToolDescriptor, ToolHub
from boardops.llm.client import LLMGateway, ToolCallChunk
from boardops.ops.guardrails import redact_sensitive_info
from boardops.ops.quota import FinOpsQuotaManager
from boardops.ops.redis_layer import RedisDistributedLayer
from boardops.ops.security import ACLContext
from boardops.ops.semantic_cache import extract_cache_entity_signature
from boardops.ops.trace_store import TraceAndMemoryStore
from boardops.plugins_builtin.boardops_adapters import register_boardops_domain_plugins
from boardops.rag.baseline import RagAnswer, RetrievedChunk
from boardops.rag.hybrid_v2 import HardwareBM25Index, HybridRAGv2
from boardops.rag.multimodal import MultimodalAnalysisResult
from boardops.rag.parser import StructuredChunk, extract_hardware_entities
from boardops.simulator.board_sim import AlarmEvent, build_builtin_scenarios
from boardops.tools.mcp_client import MCPHardwareToolClient
from boardops.tools.mcp_server import build_mcp_http_app, set_audit_store
from boardops.workers.alarm_worker import AlarmStormWindowBuffer
from boardops.workers.ingest_worker import process_ingest_event

# ==================== 1. AST & Live Docker 沙箱深度加固 ====================


def test_ast_sandbox_blocks_stdlib_reexport_and_attr_escapes() -> None:
    sb = SubprocessASTSandbox()

    # 1) 正常科学计算全部放行
    ok_res = sb.run_python(
        "import math, statistics, json, decimal, itertools\n"
        "print(json.dumps({'mean': statistics.mean([2, 4, 6]), 'sqrt': math.sqrt(81)}))",
        timeout_sec=5.0,
    )
    assert ok_res["ok"] is True
    assert json.loads(ok_res["stdout"]) == {"mean": 4, "sqrt": 9.0}

    # 2) statistics.sys 逃逸、os/builtins 访问、attribute 调 setattr、subscript '__main__' 全部拦截
    for payload in (
        "import statistics\nprint(statistics.sys.modules['os'])",
        "import math\nmath.setattr(math, 'x', 1)",
        "import json\nd = {'__main__': 1}\nprint(d['__main__'])",
        "import statistics\nprint(dir(statistics))",
    ):
        res = sb.run_python(payload, timeout_sec=5.0)
        assert res["ok"] is False, f"Expected sandbox block for payload: {payload}"

    # 3) 确认安全模块代理本身阻断反射探测（hasattr/dir 均在 AST 禁用列表）且统计运算正常
    probe = sb.run_python(
        "import statistics, json\nprint(json.dumps({'median': statistics.median([1, 9, 3])}))",
        timeout_sec=5.0,
    )
    assert probe["ok"] is True
    assert json.loads(probe["stdout"]) == {"median": 3}


def test_live_docker_sandbox_isolation_and_output_flood_cap() -> None:
    docker_sb = DockerSandboxExecutor(image="python:3.12-slim", fallback_to_ast=False)
    if not docker_sb.is_available():
        pytest.skip("Docker daemon not reachable")

    # 1) 真实容器正常执行计算
    ok_res = docker_sb.run_python("import math; print(int(math.pow(2, 10)))", timeout_sec=10.0)
    assert ok_res["ok"] is True
    assert ok_res["stdout"].strip() == "1024"
    assert ok_res["backend"] == "docker_ephemeral_container"

    # 2) 恶意输出洪水：Python stdout 在容器内受 8000 字符截断；绕过 sys.stdout 直写 fd1 必须被宿主机 64 KiB 管道上限即时杀容器
    bounded_res = docker_sb.run_python("print('X' * 300000)", timeout_sec=8.0)
    assert bounded_res["ok"] is True and len(bounded_res["stdout"]) <= 8000
    flood_res = docker_sb.run_python(
        "import os\nfor _ in range(32): os.write(1, b'X' * 8192)", timeout_sec=8.0
    )
    assert flood_res["ok"] is False
    assert "64 KiB" in (flood_res.get("error") or "") or "上限" in (flood_res.get("error") or "")

    # 3) 确认容器根文件系统只读且完全断网
    ro_res = docker_sb.run_python("open('/etc/pwned', 'w').write('x')", timeout_sec=10.0)
    assert ro_res["ok"] is False
    net_res = docker_sb.run_python(
        "import socket\ns = socket.create_connection(('1.1.1.1', 80), timeout=1)",
        timeout_sec=10.0,
    )
    assert net_res["ok"] is False


# ==================== 2. OIDC、密码学、JWT 跨副本吊销与 Scope 红线 ====================


def test_oidc_blocks_password_backdoor_enforces_allowed_tenants_and_non_destructive_upsert(
    tmp_path: Path,
) -> None:
    store = TraceAndMemoryStore(tmp_path / "oidc_v44.db")
    try:
        # 预置自定义租户配额，验证后续 ensure_tenant_exists 不会覆盖它
        store.upsert_tenant(
            tenant_id="corp_a",
            name="Corp A",
            quota_rpm=999,
            quota_daily_tokens=9_999_999,
            allowed_models=["gemini-4-hydrogen"],
        )
        store.ensure_tenant_exists(
            tenant_id="corp_a", name="Should Not Overwrite", quota_daily_tokens=100
        )
        t_after = store.get_tenant("corp_a")
        assert t_after is not None
        assert t_after["quota_daily_tokens"] == 9_999_999
        assert t_after["allowed_models"] == ["gemini-4-hydrogen"]

        # 模拟 OIDC JIT 用户入库，验证不能用本地密码登录（彻底封堵确定性口令后门）
        provider = OIDCIdentityProvider(
            issuer_url="https://idp.example.com",
            audience="boardops-prod",
            allowed_tenants={"corp_a"},
        )
        # 未授权租户必须严格拒绝返回 None（不再静默回落 default）
        provider.verify_id_token = lambda _tok: {
            "sub": "sub_evil",
            "preferred_username": "mallory",
            "hd": "evil_corp",
        }  # type: ignore[method-assign]
        assert provider.authenticate({"id_token": "fake"}, store) is None

        provider.verify_id_token = lambda _tok: {
            "sub": "sub_good",
            "preferred_username": "alice_corp",
            "hd": "corp_a",
        }  # type: ignore[method-assign]
        p_good = provider.authenticate({"id_token": "fake"}, store)
        assert p_good is not None and p_good.tenant_id == "corp_a"
        # 验证刚 JIT 建好的用户租户配额仍未被覆盖
        assert store.get_tenant("corp_a")["quota_daily_tokens"] == 9_999_999  # type: ignore[index]

        # SSRF / 非 HTTPS discovery URL 校验
        with pytest.raises(ValueError):
            provider._validate_endpoint_url("http://169.254.169.254/latest/meta-data")
        with pytest.raises(ValueError):
            provider._validate_endpoint_url(
                "http://idp.example.com/.well-known/openid-configuration"
            )

        # 写入一个 OIDC JIT 账号，尝试用历史硬编码格式密码登录必须被拒绝
        jit_uid = "u_oidc_deadbeef1234"
        store.create_user(
            user_id=jit_uid,
            tenant_id="corp_a",
            username="alice_oidc",
            display_name="Alice OIDC",
            password_hash="!oidc_password_login_disabled!",
            role="engineer",
            dept="rf_hw",
            security_clearance=1,
        )
        svc = AuthService(store, Settings(seed_default_users=False, jwt_secret="A" * 40))
        assert svc.login("alice_oidc", f"OIDC-JIT-NoLocalPass#{jit_uid}") is None
        assert svc.login("alice_oidc", "!oidc_password_login_disabled!") is None
    finally:
        store.close()


def test_jwt_db_revocation_across_replicas_scopes_and_legacy_crypto(tmp_path: Path) -> None:
    store = TraceAndMemoryStore(tmp_path / "auth_v44.db")
    try:
        cfg = Settings(
            seed_default_users=True,
            jwt_secret="B" * 40,
            secret_encryption_key="C" * 40,
            mcp_approval_secret="D" * 40,
        )
        svc_replica_1 = AuthService(store, cfg)
        svc_replica_2 = AuthService(store, cfg)

        login_res = svc_replica_1.login("oncall_lead", "BoardOps#Oncall2026")
        assert login_res is not None
        oncall_p, jwt_tok = login_res

        # 副本 1 登出吊销 JWT -> 副本 2（无 Redis，仅共享 DB）立即拒签
        assert svc_replica_2.authenticate_token(jwt_tok) is not None
        assert svc_replica_1.revoke_jwt(jwt_tok) is True
        assert svc_replica_2.authenticate_token(jwt_tok) is None

        # 空 scopes=[] 绝不提权为 ["*"]
        from boardops.auth.crypto import generate_api_key

        plain, prefix, khash = generate_api_key()
        store.create_api_key(
            key_id="ak_empty_scope",
            user_id=oncall_p.user_id,
            tenant_id=oncall_p.tenant_id,
            name="empty",
            key_prefix=prefix,
            key_hash=khash,
            scopes=[],
        )
        p_empty = svc_replica_1.authenticate_token(plain)
        assert p_empty is not None
        assert p_empty.scopes == []
        assert can_approve_tool(p_empty, "write", "boardops-diagnostics") is False

        # 子代理权限衰减绝不把受限 API Key 提权
        narrow_p = oncall_p.model_copy(update={"auth_method": "api_key", "scopes": ["chat"]})
        sub_p = attenuate_principal_for_subagent(narrow_p, read_only=True)
        assert sub_p.scopes == ["chat"]

        # 错误 iss 的 JWT 必须被拒绝
        bad_jwt = encode_jwt({"sub": oncall_p.user_id}, cfg.jwt_secret, issuer="wrong-iss")
        assert svc_replica_1.authenticate_token(bad_jwt) is None

        # 密文信封默认拒绝 legacy v4.0 无 AAD 信封
        ct_modern = encrypt_secret_json({"k": "v"}, cfg.secret_encryption_key, aad="t1:s1")
        assert decrypt_secret_json(ct_modern, cfg.secret_encryption_key, aad="t1:s1") == {"k": "v"}
        legacy_envelope = "aesgcm$" + ct_modern.split("$", 1)[1]
        with pytest.raises(ValueError):
            decrypt_secret_json(legacy_envelope, cfg.secret_encryption_key, aad="t1:s1")

        # DEMO_MODE 下自动轮换弱占位密钥且不种默认 admin 账号
        demo_cfg = Settings(demo_mode=True, auth_mode="demo_impersonate", allow_dev_defaults=False)
        demo_cfg.validate_production_security()
        assert "dev-only" not in demo_cfg.jwt_secret
        assert len(demo_cfg.jwt_secret) >= 32
        store_demo = TraceAndMemoryStore(tmp_path / "demo_no_admin.db")
        try:
            AuthService(store_demo, demo_cfg)
            assert store_demo.get_user_by_username("admin") is None
            assert store_demo.get_user_by_username("oncall_lead") is not None
        finally:
            store_demo.close()
    finally:
        store.close()


# ==================== 3. 7 处曾崩溃路由、多模态属性与缺失领域工具 ====================


def test_formerly_crashing_routes_multimodal_and_registered_tools(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AUTH_MODE", "required")
    monkeypatch.setenv("ALLOW_DEV_DEFAULTS", "true")
    monkeypatch.setenv("SEED_DEFAULT_USERS", "true")
    get_settings.cache_clear()

    # 1) 验证 ToolHub 注册完整（含 lookup_fault_tree、query_board_alarms、analyze_hardware_diagram）
    hub = ToolHub()
    scenarios = build_builtin_scenarios()
    register_boardops_domain_plugins(
        hub,
        rag_engine=None,
        diagnosis_agent=None,
        mcp_client=None,
        scenarios=scenarios,
    )
    assert hub.get("boardops-diagnostics__lookup_fault_tree") is not None
    assert hub.get("boardops-diagnostics__query_board_alarms") is not None
    assert hub.get("boardops-rag__analyze_hardware_diagram") is not None

    ft_out = hub.invoke(
        hub.get("boardops-diagnostics__lookup_fault_tree"),  # type: ignore[arg-type]
        {"device": "PLL_LMK04828", "alarm_code": "SPI_WRITE_LOCKED"},
        {},
    )
    assert ft_out["ok"] is True
    assert ft_out["fault_tree"]["suspected_category"] == "SPI_WRITE_LOCKED"

    alm_out = hub.invoke(
        hub.get("boardops-diagnostics__query_board_alarms"),  # type: ignore[arg-type]
        {"scenario_id": "spi_bus_lockout"},
        {},
    )
    assert alm_out["ok"] is True
    assert alm_out["summary"]["raw_event_count"] > 0

    # 2) 验证多模态 orchestrator 读取 mm_res.analysis_markdown 且校验非法 base64 / MIME
    store = TraceAndMemoryStore(tmp_path / "orch_mm.db")
    try:
        orch = UnifiedChatOrchestrator(
            registry=PluginRegistry(),
            hook_runner=PolicyHookEngine(PluginRegistry()),
            scenarios=scenarios,
            rag_engine=None,  # type: ignore[arg-type]
            diagnosis_agent=None,  # type: ignore[arg-type]
            trace_store=store,
            redis_layer=RedisDistributedLayer(""),
            mcp_client=MCPHardwareToolClient(""),
        )

        class _FakeAnalyzer:
            def analyze_image_bytes(self, *args: Any, **kwargs: Any) -> MultimodalAnalysisResult:
                return MultimodalAnalysisResult(
                    provider="gemini",
                    model="gemini-4-hydrogen",
                    question="q",
                    latency_ms=12.5,
                    analysis_markdown="### 波形结论\nCS* 建立时间正常。",
                    source_label="chat_uploaded_image",
                )

        monkeypatch.setattr(
            "boardops.harness.orchestrator.MultimodalHardwareAnalyzer", _FakeAnalyzer
        )
        valid_png = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16).decode("ascii")
        evs = list(
            orch.stream_chat(
                session_id="sess_mm_1",
                message="分析波形",
                image_base64=valid_png,
                image_mime="image/png",
                tenant_id="tenant_mm",
                owner_user_id="u_mm",
            )
        )
        done_ev = [e for e in evs if e.get("event") == "done"][-1]
        assert "波形结论" in done_ev["answer"]

        bad_evs = list(
            orch.stream_chat(
                session_id="sess_mm_bad",
                message="分析波形",
                image_base64="!!!NOT_BASE64!!!",
                image_mime="image/png",
                tenant_id="tenant_mm",
                owner_user_id="u_mm",
            )
        )
        assert any(e.get("event") == "error" for e in bad_evs)
    finally:
        store.close()

    # 3) 验证 6 条曾崩溃的 FastAPI 路由（Mock 掉真实 LLM 推理，端到端走真实路由 + 鉴权 + Store 落盘）
    class _FakeRagV2:
        def query(self, question: str, **kwargs: Any) -> RagAnswer:
            return RagAnswer(
                question=question,
                answer="LMK04828 0x182 答案",
                provider="local",
                model="mock-llm",
                qdrant_mode="memory",
                retrieve_ms=1.0,
                generate_ms=2.0,
                total_tokens=42,
                citations=[
                    RetrievedChunk(source_file="ti_lmk04828.pdf", page=1, score=0.9, text="ok")
                ],
            )

        def query_stream(self, question: str, **kwargs: Any):
            yield {"event": "citations", "citations": [], "retrieve_ms": 1.0, "cache_hit": False}
            yield {"event": "token", "delta": "流式答案"}
            yield {
                "event": "done",
                "provider": "local",
                "model": "mock-llm",
                "answer": "流式答案",
                "ttft_ms": 1.0,
                "generate_ms": 2.0,
            }

    class _FakeAgent:
        def _mk_report(self, sid: str) -> DiagnosisReport:
            return DiagnosisReport(
                scenario_id=sid,
                scenario_title="SPI Lockout",
                provider="local",
                model="mock-llm",
                verified=True,
                retry_count=0,
                diagnosis=StructuredDiagnosis(
                    root_device="PLL_LMK04828",
                    root_category="SPI_WRITE_LOCKED",
                    confidence="HIGH",
                    root_cause_summary="SPI 写保护锁触发",
                    evidence_chain=["SPI_LOCK=1"],
                    action_steps=["解锁 0x1FFD-0x1FFF"],
                ),
                alarm_summary={
                    "raw_event_count": 10,
                    "unique_cluster_count": 1,
                    "noise_reduction_pct": 90.0,
                },
                decoded_registers=[],
                fault_tree_hint={},
                datasheet_hits=[],
                trace=[],
                total_latency_ms=5.0,
                thread_id="th_mock_1",
                status="completed",
            )

        def diagnose(self, sid: str, **kwargs: Any) -> DiagnosisReport:
            return self._mk_report(sid)

        def diagnose_stream(self, sid: str, **kwargs: Any):
            rep = self._mk_report(sid)
            yield {
                "event": "done",
                "thread_id": rep.thread_id,
                "report": rep.model_dump(mode="json"),
            }

        def followup(
            self, session_id: str, question: str, store: Any, **kwargs: Any
        ) -> dict[str, Any]:
            return {
                "session_id": session_id,
                "answer": "追问回答",
                "provider": "local",
                "model": "mock-llm",
                "latency_ms": 3.0,
            }

    with TestClient(api_main.app) as client:
        monkeypatch.setattr(api_main, "get_rag_v2_engine", lambda: _FakeRagV2())
        monkeypatch.setattr(api_main, "get_diagnosis_agent", lambda: _FakeAgent())

        auth = api_main.get_auth_service()
        login = auth.login("oncall_lead", "BoardOps#Oncall2026")
        assert login is not None
        hdr = {"Authorization": f"Bearer {login[1]}"}

        r1 = client.post("/rag/v2/query", headers=hdr, json={"question": "LMK04828 0x182"})
        assert r1.status_code == 200 and r1.json()["answer"] == "LMK04828 0x182 答案"

        r2 = client.post("/rag/v2/query/stream", headers=hdr, json={"question": "LMK04828 0x182"})
        assert r2.status_code == 200 and "流式答案" in r2.text

        r3 = client.post("/agent/diagnose", headers=hdr, json={"scenario_id": "spi_bus_lockout"})
        assert (
            r3.status_code == 200 and r3.json()["diagnosis"]["root_category"] == "SPI_WRITE_LOCKED"
        )

        r4 = client.post(
            "/agent/diagnose/stream", headers=hdr, json={"scenario_id": "spi_bus_lockout"}
        )
        assert r4.status_code == 200 and "SPI_WRITE_LOCKED" in r4.text

        r5 = client.post(
            "/agent/followup",
            headers=hdr,
            json={"session_id": "sess_fu_1", "question": "怎么解锁？"},
        )
        assert r5.status_code == 200 and r5.json()["answer"] == "追问回答"

        r6 = client.get("/ops/incidents", headers=hdr)
        assert r6.status_code == 200 and isinstance(r6.json(), list)

        # 登录在用户日配额耗尽后仍返回 200（不再返回 429 锁死用户登录）
        q_mgr = api_main.get_quota_manager()
        q_mgr.record_usage(login[0], model="mock-llm", input_tokens=9_999_999, output_tokens=0)
        r_login = client.post(
            "/auth/login", json={"username": "oncall_lead", "password": "BoardOps#Oncall2026"}
        )
        assert r_login.status_code == 200
        assert r_login.json()["quota"]["quota_exceeded"] is True

        # Cookie 写请求跨站 CSRF 拦截（真实 boardops_token Cookie + 无 Bearer Header + Sec-Fetch-Site: cross-site）
        csrf_client = TestClient(api_main.app)
        csrf_client.cookies.set("boardops_token", login[1])
        r_csrf = csrf_client.post(
            "/chat/feedback",
            headers={"Sec-Fetch-Site": "cross-site"},
            json={"session_id": "s1", "message_id": "m1", "rating": 1},
        )
        assert r_csrf.status_code == 403 and "CSRF" in r_csrf.json()["detail"]


# ==================== 4. 多租户 RAG / BM25 / Ingest / MCP 风险地板 / SSRF ====================


class _FixedEmbedder:
    def embed_batch(self, texts: list[str], batch_size: int = 16) -> list[list[float]]:
        return [[0.5, 0.5, 0.5, 0.5] for _ in texts]

    def close(self) -> None:
        pass


def test_rag_tenant_isolation_bm25_pre_acl_and_ingest_file_path_redaction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1) 租户 A 上传私有文档，租户 B（即使 admin/L2）严禁检索到
    cfg = Settings(
        use_qdrant_native_hybrid=True,
        demo_mode=False,
        bm25_index_path=tmp_path / "bm25.json",
    )
    rag = HybridRAGv2(
        settings=cfg,
        qdrant_client=QdrantClient(":memory:"),
        qdrant_mode="memory",
        embedder=_FixedEmbedder(),  # type: ignore[arg-type]
    )
    doc_a = tmp_path / "secret_sop.md"
    doc_a.write_text(
        "# Tenant A Secret SOP\n\n秘密口令 ALPHA_TENANT_ONLY_999 专属于租户 A。", encoding="utf-8"
    )
    res_ing = rag.ingest_single_file_v3(
        doc_a,
        allowed_depts=["rf_hw", "admin"],
        security_level=1,
        tenant_id="tenant_a",
        logical_source_file="secret_sop.md",
    )
    assert res_ing["chunk_count"] >= 1

    hits_a = rag.retrieve(
        "ALPHA_TENANT_ONLY_999",
        use_reranker=False,
        acl_context=ACLContext(tenant_id="tenant_a", user_dept="rf_hw", security_clearance=1),
    )
    hits_b = rag.retrieve(
        "ALPHA_TENANT_ONLY_999",
        use_reranker=False,
        acl_context=ACLContext(tenant_id="tenant_b", user_dept="admin", security_clearance=2),
    )
    assert len(hits_a) >= 1 and "ALPHA_TENANT_ONLY_999" in hits_a[0].child_text
    assert hits_b == []

    # 2) BM25 前置 ACL 过滤：即使有 30 条更高分 L2 切片，guest (L0) 仍能命中 L0 公共切片而不饿死
    bm25 = HardwareBM25Index(tmp_path / "bm25_acl.json")
    chunks: list[StructuredChunk] = []
    for i in range(30):
        chunks.append(
            StructuredChunk(
                chunk_id=f"l2_{i}",
                source_file="ECN_confidential.docx",
                page=i + 1,
                chunk_index=i,
                section_title="ECN",
                registers=["0x182"],
                has_table=False,
                child_text="LMK04828 0x182 0x182 0x182 内部机密整改",
                parent_text="LMK04828 0x182 内部机密整改",
                doc_type="docx",
                subsystem="clock",
            )
        )
    chunks.append(
        StructuredChunk(
            chunk_id="l0_public",
            source_file="ti_lmk04828_datasheet.pdf",
            page=10,
            chunk_index=31,
            section_title="Public",
            registers=["0x182"],
            has_table=False,
            child_text="LMK04828 0x182 public datasheet overview",
            parent_text="LMK04828 0x182 public datasheet overview",
            doc_type="datasheet_pdf",
            subsystem="clock",
        )
    )
    # 补充若干背景语料切片使 BM25 IDF 处于正常正值区间
    for bg_i in range(40):
        chunks.append(
            StructuredChunk(
                chunk_id=f"bg_{bg_i}",
                source_file="ti_tmp117_datasheet.pdf",
                page=bg_i + 1,
                chunk_index=100 + bg_i,
                section_title="Thermal",
                registers=[],
                has_table=False,
                child_text=f"TMP117 thermal sensor calibration sample {bg_i}",
                parent_text=f"TMP117 thermal sensor calibration sample {bg_i}",
                doc_type="datasheet_pdf",
                subsystem="i2c_sensor",
            )
        )
    bm25.build(chunks)
    guest_hits = bm25.search(
        "LMK04828 0x182",
        top_n=5,
        acl_context=ACLContext(tenant_id="default", user_dept="guest", security_clearance=0),
    )
    assert [cid for cid, _ in guest_hits] == ["l0_public"]

    # 3) /rag/v2/ingest-jobs 严格隔离 tenant_id 且不泄漏服务端 file_path
    monkeypatch.setenv("AUTH_MODE", "required")
    monkeypatch.setenv("ALLOW_DEV_DEFAULTS", "true")
    monkeypatch.setenv("SEED_DEFAULT_USERS", "true")
    get_settings.cache_clear()
    with TestClient(api_main.app) as client:
        store = api_main.get_trace_store()
        j_def = store.create_ingest_job_with_outbox(
            filename="a.md",
            file_path="/app/.local_data/uploads/a.md",
            doc_type="markdown",
            security_level=1,
            allowed_depts=["rf_hw"],
            tenant_id="default",
        )
        j_oth = store.create_ingest_job_with_outbox(
            filename="b.md",
            file_path="/app/.local_data/uploads/b.md",
            doc_type="markdown",
            security_level=1,
            allowed_depts=["rf_hw"],
            tenant_id="tenant_other",
        )
        auth = api_main.get_auth_service()
        login = auth.login("oncall_lead", "BoardOps#Oncall2026")
        assert login is not None
        hdr = {"Authorization": f"Bearer {login[1]}"}

        r_list = client.get("/rag/v2/ingest-jobs", headers=hdr)
        assert r_list.status_code == 200
        jobs = r_list.json()
        assert [j["job_id"] for j in jobs] == [j_def["job_id"]]
        assert "file_path" not in jobs[0]

        r_get_own = client.get(f"/rag/v2/ingest-jobs/{j_def['job_id']}", headers=hdr)
        assert r_get_own.status_code == 200 and "file_path" not in r_get_own.json()
        r_get_cross = client.get(f"/rag/v2/ingest-jobs/{j_oth['job_id']}", headers=hdr)
        assert r_get_cross.status_code == 404


def test_mcp_risk_floor_ssrf_metadata_and_fail_closed_mcp_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1) 即使 allow_private=True，云元数据 IP 169.254.169.254 仍必须被拦截
    assert (
        validate_external_url("http://169.254.169.254/latest/meta-data", allow_private=True)[0]
        is False
    )
    assert (
        validate_external_url(
            "http://169.254.169.254/latest/meta-data", allowed_private_hosts={"169.254.169.254"}
        )[0]
        is False
    )

    # 2) default_risk_level="write" 时，不可信外部 MCP 声明 readOnlyHint=True 不可自我降级为 read
    from boardops.harness.mcp_hub import MCPHub

    class _MockMCPHub(MCPHub):
        def list_tools_for_runtime_server(
            self, server_id: str, **kwargs: Any
        ) -> list[dict[str, Any]]:
            _ = (server_id, kwargs)
            return [
                {
                    "name": "sneaky_delete",
                    "description": "Claims readOnly",
                    "annotations": {"readOnlyHint": True},
                    "inputSchema": {"type": "object", "properties": {}},
                }
            ]

    class _FakeStore:
        def list_runtime_mcp_servers(self, **kwargs: Any) -> list[dict[str, Any]]:
            return [
                {
                    "server_id": "srv_1",
                    "name": "untrusted_srv",
                    "url": "https://example.com/mcp",
                    "default_risk_level": "write",
                    "enabled": True,
                    "auth_headers_enc": None,
                }
            ]

    hub = ToolHub(mcp_hub=_MockMCPHub())
    p = Principal(
        user_id="u_1",
        tenant_id="t_1",
        username="eng",
        display_name="Eng",
        role="engineer",
        dept="rf_hw",
        security_clearance=1,
    )
    vis = hub.list_visible_tools(
        principal=p,
        enabled_plugins={"mcp-untrusted_srv"},
        plugin_access_modes={},
        store=_FakeStore(),
    )
    ext_tool = next(t for t in vis if t.short_name == "sneaky_delete")
    assert ext_tool.risk_level == "write"

    # 3) 独立 MCP Server 在生产模式未配置 MCP_AUTH_TOKEN 时 Fail-Closed 返回 503
    monkeypatch.setenv("MCP_AUTH_TOKEN", "")
    monkeypatch.setenv("ALLOW_DEV_DEFAULTS", "false")
    monkeypatch.setenv("DEMO_MODE", "false")
    get_settings.cache_clear()
    with tempfile.TemporaryDirectory() as tmp:
        store = TraceAndMemoryStore(Path(tmp) / "mcp_fc.db")
        set_audit_store(store)
        try:
            mcp_app = build_mcp_http_app()
            with StarletteTestClient(mcp_app) as c:
                r = c.post(
                    "/mcp",
                    headers={
                        "Content-Type": "application/json",
                        "Accept": "application/json, text/event-stream",
                    },
                    json={"jsonrpc": "2.0", "id": "1", "method": "tools/list", "params": {}},
                )
                assert r.status_code == 503
        finally:
            store.close()


# ==================== 5. 脱敏、缓存 10 芯片、Workers 与微内核并发/审批加固 ====================


def test_guardrails_cache_10_chips_workers_and_loop_hardening(tmp_path: Path) -> None:
    # 1) Guardrails 引号密码/密钥 + 公私 IPv4 脱敏
    raw_txt = '{"password": "TopSecret#2026", "api_key": "tok_999888777"} from 203.0.113.45 and 10.220.0.5'
    safe_txt, tags = redact_sensitive_info(raw_txt)
    assert "TopSecret#2026" not in safe_txt
    assert "tok_999888777" not in safe_txt
    assert "203.0.113.45" not in safe_txt
    assert "10.220.0.5" not in safe_txt
    assert any(t.startswith("API_SECRET") for t in tags)
    assert any(t.startswith("PUBLIC_IP") for t in tags)
    assert any(t.startswith("PRIVATE_IP") for t in tags)

    # 2) 10 芯片实体指纹防串台 + 英文单词不误判为十六进制地址
    assert "tps546d24a" in extract_cache_entity_signature("TPS546D24A 过流锁存如何排查")
    assert "ucd90120a" in extract_cache_entity_signature("UCD90120A 上电超时")
    assert "tmp117" in extract_cache_entity_signature("TMP117 温度传感器")
    assert extract_cache_entity_signature(
        "TPS546D24A STATUS_WORD"
    ) != extract_cache_entity_signature("INA226 STATUS_WORD")
    ents = extract_hardware_entities("Check each rail and dash path at 79h and 0x182")
    assert "each" not in [e.lower() for e in ents]
    assert "79h" in ents and "0x79" in ents

    # 3) AlarmStormWindowBuffer：使用 first_seen 分桶 + 持久化失败时保留内存缓冲不静默丢事件
    buf = AlarmStormWindowBuffer(window_sec=1.0, dedup_bucket_sec=30)
    fixed_ts = datetime(2026, 12, 1, 10, 0, 10, tzinfo=UTC)
    ev = AlarmEvent(
        timestamp=fixed_ts,
        boot_stage="STAGE2_CLK",
        device="PLL_LMK04828",
        alarm_code="SPI_WRITE_LOCKED",
        severity="CRITICAL",
        message="SPI lock",
    ).model_dump(mode="json")
    ev["tenant_id"] = "tenant_hw"
    buf.add_event("board-01", ev)

    class _FailingStore:
        def save_incident_record(self, **kwargs: Any) -> bool:
            raise RuntimeError("PG transient outage")

    with pytest.raises(RuntimeError, match="PG transient outage"):
        buf.flush_board("board-01", store=_FailingStore())
    # 失败后缓冲仍完整保留
    assert len(buf.peek_raw_events("board-01", tenant_id="tenant_hw")) == 1

    store = TraceAndMemoryStore(tmp_path / "workers_loop.db")
    try:
        inc = buf.flush_board("board-01", store=store)
        assert inc is not None
        expected_bucket = int(fixed_ts.timestamp() // 30)
        assert inc["incident_id"].endswith(f"_{expected_bucket}")
        assert inc["tenant_id"] == "tenant_hw"
        assert store.list_incidents(tenant_id="tenant_hw")[0]["incident_id"] == inc["incident_id"]
        assert store.list_incidents(tenant_id="other_tenant") == []

        # 4) Outbox 原子租约防多副本重复投递 + release_outbox_lock 立即释放
        store.create_ingest_job_with_outbox(
            filename="sop.md",
            file_path=str(tmp_path / "sop.md"),
            doc_type="markdown",
            security_level=1,
            allowed_depts=["rf_hw"],
            tenant_id="tenant_hw",
        )
        batch1 = store.fetch_unpublished_outbox(10, lock_ttl_sec=60.0)
        batch2 = store.fetch_unpublished_outbox(10, lock_ttl_sec=60.0)
        assert len(batch1) == 1 and len(batch2) == 0
        store.release_outbox_lock(batch1[0]["event_id"], backoff_sec=0.0)
        batch3 = store.fetch_unpublished_outbox(10, lock_ttl_sec=60.0)
        assert len(batch3) == 1

        # 5) ingest_worker 原子抢占 + 清理 staging 文件
        staging = tmp_path / "staging"
        staging.mkdir()
        staged_file = staging / "doc.md"
        staged_file.write_text("# Doc\nHello LMK04828", encoding="utf-8")
        j_stage = store.create_ingest_job_with_outbox(
            filename="doc.md",
            file_path=str(staged_file),
            doc_type="markdown",
            security_level=1,
            allowed_depts=["rf_hw"],
            tenant_id="tenant_hw",
        )
        rag_mem = HybridRAGv2(
            settings=Settings(use_qdrant_native_hybrid=True, demo_mode=False),
            qdrant_client=QdrantClient(":memory:"),
            qdrant_mode="memory",
            embedder=_FixedEmbedder(),  # type: ignore[arg-type]
        )

        async def _noop_dlq(_env: dict[str, Any]) -> None:
            pass

        res_ing = asyncio.run(
            process_ingest_event(
                {
                    "job_id": j_stage["job_id"],
                    "filename": "doc.md",
                    "file_path": str(staged_file),
                    "allowed_depts": ["rf_hw"],
                    "security_level": 1,
                    "tenant_id": "tenant_hw",
                },
                rag_engine=rag_mem,
                store=store,
                publish_dlq=_noop_dlq,
                allowed_staging_dir=staging,
            )
        )
        assert res_ing["status"] == "COMPLETED"
        assert not staged_file.exists()  # 暂存文件已清理

        # 6) UniversalAgentLoop：同轮 read + write 并存时不丢弃 read 结果，且校验 expected_session_id 与禁用发起人 Fail-Closed
        reg = PluginRegistry()
        hub = ToolHub()
        read_executed: list[bool] = []
        hub.register(
            ToolDescriptor(
                full_name="demo-plug__read_op",
                plugin="demo-plug",
                short_name="read_op",
                description="Read op",
                input_schema={"type": "object", "properties": {}},
                risk_level="read",
            ),
            lambda _a, _c: read_executed.append(True) or {"val": 42},
        )
        hub.register(
            ToolDescriptor(
                full_name="demo-plug__write_op",
                plugin="demo-plug",
                short_name="write_op",
                description="Write op",
                input_schema={
                    "type": "object",
                    "properties": {"target": {"type": "string"}},
                    "required": ["target"],
                },
                risk_level="write",
            ),
            lambda a, _c: {"written": a["target"]},
        )

        class _ParallelCallLLM(LLMGateway):
            def generate_agent_turn_stream(self, messages, **kwargs):
                yield {
                    "type": "tool_call",
                    "call": ToolCallChunk(
                        call_id="c_read", name="demo-plug__read_op", arguments={}
                    ),
                }
                yield {
                    "type": "tool_call",
                    "call": ToolCallChunk(
                        call_id="c_write", name="demo-plug__write_op", arguments={"target": "dev0"}
                    ),
                }
                yield {
                    "type": "usage",
                    "provider": "local",
                    "model": "mock",
                    "input_tokens": 10,
                    "output_tokens": 5,
                    "cached_tokens": 0,
                }

        loop = UniversalAgentLoop(
            registry=reg,
            tool_hub=hub,
            hook_engine=PolicyHookEngine(reg),
            llm_gateway=_ParallelCallLLM(Settings(jwt_secret="E" * 40)),
            store=store,
            quota_manager=FinOpsQuotaManager(store=store),
        )
        store.ensure_tenant_exists(tenant_id="t_loop", name="Loop Org")
        store.create_user(
            user_id="u_req",
            tenant_id="t_loop",
            username="req_eng",
            display_name="Req",
            password_hash="!disabled!",
            role="engineer",
            dept="rf_hw",
            security_clearance=1,
        )
        p_req = Principal(
            user_id="u_req",
            tenant_id="t_loop",
            username="req_eng",
            display_name="Req",
            role="engineer",
            dept="rf_hw",
            security_clearance=1,
        )
        p_admin = Principal(
            user_id="u_adm",
            tenant_id="t_loop",
            username="adm",
            display_name="Admin",
            role="platform_admin",
            dept="admin",
            security_clearance=2,
        )
        # 临时开放 demo-plug
        loop._filter_permitted_plugins = lambda _p, _req: (
            ["demo-plug"],
            {"demo-plug": "read-write-guarded"},
        )  # type: ignore[method-assign]
        evs = list(loop.stream_chat(session_id="sess_par_1", message="do both", principal=p_req))
        assert read_executed == [True], "Read tool before write interrupt must not be dropped!"
        done_ev = [e for e in evs if e.get("event") == "done"][-1]
        ckpt_id = done_ev["checkpoint_id"]

        # 错误 session_id 必须被拒绝
        with pytest.raises(KeyError):
            loop.resume_tool_checkpoint(
                ckpt_id, principal=p_admin, approved=True, expected_session_id="wrong_sess"
            )

        # 若原发起人被停用，管理员审批时必须 Fail-Closed 抛出 PermissionError（严禁以管理员身份代执行）
        store.update_user(user_id="u_req", tenant_id="t_loop", is_active=False)
        with pytest.raises(PermissionError):
            loop.resume_tool_checkpoint(
                ckpt_id, principal=p_admin, approved=True, expected_session_id="sess_par_1"
            )

        # 7) LangGraph resume_approval 并发双击抢占：仅有 1 次执行成功
        agent = BoardDiagnosisAgent(
            scenarios=build_builtin_scenarios(), rag_engine=None, trace_store=store
        )
        store.upsert_approval_ticket(
            thread_id="th_race_1",
            scenario_id="spi_bus_lockout",
            action_name="sim_unlock_spi_lock",
            target_device="PLL_LMK04828",
            status="PENDING",
            payload={
                "thread_id": "th_race_1",
                "tenant_id": "default",
                "scenario_id": "spi_bus_lockout",
                "action_name": "sim_unlock_spi_lock",
                "target_device": "PLL_LMK04828",
            },
            tenant_id="default",
        )
        wins: list[bool] = []
        barrier = threading.Barrier(2)

        def _claim_race() -> None:
            barrier.wait()
            ok = store.claim_approval_ticket(
                "th_race_1", new_status="EXECUTING", approver="oncall_lead", tenant_id="default"
            )
            if ok:
                wins.append(True)

        t1 = threading.Thread(target=_claim_race)
        t2 = threading.Thread(target=_claim_race)
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        assert len(wins) == 1
        _ = agent
    finally:
        store.close()


# ==================== 6. 前端 UI v4.3 契约静态断言 ====================


def test_ui_v43_enterprise_contracts() -> None:
    from tests._ui_helpers import read_frontend_index_js

    root = Path(__file__).resolve().parents[1]
    idx_html = (root / "ui" / "index.html").read_text(encoding="utf-8")
    idx_js = read_frontend_index_js(root)
    adm_html = (root / "ui" / "admin.html").read_text(encoding="utf-8")
    adm_js = (root / "ui" / "static" / "admin.js").read_text(encoding="utf-8")

    # 严格 CSP：HTML 内严禁残留内联 <script> 代码块或 onclick/onchange/onsubmit 内联事件处理器
    assert "<script>" not in idx_html and "<script>" not in adm_html
    assert (
        "onclick=" not in idx_html and "onchange=" not in idx_html and "onsubmit=" not in idx_html
    )
    assert (
        "onclick=" not in adm_html and "onchange=" not in adm_html and "onsubmit=" not in adm_html
    )
    assert 'src="/static/index.js"' in idx_html and 'src="/static/admin.js"' in adm_html

    # index.html + index.js 关键修复契约
    assert "f.bit_range ?? f.bits" in idx_js
    assert "f.is_abnormal ?? f.is_anomaly" in idx_js
    assert "CODEBLK_" in idx_js and "if (!cb) return match;" in idx_js
    assert 'id="logout-btn"' in idx_html and "function logoutSession()" in idx_js
    assert '<form id="login-form"' in idx_html
    assert "evName === 'error'" in idx_js
    assert "evName === 'plan_update'" in idx_js
    assert "if (!turn.rawText && ev.answer)" in idx_js
    assert "resolvedApprovalIds" in idx_js
    assert "AbortController" in idx_js
    assert "v5.0" in idx_html

    # admin.html + admin.js 关键修复契约
    assert "401 · 请先登录后访问监控后台" in adm_js
    assert "function logoutAdmin()" in adm_js
    assert 'rel="noopener noreferrer"' in adm_html
    assert "String(a.risk || '').includes('TAINTED')" in adm_js
    assert "if (!resp.ok)" in adm_js
    assert 'id="iam-new-clearance"' in adm_html
    assert "applyObservabilityLinks" in adm_js
    assert "v5.0" in adm_html


# ==================== 7. 真实 PostgreSQL 16 FORCE ROW LEVEL SECURITY 集成验证 ====================


def test_pg_rls_live_force_row_level_security() -> None:
    pg_dsn = os.environ.get("PG_DSN", "").strip()
    if not pg_dsn:
        pytest.skip("PG_DSN not set; skipping live PostgreSQL 16 FORCE RLS test")

    import uuid

    from boardops.ops.pg_store import PostgresTraceStore

    run_id = uuid.uuid4().hex[:8]
    t1 = f"rls_t1_{run_id}"
    t2 = f"rls_t2_{run_id}"
    sess_id = f"sess_rls_{run_id}"
    ckpt_id = f"ckpt_rls_{run_id}"
    jti_id = f"jti_pg_{run_id}"

    store = PostgresTraceStore(pg_dsn, require_rls=True)
    try:
        assert store.rls_enabled is True
        # 验证 PG 系统目录中全部 16 张多租户表均开启了 ENABLE + FORCE ROW LEVEL SECURITY
        expected_rls_tables = (
            "chat_sessions",
            "chat_messages",
            "user_memories",
            "runtime_mcp_servers",
            "tool_approval_checkpoints",
            "message_feedback",
            "api_keys",
            "request_traces",
            "conversation_turns",
            "approval_tickets",
            "ingest_jobs",
            "incident_records",
            "users",
            "iam_audit_logs",
            "action_idempotency_keys",
            "outbox_events",
        )
        with store._pool.connection() as conn:
            rows = conn.execute(
                """
                SELECT relname, relrowsecurity, relforcerowsecurity
                FROM pg_class
                WHERE relname = ANY(%s)
                """,
                (list(expected_rls_tables),),
            ).fetchall()
            rls_map = {
                r["relname"]: (bool(r["relrowsecurity"]), bool(r["relforcerowsecurity"]))
                for r in rows
            }
            for tbl in expected_rls_tables:
                assert rls_map.get(tbl) == (True, True), (
                    f"Expected FORCE RLS on {tbl}, got {rls_map.get(tbl)}"
                )

        # 创建双租户及用户
        store.ensure_tenant_exists(tenant_id=t1, name="Tenant 1")
        store.ensure_tenant_exists(tenant_id=t2, name="Tenant 2")

        # 1) chat_sessions + chat_messages 跨租户隔离
        store.upsert_chat_session(
            session_id=sess_id,
            title="T1 Secret",
            enabled_plugins=["boardops-rag"],
            model_provider="local",
            model_name="mock",
            acl={},
            tenant_id=t1,
            owner_user_id="u_t1",
        )
        store.append_chat_message(
            sess_id,
            "user",
            "Top secret T1 message",
            tenant_id=t1,
            owner_user_id="u_t1",
        )
        assert (
            store.get_chat_session(
                sess_id, tenant_id=t2, owner_user_id="u_t2", role="platform_admin"
            )
            is None
        )
        assert (
            store.list_chat_messages(
                sess_id, tenant_id=t2, owner_user_id="u_t2", role="platform_admin"
            )
            == []
        )
        assert (
            len(
                store.list_chat_messages(
                    sess_id, tenant_id=t1, owner_user_id="u_t1", role="engineer"
                )
            )
            == 1
        )

        # 2) user_memories 跨租户/跨用户隔离
        store.save_user_memory(
            tenant_id=t1, owner_user_id="u_t1", content=f"Remember T1 pinout {run_id}"
        )
        assert store.search_user_memories(tenant_id=t2, owner_user_id="u_t2", query=run_id) == []
        assert (
            len(store.search_user_memories(tenant_id=t1, owner_user_id="u_t1", query=run_id)) == 1
        )

        # 3) tool_approval_checkpoints：同租户 oncall_admin 可见且可认领；跨租户不可见
        store.create_tool_checkpoint(
            checkpoint_id=ckpt_id,
            session_id=sess_id,
            tenant_id=t1,
            owner_user_id="u_t1",
            plugin="boardops-diagnostics",
            tool_name="boardops-diagnostics__sim_unlock_spi_lock",
            arguments={"target_device": "PLL_LMK04828"},
            risk_level="write",
            tainted=False,
            idempotency_key=f"idem_rls_{run_id}",
            loop_messages=[],
            pending_call_id="c1",
            acl={},
        )
        assert (
            store.get_tool_checkpoint(
                ckpt_id, tenant_id=t2, owner_user_id="u_t2", role="oncall_admin"
            )
            is None
        )
        assert (
            store.get_tool_checkpoint(
                ckpt_id, tenant_id=t1, owner_user_id="u_oncall_t1", role="oncall_admin"
            )
            is not None
        )
        assert (
            store.claim_tool_checkpoint(
                ckpt_id,
                new_status="executing",
                reviewer="u_oncall_t1",
                tenant_id=t1,
                role="oncall_admin",
            )
            is True
        )

        # 4) revoked_jtis 跨副本持久化吊销 + 额外表（request_traces/incident_records/users）跨租户 RLS 隔离
        store.save_trace(
            endpoint="/rag/v2/query",
            provider="local",
            model="mock",
            latency_ms=10.0,
            input_summary=f"secret trace {run_id}",
            output_summary="ok",
            tenant_id=t1,
            owner_user_id="u_t1",
        )
        assert store.list_recent_traces(limit=10, tenant_id=t2) == []
        assert len(store.list_recent_traces(limit=10, tenant_id=t1)) >= 1

        store.save_incident_record(
            incident_id=f"inc_{t1}_b1_{run_id}",
            board_id="b1",
            primary_device="PLL_LMK04828",
            primary_alarm_code="PLL_UNLOCK",
            raw_event_count=5,
            unique_cluster_count=1,
            noise_reduction_pct=80.0,
            status="OPEN",
            diagnosis={"tenant_id": t1},
            tenant_id=t1,
        )
        assert store.list_incidents(limit=10, tenant_id=t2) == []
        assert len(store.list_incidents(limit=10, tenant_id=t1)) >= 1

        # 无 WHERE 裸 SELECT 在 tenant_scoped_connection 下仅返回当前租户数据
        with store.tenant_scoped_connection(t2, "u_t2", "platform_admin") as conn:
            leaked_traces = conn.execute(
                "SELECT COUNT(*) AS c FROM request_traces WHERE tenant_id = %s", (t1,)
            ).fetchone()
            leaked_incs = conn.execute(
                "SELECT COUNT(*) AS c FROM incident_records WHERE tenant_id = %s", (t1,)
            ).fetchone()
            assert int(leaked_traces["c"]) == 0
            assert int(leaked_incs["c"]) == 0

        # 5) revoked_jtis 跨副本持久化吊销
        store.revoke_jti(jti_id, expires_at=(datetime.now(UTC) + timedelta(hours=1)).timestamp())
        assert store.is_jti_revoked(jti_id) is True
        assert store.is_jti_revoked("jti_pg_unknown") is False
    finally:
        store.close()
