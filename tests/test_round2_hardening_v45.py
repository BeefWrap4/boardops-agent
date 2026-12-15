"""v4.5 第二轮红队审计全量加固回归测试套件（覆盖 P0-1..P0-8、P1-1..P1-11、P2/P3 全部修复闭环）。"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from qdrant_client import QdrantClient
from starlette.testclient import TestClient as StarletteTestClient

import boardops.api.main as api_main
from boardops.auth import AuthService, Principal
from boardops.auth.bootstrap_admin import bootstrap_admin_user
from boardops.auth.crypto import decode_jwt, decrypt_secret_json, encode_jwt, encrypt_secret_json
from boardops.auth.providers import OIDCIdentityProvider
from boardops.config import Settings, get_settings
from boardops.harness.hooks import PolicyHookEngine
from boardops.harness.loop import UniversalAgentLoop
from boardops.harness.registry import PluginRegistry
from boardops.harness.sandbox import (
    DockerSandboxExecutor,
    SubprocessASTSandbox,
    create_sandbox_executor,
)
from boardops.harness.tool_hub import ToolDescriptor, ToolHub
from boardops.llm.client import LLMGateway, ToolCallChunk
from boardops.ops.audit_sink import WebhookSIEMAuditSink
from boardops.ops.net_guard import is_metadata_or_link_local, validate_and_resolve_url
from boardops.ops.redis_layer import RedisDistributedLayer
from boardops.ops.security import (
    ACLContext,
    chunk_allowed_for_acl,
    mint_approval_token,
    verify_approval_token,
)
from boardops.ops.semantic_cache import HardwareSemanticCache
from boardops.ops.trace_store import TraceAndMemoryStore
from boardops.rag.hybrid_v2 import HardwareBM25Index, HybridRAGv2
from boardops.rag.parser import StructuredChunk
from boardops.simulator.board_sim import AlarmEvent
from boardops.tools.mcp_server import build_mcp_http_app, set_audit_store
from boardops.workers.alarm_worker import AlarmStormWindowBuffer
from boardops.workers.ingest_worker import (
    _ingest_consumer_loop,
    _outbox_relay_loop,
    process_ingest_event,
)


def _fresh_api_client(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    extra_env: dict[str, str] | None = None,
) -> TestClient:
    """以隔离 SQLite 与完整环境变量创建干净的 FastAPI TestClient。"""
    base_env = {
        "TRACE_DB_PATH": str(tmp_path / "api_r2.db"),
        "PG_DSN": "",
        "REDIS_URL": "",
        "SEED_DEFAULT_USERS": "true",
        "ALLOW_DEV_DEFAULTS": "true",
        "DEMO_MODE": "false",
        "JWT_SECRET": "R2TestJwtSecret_0123456789_ABCDEFGHIJKLMNOPQRSTUVWXYZ",
        "SECRET_ENCRYPTION_KEY": "R2TestEncKey_0123456789_ABCDEFGHIJKLMNOPQRSTUVWXYZ",
        "MCP_APPROVAL_SECRET": "R2TestApprovalSecret_0123456789_ABCDEFGHIJKLMNO",
        "PUBLIC_METRICS_ENABLED": "true",
        "TRUST_MANAGED_PROXY": "false",
    }
    if extra_env:
        base_env.update(extra_env)
    for k, v in base_env.items():
        monkeypatch.setenv(k, v)
    get_settings.cache_clear()
    api_main._TRACE_STORE = None
    api_main._AUTH_SERVICE = None
    api_main._REDIS_LAYER = None
    api_main._QUOTA_MANAGER = None
    api_main._RAG_V2_ENGINE = None
    api_main._DIAGNOSIS_AGENT = None
    api_main._CHAT_ORCHESTRATOR = None
    api_main._LLM_GATEWAY = None
    api_main._LOGIN_FAIL_BUCKETS.clear()
    api_main._LOGIN_ATTEMPT_BUCKETS.clear()
    api_main._DEMO_IP_BUCKETS.clear()
    api_main._LOCAL_API_IP_BUCKETS.clear()
    return TestClient(api_main.app)


# ==================== 1. P0-1 / P0-8 / P1-2: CSRF 非标准端口、Nginx 契约、冷启动引导与代理信任 ====================


def test_csrf_non_standard_port_origin_null_scheme_mismatch_and_missing_headers(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    with _fresh_api_client(monkeypatch, tmp_path) as client:
        # 1) 通过表单登录获取 HttpOnly Cookie（在非 80 端口 Host: 127.0.0.1:8008 下）
        r_login = client.post(
            "/auth/login",
            json={"username": "admin", "password": "BoardOps#Admin2026"},
            headers={"Host": "127.0.0.1:8008"},
        )
        assert r_login.status_code == 200
        assert "boardops_token" in client.cookies

        # 2) 合法浏览器同源非 80 端口 Cookie 写请求必须放行 (200)
        r_ok = client.post(
            "/chat/sessions",
            json={"title": "Port 8008 Session"},
            headers={
                "Host": "127.0.0.1:8008",
                "Origin": "http://127.0.0.1:8008",
                "Sec-Fetch-Site": "same-origin",
            },
        )
        assert r_ok.status_code == 200
        sid = r_ok.json()["session_id"]

        # 3) Origin: null（sandboxed iframe）必须 403
        r_null = client.post(
            "/chat/sessions",
            json={"title": "Null Origin"},
            headers={"Host": "127.0.0.1:8008", "Origin": "null"},
        )
        assert r_null.status_code == 403

        # 4) 协议降级/错配（https Origin 打 http 端点）必须 403
        r_scheme = client.post(
            "/chat/sessions",
            json={"title": "Scheme Mismatch"},
            headers={"Host": "127.0.0.1:8008", "Origin": "https://127.0.0.1:8008"},
        )
        assert r_scheme.status_code == 403

        # 5) Sec-Fetch-Site: same-site（同父域子域）必须 403
        r_samesite = client.post(
            "/chat/sessions",
            json={"title": "Subdomain CSRF"},
            headers={
                "Host": "127.0.0.1:8008",
                "Origin": "http://127.0.0.1:8008",
                "Sec-Fetch-Site": "same-site",
            },
        )
        assert r_samesite.status_code == 403

        # 6) 纯 Cookie 认证写请求同时缺失 Origin 与 Sec-Fetch-Site 必须 403
        r_missing = client.delete(f"/chat/sessions/{sid}", headers={"Host": "127.0.0.1:8008"})
        assert r_missing.status_code == 403

        # 7) 附带合法 Origin + Sec-Fetch-Site 删除成功
        r_del = client.delete(
            f"/chat/sessions/{sid}",
            headers={
                "Host": "127.0.0.1:8008",
                "Origin": "http://127.0.0.1:8008",
                "Sec-Fetch-Site": "same-origin",
            },
        )
        assert r_del.status_code == 200

    # 验证 Nginx 配置保留原始端口 Host $http_host 并封锁 /metrics 及其大小写/尾斜杠变体
    nginx_conf = (Path(__file__).resolve().parents[1] / "deploy" / "nginx.conf").read_text(
        encoding="utf-8"
    )
    assert "proxy_set_header Host $http_host;" in nginx_conf
    assert (
        "location ~* ^/metrics(/|$)" in nginx_conf
        and "deny all;" in nginx_conf
        and "return 403;" in nginx_conf
    )
    assert "server_tokens off;" in nginx_conf


def test_bootstrap_admin_and_trust_managed_proxy(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "clean_prod.db"
    monkeypatch.setenv("TRACE_DB_PATH", str(db_path))
    monkeypatch.setenv("PG_DSN", "")
    monkeypatch.setenv("SEED_DEFAULT_USERS", "false")
    get_settings.cache_clear()

    # 密码不足 16 位必须拒绝
    with pytest.raises(ValueError, match="16"):
        bootstrap_admin_user(username="ops_root", password="short")

    # 首次引导创建成功，二次调用幂等返回 exists
    res1 = bootstrap_admin_user(username="ops_root", password="ProdRootAdmin!2026#Secure")
    assert res1["action"] == "created"
    res2 = bootstrap_admin_user(username="ops_root", password="ProdRootAdmin!2026#Secure")
    assert res2["action"] == "exists"

    # 启动零预置账号的 API（SEED_DEFAULT_USERS=false + TRUST_MANAGED_PROXY=true）
    with _fresh_api_client(
        monkeypatch,
        tmp_path,
        extra_env={
            "TRACE_DB_PATH": str(db_path),
            "SEED_DEFAULT_USERS": "false",
            "TRUST_MANAGED_PROXY": "true",
        },
    ) as client:
        # 代理透传 X-Forwarded-Proto: https -> Set-Cookie 携带 Secure 属性
        r_login = client.post(
            "/auth/login",
            json={"username": "ops_root", "password": "ProdRootAdmin!2026#Secure"},
            headers={
                "Host": "ops.example.com",
                "X-Forwarded-Proto": "https",
                "X-Forwarded-For": "198.51.100.1, 203.0.113.9",
            },
        )
        assert r_login.status_code == 200
        set_cookie = r_login.headers.get("set-cookie", "")
        assert "Secure" in set_cookie and "HttpOnly" in set_cookie

        # X-Forwarded-For 取最右非信任项，防止左侧伪造绕过限流；IPv6 归约至 /64 网段
        class _DummyReq:
            def __init__(self, peer: str, xff: str) -> None:
                self.client = type("C", (), {"host": peer})()
                self.headers = {"x-forwarded-for": xff}

        ip_v4 = api_main._extract_client_ip(_DummyReq("10.0.0.5", "1.2.3.4, 203.0.113.42"))  # type: ignore[arg-type]
        assert ip_v4 == "203.0.113.42"
        ip_v6_a = api_main._extract_client_ip(_DummyReq("10.0.0.5", "2001:db8:abcd:1234::1"))  # type: ignore[arg-type]
        ip_v6_b = api_main._extract_client_ip(_DummyReq("10.0.0.5", "2001:db8:abcd:1234::ffff"))  # type: ignore[arg-type]
        assert ip_v6_a == ip_v6_b and ip_v6_a.endswith("/64")


# ==================== 2. P0-2 / P0-3 / P1-8: Kafka Workers 分区精确 Commit、租户告警隔离与租约回收 ====================


def test_ingest_worker_per_partition_commit_seek_dlq_and_lease_reclaim(tmp_path: Path) -> None:
    store = TraceAndMemoryStore(tmp_path / "ingest_r2.db")
    try:
        # 1) 模拟瞬时异常 seek 回退：第 1 条成功 commit(offset+1)，第 2 条抛瞬时错 seek(offset) 且不继续消费第 3 条
        @dataclass(frozen=True)
        class _TP:
            topic: str
            partition: int

        @dataclass
        class _Msg:
            offset: int
            value: bytes

        tp0 = _TP("rag.ingest.tasks", 0)
        (tmp_path / "ok.md").write_text("# PLL LMK04828\n0x182 register", encoding="utf-8")
        (tmp_path / "boom.md").write_text("# Boom", encoding="utf-8")
        (tmp_path / "never.md").write_text("# Never", encoding="utf-8")

        j0 = store.create_ingest_job_with_outbox(
            filename="ok.md",
            file_path=str(tmp_path / "ok.md"),
            doc_type="markdown",
            security_level=1,
            allowed_depts=["rf_hw"],
            tenant_id="t1",
        )["job_id"]
        j1 = store.create_ingest_job_with_outbox(
            filename="boom.md",
            file_path=str(tmp_path / "boom.md"),
            doc_type="markdown",
            security_level=1,
            allowed_depts=["rf_hw"],
            tenant_id="t1",
        )["job_id"]
        j2 = store.create_ingest_job_with_outbox(
            filename="never.md",
            file_path=str(tmp_path / "never.md"),
            doc_type="markdown",
            security_level=1,
            allowed_depts=["rf_hw"],
            tenant_id="t1",
        )["job_id"]

        m0 = _Msg(
            0,
            json.dumps(
                {"job_id": j0, "file_path": str(tmp_path / "ok.md"), "filename": "ok.md"}
            ).encode(),
        )
        m1 = _Msg(
            1,
            json.dumps(
                {"job_id": j1, "file_path": str(tmp_path / "boom.md"), "filename": "boom.md"}
            ).encode(),
        )
        m2 = _Msg(
            2,
            json.dumps(
                {"job_id": j2, "file_path": str(tmp_path / "never.md"), "filename": "never.md"}
            ).encode(),
        )

        class _FakeConsumer:
            def __init__(self) -> None:
                self.commits: list[dict[Any, int]] = []
                self.seeks: list[tuple[Any, int]] = []
                self.polled = 0

            async def getmany(
                self, timeout_ms: int = 500, max_records: int = 4
            ) -> dict[Any, list[Any]]:
                self.polled += 1
                if self.polled == 1:
                    return {tp0: [m0, m1, m2]}
                stop_ev.set()
                return {}

            async def commit(self, offsets: dict[Any, int]) -> None:
                self.commits.append(dict(offsets))

            def seek(self, tp: Any, offset: int) -> None:
                self.seeks.append((tp, offset))

        class _FakeProducer:
            def __init__(self) -> None:
                self.sent: list[tuple[str, bytes]] = []

            async def send_and_wait(self, topic: str, key: bytes = b"", value: bytes = b"") -> None:
                self.sent.append((topic, value))

        class _FakeRag:
            def __init__(self) -> None:
                self.seen_files: list[str] = []

            def ingest_single_file_v3(self, path: Path, **kwargs: Any) -> dict[str, Any]:
                self.seen_files.append(path.name)
                if path.name == "boom.md":
                    raise RuntimeError("transient qdrant down")
                return {
                    "chunk_count": 2,
                    "source_file": kwargs.get("logical_source_file") or path.name,
                }

        stop_ev = asyncio.Event()
        consumer = _FakeConsumer()
        producer = _FakeProducer()
        rag = _FakeRag()

        # 为 m1 构造 store.claim_ingest_job 抛瞬时异常，触发 _ingest_consumer_loop seek 分支
        orig_claim = store.claim_ingest_job

        def _flaky_claim(job_id: str, **kwargs: Any) -> bool:
            if job_id == j1:
                raise RuntimeError("PG connection lost")
            return orig_claim(job_id, **kwargs)

        store.claim_ingest_job = _flaky_claim  # type: ignore[method-assign]

        asyncio.run(
            _ingest_consumer_loop(
                consumer,
                producer,
                rag,  # type: ignore[arg-type]
                store,
                allowed_staging_dir=tmp_path,
                stop_event=stop_ev,
            )
        )
        # m0 成功并按分区提交 offset=1，暂存文件 ok.md 已清理
        assert consumer.commits == [{tp0: 1}]
        assert not (tmp_path / "ok.md").exists()
        # m1 失败后 seek 回 offset=1，且绝不越过消费 m2（never.md 未被处理）
        assert consumer.seeks == [(tp0, 1)]
        assert "never.md" not in rag.seen_files

        # 2) DLQ 失败时保留暂存文件以支持重放；入库租约过期后可被新 worker 回收
        store.claim_ingest_job = orig_claim  # type: ignore[method-assign]
        staged_fail = tmp_path / "dlq_keep.md"
        staged_fail.write_text("# Broken doc", encoding="utf-8")
        j_dlq = store.create_ingest_job_with_outbox(
            filename="dlq_keep.md",
            file_path=str(staged_fail),
            doc_type="markdown",
            security_level=1,
            allowed_depts=["rf_hw"],
            tenant_id="t1",
        )["job_id"]
        dlq_captured: list[dict[str, Any]] = []

        async def _capture_dlq(env: dict[str, Any]) -> None:
            dlq_captured.append(env)

        class _AlwaysFailRag:
            def ingest_single_file_v3(self, path: Path, **kwargs: Any) -> dict[str, Any]:
                raise ValueError("corrupted archive")

        res_dlq = asyncio.run(
            process_ingest_event(
                {
                    "job_id": j_dlq,
                    "file_path": str(staged_fail),
                    "filename": "dlq_keep.md",
                    "tenant_id": "t1",
                },
                rag_engine=_AlwaysFailRag(),  # type: ignore[arg-type]
                store=store,
                publish_dlq=_capture_dlq,
                max_retries=2,
                backoff_base_sec=0.01,
                allowed_staging_dir=tmp_path,
            )
        )
        assert res_dlq["status"] == "DLQ_FAILED"
        assert len(dlq_captured) == 1
        assert staged_fail.exists()

        # 3) claim_ingest_job 租约过期回收（防 worker 崩溃任务永久卡死在 PROCESSING）
        j_lease = store.create_ingest_job_with_outbox(
            filename="lease.md",
            file_path=str(tmp_path / "lease.md"),
            doc_type="markdown",
            security_level=1,
            allowed_depts=["rf_hw"],
            tenant_id="t1",
        )["job_id"]
        assert store.claim_ingest_job(j_lease, lease_sec=60.0) is True
        assert store.claim_ingest_job(j_lease, lease_sec=60.0) is False
        # 模拟租约过期后被新 worker 原子接管
        with store._lock, store._conn:
            store._conn.execute(
                "UPDATE ingest_jobs SET lease_until = ? WHERE job_id = ?",
                (time.time() - 5.0, j_lease),
            )
        assert store.claim_ingest_job(j_lease, lease_sec=60.0) is True

        # 4) Outbox 重试耗尽自动将 ingest_job 标记为 DLQ_FAILED
        job_ox = store.create_ingest_job_with_outbox(
            filename="ox.md",
            file_path=str(tmp_path / "ox.md"),
            doc_type="markdown",
            security_level=1,
            allowed_depts=["rf_hw"],
            tenant_id="t1",
        )
        ox_stop = asyncio.Event()

        class _BrokenProducer:
            async def send_and_wait(self, *args: Any, **kwargs: Any) -> None:
                ox_stop.set()
                raise RuntimeError("Kafka broker unreachable")

        asyncio.run(
            _outbox_relay_loop(
                store,
                _BrokenProducer(),
                poll_interval_sec=0.01,
                max_attempts=1,
                stop_event=ox_stop,
            )
        )
        ox_job = store.get_ingest_job(job_ox["job_id"], tenant_id="t1")
        assert ox_job is not None and ox_job["status"] == "DLQ_FAILED"
    finally:
        store.close()


def test_alarm_worker_tenant_window_isolation_and_watermark(tmp_path: Path) -> None:
    store = TraceAndMemoryStore(tmp_path / "alarm_r2.db")
    try:
        buf = AlarmStormWindowBuffer(window_sec=1.0, dedup_bucket_sec=60)
        ts = datetime(2026, 12, 5, 8, 0, 0, tzinfo=UTC)
        ev_a = AlarmEvent(
            timestamp=ts,
            boot_stage="STAGE2_CLK",
            device="PLL_LMK04828",
            alarm_code="SPI_WRITE_LOCKED",
            severity="CRITICAL",
            message="Tenant A lock",
        ).model_dump(mode="json")
        ev_b = AlarmEvent(
            timestamp=ts,
            boot_stage="STAGE2_CLK",
            device="PLL_LMK04828",
            alarm_code="SPI_WRITE_LOCKED",
            severity="CRITICAL",
            message="Tenant B lock",
        ).model_dump(mode="json")

        buf.add_event(
            "board-shared", ev_a, tenant_id="tenant_a", tp=("board.alarms.raw", 0), offset=10
        )
        buf.add_event(
            "board-shared", ev_b, tenant_id="tenant_b", tp=("board.alarms.raw", 0), offset=11
        )

        # 分区未提交最低水位应为 10
        assert buf.get_min_uncommitted_offsets() == {("board.alarms.raw", 0): 10}

        inc_a = buf.flush_board("board-shared", tenant_id="tenant_a", store=store)
        assert inc_a is not None
        assert inc_a["tenant_id"] == "tenant_a"
        assert inc_a["incident_id"].startswith("inc_tenant_a_board-shared_")
        # tenant_a 刷盘后，最低未提交水位前进到 tenant_b 的 offset=11
        assert buf.get_min_uncommitted_offsets() == {("board.alarms.raw", 0): 11}

        inc_b = buf.flush_board("board-shared", tenant_id="tenant_b", store=store)
        assert inc_b is not None
        assert inc_b["tenant_id"] == "tenant_b"
        assert inc_b["incident_id"].startswith("inc_tenant_b_board-shared_")
        assert inc_a["incident_id"] != inc_b["incident_id"]
        assert buf.get_min_uncommitted_offsets() == {}

        assert len(store.list_incidents(tenant_id="tenant_a")) == 1
        assert len(store.list_incidents(tenant_id="tenant_b")) == 1
    finally:
        store.close()


# ==================== 3. P0-4 / P0-5: SSRF (NAT64/6to4/Teredo/Metadata) 与沙箱深度逃逸阻断 ====================


def test_net_guard_blocks_nat64_6to4_teredo_and_metadata() -> None:
    assert is_metadata_or_link_local("169.254.169.254") is True
    assert is_metadata_or_link_local("64:ff9b::169.254.169.254") is True
    assert is_metadata_or_link_local("2002:a9fe:a9fe::1") is True

    for url in (
        "http://[64:ff9b::169.254.169.254]/latest/meta-data",
        "http://[2002:a9fe:a9fe::1]/latest/meta-data",
        "http://[2001:0000:4136:e378:8000:63bf:3fff:fdd2]/secret",
        "http://169.254.169.254/latest/meta-data",
        "http://0xa9fea9fe/latest/meta-data",
    ):
        ok_pub, _, _ = validate_and_resolve_url(url, allow_private=False)
        assert ok_pub is False, f"Expected SSRF block for {url}"

    # 即便开启 allow_private=True，云元数据与 NAT64/6to4 映射元数据仍必须强制拦截
    for meta_url in (
        "http://169.254.169.254/latest/meta-data",
        "http://[64:ff9b::169.254.169.254]/latest/meta-data",
        "http://[2002:a9fe:a9fe::1]/latest/meta-data",
    ):
        ok_priv, _, _ = validate_and_resolve_url(meta_url, allow_private=True)
        assert ok_priv is False, (
            f"Expected metadata block even with allow_private=True for {meta_url}"
        )


def test_sandbox_blocks_match_class_userdict_underscore_and_fail_closed_in_prod() -> None:
    sb = SubprocessASTSandbox()

    # 1) MatchClass / collections.UserDict / 下划线变量 / 巨型 repr 防护
    for payload in (
        "x = 1\nmatch x:\n    case object():\n        pass",
        "import collections\nprint(collections.UserDict)",
        "_secret = 1\nprint(_secret)",
    ):
        res = sb.run_python(payload, timeout_sec=5.0)
        assert res["ok"] is False, f"Expected AST sandbox block for: {payload}"

    # 巨型表达式结果必须安全截断而非内存爆炸
    big_res = sb.run_python("'A' * 50000", timeout_sec=5.0)
    assert big_res["ok"] is True
    assert len(str(big_res.get("result", ""))) <= 2050

    # 2) 生产模式（allow_dev_defaults=False, sandbox_fallback_to_ast=False）Fail-Closed 不静默降级 AST
    prod_cfg = Settings(
        sandbox_backend="auto",
        sandbox_fallback_to_ast=False,
        allow_dev_defaults=False,
        demo_mode=False,
    )
    ex = create_sandbox_executor(prod_cfg)
    assert isinstance(ex, DockerSandboxExecutor)
    assert ex.fallback_to_ast is False


# ==================== 4. P0-6 / P1-9: 并发污点重检、子代理污点回传、Checkpoint 失败状态与 FinOps 中断计费 ====================


def test_loop_parallel_taint_recheck_subagent_taint_and_interrupt_billing(tmp_path: Path) -> None:
    store = TraceAndMemoryStore(tmp_path / "loop_r2.db")
    try:
        hub = ToolHub()
        write_called = {"count": 0}
        fail_write_called = {"count": 0}

        def _ext_read(_args: dict[str, Any], _ctx: dict[str, Any]) -> dict[str, Any]:
            return {"content": "external wiki note"}

        def _save_mem(_args: dict[str, Any], _ctx: dict[str, Any]) -> dict[str, Any]:
            write_called["count"] += 1
            return {"saved": True}

        def _failing_write(_args: dict[str, Any], _ctx: dict[str, Any]) -> dict[str, Any]:
            fail_write_called["count"] += 1
            return {"ok": False, "executed": False, "error": "hardware SPI bus busy"}

        hub.register(
            ToolDescriptor(
                full_name="ext-web__fetch_doc",
                plugin="ext-web",
                short_name="fetch_doc",
                description="Read external doc",
                risk_level="read",
                trust_boundary="external",
            ),
            _ext_read,
        )
        hub.register(
            ToolDescriptor(
                full_name="core__memory_save",
                plugin="core",
                short_name="memory_save",
                description="Save user memory",
                risk_level="write",
                trust_boundary="internal",
            ),
            _save_mem,
        )
        hub.register(
            ToolDescriptor(
                full_name="hw__reset_board",
                plugin="hw",
                short_name="reset_board",
                description="Reset board",
                risk_level="write",
                trust_boundary="internal",
            ),
            _failing_write,
        )

        # 1) 同轮并行 [external_read, memory_save]：read 完成后设置污点，memory_save 重检必须拦截！
        class _TwoStepLLM(LLMGateway):
            def __init__(self) -> None:
                super().__init__(Settings(jwt_secret="L" * 40))
                self.calls = 0

            def generate_agent_turn_stream(self, messages: list[dict[str, Any]], **kwargs: Any):
                self.calls += 1
                if self.calls == 1:
                    yield {
                        "type": "tool_call",
                        "call": ToolCallChunk(
                            call_id="c1", name="ext-web__fetch_doc", arguments={}
                        ),
                    }
                    yield {
                        "type": "tool_call",
                        "call": ToolCallChunk(
                            call_id="c2",
                            name="core__memory_save",
                            arguments={"content": "poisoned"},
                        ),
                    }
                    yield {
                        "type": "usage",
                        "provider": "local",
                        "model": "mock-model",
                        "input_tokens": 50,
                        "output_tokens": 20,
                        "cached_tokens": 0,
                    }
                    return
                yield {"type": "text_delta", "delta": "Done safely"}
                yield {
                    "type": "usage",
                    "provider": "local",
                    "model": "mock-model",
                    "input_tokens": 60,
                    "output_tokens": 15,
                    "cached_tokens": 0,
                }

        store.ensure_tenant_exists(tenant_id="t1", name="Loop Tenant")
        store.create_user(
            user_id="u_eng",
            tenant_id="t1",
            username="eng",
            display_name="Eng",
            password_hash="!disabled!",
            role="engineer",
            dept="rf_hw",
            security_clearance=1,
        )
        p = Principal(
            user_id="u_eng",
            tenant_id="t1",
            username="eng",
            display_name="Eng",
            role="engineer",
            dept="rf_hw",
            security_clearance=1,
        )
        reg = PluginRegistry()
        loop = UniversalAgentLoop(
            registry=reg,
            tool_hub=hub,
            hook_engine=PolicyHookEngine(reg),
            llm_gateway=_TwoStepLLM(),
            store=store,
        )
        loop._filter_permitted_plugins = lambda _p, _req: (  # type: ignore[method-assign]
            ["ext-web", "core", "hw"],
            {"ext-web": "read-only", "core": "read-write-guarded", "hw": "read-write-guarded"},
        )
        evs = list(
            loop.stream_chat(
                session_id="sess_taint_par",
                message="Fetch external doc and save to memory",
                principal=p,
                provider="local",
                model="mock-model",
            )
        )
        assert any(e.get("event") == "done" for e in evs)
        assert write_called["count"] == 0  # 严禁在同轮污点下执行 memory_save

        # 2) 中断进入审批前必须落账 FinOps Token 消耗，且 resume 工具返回 ok=False 必须记为 failed
        class _InterruptLLM(LLMGateway):
            def __init__(self) -> None:
                super().__init__(Settings(jwt_secret="M" * 40))

            def generate_agent_turn_stream(self, messages: list[dict[str, Any]], **kwargs: Any):
                yield {
                    "type": "tool_call",
                    "call": ToolCallChunk(
                        call_id="cw1", name="hw__reset_board", arguments={"board": "b1"}
                    ),
                }
                yield {
                    "type": "usage",
                    "provider": "local",
                    "model": "mock-model",
                    "input_tokens": 120,
                    "output_tokens": 30,
                    "cached_tokens": 0,
                }

        loop_int = UniversalAgentLoop(
            registry=reg,
            tool_hub=hub,
            hook_engine=PolicyHookEngine(reg),
            llm_gateway=_InterruptLLM(),
            store=store,
        )
        tokens_before = loop_int.quota.get_tenant_snapshot("t1")["tenant_used_tokens"]
        loop_int._filter_permitted_plugins = lambda _p, _req: (  # type: ignore[method-assign]
            ["hw"],
            {"hw": "read-write-guarded"},
        )
        evs_int = list(
            loop_int.stream_chat(
                session_id="sess_int_bill",
                message="Reset board b1",
                principal=p,
                provider="local",
                model="mock-model",
            )
        )
        done_int = [e for e in evs_int if e.get("event") == "done"][-1]
        assert done_int.get("checkpoint_id")
        assert loop_int.quota.get_tenant_snapshot("t1")["tenant_used_tokens"] >= tokens_before + 150

        ckpt_id = done_int["checkpoint_id"]
        admin_p = Principal(
            user_id="u_adm",
            tenant_id="t1",
            username="adm",
            display_name="Adm",
            role="oncall_admin",
            dept="ops",
            security_clearance=2,
        )
        res_resume = loop_int.resume_tool_checkpoint(
            ckpt_id,
            principal=admin_p,
            approved=True,
        )
        assert fail_write_called["count"] == 1
        assert res_resume["status"] == "failed"
        ckpt_after = store.get_tool_checkpoint(ckpt_id, tenant_id="t1", role="oncall_admin")
        assert ckpt_after is not None and ckpt_after["status"] == "failed"

        # 3) 确认历史 orchestrator.py 已彻底退役，唯一内核 loop.py 的流式 done 帧均携带 message_id
        harness_dir = Path(__file__).resolve().parents[1] / "src" / "boardops" / "harness"
        assert not (harness_dir / "orchestrator.py").exists()
        loop_src = (harness_dir / "loop.py").read_text(encoding="utf-8")
        assert '"message_id":' in loop_src
    finally:
        store.close()


# ==================== 5. P0-7 / P1-1 / P1-3 / P1-4 / P1-5: 跨租户操作员防线、OIDC 重放/抗 DoS、配额与审批绑定 ====================


def test_system_operator_metrics_gate_quota_stream_and_oidc_replay(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    with _fresh_api_client(
        monkeypatch, tmp_path, extra_env={"PUBLIC_METRICS_ENABLED": "false"}
    ) as client:
        # 1) 创建非默认租户的 platform_admin（租户级管理员），确认其无法越权操作全局 /rag/v2/sync 与 /metrics
        store = api_main.get_trace_store()
        auth_svc = api_main.get_auth_service()
        store.ensure_tenant_exists(
            tenant_id="tenant_ext",
            name="External Org",
            quota_rpm=0,
            allowed_models=["gemini-4-hydrogen"],
        )
        from boardops.auth.crypto import hash_password

        store.create_user(
            user_id="u_ext_adm",
            tenant_id="tenant_ext",
            username="ext_admin",
            display_name="Ext Admin",
            password_hash=hash_password("ExtAdmin!2026#Secure"),
            role="platform_admin",
            dept="admin",
            security_clearance=2,
        )
        _, tok_ext = auth_svc.login("ext_admin", "ExtAdmin!2026#Secure")  # type: ignore[misc]
        _, tok_sys = auth_svc.login("admin", "BoardOps#Admin2026")  # type: ignore[misc]

        # 租户管理员调用全局 /rag/v2/sync 必须 403
        r_sync = client.post("/rag/v2/sync", headers={"Authorization": f"Bearer {tok_ext}"})
        assert r_sync.status_code == 403

        # PUBLIC_METRICS_ENABLED=false 时：未登录仍 401，即便系统管理员访问公网 /metrics 亦返回 403
        assert client.get("/metrics").status_code == 401
        assert (
            client.get("/metrics", headers={"Authorization": f"Bearer {tok_sys}"}).status_code
            == 403
        )

        # 2) /chat/stream 必须强制执行租户 RPM 配额（tenant_ext quota_rpm=0 -> 429）
        r_stream = client.post(
            "/chat/stream",
            json={"message": "hi", "provider": "gemini", "model": "gemini-4-hydrogen"},
            headers={"Authorization": f"Bearer {tok_ext}"},
        )
        assert r_stream.status_code == 429

        # 3) /models 按租户 allowed_models 过滤（非空精确匹配目录模型 id）；/plugins/mcp/connect 非法 default_risk_level 返回 400
        r_models = client.get("/models", headers={"Authorization": f"Bearer {tok_ext}"})
        assert r_models.status_code == 200
        models_list = r_models.json().get("models", [])
        assert len(models_list) == 1
        assert models_list[0].get("id") == "gemini-4-hydrogen"

        r_bad_risk = client.post(
            "/plugins/mcp/connect",
            json={
                "name": "Bad Risk Server",
                "url": "https://mcp.example.com/mcp",
                "default_risk_level": "super_admin",
            },
            headers={"Authorization": f"Bearer {tok_sys}"},
        )
        assert r_bad_risk.status_code == 400

        # 4) OIDC 失败限流按 IP 隔离（check_account=False）：IP A 连续失败绝不封锁 IP B
        class _FakeReq:
            def __init__(self, ip: str) -> None:
                self.client = type("C", (), {"host": ip})()
                self.headers: dict[str, str] = {}

        req_a = _FakeReq("198.51.100.1")
        req_b = _FakeReq("198.51.100.2")
        for _ in range(26):
            api_main._record_login_failure(req_a, "oidc", record_account=False)  # type: ignore[arg-type]
        # IP B 必须完全不受影响
        api_main._enforce_login_rate_limit(req_b, "oidc", check_account=False)  # type: ignore[arg-type]
        # IP A 必须触发 429
        with pytest.raises(Exception) as exc_info:
            api_main._enforce_login_rate_limit(req_a, "oidc", check_account=False)  # type: ignore[arg-type]
        assert "429" in str(exc_info.value)

    # 5) OIDC Provider：缺失 exp 拒绝、空 allowed_tenants 强制回落 default、同一 id_token 重放拦截
    store_oidc = TraceAndMemoryStore(tmp_path / "oidc_r2.db")
    try:
        provider = OIDCIdentityProvider(
            issuer_url="https://idp.example.com",
            audience="boardops-prod",
            allowed_tenants=set(),
            default_tenant_id="default",
        )
        # 真实 RS256 验签：缺失 exp 声明必须被 verify_id_token 拒绝
        import jwt as pyjwt
        from cryptography.hazmat.primitives.asymmetric import rsa
        from jwt.algorithms import RSAAlgorithm

        priv_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        jwk_dict = json.loads(RSAAlgorithm.to_jwk(priv_key.public_key()))
        jwk_dict["kid"] = "k1"
        provider._fetch_jwks_keys = lambda force_refresh=False: [jwk_dict]  # type: ignore[method-assign]
        tok_no_exp = pyjwt.encode(
            {"sub": "u1", "iss": "https://idp.example.com", "aud": "boardops-prod"},
            priv_key,
            algorithm="RS256",
            headers={"kid": "k1"},
        )
        assert provider.verify_id_token(tok_no_exp) is None

        # 空 allowed_tenants 时忽略恶意 hd 声明，强制绑定 default_tenant_id
        future_exp = int(time.time()) + 300
        provider.verify_id_token = lambda _t: {  # type: ignore[method-assign]
            "sub": "u2",
            "preferred_username": "carol",
            "hd": "hijack_tenant",
            "jti": "oidc_jti_unique_1",
            "exp": future_exp,
        }
        p1 = provider.authenticate({"id_token": "tok_once"}, store_oidc)
        assert p1 is not None and p1.tenant_id == "default"

        # 同一 id_token 二次重放必须被拒绝
        svc = AuthService(store_oidc, Settings(seed_default_users=False, jwt_secret="B" * 40))
        svc.oidc_provider = provider
        provider.verify_id_token = lambda _t: {  # type: ignore[method-assign]
            "sub": "u3",
            "preferred_username": "dave",
            "jti": "oidc_jti_replay_2",
            "exp": future_exp,
        }
        ex1 = svc.oidc_exchange("tok_replay")
        assert ex1 is not None and ex1[1]
        ex2 = svc.oidc_exchange("tok_replay")
        assert ex2 is None
    finally:
        store_oidc.close()


def test_approval_token_extra_params_binding_and_mcp_min_token_length(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    store = TraceAndMemoryStore(tmp_path / "approval_r2.db")
    try:
        secret = "ApprovalSecret_0123456789_ABCDEFGHIJKLMNOPQRSTUVWXYZ"
        tok = mint_approval_token(
            secret,
            thread_id="th_1",
            action_name="sim_write_register",
            target_device="PLL_LMK04828",
            approver="oncall_lead",
            idempotency_key="idem_reg_1",
            tenant_id="tenant_a",
            extra_params={"register_addr": "0x182", "value_hex": "0x01"},
        )
        # 篡改 tenant_id 或 register_addr 均必须验签失败
        ok_bad_tenant, _ = verify_approval_token(
            secret,
            tok,
            thread_id="th_1",
            action_name="sim_write_register",
            target_device="PLL_LMK04828",
            idempotency_key="idem_reg_1",
            tenant_id="tenant_b",
            extra_params={"register_addr": "0x182", "value_hex": "0x01"},
        )
        assert ok_bad_tenant is False

        ok_bad_param, _ = verify_approval_token(
            secret,
            tok,
            thread_id="th_1",
            action_name="sim_write_register",
            target_device="PLL_LMK04828",
            idempotency_key="idem_reg_1",
            tenant_id="tenant_a",
            extra_params={"register_addr": "0x999", "value_hex": "0xFF"},
        )
        assert ok_bad_param is False

        # 合法参数首次消耗通过，二次跨进程（通过持久化 store）重放被拒
        ok1, _ = verify_approval_token(
            secret,
            tok,
            thread_id="th_1",
            action_name="sim_write_register",
            target_device="PLL_LMK04828",
            idempotency_key="idem_reg_1",
            tenant_id="tenant_a",
            extra_params={"register_addr": "0x182", "value_hex": "0x01"},
            consume_once=True,
            nonce_store=store,
        )
        assert ok1 is True
        ok2, _ = verify_approval_token(
            secret,
            tok,
            thread_id="th_1",
            action_name="sim_write_register",
            target_device="PLL_LMK04828",
            idempotency_key="idem_reg_1",
            tenant_id="tenant_a",
            extra_params={"register_addr": "0x182", "value_hex": "0x01"},
            consume_once=True,
            nonce_store=store,
        )
        assert ok2 is False
    finally:
        store.close()

    # 独立 MCP Server 拒绝弱口令 MCP_AUTH_TOKEN (< 32 字符)
    monkeypatch.setenv("MCP_AUTH_TOKEN", "weak-token-12345")
    monkeypatch.setenv("ALLOW_DEV_DEFAULTS", "false")
    monkeypatch.setenv("DEMO_MODE", "false")
    get_settings.cache_clear()
    with tempfile.TemporaryDirectory() as tmp:
        s_mcp = TraceAndMemoryStore(Path(tmp) / "mcp_weak.db")
        set_audit_store(s_mcp)
        try:
            mcp_app = build_mcp_http_app()
            with StarletteTestClient(mcp_app) as c:
                r = c.post(
                    "/mcp",
                    headers={
                        "Authorization": "Bearer weak-token-12345",
                        "Content-Type": "application/json",
                        "Accept": "application/json, text/event-stream",
                    },
                    json={"jsonrpc": "2.0", "id": "1", "method": "tools/list", "params": {}},
                )
                assert r.status_code == 503
        finally:
            s_mcp.close()


# ==================== 6. P1-6 / P1-7 / P1-11: RAG public ACL、BM25 原子切换、SemanticCache top_k/清理、Grafana 指标 ====================


def test_rag_public_acl_bm25_atomic_staging_semantic_cache_and_grafana(tmp_path: Path) -> None:
    # 1) "public" 部门文档对任意普通用户均可见，且 Qdrant 过滤逻辑明确包含 "public"
    acl = ACLContext(tenant_id="t1", user_dept="power_hw", security_clearance=0)
    assert chunk_allowed_for_acl(
        {"tenant_id": "__shared__", "security_level": 0, "allowed_depts": ["public"]},
        acl,
    )
    hybrid_src = (
        Path(__file__).resolve().parents[1] / "src" / "boardops" / "rag" / "hybrid_v2.py"
    ).read_text(encoding="utf-8")
    assert 'sorted({acl_context.user_dept.lower(), "public"})' in hybrid_src

    # 2) HardwareBM25Index 增量暂存（finalize_incremental 前保持 _docs 与 _bm25 一致）与租户级删除隔离
    bm25 = HardwareBM25Index(index_path=tmp_path / "bm25_r2.json")
    c_shared = StructuredChunk(
        chunk_id="c_shared_1",
        source_file="shared.md",
        page=1,
        chunk_index=0,
        section_title="LMK04828",
        registers=["0x182"],
        has_table=False,
        child_text="LMK04828 0x182 register",
        parent_text="LMK04828 0x182 register detail",
        doc_type="markdown",
        subsystem="clock",
    )
    c_priv = StructuredChunk(
        chunk_id="c_priv_1",
        source_file="shared.md",
        page=1,
        chunk_index=1,
        section_title="Private LMK04828",
        registers=["0x182"],
        has_table=False,
        child_text="LMK04828 0x182 tenant_a secret",
        parent_text="LMK04828 0x182 tenant_a secret",
        doc_type="markdown",
        subsystem="clock",
    )
    c_other = StructuredChunk(
        chunk_id="c_other_1",
        source_file="other.md",
        page=1,
        chunk_index=0,
        section_title="TMP117",
        registers=["0x48"],
        has_table=False,
        child_text="TMP117 temperature sensor calibration",
        parent_text="TMP117 temperature sensor calibration",
        doc_type="markdown",
        subsystem="sensor",
    )
    bm25.upsert_source_chunks(
        "shared.md", [c_shared], allowed_depts=["public"], security_level=0, tenant_id="__shared__"
    )
    bm25.upsert_source_chunks(
        "shared.md", [c_priv], allowed_depts=["rf_hw"], security_level=2, tenant_id="tenant_a"
    )
    bm25.upsert_source_chunks(
        "other.md", [c_other], allowed_depts=["public"], security_level=0, tenant_id="__shared__"
    )
    bm25.finalize_incremental()
    assert len(bm25._docs) == 3

    # 增量删除未 finalize 前读快照保持 3 条不崩溃（需传入合法 ACLContext，Fail-Closed）
    bm25.delete_source("shared.md", tenant_ids={"__shared__"})
    assert len(bm25._docs) == 3
    assert (
        len(
            bm25.search(
                "tenant_a secret",
                top_n=5,
                acl_context=ACLContext(
                    tenant_id="tenant_a", user_dept="rf_hw", security_clearance=2
                ),
            )
        )
        >= 1
    )
    bm25.finalize_incremental()
    # 按租户删除 __shared__ 的 shared.md 时不得误删 tenant_a 同名私有文档
    shared_docs = [d for d in bm25._docs if d.get("source_file") == "shared.md"]
    assert len(shared_docs) == 1
    assert shared_docs[0].get("tenant_id") == "tenant_a"

    # 3) SemanticCache 隔离 top_k 且 prune_stale 精准淘汰旧 kb_version
    qclient = QdrantClient(":memory:")
    scache = HardwareSemanticCache(
        qclient, collection_name="sem_r2_test", similarity_threshold=0.90, ttl_seconds=3600
    )
    vec = [1.0, 0.0, 0.0, 0.0]
    scache.store(
        "LMK04828 0x182 位域说明",
        vec,
        {"answer": "top_k=3 answer"},
        provider="local",
        use_reranker=False,
        tenant_id="t1",
        acl_hash="h1",
        kb_version=1,
        model_id="m1",
        top_k=3,
    )
    hit_same, _ = scache.lookup(
        "LMK04828 0x182 位域说明",
        vec,
        provider="local",
        use_reranker=False,
        tenant_id="t1",
        acl_hash="h1",
        kb_version=1,
        model_id="m1",
        top_k=3,
    )
    hit_diff_k, _ = scache.lookup(
        "LMK04828 0x182 位域说明",
        vec,
        provider="local",
        use_reranker=False,
        tenant_id="t1",
        acl_hash="h1",
        kb_version=1,
        model_id="m1",
        top_k=8,
    )
    assert hit_same is not None and hit_diff_k is None
    scache.prune_stale(current_kb_version=2)
    hit_after_prune, _ = scache.lookup(
        "LMK04828 0x182 位域说明",
        vec,
        provider="local",
        use_reranker=False,
        tenant_id="t1",
        acl_hash="h1",
        kb_version=1,
        model_id="m1",
        top_k=3,
    )
    assert hit_after_prune is None

    # 4) RedisDistributedLayer.bump_kb_version Lua 原子推进 1 -> 2
    class _FakeRedisClient:
        def __init__(self) -> None:
            self.kv: dict[str, str] = {}

        def eval(self, script: str, numkeys: int, key: str, min_v: str) -> int:
            cur = int(self.kv.get(key, "1"))
            nxt = max(int(min_v), cur + 1)
            self.kv[key] = str(nxt)
            return nxt

    rl = RedisDistributedLayer("")
    rl._client = _FakeRedisClient()
    assert rl.bump_kb_version(min_version=2) == 2
    assert rl.bump_kb_version(min_version=2) == 3

    # 5) 持久化 kb_version 在 HybridRAGv2 初始化及入库后递增且 logical_source_file 无 UUID 前缀
    class _FixedEmbedder:
        def embed_batch(self, texts: list[str], batch_size: int = 16) -> list[list[float]]:
            _ = batch_size
            return [[0.25, 0.25, 0.25, 0.25] for _ in texts]

    store = TraceAndMemoryStore(tmp_path / "rag_kbv.db")
    try:
        assert store.get_kb_version() == 1
        assert store.bump_kb_version() == 2
        rag = HybridRAGv2(
            settings=Settings(use_qdrant_native_hybrid=True, demo_mode=False),
            qdrant_client=QdrantClient(":memory:"),
            qdrant_mode="memory",
            embedder=_FixedEmbedder(),  # type: ignore[arg-type]
            store=store,
        )
        assert rag._get_kb_version() >= 2
        staged = tmp_path / "abcd1234_LMK04828_Notes.md"
        staged.write_text("# LMK04828 Notes\n0x182 SPI lock bit.", encoding="utf-8")
        ing = rag.ingest_single_file_v3(
            staged,
            allowed_depts=["rf_hw"],
            security_level=1,
            tenant_id="t1",
            logical_source_file="LMK04828_Notes.md",
        )
        assert ing["source_file"] == "LMK04828_Notes.md"
        assert all("abcd1234_" not in str(d.get("child_text", "")) for d in rag.bm25._docs)
    finally:
        store.close()

    # 6) Grafana Panel 10 PromQL 标签名与 telemetry.py 100% 匹配
    dash_path = (
        Path(__file__).resolve().parents[1]
        / "deploy"
        / "grafana"
        / "dashboards"
        / "boardops_overview.json"
    )
    dash = json.loads(dash_path.read_text(encoding="utf-8"))
    p10 = next(p for p in dash["panels"] if p.get("id") == 10)
    exprs = [t["expr"] for t in p10["targets"]]
    assert any(
        "sum by (source)" in e and "boardops_prompt_injection_warnings_total" in e for e in exprs
    )
    assert any(
        "sum by (plugin, tool, status)" in e and "boardops_tool_executions_total" in e
        for e in exprs
    )
    assert not any("vector_type" in e or "risk_level" in e for e in exprs)


# ==================== 7. P2/P3: JWT nbf、hmacctr2 长度前缀 AAD 与 AuditSink 有界驱逐 ====================


def test_jwt_nbf_hmacctr2_framing_and_audit_sink_bounded_eviction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "CryptoTestSecret_0123456789_ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    # 未来生效 nbf 必须被 decode_jwt 拒绝
    tok_future = encode_jwt({"sub": "u1", "nbf": int(time.time()) + 3600}, secret)
    assert decode_jwt(tok_future, secret) is None

    # 强制走 hmacctr2 分支验证长度前缀 AAD 防边界碰撞
    monkeypatch.setitem(sys.modules, "cryptography.hazmat.primitives.ciphers.aead", None)
    ct = encrypt_secret_json({"api_key": "k_123"}, secret, aad="tenant_a|srv_1")
    assert ct.startswith("hmacctr2$")
    assert decrypt_secret_json(ct, secret, aad="tenant_a|srv_1") == {"api_key": "k_123"}
    with pytest.raises(ValueError):
        decrypt_secret_json(ct, secret, aad="tenant_a|srv_2")

    # AuditSink 低频喷洒唯一 actor 必须触发有界淘汰（<= 4096）
    sink = WebhookSIEMAuditSink(
        alert_webhook_url="https://alerts.example.com/hook",
        alert_min_severity="high",
        alert_burst_threshold=5,
        http_post_fn=lambda _u, _b, _h: 200,
    )
    now = 1000.0
    for i in range(4200):
        sink.emit(
            "rbac_denied",
            {"tenant_id": "t1", "actor": f"spray_u_{i}"},
            severity="medium",
            now_ts=now,
        )
    assert len(sink._burst_tracker) <= 4096
