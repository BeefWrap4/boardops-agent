"""Phase 2.5 / Phase 3 分布式云原生能力离线单元与集成测试（无需外部 Docker 即可 CI 100% 绿灯）。

覆盖范围：
1. M1: LangGraph interrupt() 高危写操作人工审批挂起 + Command(resume=...) 批准/拒绝恢复 + 工单落盘；
2. M2: 5 维缓存隔离键（租户/ACL/知识库版本/模型/硬件实体）、Qdrant 5D 语义缓存隔离、Redis Fail-Open 降级；
3. M3: Qdrant 无状态硬件 SparseVector 哈希确定性 + Chunk 级 ACL 过滤（机密文档 0% 越权泄漏）；
4. M4: 独立 MCP 2.x Streamable HTTP 服务 ASGI 联调（只读工具 + RBAC 403 + HMAC 防伪造 + 3 次重试强幂等）；
5. M5: Kafka 告警风暴窗口聚合与幂等去重 + Transactional Outbox 原子写 + 毒丸文档 3 次重试进 DLQ。
"""

from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path
from typing import Any

from qdrant_client import QdrantClient
from starlette.testclient import TestClient

from boardops.agent.graph import BoardDiagnosisAgent
from boardops.config import get_settings
from boardops.llm.client import LLMResponse
from boardops.ops.redis_layer import RedisDistributedLayer
from boardops.ops.security import (
    ACLContext,
    chunk_allowed_for_acl,
    infer_document_acl,
    mint_approval_token,
    verify_approval_token,
)
from boardops.ops.semantic_cache import HardwareSemanticCache
from boardops.ops.trace_store import TraceAndMemoryStore
from boardops.rag.hybrid_v2 import compute_hardware_sparse_vector
from boardops.simulator.board_sim import build_builtin_scenarios
from boardops.tools.mcp_server import (
    build_mcp_http_app,
    get_write_execution_count,
    set_audit_store,
)
from boardops.workers.alarm_worker import AlarmStormWindowBuffer
from boardops.workers.ingest_worker import process_ingest_event


class _StubHighRiskLLM:
    """确定性 Stub LLM：返回可通过 4 项 Verifier 校验的 LMK04828 SPI 写保护锁根因 JSON。"""

    def generate(self, prompt: str, **kwargs: Any) -> LLMResponse:
        del prompt, kwargs
        payload = {
            "root_device": "PLL_LMK04828",
            "root_category": "SPI_WRITE_LOCKED",
            "confidence": "HIGH",
            "escalate_to_human": False,
            "root_cause_summary": "LMK04828 SPI 写保护锁寄存器未解锁导致配置写入被丢弃且 PLL2 失锁。",
            "evidence_chain": [
                "告警风暴首现异常为 PLL_LMK04828:SPI_CFG_REJECTED",
                "寄存器位域解码显示 SPI_LOCK 置位",
            ],
            "action_steps": ["解除 SPI 写保护锁寄存器并重新写入 PLL 配置"],
            "citations": [],
        }
        return LLMResponse(
            text=json.dumps(payload, ensure_ascii=False),
            provider="local",
            model="stub-v3-dpo",
            latency_ms=5.0,
            total_tokens=120,
        )


def test_m1_langgraph_approval_interrupt_and_resume() -> None:
    """验证高危写操作通过 LangGraph interrupt() 挂起，并支持批准执行与拒绝两种 resume 分支。"""
    with tempfile.TemporaryDirectory() as tmp:
        store = TraceAndMemoryStore(Path(tmp) / "test_v3.db")
        set_audit_store(store)
        try:
            agent = BoardDiagnosisAgent(
                llm_gateway=_StubHighRiskLLM(),  # type: ignore[arg-type]
                trace_store=store,
            )
            # 1) 批准分支
            paused = agent.diagnose("spi_bus_lockout", require_approval=True)
            assert paused.status == "pending_approval"
            assert paused.thread_id is not None
            assert paused.pending_approval is not None
            assert paused.pending_approval["action_name"] == "sim_unlock_spi_lock"

            ticket = store.get_approval_ticket(paused.thread_id)
            assert ticket is not None and ticket["status"] == "PENDING"

            resumed = agent.resume_approval(
                paused.thread_id,
                approved=True,
                approver="lead_alice",
                idempotency_key="idem_unit_approve_01",
            )
            assert resumed.status == "completed"
            assert resumed.remediation_result is not None
            assert resumed.remediation_result["executed"] is True
            assert resumed.remediation_result["hardware_audit"]["post_check"] == "PLL_LOCKED"

            ticket_done = store.get_approval_ticket(paused.thread_id)
            assert ticket_done is not None and ticket_done["status"] == "APPROVED_EXECUTED"

            # 2) 拒绝分支
            paused_rej = agent.diagnose("spi_bus_lockout", require_approval=True)
            assert paused_rej.status == "pending_approval" and paused_rej.thread_id
            rejected = agent.resume_approval(
                paused_rej.thread_id,
                approved=False,
                approver="lead_bob",
                reason="现场需要先接示波器抓取波形",
            )
            assert rejected.status == "rejected"
            assert rejected.remediation_result is not None
            assert rejected.remediation_result["approved"] is False
        finally:
            set_audit_store(None)
            store.close()


