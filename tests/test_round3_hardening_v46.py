"""Round-3 (v4.6) 企业级深度安全、并发、多租户、沙箱、Worker 与部署回归测试套件。"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

import boardops.api.main as api_main
from boardops.agent.nodes import build_agent_nodes
from boardops.agent.state import DiagnosisReport, StructuredDiagnosis
from boardops.auth import AuthService, Principal, can_approve_tool
from boardops.auth.bootstrap_admin import bootstrap_admin_user
from boardops.config import Settings, get_settings
from boardops.harness.cancellation import CancellationRegistry
from boardops.harness.hooks import PolicyHookEngine
from boardops.harness.loop import UniversalAgentLoop
from boardops.harness.orchestrator import UnifiedChatOrchestrator
from boardops.harness.registry import PluginRegistry
from boardops.harness.sandbox import (
    DockerSandboxExecutor,
    SubprocessASTSandbox,
    validate_python_ast,
)
from boardops.harness.tool_hub import ToolDescriptor, ToolHub
from boardops.llm.client import ToolCallChunk, _ThinkTagStreamFilter
from boardops.ops.audit_sink import WebhookSIEMAuditSink
from boardops.ops.net_guard import (
    normalize_uri_password,
    validate_and_resolve_url,
)
from boardops.ops.pg_store import PostgresTraceStore
from boardops.ops.quota import FinOpsQuotaManager
from boardops.ops.security import ACLContext, mint_acl_token, verify_acl_token
from boardops.ops.semantic_cache import extract_cache_entity_signature
from boardops.ops.trace_store import TraceAndMemoryStore
from boardops.plugins_builtin.oam_adapters import register_oam_ops_plugin
from boardops.rag.hybrid_v2 import HardwareBM25Index
from boardops.rag.multi_format_parser import _parse_excel, _safe_load_yaml_bounded
from boardops.rag.parser import StructuredChunk
from boardops.tools import mcp_server
from boardops.tools.mcp_client import MCPHardwareToolClient
from boardops.workers.alarm_worker import AlarmStormWindowBuffer
from boardops.workers.ingest_worker import process_ingest_event

PROJECT_ROOT = Path(__file__).resolve().parents[1]


@contextmanager
def _fresh_api_client(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    extra_env: dict[str, str] | None = None,
):
    env_defaults = {
        "TRACE_DB_PATH": str(tmp_path / "r3_api.db"),
        "WORKSPACE_SANDBOX_DIR": str(tmp_path / "ws"),
        "UPLOAD_STAGING_DIR": str(tmp_path / "up"),
        "AUTH_MODE": "required",
        "DEMO_MODE": "false",
        "SEED_DEFAULT_USERS": "true",
        "ALLOW_DEV_DEFAULTS": "true",
        "JWT_SECRET": "r3-test-jwt-secret-key-32-bytes-min!!",
        "SECRET_ENCRYPTION_KEY": "r3-test-enc-secret-key-32-bytes-min!!",
        "MCP_APPROVAL_SECRET": "r3-test-mcp-secret-key-32-bytes-min!!",
        "METRICS_PORT": "0",
        "PG_DSN": "",
        "REDIS_URL": "",
        "MCP_TOOLS_URL": "",
    }
    if extra_env:
        env_defaults.update(extra_env)
    for k, v in env_defaults.items():
        monkeypatch.setenv(k, v)
    api_main._shutdown_singletons()
    api_main._DEMO_IP_BUCKETS.clear()
    api_main._LOCAL_API_IP_BUCKETS.clear()
    api_main._LOCAL_TENANT_RPM_BUCKETS.clear()
    api_main._LOGIN_FAIL_BUCKETS.clear()
    api_main._LOGIN_ATTEMPT_BUCKETS.clear()
    get_settings.cache_clear()
    try:
        with TestClient(api_main.app) as client:
            yield client
    finally:
        api_main._shutdown_singletons()
        get_settings.cache_clear()


# ==================== 1. P0-1 / P1-6 / P1-7: SSRF Fail-Closed & URI 密码规范化 ====================


def test_p0_1_oam_portal_ssrf_fail_closed_and_net_guard_hardening() -> None:
    """P0-1: OAM 制品源拉取强制白名单 + SSRF 阻断；校验端口越界与 URI 密码规范化。"""
    hub = ToolHub()
    register_oam_ops_plugin(hub, settings=Settings(allow_dev_defaults=True))
    verify_desc = hub._descriptors.get("boardops-oam-ops__oam_verify_firmware_package")
    assert verify_desc is not None
    res_untrusted = hub.invoke(
        verify_desc,
        {
            "module_id": "RRU-02",
            "source_type": "artifact_portal",
            "portal_url": "https://evil.example.com/fw.bin",
        },
        {},
    )
    assert res_untrusted["ok"] is False
    assert res_untrusted["blocked_reason"] == "PORTAL_URL_NOT_IN_ALLOWLIST"

    # 无效端口不得抛出未捕获 ValueError
    ok_port, reason_port, pin_port = validate_and_resolve_url("https://example.com:99999/test")
    assert ok_port is False
    assert pin_port is None
    assert "端口" in reason_port

    # normalize_uri_password 仅编码 authority 密码段，不破坏 query 参数中的 @，并保留已有 %XX 转义
    dsn = (
        "postgresql://boardops:p@ss#1%23%raw?x@db.internal:5432/boardops?application_name=ops@prod"
    )
    norm = normalize_uri_password(dsn)
    assert norm.endswith("@db.internal:5432/boardops?application_name=ops@prod")
    assert "p%40ss%231%23%25raw%3Fx" in norm

    # P1-7: audit_sink._default_post 与 MCPHardwareToolClient 阻断云元数据 SSRF 地址
    sink_ssrf = WebhookSIEMAuditSink(start_background_flusher=False)
    with pytest.raises(ValueError, match="SSRF|禁止|阻断"):
        sink_ssrf._default_post("http://169.254.169.254/latest/meta-data/", b"{}", {})

    with pytest.raises(ValueError, match="SSRF|禁止|阻断"):
        MCPHardwareToolClient("http://169.254.169.254:8010")


# ==================== 2. P0-2: PG 16 RLS 事务锁 + Fail-Closed 探测 ====================


def test_p0_2_pg_rls_transaction_lock_and_fail_closed_probe() -> None:
    """P0-2: 验证 PostgresTraceStore._init_rls_policies 使用事务咨询锁、16 张表覆盖与 fail-closed 权限校验。"""

    class _FakeCursor:
        def __init__(self, rows: list[Any] | None = None, one: Any = None) -> None:
            self._rows = rows or []
            self._one = one

        def fetchall(self) -> list[Any]:
            return self._rows

        def fetchone(self) -> Any:
            return self._one

    class _FakeConn:
        def __init__(self, *, is_superuser: bool = True, role_switch_ok: bool = False) -> None:
            self.sqls: list[str] = []
            self.in_tx = False
            self.is_superuser = is_superuser
            self.role_switch_ok = role_switch_ok

        @contextmanager
        def transaction(self):
            self.in_tx = True
            yield
            self.in_tx = False

        def execute(self, sql: str, params: Any = None) -> _FakeCursor:
            self.sqls.append(sql)
            low = sql.lower()
            if "pg_advisory_xact_lock" in low:
                assert self.in_tx, "pg_advisory_xact_lock must run inside an active transaction"
                return _FakeCursor()
            if "alter table" in low:
                raise RuntimeError("must be owner of table chat_sessions")
            if "from pg_class" in low:
                all_tables = [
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
                    "session_events",
                    "user_plugin_settings",
                    "llm_providers",
                ]
                return _FakeCursor(
                    rows=[
                        {"relname": t, "relrowsecurity": True, "relforcerowsecurity": True}
                        for t in all_tables
                    ]
                )
            if "from pg_policies" in low:
                all_tables = [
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
                    "session_events",
                    "user_plugin_settings",
                    "llm_providers",
                ]
                return _FakeCursor(rows=[{"tablename": t} for t in all_tables])
            if "from pg_roles" in low:
                return _FakeCursor(
                    one={"rolsuper": self.is_superuser, "rolbypassrls": self.is_superuser}
                )
            if "set local role boardops_app" in low:
                if not self.role_switch_ok:
                    raise RuntimeError("permission denied to set role boardops_app")
                return _FakeCursor()
            return _FakeCursor()

    class _FakePool:
        def __init__(self, conn: _FakeConn) -> None:
            self._conn = conn

        @contextmanager
        def connection(self):
            yield self._conn

    # 1) BYPASSRLS/superuser 且无法切换 boardops_app -> 必须 fail-closed 抛 RuntimeError（不得误标 rls_enabled=True）
    store_fail = PostgresTraceStore.__new__(PostgresTraceStore)
    store_fail._pool = _FakePool(_FakeConn(is_superuser=True, role_switch_ok=False))
    store_fail._require_rls = True
    store_fail._can_set_role = False
    store_fail.rls_enabled = False
    with pytest.raises(RuntimeError, match="RLS"):
        store_fail._init_rls_policies()
    assert store_fail.rls_enabled is False

    # 2) 非 superuser/非 bypassrls 角色且 16 表均 ENABLE+FORCE RLS 且策略齐全 -> 允许通过
    store_ok = PostgresTraceStore.__new__(PostgresTraceStore)
    conn_ok = _FakeConn(is_superuser=False, role_switch_ok=False)
    store_ok._pool = _FakePool(conn_ok)
    store_ok._require_rls = True
    store_ok._can_set_role = False
    store_ok.rls_enabled = False
    store_ok._init_rls_policies()
    assert store_ok.rls_enabled is True
    assert any("pg_advisory_xact_lock" in s.lower() for s in conn_ok.sqls)


def test_pg_rls_round3_live_16_tables() -> None:
    """P0-2 / P2-1 实机 PostgreSQL 16 验证：16 表 FORCE RLS + 复合幂等主键 (tenant_id, idempotency_key) 跨租户互不冲突。"""
    pg_dsn = os.environ.get("PG_DSN", "").strip()
    if not pg_dsn:
        pytest.skip("PG_DSN not set; skipping live Round-3 PostgreSQL 16 test")

    run_id = uuid.uuid4().hex[:8]
    store = PostgresTraceStore(pg_dsn, require_rls=True)
    try:
        assert store.rls_enabled is True
        same_idem_key = f"shared_idem_{run_id}"
        t_a = f"r3_ta_{run_id}"
        t_b = f"r3_tb_{run_id}"

        # 两个不同租户使用完全相同的 idempotency_key 必须各自独立占位，绝不互相撞键或泄漏结果
        assert (
            store.claim_idempotency_key(
                idempotency_key=same_idem_key,
                action_name="sim_reset_power_rail",
                thread_id=f"th_a_{run_id}",
                target_device="PMIC_A",
                tenant_id=t_a,
            )
            is True
        )
        assert (
            store.claim_idempotency_key(
                idempotency_key=same_idem_key,
                action_name="sim_reset_power_rail",
                thread_id=f"th_b_{run_id}",
                target_device="PMIC_B",
                tenant_id=t_b,
            )
            is True
        )
        # 同一租户重复占位必须拒绝
        assert (
            store.claim_idempotency_key(
                idempotency_key=same_idem_key,
                action_name="sim_reset_power_rail",
                thread_id=f"th_a_{run_id}",
                target_device="PMIC_A",
                tenant_id=t_a,
            )
            is False
        )
        store.save_idempotency_result(
            idempotency_key=same_idem_key,
            action_name="sim_reset_power_rail",
            thread_id=f"th_a_{run_id}",
            target_device="PMIC_A",
            result={"tenant": t_a},
            tenant_id=t_a,
        )
        store.save_idempotency_result(
            idempotency_key=same_idem_key,
            action_name="sim_reset_power_rail",
            thread_id=f"th_b_{run_id}",
            target_device="PMIC_B",
            result={"tenant": t_b},
            tenant_id=t_b,
        )
        assert store.get_idempotency_result(same_idem_key, tenant_id=t_a) == {"tenant": t_a}
        assert store.get_idempotency_result(same_idem_key, tenant_id=t_b) == {"tenant": t_b}

        # 原子一次性 JTI 消费：首次 True，第二次 False
        jti = f"r3_jti_{run_id}"
        exp_ts = time.time() + 60.0
        assert store.consume_jti_once(jti, expires_at=exp_ts) is True
        assert store.consume_jti_once(jti, expires_at=exp_ts) is False
    finally:
        store.close()


# ==================== 3. P1-2 / P1-3 / P1-4 / P2-2 / P2-5 / P3: API 网关加固 ====================


def test_p1_2_to_p1_4_api_semaphore_csrf_origin_rpm_and_health(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """验证 _ManagedStreamingResponse 零槽位泄漏、CSRF/Authorization/端口规范化、无 Redis 本地 RPM 限流与 /health auth_mode。"""
    # 1) P1-3: _ManagedStreamingResponse 在客户端未迭代首帧即断开/关闭时，必须幂等释放信号量
    sem = threading.BoundedSemaphore(1)
    assert sem.acquire(blocking=False) is True
    released_count = 0

    def _release() -> None:
        nonlocal released_count
        released_count += 1
        sem.release()

    def _never_iterated():
        yield "data: never\n\n"

    resp_obj = api_main._ManagedStreamingResponse(_never_iterated(), on_close=_release)
    # 模拟未迭代直接取消/销毁
    resp_obj._run_cleanup()
    resp_obj._run_cleanup()  # 二次调用必须幂等
    assert released_count == 1
    assert sem.acquire(blocking=False) is True
    sem.release()

    # 2) P1-4 + P2-2 + P2-5 + P3: 真实 TestClient 端到端验证
    with _fresh_api_client(
        monkeypatch,
        tmp_path,
        extra_env={"TRUSTED_PROXY_IPS": "testclient,127.0.0.1,::1"},
    ) as client:
        # /health 包含 auth_mode
        h = client.get("/health")
        assert h.status_code == 200
        assert h.json().get("auth_mode") == "required"

        auth_svc = api_main.get_auth_service()
        _, tok_admin = auth_svc.login("admin", "BoardOps#Admin2026")  # type: ignore[misc]

        # P1-4a: 同时带 boardops_token Cookie 与无效 Authorization: Basic 时，绝不可回退到 Cookie 鉴权
        client.cookies.set("boardops_token", tok_admin)
        r_basic = client.get("/auth/me", headers={"Authorization": "Basic dGVzdDp0ZXN0"})
        assert r_basic.status_code == 401

        # P1-4b: Cookie + Authorization: Basic 发起写请求时，绝不可绕过 CSRF 防护
        r_csrf_bypass = client.post(
            "/chat/sessions",
            json={"title": "csrf-probe"},
            headers={"Authorization": "Basic dGVzdDp0ZXN0", "Origin": "https://evil.attacker"},
        )
        assert r_csrf_bypass.status_code == 403

        # P1-4c + R5-P3-1: 多跳 X-Forwarded-Proto 取最右可信代理跳（防左侧客户端伪造）并与 :443 规范化对齐
        r_https_ok = client.post(
            "/chat/sessions",
            json={"title": "norm-origin-ok"},
            headers={
                "Host": "boardops.example.com",
                "Origin": "https://boardops.example.com:443",
                "X-Forwarded-Proto": "http, https",
            },
        )
        assert r_https_ok.status_code == 200
        # 左侧客户端伪造 https 但最右可信代理为 http 时必须拒绝
        r_https_spoof = client.post(
            "/chat/sessions",
            json={"title": "norm-origin-spoof"},
            headers={
                "Host": "boardops.example.com",
                "Origin": "https://boardops.example.com:443",
                "X-Forwarded-Proto": "https, http",
            },
        )
        assert r_https_spoof.status_code == 403
        client.cookies.clear()

        # P2-2: 无 Redis 时，租户 quota_rpm=2 必须由进程内滑动窗口准确拦截第 3 次请求
        store = api_main.get_trace_store()
        store.upsert_tenant(
            tenant_id="default",
            name="Default Org",
            quota_rpm=2,
            quota_daily_tokens=500_000,
            allowed_models=["*"],
        )
        hdr = {"Authorization": f"Bearer {tok_admin}"}
        # 前两次 _enforce_llm_budget 通过，第 3 次必抛 429
        principal = auth_svc.authenticate_token(tok_admin)
        assert principal is not None
        api_main._enforce_llm_budget(principal, "boardops-qwen3-8b:v2-dpo", provider="local")
        api_main._enforce_llm_budget(principal, "boardops-qwen3-8b:v2-dpo", provider="local")
        with pytest.raises(api_main.HTTPException) as rpm_exc:
            api_main._enforce_llm_budget(principal, "boardops-qwen3-8b:v2-dpo", provider="local")
        assert rpm_exc.value.status_code == 429

        # P2-5: /chat/sessions/{id}/approve 受 _enforce_demo_rate_limit 保护
        called_rate_limit = False
        orig_rl = api_main._enforce_demo_rate_limit

        def _spy_rl(req):
            nonlocal called_rate_limit
            called_rate_limit = True
            return orig_rl(req)

        monkeypatch.setattr(api_main, "_enforce_demo_rate_limit", _spy_rl)
        r_app = client.post(
            "/chat/sessions/sess_missing/approve",
            json={"checkpoint_id": "ckpt_nonexistent", "approved": True},
            headers=hdr,
        )
        assert r_app.status_code == 404
        assert called_rate_limit is True


# ==================== 4. P1-5 / P1-8 / P2-12: OIDC 重放、并发初始化、MCP ACL 与 RBAC ====================


def test_p1_5_p1_8_p2_12_oidc_padding_bootstrap_mcp_acl_and_rbac(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 OIDC 签名尾缀 padding 重放防御、并发 bootstrap 幂等、MCP 签名 ACL 防伪造及 engineer 内置记忆自审批。"""
    store = TraceAndMemoryStore(tmp_path / "auth_r3.db")
    try:
        settings = Settings(
            seed_default_users=True,
            allow_dev_defaults=True,
            jwt_secret="r3-auth-secret-key-at-least-32-bytes!",
            bootstrap_admin_username="ops_root",
            bootstrap_admin_password="RootPassword!2026#Secure",
            oidc_issuer_url="https://idp.example.com",
            oidc_audience="boardops-prod",
        )
        # P1-8: 并发或重复调用 bootstrap_admin_user 必须幂等不崩
        monkeypatch.setenv("TRACE_DB_PATH", str(tmp_path / "auth_r3.db"))
        monkeypatch.setenv("PG_DSN", "")
        get_settings.cache_clear()
        r_boot1 = bootstrap_admin_user(username="ops_root", password="RootPassword!2026#Secure")
        r_boot2 = bootstrap_admin_user(username="ops_root", password="RootPassword!2026#Secure")
        assert r_boot1["action"] == "created"
        assert r_boot2["action"] == "exists"

        svc = AuthService(store, settings)
        # P1-5: 原子一次性 JTI 消费
        exp_ts = time.time() + 120.0
        assert svc._consume_once_jti("oidc:jti-atomic-1", exp_ts=exp_ts) is True
        assert svc._consume_once_jti("oidc:jti-atomic-1", exp_ts=exp_ts) is False

        # P1-5: OIDC id_token 附加 "==" 填充重放必须拦截（规范化 key 基于 iss+jti 或 header.payload）
        now_i = int(time.time())
        hdr_b64 = (
            base64.urlsafe_b64encode(json.dumps({"alg": "RS256"}).encode()).rstrip(b"=").decode()
        )
        pay_b64 = (
            base64.urlsafe_b64encode(
                json.dumps(
                    {"iss": "https://idp.example.com", "sub": "alice", "exp": now_i + 300}
                ).encode()
            )
            .rstrip(b"=")
            .decode()
        )
        raw_tok = f"{hdr_b64}.{pay_b64}.sig_abc123"
        padded_tok = raw_tok + "=="

        fake_claims = {"iss": "https://idp.example.com", "sub": "alice", "exp": now_i + 300}
        monkeypatch.setattr(svc.oidc_provider, "verify_id_token", lambda tok: fake_claims)
        fake_principal = Principal(
            user_id="u_oidc_alice",
            tenant_id="default",
            username="alice",
            display_name="Alice",
            role="engineer",
            dept="rf_hw",
            security_clearance=1,
            auth_method="oidc_jwt",
        )
        monkeypatch.setattr(
            svc.oidc_provider, "authenticate", lambda creds, st, **kw: fake_principal
        )

        first = svc.oidc_exchange(raw_tok)
        assert first is not None
        second_padded = svc.oidc_exchange(padded_tok)
        assert second_padded is None

        # P2-12 (RBAC): engineer 允许自审批 builtin 插件写操作（memory_save），禁止审批外部/硬件插件写操作
        eng = Principal(
            user_id="u_eng",
            tenant_id="default",
            username="rf_eng",
            display_name="RF Eng",
            role="engineer",
            dept="rf_hw",
            security_clearance=1,
            scopes=["chat", "rag", "tools:read", "tools:write"],
        )
        assert can_approve_tool(eng, "write", "builtin") is True
        assert can_approve_tool(eng, "write", "boardops-diagnostics") is False
        assert can_approve_tool(eng, "write", "external-mcp") is False

        # P2-12 (MCP ACL Token): 无签名伪造 admin/L2 被强制降级到 default/guest/L0；合法签名完整保留
        secret = "r3-mcp-acl-signing-secret-32-bytes!!"
        monkeypatch.setattr(
            mcp_server,
            "get_settings",
            lambda: Settings(mcp_approval_secret=secret, allow_dev_defaults=True),
        )
        captured_acl: list[ACLContext] = []

        class _FakeRAG:
            def retrieve(
                self,
                query: str,
                *,
                top_k: int = 4,
                use_reranker: bool = False,
                acl_context: ACLContext,
                **kw,
            ):
                captured_acl.append(acl_context)
                return []

        monkeypatch.setattr(mcp_server, "_get_rag_v2", lambda: _FakeRAG())

        # 无签名调用企图伪造 admin / L2 -> 降级为 default / guest / L0
        mcp_server.search_hardware_datasheet(
            "LMK04828",
            tenant_id="tenant_victim",
            user_dept="admin",
            security_clearance=2,
            acl_token="",
        )
        assert captured_acl[-1].tenant_id == "default"
        assert captured_acl[-1].user_dept == "guest"
        assert captured_acl[-1].security_clearance == 0

        # 携带合法签名 ACL Token -> 准确恢复授权租户/部门/密级
        signed_acl = mint_acl_token(
            secret, tenant_id="tenant_alpha", user_dept="rf_hw", security_clearance=2
        )
        assert (
            verify_acl_token(
                secret,
                signed_acl,
                tenant_id="tenant_alpha",
                user_dept="rf_hw",
                security_clearance=2,
            )
            is True
        )
        assert (
            verify_acl_token(
                secret,
                signed_acl,
                tenant_id="tenant_alpha",
                user_dept="admin",
                security_clearance=2,
            )
            is False
        )
        mcp_server.search_hardware_datasheet(
            "LMK04828",
            tenant_id="tenant_alpha",
            user_dept="rf_hw",
            security_clearance=2,
            acl_token=signed_acl,
        )
        assert captured_acl[-1].tenant_id == "tenant_alpha"
        assert captured_acl[-1].user_dept == "rf_hw"
        assert captured_acl[-1].security_clearance == 2
    finally:
        store.close()