def test_m2_5d_cache_isolation_and_redis_fail_open() -> None:
    """验证 5 维精确/语义缓存严格隔离（防跨租户/跨密级/旧知识库串台）及 Redis 故障 Fail-Open。"""
    acl_guest = ACLContext(tenant_id="t1", user_dept="guest", security_clearance=0)
    acl_rf = ACLContext(tenant_id="t1", user_dept="rf_hw", security_clearance=2)

    k_guest = RedisDistributedLayer.build_exact_cache_key(
        tenant_id=acl_guest.tenant_id,
        acl_hash=acl_guest.acl_hash,
        kb_version=1,
        model_id="local:v2-dpo",
        entity_signature=["0x182", "lmk04828"],
        question="LMK04828 0x182 位域是什么？",
        use_reranker=False,
    )
    k_rf = RedisDistributedLayer.build_exact_cache_key(
        tenant_id=acl_rf.tenant_id,
        acl_hash=acl_rf.acl_hash,
        kb_version=1,
        model_id="local:v2-dpo",
        entity_signature=["0x182", "lmk04828"],
        question="LMK04828 0x182 位域是什么？",
        use_reranker=False,
    )
    k_kb2 = RedisDistributedLayer.build_exact_cache_key(
        tenant_id=acl_rf.tenant_id,
        acl_hash=acl_rf.acl_hash,
        kb_version=2,
        model_id="local:v2-dpo",
        entity_signature=["0x182", "lmk04828"],
        question="LMK04828 0x182 位域是什么？",
        use_reranker=False,
    )
    assert len({k_guest, k_rf, k_kb2}) == 3

    # Qdrant 内存实例验证 5 维语义缓存隔离
    qclient = QdrantClient(":memory:")
    sem = HardwareSemanticCache(qclient, similarity_threshold=0.85)
    vec = [1.0, 0.0, 0.0, 0.0]
    sem.store(
        "LMK04828 0x182 位域含义",
        vec,
        {"answer": "rf_secret_answer"},
        provider="local",
        use_reranker=False,
        tenant_id="t1",
        acl_hash=acl_rf.acl_hash,
        kb_version=1,
        model_id="v2-dpo",
    )
    hit_rf, _ = sem.lookup(
        "LMK04828 0x182 位域含义",
        vec,
        provider="local",
        use_reranker=False,
        tenant_id="t1",
        acl_hash=acl_rf.acl_hash,
        kb_version=1,
        model_id="v2-dpo",
    )
    assert hit_rf is not None and hit_rf["answer"] == "rf_secret_answer"

    # 不同 ACL / 不同 kb_version 均必须未命中（零串台）
    hit_guest, _ = sem.lookup(
        "LMK04828 0x182 位域含义",
        vec,
        provider="local",
        use_reranker=False,
        tenant_id="t1",
        acl_hash=acl_guest.acl_hash,
        kb_version=1,
        model_id="v2-dpo",
    )
    hit_stale, _ = sem.lookup(
        "LMK04828 0x182 位域含义",
        vec,
        provider="local",
        use_reranker=False,
        tenant_id="t1",
        acl_hash=acl_rf.acl_hash,
        kb_version=2,
        model_id="v2-dpo",
    )
    assert hit_guest is None
    assert hit_stale is None

    # Redis 故障时严格 Fail-Open，绝不抛异常阻断请求
    class _BrokenRedis:
        def get(self, *_args: Any, **_kwargs: Any) -> Any:
            raise TimeoutError("simulated redis freeze")

        def xadd(self, *_args: Any, **_kwargs: Any) -> Any:
            raise ConnectionError("simulated redis down")

    layer = RedisDistributedLayer("")
    layer._client = _BrokenRedis()
    layer._rate_script = lambda **_kwargs: (_ for _ in ()).throw(TimeoutError("redis paused"))
    allowed, _, degraded = layer.check_rate_limit("127.0.0.1", limit=10)
    assert allowed is True and degraded is True
    assert layer.get_exact_cache("any_key") is None
    ev_id = layer.publish_sse_event("run_1", "token", {"delta": "ok"})
    assert ev_id.startswith("local-")


def test_m3_sparse_vector_determinism_and_chunk_acl() -> None:
    """验证无状态硬件 SparseVector 哈希确定性与 Chunk 级 ACL 零越权策略。"""
    sv1 = compute_hardware_sparse_vector("LMK04828 寄存器 0x182 PLL2_DLD 失锁", is_query=True)
    sv2 = compute_hardware_sparse_vector("LMK04828 寄存器 0x182 PLL2_DLD 失锁", is_query=True)
    assert sv1.indices == sv2.indices and len(sv1.indices) >= 4
    assert sv1.values == sv2.values

    ecn_depts, ecn_lvl = infer_document_acl("ECN_2026_Hardware_Errata.docx", "docx", "clock")
    pdf_depts, pdf_lvl = infer_document_acl("ti_lmk04828_datasheet.pdf", "datasheet_pdf", "clock")
    assert ecn_lvl == 2 and pdf_lvl == 0

    guest = ACLContext(user_dept="guest", security_clearance=0)
    rf_eng = ACLContext(user_dept="rf_hw", security_clearance=2)

    assert (
        chunk_allowed_for_acl({"allowed_depts": ecn_depts, "security_level": ecn_lvl}, guest)
        is False
    )
    assert (
        chunk_allowed_for_acl({"allowed_depts": pdf_depts, "security_level": pdf_lvl}, guest)
        is True
    )
    assert (
        chunk_allowed_for_acl({"allowed_depts": ecn_depts, "security_level": ecn_lvl}, rf_eng)
        is True
    )


def test_m4_standalone_mcp_streamable_http_security_and_idempotency(monkeypatch) -> None:
    """验证独立 MCP Streamable HTTP 容器接口：Fail-Closed Bearer 鉴权 + 未授权拒绝 + HMAC 防篡改 + 3 次重试仅执行一次。"""
    monkeypatch.setenv("MCP_AUTH_TOKEN", "test-mcp-bearer-secret-token-32chars")
    get_settings.cache_clear()
    with tempfile.TemporaryDirectory() as tmp:
        store = TraceAndMemoryStore(Path(tmp) / "mcp_test.db")
        set_audit_store(store)
        try:
            app = build_mcp_http_app()
            headers = {
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                "Authorization": "Bearer test-mcp-bearer-secret-token-32chars",
            }
            with TestClient(app) as client:
                assert client.get("/health").status_code == 200
                # 0) 缺失 Bearer 令牌必须被 Fail-Closed 拦截 (401)
                r_no_bearer = client.post(
                    "/mcp",
                    headers={
                        "Content-Type": "application/json",
                        "Accept": "application/json, text/event-stream",
                    },
                    json={"jsonrpc": "2.0", "id": "0", "method": "tools/list", "params": {}},
                )
                assert r_no_bearer.status_code == 401

                # 1) 未授权角色调用写工具 -> 403
                r_unauth = client.post(
                    "/mcp",
                    headers=headers,
                    json={
                        "jsonrpc": "2.0",
                        "id": "1",
                        "method": "tools/call",
                        "params": {
                            "name": "sim_unlock_spi_lock",
                            "arguments": {
                                "target_device": "PLL_LMK04828",
                                "thread_id": "th_sec_1",
                                "approval_token": "fake.token.sig",
                                "idempotency_key": "idem_unauth",
                                "role": "viewer",
                            },
                        },
                    },
                )
                body_unauth = json.loads(r_unauth.json()["result"]["content"][0]["text"])
                assert body_unauth["authorized"] is False and body_unauth["http_status"] == 403

                # 2) 合法 HMAC 令牌（强绑定 idempotency_key）+ 相同 idempotency_key 重放 3 次 -> 底层仅执行 1 次
                secret = get_settings().mcp_approval_secret
                idem_key = "idem_mcp_triple_replay_01"
                token = mint_approval_token(
                    secret,
                    thread_id="th_sec_1",
                    action_name="sim_unlock_spi_lock",
                    target_device="PLL_LMK04828",
                    approver="oncall_lead",
                    idempotency_key=idem_key,
                )
                ok, who = verify_approval_token(
                    secret,
                    token,
                    thread_id="th_sec_1",
                    action_name="sim_unlock_spi_lock",
                    target_device="PLL_LMK04828",
                    idempotency_key=idem_key,
                )
                assert ok is True and who == "oncall_lead"

                results = []
                for idx in range(3):
                    resp = client.post(
                        "/mcp",
                        headers=headers,
                        json={
                            "jsonrpc": "2.0",
                            "id": f"call_{idx}",
                            "method": "tools/call",
                            "params": {
                                "name": "sim_unlock_spi_lock",
                                "arguments": {
                                    "target_device": "PLL_LMK04828",
                                    "thread_id": "th_sec_1",
                                    "approval_token": token,
                                    "idempotency_key": idem_key,
                                    "role": "oncall_admin",
                                },
                            },
                        },
                    )
                    results.append(json.loads(resp.json()["result"]["content"][0]["text"]))

                assert results[0]["executed"] is True and results[0]["idempotent_replay"] is False
                assert results[1]["idempotent_replay"] is True
                assert results[2]["idempotent_replay"] is True
                assert (
                    results[0]["execution_id"]
                    == results[1]["execution_id"]
                    == results[2]["execution_id"]
                )
                assert get_write_execution_count(f"sim_unlock_spi_lock:{idem_key}") == 1

                # 3) 拿同一令牌换一个新 idempotency_key 企图跨次重放 -> 严格 403 拒绝
                r_replay_new = client.post(
                    "/mcp",
                    headers=headers,
                    json={
                        "jsonrpc": "2.0",
                        "id": "call_hijack",
                        "method": "tools/call",
                        "params": {
                            "name": "sim_unlock_spi_lock",
                            "arguments": {
                                "target_device": "PLL_LMK04828",
                                "thread_id": "th_sec_1",
                                "approval_token": token,
                                "idempotency_key": "idem_hijack_new",
                                "role": "oncall_admin",
                            },
                        },
                    },
                )
                body_hijack = json.loads(r_replay_new.json()["result"]["content"][0]["text"])
                assert body_hijack["authorized"] is False and body_hijack["http_status"] == 403
        finally:
            set_audit_store(None)
            store.close()