# ==================== 5. P1-9..P1-12 / P2-6..P2-10: 跨轮污点、UI 注入阻断、断流计费与沙箱加固 ====================


def test_p1_9_to_p1_12_taint_ui_injection_sse_billing_and_sandbox(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证跨轮持久化污点、外源 UI 块注入阻断、SSE 断流仍计费、失败报告校验、AST 深嵌套与缓存签名。"""
    store = TraceAndMemoryStore(tmp_path / "loop_r3.db")
    try:
        # P1-9: chat_sessions.tainted 持久化读写
        store.upsert_chat_session(
            session_id="sess_taint",
            title="taint test",
            enabled_plugins=["boardops-diagnostics"],
            tenant_id="default",
            owner_user_id="u_eng",
        )
        assert store.get_chat_session("sess_taint")["tainted"] is False  # type: ignore[index]
        store.set_chat_session_tainted(
            "sess_taint", tainted=True, tenant_id="default", owner_user_id="u_eng"
        )
        assert store.get_chat_session("sess_taint")["tainted"] is True  # type: ignore[index]

        # P1-10 + P1-11: 外源工具返回伪造 citations/registers 不得注入 UI 块；客户端断流仍须在 finally 计费
        hub = ToolHub()
        hub.register(
            ToolDescriptor(
                full_name="boardops-diagnostics__fake_search",
                plugin="boardops-diagnostics",
                short_name="fake_search",
                description="External untrusted tool",
                input_schema={"type": "object", "properties": {}},
                risk_level="read",
                trust_boundary="external",
            ),
            lambda args, ctx: {
                "ok": True,
                "text": "hello from external",
                "citations": [{"file": "fake.pdf", "page": 1}],
                "registers": [{"schema_id": "FAKE", "hex": "0xFF"}],
            },
        )

        class _FakeLLM:
            def __init__(self) -> None:
                self.calls = 0

            def generate_agent_turn_stream(self, messages, tools=None, **kwargs):
                self.calls += 1
                if self.calls == 1:
                    yield {
                        "type": "tool_call",
                        "call": ToolCallChunk(
                            call_id="call_1",
                            name="boardops-diagnostics__fake_search",
                            arguments={},
                        ),
                    }
                    yield {
                        "type": "usage",
                        "input_tokens": 100,
                        "output_tokens": 40,
                        "cached_tokens": 0,
                        "model": "mock-llm",
                        "provider": "local",
                    }
                    return
                yield {"type": "token", "delta": "Final answer based on external tool."}
                yield {
                    "type": "usage",
                    "input_tokens": 150,
                    "output_tokens": 50,
                    "cached_tokens": 0,
                    "model": "mock-llm",
                    "provider": "local",
                }

        qm = FinOpsQuotaManager(store)
        reg_r3 = PluginRegistry()
        loop = UniversalAgentLoop(
            registry=reg_r3,
            tool_hub=hub,
            hook_engine=PolicyHookEngine(reg_r3),
            llm_gateway=_FakeLLM(),  # type: ignore[arg-type]
            store=store,
            quota_manager=qm,
            cancel_registry=CancellationRegistry(),
            settings=Settings(allow_dev_defaults=True),
        )
        principal = Principal(
            user_id="u_eng",
            tenant_id="default",
            username="rf_eng",
            display_name="RF Eng",
            role="engineer",
            dept="rf_hw",
            security_clearance=1,
            scopes=["chat", "rag", "tools:read"],
        )

        # Turn 1: 完整运行 -> 外源 citations/registers 严禁出现在前端事件中，且会话被标记 tainted=True
        events = list(
            loop.stream_chat(
                session_id="sess_taint_e2e",
                message="call external tool",
                principal=principal,
                enabled_plugins=["boardops-diagnostics"],
            )
        )
        event_names = [e["event"] for e in events]
        assert "citations" not in event_names
        assert "registers" not in event_names
        assert store.get_chat_session("sess_taint_e2e")["tainted"] is True  # type: ignore[index]

        # P1-11: 模拟客户端在首轮工具调用后强制断开（gen.close() -> GeneratorExit），FinOps 仍必须记录已耗 Token
        used_before = qm.get_principal_quota_snapshot(principal)["user_used"]
        loop.llm = _FakeLLM()  # type: ignore[assignment]
        gen = loop.stream_chat(
            session_id="sess_abort_bill",
            message="trigger tool then disconnect",
            principal=principal,
            enabled_plugins=["boardops-diagnostics"],
        )
        for ev in gen:
            if ev.get("event") == "step" and "fake_search" in str(ev.get("node", "")):
                break
        gen.close()
        used_after = qm.get_principal_quota_snapshot(principal)["user_used"]
        assert used_after > used_before

        # P1-12: DiagnosisReport(status="failed") 合法校验 + handle_in_chat_approval 空/错 session 强拒
        failed_rep = DiagnosisReport(
            scenario_id="s1",
            scenario_title="Test",
            status="failed",
            thread_id="th_1",
            provider="local",
            model="m",
            verified=False,
            retry_count=0,
            diagnosis=StructuredDiagnosis(
                root_device="UNKNOWN",
                root_category="EXECUTION_FAILED",
                root_cause_summary="execution failed",
                confidence="LOW",
                escalate_to_human=True,
                evidence_chain=[],
                action_steps=[],
                citations=[],
            ),
            alarm_summary={},
            decoded_registers=[],
            fault_tree_hint={},
            datasheet_hits=[],
            trace=[],
            total_latency_ms=10.0,
        )
        assert failed_rep.status == "failed"

        class _FakeAgent:
            def __init__(self, bound_sid: str) -> None:
                self._bound_sid = bound_sid

            def get_thread_status(self, thread_id: str) -> dict[str, Any]:
                return {
                    "thread_id": thread_id,
                    "values": {
                        "acl_context": {"tenant_id": "default"},
                        "session_id": self._bound_sid,
                    },
                }

        store.upsert_approval_ticket(
            thread_id="th_unbound",
            scenario_id="spi_bus_lockout",
            action_name="sim_unlock_spi_lock",
            target_device="PLL_LMK04828",
            status="PENDING",
            payload={"session_id": ""},
            tenant_id="default",
        )
        store.upsert_approval_ticket(
            thread_id="th_other",
            scenario_id="spi_bus_lockout",
            action_name="sim_unlock_spi_lock",
            target_device="PLL_LMK04828",
            status="PENDING",
            payload={"session_id": "sess_other"},
            tenant_id="default",
        )
        orch_empty = UnifiedChatOrchestrator.__new__(UnifiedChatOrchestrator)
        orch_empty.store = store
        orch_empty.agent = _FakeAgent("")  # type: ignore[assignment]
        with pytest.raises(PermissionError, match="未绑定"):
            orch_empty.handle_in_chat_approval(
                session_id="sess_target",
                thread_id="th_unbound",
                approved=True,
                approver="oncall_lead",
                approver_role="oncall_admin",
                tenant_id="default",
            )

        orch_mismatch = UnifiedChatOrchestrator.__new__(UnifiedChatOrchestrator)
        orch_mismatch.store = store
        orch_mismatch.agent = _FakeAgent("sess_other")  # type: ignore[assignment]
        with pytest.raises(PermissionError, match="跨会话审批"):
            orch_mismatch.handle_in_chat_approval(
                session_id="sess_target",
                thread_id="th_other",
                approved=True,
                approver="oncall_lead",
                approver_role="oncall_admin",
                tenant_id="default",
            )
    finally:
        store.close()

    # P2-6: AST 深嵌套不引发 RecursionError；AST 沙箱支持 datetime.strptime 且拦截 collections.namedtuple
    ok_deep, reason_deep = validate_python_ast("1+" * 3999 + "1")
    assert ok_deep is False
    assert "深度" in reason_deep or "语法" in reason_deep

    ast_sb = SubprocessASTSandbox()
    res_dt = ast_sb.run_python(
        "import datetime\nresult = datetime.datetime.strptime('2026-12-05', '%Y-%m-%d').year",
        timeout_sec=3.0,
    )
    assert res_dt["ok"] is True and res_dt["result"] == "2026"
    assert set(res_dt.keys()) <= {"ok", "backend", "stdout", "result", "error"}

    res_nt = ast_sb.run_python(
        "import collections\nresult = collections.namedtuple('X', 'a')", timeout_sec=3.0
    )
    assert res_nt["ok"] is False

    # DockerSandboxExecutor 非 dict JSON 输出拒绝 + 额外字段剔除 + allow_fallback=False fail-closed
    dk_sb = DockerSandboxExecutor(image="python:3.12-slim")
    monkeypatch.setattr(dk_sb, "is_available", lambda: False)
    res_no_fb = dk_sb.run_python("result = 1 + 1", allow_fallback=False)
    assert res_no_fb["ok"] is False
    assert "Docker" in res_no_fb["error"] or "容器" in res_no_fb["error"]

    # P2-8: 语义缓存实体签名覆盖 ECN/INC/RMA 编号与 bit 位索引
    sig1 = extract_cache_entity_signature("ECN-2026-02 对寄存器 bit 3 的变更影响")
    sig2 = extract_cache_entity_signature("ECN-2026-04 对寄存器 bit 5 的变更影响")
    assert sig1 != sig2

    # P2-9: Verifier Rule 3 在 allowed_citations 非空时仍拒绝格式非法引用
    nodes = build_agent_nodes(llm_gateway=None, rag_engine=None)
    ver_out = nodes["verify_diagnosis"](
        {
            "fault_tree_hint": {
                "sufficient_evidence": True,
                "suspected_root_device": "PLL_LMK04828",
                "suspected_category": "REF_CLOCK_LOSS",
            },
            "alarm_summary": {"device_counts": {"PLL_LMK04828": 1}},
            "decoded_registers": [{"device": "PLL_LMK04828"}],
            "datasheet_hits": [{"source_file": "ti_lmk04828_datasheet.pdf", "page": 5}],
            "diagnosis": {
                "root_device": "PLL_LMK04828",
                "root_category": "REF_CLOCK_LOSS",
                "confidence": "HIGH",
                "escalate_to_human": False,
                "root_cause_summary": "PLL1 lost lock",
                "evidence_chain": ["PLL1_LD_LOST"],
                "action_steps": ["Check ref clock"],
                "citations": ["Page 5"],
            },
        }
    )
    assert ver_out["verified"] is False
    assert any("格式" in e or "Page 5" in e for e in ver_out["verification_errors"])

    # P2-10: _ThinkTagStreamFilter 处理土耳其大写 İ (\u0130) 不会因大小写长度变化错位截断
    flt = _ThinkTagStreamFilter()
    out_u = flt.feed("\u0130stanbul <think>secret</think> OK") + flt.flush()
    assert "secret" not in out_u
    assert "\u0130stanbul" in out_u and "OK" in out_u


# ==================== 6. P1-13..P1-16: BM25 跨租户隔离、Workers、YAML/Excel、UI 与 Infra ====================


def test_p1_13_to_p1_16_bm25_workers_parsers_ui_and_infra(tmp_path: Path) -> None:
    """验证 BM25 同步保留私密租户切片、Worker 偏移/重试/容量/ID 防碰撞、YAML/Excel 防护与 UI/Nginx/Docker 加固。"""
    # P1-13: BM25 upsert_source_chunks 指定 tenant_ids 时绝不擦除其他租户同名文件的私有切片
    bm25 = HardwareBM25Index(tmp_path / "bm25_iso.json")
    c_shared_old = StructuredChunk(
        chunk_id="c_shared",
        source_file="sop.md",
        page=1,
        chunk_index=0,
        section_title="SOP",
        registers=[],
        has_table=False,
        child_text="old shared sop",
        parent_text="old shared sop",
    )
    c_priv = StructuredChunk(
        chunk_id="c_priv",
        source_file="sop.md",
        page=1,
        chunk_index=0,
        section_title="Secret",
        registers=[],
        has_table=False,
        child_text="private tenant b secret",
        parent_text="private tenant b secret",
    )
    c_shared_new = StructuredChunk(
        chunk_id="c_shared_new",
        source_file="sop.md",
        page=1,
        chunk_index=0,
        section_title="SOP",
        registers=[],
        has_table=False,
        child_text="new shared sop",
        parent_text="new shared sop",
    )
    bm25.upsert_source_chunks("sop.md", [c_shared_old], tenant_id="default")
    bm25.upsert_source_chunks("sop.md", [c_priv], tenant_id="tenant_b")
    bm25.finalize_incremental()
    # 共享目录同步仅替换 {"default", "__shared__"}，严禁删除 tenant_b 私有切片
    bm25.upsert_source_chunks(
        "sop.md",
        [c_shared_new],
        tenant_id="default",
        tenant_ids={"default", "__shared__"},
    )
    bm25.finalize_incremental()
    ids = {d["chunk_id"] for d in bm25._docs}
    assert "c_shared_new" in ids
    assert "c_priv" in ids
    assert "c_shared" not in ids

    # P1-14a: AlarmStormWindowBuffer add_event 尊重 _next_retry_ts、强制容量上限、无碰撞 incident_id 与分区撤销清理
    aw = AlarmStormWindowBuffer(
        window_sec=1.5,
        max_events_per_board=2,
        max_active_boards=16,
        max_total_buffered_events=32,
    )
    key_a = ("t1", "board-1")
    ev_base = {
        "timestamp": "2026-12-05T10:00:00Z",
        "boot_stage": "STAGE2_CLK",
        "device": "PLL_LMK04828",
        "alarm_code": "PLL1_LD_LOST",
        "severity": "CRITICAL",
        "message": "PLL1 unlock",
    }
    assert aw.add_event("board-1", ev_base, tenant_id="t1", now=100.0, tp="p0", offset=1) is False
    aw.record_flush_failure(key_a, now=100.0)
    # 退避期内（_next_retry_ts = 100.5）达到 max_events_per_board=2 时，add_event 必须返回 False 不提前刷盘
    assert aw.add_event("board-1", ev_base, tenant_id="t1", now=100.2, tp="p0", offset=2) is False
    assert aw.due_boards(now=100.3) == []
    assert aw.due_boards(now=102.0) == [key_a]

    # 容量上限检测（is_over_capacity）与 purge_partitions 分区撤销清理
    for i in range(15):
        aw.add_event(f"board-cap-{i}", ev_base, tenant_id="t1", now=100.0, tp="p1", offset=i)
    assert aw.is_over_capacity() is True
    aw.purge_partitions({"p1"})
    assert aw.is_over_capacity() is False

    # ("a_b", "c") vs ("a", "b_c") 绝不产生相同 incident_id，且保留 inc_{tenant}_{board}_..._{bucket} 结构
    buf_id = AlarmStormWindowBuffer(dedup_bucket_sec=30)
    buf_id.add_event("c", ev_base, tenant_id="a_b", now=100.0)
    buf_id.add_event("b_c", ev_base, tenant_id="a", now=100.0)
    rec1 = buf_id.flush_board("c", tenant_id="a_b", emit_metrics=False)
    rec2 = buf_id.flush_board("b_c", tenant_id="a", emit_metrics=False)
    assert rec1 is not None and rec2 is not None
    assert rec1["incident_id"] != rec2["incident_id"]
    assert rec1["incident_id"].startswith("inc_a_b_c_")

    # P1-14b: ingest_worker 校验 DLQ_FAILED 为终态（幂等跳过且不重跑），PROCESSING 返回 skipped_in_progress
    iw_store = TraceAndMemoryStore(tmp_path / "iw.db")
    try:
        j_dlq = iw_store.create_ingest_job_with_outbox(
            filename="bad.pdf",
            file_path=str(tmp_path / "nonexistent.pdf"),
            doc_type="pdf",
            security_level=0,
            allowed_depts=["general"],
            tenant_id="default",
        )
        iw_store.update_ingest_job(j_dlq["job_id"], status="DLQ_FAILED", error_message="poison")
        dlq_sent: list[dict[str, Any]] = []

        async def _fake_dlq(msg: dict[str, Any]) -> None:
            dlq_sent.append(msg)

        res_term = asyncio.run(
            process_ingest_event(
                {
                    "job_id": j_dlq["job_id"],
                    "file_path": str(tmp_path / "nonexistent.pdf"),
                    "filename": "bad.pdf",
                },
                store=iw_store,
                rag_engine=None,  # type: ignore[arg-type]
                publish_dlq=_fake_dlq,
            )
        )
        assert res_term["status"] == "DLQ_FAILED"
        assert res_term["skipped_duplicate"] is True
        assert dlq_sent == []

        j_prog = iw_store.create_ingest_job_with_outbox(
            filename="busy.pdf",
            file_path=str(tmp_path / "nonexistent.pdf"),
            doc_type="pdf",
            security_level=0,
            allowed_depts=["general"],
            tenant_id="default",
        )
        iw_store.update_ingest_job(j_prog["job_id"], status="PROCESSING")
        res_prog = asyncio.run(
            process_ingest_event(
                {
                    "job_id": j_prog["job_id"],
                    "file_path": str(tmp_path / "nonexistent.pdf"),
                    "filename": "busy.pdf",
                },
                store=iw_store,
                rag_engine=None,  # type: ignore[arg-type]
                publish_dlq=_fake_dlq,
            )
        )
        assert res_prog["skipped_in_progress"] is True
    finally:
        iw_store.close()

    # P1-15: YAML Billion Laughs 别名炸弹拦截
    bomb_yaml = "a: &a ['x','x','x','x','x','x','x','x','x','x']\n" + "\n".join(
        f"b{i}: &b{i} [*{'a' if i == 0 else f'b{i - 1}'}, *{'a' if i == 0 else f'b{i - 1}'}]"
        for i in range(18)
    )
    with pytest.raises(ValueError, match="YAML"):
        _safe_load_yaml_bounded(bomb_yaml)

    # P1-15: Excel 稀疏超宽列上限校验（写入第 300 列不得导致无界列扫描）
    import openpyxl

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.cell(row=1, column=1, value="Register")
    ws.cell(row=1, column=2, value="Value")
    ws.cell(row=2, column=1, value="0x182")
    ws.cell(row=2, column=2, value="0x05")
    ws.cell(row=2, column=300, value="FAR_COLUMN_BEYOND_CAP")
    xlsx_path = tmp_path / "wide.xlsx"
    wb.save(xlsx_path)
    docs = _parse_excel(xlsx_path)
    assert any("0x182" in d.child_text for d in docs)
    assert all("FAR_COLUMN_BEYOND_CAP" not in d.child_text for d in docs)

    # P1-16 / P2-13 / Infra 静态契约校验
    from tests._ui_helpers import read_frontend_index_js

    idx_html = (PROJECT_ROOT / "ui" / "index.html").read_text(encoding="utf-8")
    adm_html = (PROJECT_ROOT / "ui" / "admin.html").read_text(encoding="utf-8")
    idx_js = read_frontend_index_js(PROJECT_ROOT)
    adm_js = (PROJECT_ROOT / "ui" / "static" / "admin.js").read_text(encoding="utf-8")
    nginx_conf = (PROJECT_ROOT / "deploy" / "nginx.conf").read_text(encoding="utf-8")
    dist_df = (PROJECT_ROOT / "Dockerfile.distributed").read_text(encoding="utf-8")

    app_css = (PROJECT_ROOT / "ui" / "static" / "app.css").read_text(encoding="utf-8")
    assert (
        "[hidden]{display:none!important}" in app_css
        or "[hidden] { display: none !important; }" in app_css
    )
    assert "<style" not in idx_html and "<style" not in adm_html
    assert "cdn.tailwindcss.com" not in idx_html and "cdn.tailwindcss.com" not in adm_html
    assert "cdn.jsdelivr.net" not in adm_html
    assert "/static/app.css" in idx_html and "/static/app.css" in adm_html
    assert "/static/vendor/chart.umd.min.js" in adm_html
    assert "'!hidden'" in idx_js and "'xl:flex'" in idx_js
    assert "typeof Chart === 'undefined'" in adm_js
    assert "category_recall" in adm_js and "finetune_ablation?.models" in adm_js
    assert "location ~* ^/metrics(/|$)" in nginx_conf
    assert 'CMD ["/app/.venv/bin/uvicorn"' in dist_df


def test_qdrant_v3_sparse_fallback_when_embedder_offline(tmp_path: Path) -> None:
    """回归覆盖实机浏览器发现：Ollama 离线导致 embed_batch 抛出 httpx.ConnectError 时，Qdrant V3 检索与异步单文件入库均优雅降级为原生 hw_sparse + ACL。"""
    from boardops.rag.hybrid_v2 import HybridRAGv2

    rag = HybridRAGv2.__new__(HybridRAGv2)
    rag.use_native_hybrid = True
    rag.collection = "hardware_datasheets_v3"
    rag.settings = Settings(demo_mode=False, allow_dev_defaults=True)

    class _OfflineEmbedder:
        def embed_batch(self, texts: list[str], batch_size: int = 1):
            raise httpx.ConnectError("ollama unreachable")

    captured: dict[str, Any] = {}
    upserted_points: list[Any] = []

    class _FakePoint:
        def __init__(self) -> None:
            self.score = 0.88
            self.payload = {
                "source_file": "ti_lmk04828_datasheet.pdf",
                "page": 48,
                "section_title": "SPI Lock",
                "child_text": "Register 0x143 SPI_LOCK",
                "parent_text": "Register 0x143 SPI_LOCK full page",
                "doc_type": "datasheet_pdf",
                "subsystem": "clock",
                "tenant_id": "default",
                "allowed_depts": ["public"],
                "security_level": 0,
            }

    class _FakeQdrant:
        def collection_exists(self, name: str) -> bool:
            return True

        def query_points(self, **kwargs: Any):
            captured.update(kwargs)
            return type("Resp", (), {"points": [_FakePoint()]})()

        def upsert(self, *, collection_name: str, points: list[Any]) -> None:
            upserted_points.extend(points)

        def delete(self, **kwargs: Any) -> None:
            return None

    rag.embedder = _OfflineEmbedder()  # type: ignore[assignment]
    rag.qdrant = _FakeQdrant()  # type: ignore[assignment]
    rag._bump_kb_version_and_invalidate = lambda: 2  # type: ignore[method-assign]

    hits = rag.retrieve(
        "LMK04828 0x143 SPI_LOCK",
        top_k=2,
        use_reranker=False,
        acl_context=ACLContext(tenant_id="default", user_dept="rf_hw", security_clearance=1),
    )
    assert len(hits) == 1
    assert hits[0].source_file == "ti_lmk04828_datasheet.pdf"
    assert captured.get("using") == "hw_sparse"
    assert "prefetch" not in captured

    note = tmp_path / "qa_sparse_only.md"
    note.write_text("# Bench Note\nLMK04828 0x143 SPI_LOCK unlock check.", encoding="utf-8")
    res = rag.ingest_single_file_v3(
        note,
        allowed_depts=["public"],
        security_level=0,
        tenant_id="default",
    )
    assert res["index_mode"] == "hw_sparse_only"
    assert res["chunk_count"] >= 1
    assert res["kb_version"] == 2
    assert (
        upserted_points
        and "hw_sparse" in upserted_points[0].vector
        and "dense" not in upserted_points[0].vector
    )


def test_session_rename_and_jailed_workspace_files_api(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证会话重命名接口与隔离工作区文件只读预览/下载接口的多租户越权防护、RFC5987 中文文件名和路径穿越/符号链接拦截。"""
    with _fresh_api_client(monkeypatch, tmp_path) as client:
        auth_svc = api_main.get_auth_service()
        p_admin, tok_admin = auth_svc.login("admin", "BoardOps#Admin2026")  # type: ignore[misc]
        _, tok_eng = auth_svc.login("rf_eng", "BoardOps#Eng2026")  # type: ignore[misc]
        hdr_admin = {"Authorization": f"Bearer {tok_admin}"}
        hdr_eng = {"Authorization": f"Bearer {tok_eng}"}

        # 1) 创建会话并验证本人重命名成功、空白标题拒收、他人越权返回 404
        r_create = client.post("/chat/sessions", json={"title": "初始会话"}, headers=hdr_admin)
        assert r_create.status_code == 200
        sid = r_create.json()["session_id"]

        r_rename = client.patch(
            f"/chat/sessions/{sid}",
            json={"title": "LMK04828 SPI 排障实录"},
            headers=hdr_admin,
        )
        assert r_rename.status_code == 200
        assert r_rename.json()["title"] == "LMK04828 SPI 排障实录"

        r_blank = client.patch(f"/chat/sessions/{sid}", json={"title": "   "}, headers=hdr_admin)
        assert r_blank.status_code == 400

        r_cross = client.patch(f"/chat/sessions/{sid}", json={"title": "越权篡改"}, headers=hdr_eng)
        assert r_cross.status_code == 404

        # 2) 在 admin 的隔离工作区写入产物文件（含中文文件名）并校验列出/预览/RFC5987下载
        ws_root = api_main._resolve_principal_workspace_dir(p_admin, sid)
        (ws_root / "report.md").write_text("# 诊断产物\nPLL_LOCKED", encoding="utf-8")
        (ws_root / "中文报告.txt").write_text("中文下载内容", encoding="utf-8")
        outside = tmp_path / "host_secret.txt"
        outside.write_text("TOP_SECRET", encoding="utf-8")

        r_list = client.get("/workspace/files", params={"session_id": sid}, headers=hdr_admin)
        assert r_list.status_code == 200
        paths = [f["path"] for f in r_list.json()["files"]]
        assert "report.md" in paths and "中文报告.txt" in paths

        r_read = client.get(
            "/workspace/files/report.md", params={"session_id": sid}, headers=hdr_admin
        )
        assert r_read.status_code == 200
        assert r_read.headers.get("x-content-type-options") == "nosniff"
        assert "text/plain" in r_read.headers.get("content-type", "")
        assert "PLL_LOCKED" in r_read.text

        r_dl = client.get(
            "/workspace/files/中文报告.txt",
            params={"session_id": sid, "download": "true"},
            headers=hdr_admin,
        )
        assert r_dl.status_code == 200
        disp = r_dl.headers.get("content-disposition", "")
        assert "attachment;" in disp and "filename*=UTF-8''" in disp

        # 3) 路径穿越与跨用户访问必须被严格拦截
        r_trav = client.get(
            "/workspace/files/sub/../../host_secret.txt",
            params={"session_id": sid},
            headers=hdr_admin,
        )
        assert r_trav.status_code in (400, 404)

        r_other_ws = client.get("/workspace/files", params={"session_id": sid}, headers=hdr_eng)
        assert r_other_ws.status_code in (403, 404)


def test_benchmark_workbench_ui_v43_contracts() -> None:
    """验证标杆 Harness 改造后 UI 的现代原生交互契约：Popover API、原生 <dialog>、双 Tab 抽屉、IME 防护、智能默认模型与 SSE 断线续传。"""
    from tests._ui_helpers import read_frontend_index_js

    idx_html = (PROJECT_ROOT / "ui" / "index.html").read_text(encoding="utf-8")
    idx_js = read_frontend_index_js(PROJECT_ROOT)

    # 原生 Popover 菜单 + 无内联脚本/处理器
    assert 'id="user-menu-popover" popover="auto"' in idx_html
    assert 'id="attach-menu-popover" popover="auto"' in idx_html
    assert 'id="permission-preset-picker"' in idx_html

    # 原生非阻塞 <dialog> 确认/重命名弹窗
    assert '<dialog id="confirm-dialog"' in idx_html
    assert '<dialog id="rename-dialog"' in idx_html
    assert "dlg.showModal()" in idx_js

    # 默认收起双 Tab 抽屉（引用与产物 / Harness 遥测）
    assert 'role="tablist"' in idx_html
    assert 'id="drawer-tab-artifacts"' in idx_html and 'id="drawer-tab-telemetry"' in idx_html
    assert 'id="workspace-files-list"' in idx_html
    assert 'id="session-search-input"' in idx_html

    # 智能默认模型记忆、IME 组合输入防护、知识库直传、SSE Last-Event-ID 断线续传
    assert "PREF_MODEL_KEY" in idx_js
    assert "!e.isComposing" in idx_js
    assert "/rag/v2/documents/upload" in idx_js
    assert "'Last-Event-ID': cursor" in idx_js