def test_m5_alarm_storm_window_outbox_and_dlq() -> None:
    """验证告警风暴窗口聚合幂等去重、Outbox 原子入队及毒丸文档 3 次失败后转入 DLQ。"""
    with tempfile.TemporaryDirectory() as tmp:
        store = TraceAndMemoryStore(Path(tmp) / "workers_test.db")
        try:
            # 1) 告警风暴窗口聚合与幂等事故落盘
            scenarios = build_builtin_scenarios()
            s01 = scenarios["pll_unlock_cascade"]
            buf = AlarmStormWindowBuffer(window_sec=1.0, max_events_per_board=1000)
            for _ in range(5):  # 放大 5 倍模拟高频告警风暴
                for ev in s01.events:
                    buf.add_event("board-slot-01", ev.model_dump(mode="json"))

            inc1 = buf.flush_board("board-slot-01", store=store)
            assert inc1 is not None
            assert inc1["created"] is True
            assert inc1["noise_reduction_pct"] >= 85.0

            # 同一去重时间桶内再次刷盘 -> incident_id 幂等去重 (created=False)
            for ev in s01.events:
                buf.add_event("board-slot-01", ev.model_dump(mode="json"))
            inc2 = buf.flush_board("board-slot-01", store=store)
            assert inc2 is not None and inc2["created"] is False
            assert len(store.list_incidents()) == 1

            # 2) Transactional Outbox 原子写与消费流转
            job_info = store.create_ingest_job_with_outbox(
                filename="poison.pdf",
                file_path=str(Path(tmp) / "missing_poison.pdf"),
                doc_type="datasheet_pdf",
                security_level=1,
                allowed_depts=["rf_hw", "admin"],
            )
            unpub = store.fetch_unpublished_outbox()
            assert len(unpub) == 1 and unpub[0]["event_id"] == job_info["event_id"]
            store.mark_outbox_published(job_info["event_id"])
            assert store.fetch_unpublished_outbox() == []

            # 3) 毒丸文档 3 次退避重试后精准投递 DLQ
            dlq_captured: list[dict[str, Any]] = []

            async def _capture_dlq(env: dict[str, Any]) -> None:
                dlq_captured.append(env)

            res = asyncio.run(
                process_ingest_event(
                    unpub[0]["payload"],
                    rag_engine=None,  # type: ignore[arg-type]
                    store=store,
                    publish_dlq=_capture_dlq,
                    max_retries=3,
                    backoff_base_sec=0.01,
                )
            )
            assert res["status"] == "DLQ_FAILED" and res["attempts"] == 3
            assert len(dlq_captured) == 1 and dlq_captured[0]["dlq_topic"] == "rag.ingest.dlq"
            job_row = store.get_ingest_job(job_info["job_id"])
            assert (
                job_row is not None
                and job_row["status"] == "DLQ_FAILED"
                and job_row["retry_count"] == 3
            )
        finally:
            store.close()
