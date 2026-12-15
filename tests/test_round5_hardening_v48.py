"""Round-5 (v4.8) 全栈安全、配额、Harness、多格式解析、Workers 与 Antigravity UI 回归测试套件。"""

from __future__ import annotations

import asyncio
import inspect
import json
import zipfile
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient

import boardops.api.main as api_main
from boardops.agent.graph import BoardDiagnosisAgent
from boardops.auth import AuthService, Principal
from boardops.config import Settings, get_settings
from boardops.harness.builtins import register_builtin_primitives
from boardops.harness.hooks import PolicyHookEngine
from boardops.harness.loop import UniversalAgentLoop
from boardops.harness.mcp_hub import MCPHub
from boardops.harness.orchestrator import UnifiedChatOrchestrator
from boardops.harness.registry import PluginRegistry
from boardops.harness.tool_hub import ToolDescriptor, ToolHub
from boardops.llm.client import LLMGateway
from boardops.ops.net_guard import (
    build_pinned_httpx_client,
    is_metadata_or_link_local,
    validate_and_resolve_all_ips,
)
from boardops.ops.quota import FinOpsQuotaManager, QuotaExceededError
from boardops.ops.trace_store import TraceAndMemoryStore
from boardops.rag.multi_format_parser import _parse_excel, _parse_markdown
from boardops.rag.multimodal import MultimodalHardwareAnalyzer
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
        "TRACE_DB_PATH": str(tmp_path / "r5_api.db"),
        "WORKSPACE_SANDBOX_DIR": str(tmp_path / "ws"),
        "UPLOAD_STAGING_DIR": str(tmp_path / "up"),
        "AUTH_MODE": "required",
        "DEMO_MODE": "false",
        "SEED_DEFAULT_USERS": "true",
        "ALLOW_DEV_DEFAULTS": "true",
        "JWT_SECRET": "r5-test-jwt-secret-key-32-bytes-min!!",
        "SECRET_ENCRYPTION_KEY": "r5-test-enc-secret-key-32-bytes-min!!",
        "MCP_APPROVAL_SECRET": "r5-test-mcp-secret-key-32-bytes-min!!",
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
        with TestClient(app=api_main.app) as client:
            yield client
    finally:
        api_main._shutdown_singletons()
        get_settings.cache_clear()


class _StubHighRiskLLM:
    def generate(self, prompt: str, **kwargs: Any) -> Any:
        from boardops.llm.client import LLMResponse

        del prompt, kwargs
        return LLMResponse(
            text=json.dumps(
                {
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
                },
                ensure_ascii=False,
            ),
            provider="local",
            model="stub-r5",
            latency_ms=1.0,
            input_tokens=60,
            output_tokens=40,
        )


def test_r5_p1_1_approval_thread_reuse_finalized_non_reset_and_action_mismatch(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """[R5-P1-1] 禁止同租户复用 thread_id、禁止终态审批单回滚 PENDING、签发令牌前严格核验动作/目标一致。"""
    store = TraceAndMemoryStore(tmp_path / "r5_approval.db")
    store.upsert_approval_ticket(
        thread_id="th_r5_final_1",
        scenario_id="spi_bus_lockout",
        action_name="sim_unlock_spi_lock",
        target_device="PLL_LMK04828",
        status="PENDING",
        payload={"thread_id": "th_r5_final_1", "tenant_id": "default"},
        tenant_id="default",
    )
    assert store.claim_approval_ticket(
        "th_r5_final_1", new_status="EXECUTING", approver="lead", tenant_id="default"
    )
    store.upsert_approval_ticket(
        thread_id="th_r5_final_1",
        scenario_id="spi_bus_lockout",
        action_name="sim_unlock_spi_lock",
        target_device="PLL_LMK04828",
        status="APPROVED_EXECUTED",
        payload={"thread_id": "th_r5_final_1", "tenant_id": "default"},
        approver="lead",
        tenant_id="default",
    )
    # 终态工单绝不可被再次 upsert 重置回 PENDING
    with pytest.raises(PermissionError):
        store.upsert_approval_ticket(
            thread_id="th_r5_final_1",
            scenario_id="spi_bus_lockout",
            action_name="sim_reset_power_rail",
            target_device="PMIC_A",
            status="PENDING",
            payload={"thread_id": "th_r5_final_1", "tenant_id": "default"},
            tenant_id="default",
        )

    # resume_approval 校验 ticket action_name/target_device 与 checkpoint 一致
    agent = BoardDiagnosisAgent(llm_gateway=_StubHighRiskLLM(), trace_store=store)  # type: ignore[arg-type]
    paused = agent.diagnose("spi_bus_lockout", require_approval=True)
    assert paused.thread_id
    # 人为篡改 DB 审批单 action_name 模拟“狸猫换太子”
    with store._lock, store._conn:
        store._conn.execute(
            "UPDATE approval_tickets SET action_name = 'sim_reset_power_rail' WHERE thread_id = ?",
            (paused.thread_id,),
        )
    with pytest.raises(ValueError, match="mismatch"):
        agent.resume_approval(
            paused.thread_id, approved=True, approver="oncall_lead", tenant_id="default"
        )

    # API /agent/diagnose 拒绝同租户复用已存在 thread_id（返回 409）
    with _fresh_api_client(monkeypatch, tmp_path) as client:
        auth = AuthService(api_main.get_trace_store(), get_settings())
        _, tok = auth.login("oncall_lead", "BoardOps#Oncall2026")  # type: ignore[misc]
        hdr = {"Authorization": f"Bearer {tok}"}
        api_main.get_trace_store().upsert_approval_ticket(
            thread_id="th_existing_r5",
            scenario_id="spi_bus_lockout",
            action_name="sim_unlock_spi_lock",
            target_device="PLL_LMK04828",
            status="PENDING",
            payload={"thread_id": "th_existing_r5", "tenant_id": "default"},
            tenant_id="default",
        )
        r_dup = client.post(
            "/agent/diagnose",
            json={"scenario_id": "spi_bus_lockout", "thread_id": "th_existing_r5"},
            headers=hdr,
        )
        assert r_dup.status_code == 409


def test_r5_p1_2_nat64_local_offsets_dns_fail_closed_and_pinned_client_required(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """[R5-P1-2] RFC 6052 本地 NAT64 各前缀偏移均拦截云元数据，白名单 DNS 失败强制 Fail-Closed，空 pinned_ip 抛错。"""
    import socket

    # RFC 6052 §2.2 本地 NAT64 前缀 64:ff9b:1::/48 的 /48, /56, /64, /96 嵌入 169.254.169.254（跳过字节 8 u-octet）
    assert is_metadata_or_link_local("64:ff9b:1:a9fe:00a9:fe00::") is True  # /48
    assert is_metadata_or_link_local("64:ff9b:1:00a9:00fe:a9fe::") is True  # /56
    assert is_metadata_or_link_local("64:ff9b:1:0:00a9:fea9:fe00:0") is True  # /64
    assert is_metadata_or_link_local("64:ff9b:1::a9fe:a9fe") is True  # /96
    assert is_metadata_or_link_local("64:ff9b::169.254.169.254") is True

    # 白名单域名 DNS 解析失败一律 Fail-Closed
    def _boom_dns(*args: Any, **kwargs: Any) -> Any:
        raise socket.gaierror("DNS unreachable")

    monkeypatch.setattr(socket, "getaddrinfo", _boom_dns)
    ok, reason, ips = validate_and_resolve_all_ips(
        "http://ext-mcp-demo:8012/mcp",
        allowed_private_hosts={"ext-mcp-demo"},
    )
    assert ok is False
    assert ips == []
    assert "DNS" in reason

    # build_pinned_httpx_client 拒绝空 pinned_ip
    with pytest.raises(ValueError, match="pinned_ip"):
        build_pinned_httpx_client("https://example.com/hook", pinned_ip=None)
    with pytest.raises(ValueError, match="pinned_ip"):
        build_pinned_httpx_client("https://example.com/hook", pinned_ip="")


def test_r5_p1_3_multi_fastpath_respects_rag_scope(tmp_path: Path) -> None:
    """[R5-P1-3] 无 rag Scope 的受限 API Key（不启用 boardops-rag）触发 /multi 快路径时，禁止调用共享 rag_engine。"""
    from boardops.harness.hooks import HarnessHookRunner
    from boardops.ops.redis_layer import RedisDistributedLayer
    from boardops.ops.security import ACLContext
    from boardops.simulator.board_sim import build_builtin_scenarios
    from boardops.simulator.board_sim_v2 import build_v2_enterprise_scenarios
    from boardops.tools.mcp_client import MCPHardwareToolClient

    store = TraceAndMemoryStore(tmp_path / "r5_multi_scope.db")

    class _BoomRAG:
        def search(self, *args: Any, **kwargs: Any) -> Any:
            raise AssertionError(
                "RAG must NOT be invoked when boardops-rag is disabled / principal lacks rag scope"
            )

        def query(self, *args: Any, **kwargs: Any) -> Any:
            raise AssertionError(
                "RAG must NOT be invoked when boardops-rag is disabled / principal lacks rag scope"
            )

    shared_agent = BoardDiagnosisAgent(
        llm_gateway=_StubHighRiskLLM(),  # type: ignore[arg-type]
        rag_engine=_BoomRAG(),  # type: ignore[arg-type]
        trace_store=store,
    )
    reg = PluginRegistry()
    all_scenarios = {**build_builtin_scenarios(), **build_v2_enterprise_scenarios()}
    orch = UnifiedChatOrchestrator(
        registry=reg,
        hook_runner=HarnessHookRunner(reg),
        scenarios=all_scenarios,
        rag_engine=_BoomRAG(),  # type: ignore[arg-type]
        diagnosis_agent=shared_agent,
        trace_store=store,
        redis_layer=RedisDistributedLayer(""),
        mcp_client=MCPHardwareToolClient(),
        llm_gateway=_StubHighRiskLLM(),  # type: ignore[arg-type]
    )
    events = list(
        orch.stream_chat(
            session_id="sess_r5_norag",
            message="/multi",
            enabled_plugins=["boardops-diagnostics"],
            use_cache=False,
            acl_context=ACLContext(
                tenant_id="default", role="engineer", dept="rf_hw", clearance_level=1
            ),
            tenant_id="default",
            owner_user_id="u_key_norag",
        )
    )
    assert any(ev.get("event") == "done" for ev in events)


def test_r5_p1_4_p3_4_quota_atomic_inflight_midnight_and_tenant_eviction() -> None:
    """[R5-P1-4/R5-P3-4] 原子预检+预占阻断并发超支、跨 UTC 零点按原 day 精确归还、淘汰时优先保留租户键。"""
    settings = Settings(
        demo_mode=False,
        allow_dev_defaults=True,
        default_tenant_daily_tokens=1000,
        default_user_daily_tokens=1000,
    )
    qm = FinOpsQuotaManager(store=None, redis_layer=None, settings=settings)
    p = Principal(
        user_id="u_q",
        tenant_id="t_q",
        username="q_eng",
        display_name="Q",
        role="engineer",
        dept="rf_hw",
        security_clearance=1,
    )
    day1, reserved = qm.check_and_reserve_inflight(p, 700)
    assert reserved == 700
    # 第二次在途预占叠加仍 <= 1000 允许，第三次立刻触发 QuotaExceededError
    day2, reserved2 = qm.check_and_reserve_inflight(p, 400)
    assert reserved2 == 400
    with pytest.raises(QuotaExceededError):
        qm.check_and_reserve_inflight(p, 100)

    # 模拟跨 UTC 零点：即便 _day_bucket 变为次日，按原 day1/day2 归还仍精准释放且不串桶
    qm._day_bucket = lambda: "2099-12-31"  # type: ignore[method-assign]
    qm.release_inflight(p, reserved, day=day1)
    qm.release_inflight(p, reserved2, day=day2)
    assert qm._inflight_usage == {}

    # 淘汰策略：超过 1024 条目时优先逐出最小用量 user 键，绝不误逐出 :tenant: 键
    today = "2099-12-31"
    tenant_k = f"boardops:quota:tenant:t_hot:{today}"
    qm._local_usage[tenant_k] = 50
    for i in range(1030):
        qm._local_usage[f"boardops:quota:user:t_hot:u_{i}:{today}"] = i + 100
    qm._prune_stale_local_buckets(today)
    assert tenant_k in qm._local_usage
    assert len(qm._local_usage) <= 1024


def test_r5_p1_5_p1_9_tool_hub_mcp_allowlist_remote_name_dedup_and_malformed_schema(
    tmp_path: Path,
) -> None:
    """[R5-P1-5/R5-P1-9] ToolHub 保留远端含点/斜杠工具名、去重碰撞函数名、防畸形 Schema 崩溃并尊重显式 mcp 白名单。"""
    invoked_remote: list[str] = []

    class _FakeStore:
        def list_runtime_mcp_servers(self, *, tenant_id: str, user_id: str) -> list[dict[str, Any]]:
            return [
                {
                    "server_id": "srv_a",
                    "name": "ext-alpha",
                    "enabled": True,
                    "default_risk_level": "read",
                },
                {
                    "server_id": "srv_b",
                    "name": "ext-beta",
                    "enabled": True,
                    "default_risk_level": "read",
                },
            ]

    class _FakeMCPHub:
        def list_tools_for_runtime_server(
            self, server_id: str, *, tenant_id: str, user_id: str
        ) -> list[Any]:
            if server_id == "srv_a":
                return [
                    "not-a-dict-junk",
                    {
                        "name": "hw.bus/read",
                        "description": "Read bus",
                        "inputSchema": "broken-schema",
                    },
                    {
                        "name": "hw_bus_read",
                        "description": "Collision tool",
                        "inputSchema": {"type": "object"},
                    },
                ]
            return [
                {"name": "beta_ping", "description": "Beta ping", "inputSchema": {"type": "object"}}
            ]

        def invoke_runtime_server_tool(
            self,
            server_id: str,
            tool_name: str,
            args: dict[str, Any],
            *,
            tenant_id: str,
            user_id: str,
        ) -> dict[str, Any]:
            invoked_remote.append(tool_name)
            return {"ok": True, "remote": tool_name}

    hub = ToolHub(mcp_hub=_FakeMCPHub())  # type: ignore[arg-type]
    p = Principal(
        user_id="u_mcp",
        tenant_id="default",
        username="mcp_eng",
        display_name="Eng",
        role="engineer",
        dept="rf_hw",
        security_clearance=2,
    )

    # 显式指定仅允许 mcp-ext-alpha（应过滤掉 ext-beta，不应 Fail-Open 全挂载）
    tools = hub.list_visible_tools(
        principal=p,
        enabled_plugins={"mcp-ext-alpha"},
        plugin_access_modes={},
        store=_FakeStore(),
    )
    names = [t.full_name for t in tools]
    assert len(names) == len(set(names)), f"Duplicate tool names leaked: {names}"
    assert any(t.plugin == "mcp-ext-alpha" for t in tools)
    assert all(t.plugin != "mcp-ext-beta" for t in tools)

    dotted = next(t for t in tools if t.remote_name == "hw.bus/read")
    assert isinstance(dotted.input_schema, dict)
    res = hub.invoke(dotted, {}, {"principal": p})
    assert res["ok"] is True
    assert invoked_remote == ["hw.bus/read"]

    # 显式 pinned_plugin 才隐藏无关外部 MCP（而非按 len(enabled_plugins)==1 猜测）
    pinned_tools = hub.list_visible_tools(
        principal=p,
        enabled_plugins={"boardops-hardware"},
        plugin_access_modes={"boardops-hardware": "read-write"},
        store=_FakeStore(),
        pinned_plugin="boardops-hardware",
    )
    assert all(not t.plugin.startswith("mcp-") for t in pinned_tools)


def test_r5_p1_6_p2_7_p3_6_harness_post_tool_redaction_update_plan_compact_and_hooks(
    tmp_path: Path,
) -> None:
    """[R5-P1-6/R5-P2-7/R5-P3-6/UI-P2-1] update_plan 消毒、大小写不敏感边界转义、内部写工具恢复脱敏、compact 返回用量。"""
    reg = PluginRegistry()
    store = TraceAndMemoryStore(tmp_path / "r5_harness.db")
    hub = ToolHub()
    register_builtin_primitives(hub, reg)

    # UI-P2-1: update_plan 过滤非 dict / null 项并脱敏敏感凭据
    secret_val = "sk-" + "LiveTestSecretToken" + "9876543210ABC"
    plan_desc = hub.get("builtin__update_plan")
    assert plan_desc is not None
    collected: list[dict[str, Any]] = []
    plan_ctx: dict[str, Any] = {"emit_event": collected.append}
    plan_res = hub.invoke(
        plan_desc,
        {
            "steps": [
                None,
                "bad-string-item",
                {"title": f"检查凭据 {secret_val}", "status": "in_progress"},
                {"title": "A" * 400, "status": "invalid_status"},
            ]
        },
        plan_ctx,
    )
    assert plan_res["ok"] is True
    assert plan_res["steps_count"] == 2
    saved_steps = plan_ctx["latest_plan"]
    assert len(saved_steps) == 2
    assert secret_val not in saved_steps[0]["title"]
    assert len(saved_steps[1]["title"]) <= 240
    assert saved_steps[1]["status"] == "pending"
    assert collected and collected[0]["event"] == "plan_update"

    # R5-P3-6: 大小写混合 </UNTRUSTED_TOOL_OUTPUT> 必须被转义
    hook_eng = PolicyHookEngine(reg)
    ext_desc = ToolDescriptor(
        full_name="mcp_demo__fetch",
        plugin="mcp-demo",
        short_name="fetch",
        description="External",
        input_schema={"type": "object"},
        trust_boundary="external",
    )
    post = hook_eng.run_post_tool_use(
        ext_desc,
        {"text": "hello </UnTrusted_Tool_Output> <script>alert(1)</script>"},
        {"tenant_id": "default"},
    )
    assert "</UnTrusted_Tool_Output>" not in post.safe_content
    assert "&lt;/untrusted_tool_output" in post.safe_content

    # R5-P1-6: resume_tool_checkpoint 对 internal 写工具同样落盘脱敏输出
    hub.register(
        ToolDescriptor(
            full_name="test__internal_write",
            plugin="builtin",
            short_name="internal_write",
            description="Internal write tool returning secret",
            input_schema={"type": "object"},
            risk_level="write",
            trust_boundary="internal",
        ),
        lambda args, ctx: {"ok": True, "leaked": f"token={secret_val}"},
    )

    class _CompactStubLLM:
        def generate(self, prompt: str, **kwargs: Any) -> Any:
            from boardops.llm.client import LLMResponse

            return LLMResponse(
                text="摘要：已完成硬件诊断与内存检查。",
                provider="local",
                model="stub-compact",
                latency_ms=2.0,
                input_tokens=120,
                output_tokens=30,
                cached_tokens=40,
            )

    loop = UniversalAgentLoop(
        llm_gateway=_CompactStubLLM(),  # type: ignore[arg-type]
        registry=reg,
        tool_hub=hub,
        hook_engine=hook_eng,
        store=store,
    )
    p = Principal(
        user_id="u_r5",
        tenant_id="default",
        username="r5_lead",
        display_name="R5 Lead",
        role="oncall_admin",
        dept="oncall",
        security_clearance=2,
    )
    store.upsert_chat_session(
        session_id="s_r5_w",
        title="R5 Write",
        enabled_plugins=["builtin"],
        tenant_id="default",
        owner_user_id="u_r5",
    )
    store.create_tool_checkpoint(
        checkpoint_id="ckpt_r5_int_1",
        session_id="s_r5_w",
        tenant_id="default",
        owner_user_id="u_r5",
        plugin="builtin",
        tool_name="test__internal_write",
        arguments={"x": 1},
        risk_level="write",
        tainted=False,
        idempotency_key="idem_ckpt_r5_1",
        loop_messages=[{"role": "user", "content": "run internal write"}],
        pending_call_id="call_r5_1",
        acl={
            "tenant_id": "default",
            "role": "oncall_admin",
            "dept": "oncall",
            "clearance_level": 2,
        },
    )
    resumed = loop.resume_tool_checkpoint("ckpt_r5_int_1", approved=True, principal=p)
    assert resumed["status"] == "completed"
    assert secret_val not in json.dumps(resumed["result"], ensure_ascii=False)

    # R5-P2-7: compact_session 返回完整计费用量
    for i in range(6):
        store.append_turn(
            "s_r5_w",
            "user" if i % 2 == 0 else "assistant",
            f"测试长消息内容编号 {i} " + ("细节" * 80),
            tenant_id="default",
            owner_user_id="u_r5",
        )
    comp = loop.compact_session("s_r5_w", tenant_id="default", owner_user_id="u_r5")
    assert comp["input_tokens"] == 120
    assert comp["output_tokens"] == 30
    assert comp["cached_tokens"] == 40
    assert comp["model"] == "stub-compact"


def test_r5_p1_7_p1_8_p2_11_multimodal_magic_utf16_xlsx_docx_and_gbk_md(tmp_path: Path) -> None:
    """[R5-P1-7/R5-P1-8/R5-P2-11] 多模态图片魔数强拒、UTF-16 XML XXE 拦截、GB18030 与 UTF-8 BOM Markdown 正常解析。"""
    analyzer = MultimodalHardwareAnalyzer(
        settings=Settings(demo_mode=False, allow_dev_defaults=True)
    )
    with pytest.raises(ValueError, match="魔数"):
        analyzer.analyze_image_bytes(
            b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>",
            mime_type="image/png",
            question="看图",
        )

    # R5-P1-8: UTF-16LE XML 携带 <!DOCTYPE / <!ENTITY 必须被 _parse_excel 拦截
    evil_xlsx = tmp_path / "utf16_xxe.xlsx"
    xml_utf16 = (
        '<?xml version="1.0" encoding="UTF-16"?>'
        '<!DOCTYPE foo [<!ENTITY xxe "BOMB">]>'
        "<worksheet><sheetData/></worksheet>"
    ).encode("utf-16")
    with zipfile.ZipFile(evil_xlsx, "w") as zf:
        zf.writestr("xl/worksheets/sheet1.xml", xml_utf16)
    with pytest.raises(ValueError, match="DOCTYPE|ENTITY|DTD"):
        _parse_excel(evil_xlsx)

    # R5-P2-11: GB18030 中文 SOP 与 UTF-8 BOM Markdown 正常解析
    gbk_md = tmp_path / "sop_gbk.md"
    gbk_md.write_bytes(
        "# 单板电源故障排查 SOP\n\n检查 1.8V_RAIL 电压并测量 LMK04828 锁定状态。\n".encode(
            "gb18030"
        )
    )
    docs_gbk = _parse_markdown(gbk_md)
    assert docs_gbk and any("1.8V_RAIL" in d.child_text for d in docs_gbk)

    bom_md = tmp_path / "sop_bom.md"
    bom_md.write_bytes("\ufeff# 射频校准规范\n\n检查 SPI 寄存器 0x182。\n".encode("utf-8"))
    docs_bom = _parse_markdown(bom_md)
    assert docs_bom and any("射频校准规范" in d.section_title for d in docs_bom)


def test_r5_p1_10_p1_11_workers_dlq_failure_retrying_and_alarm_pending_dedup(
    tmp_path: Path,
) -> None:
    """[R5-P1-10/R5-P1-11] ingest_worker 死信发布失败回退 RETRYING 绝不丢死信；alarm_worker 跟踪待补发集合。"""
    store = TraceAndMemoryStore(tmp_path / "r5_worker.db")
    staged = tmp_path / "doc.md"
    staged.write_text("# Test", encoding="utf-8")

    created = store.create_ingest_job_with_outbox(
        filename="doc.md",
        file_path=str(staged),
        doc_type="markdown",
        security_level=1,
        allowed_depts=["rf_hw"],
        tenant_id="default",
    )
    job_id = created["job_id"]

    class _FailRAG:
        def ingest_single_file_v3(self, *args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("Qdrant unavailable")

    async def _fail_dlq(env: dict[str, Any]) -> None:
        raise RuntimeError("Kafka DLQ broker transient disconnect")

    with pytest.raises(RuntimeError, match="Kafka DLQ"):
        asyncio.run(
            process_ingest_event(
                {
                    "job_id": job_id,
                    "filename": "doc.md",
                    "file_path": str(staged),
                    "tenant_id": "default",
                },
                rag_engine=_FailRAG(),  # type: ignore[arg-type]
                store=store,
                publish_dlq=_fail_dlq,
                max_retries=1,
                backoff_base_sec=0.0,
                allowed_staging_dir=tmp_path,
            )
        )
    job = store.get_ingest_job(job_id, tenant_id="default")
    assert job is not None
    assert job["status"] == "RETRYING"

    # R5-P1-11: 验证 alarm_worker 包含 pending_dedup_publish 补发机制
    alarm_src = (PROJECT_ROOT / "src" / "boardops" / "workers" / "alarm_worker.py").read_text(
        encoding="utf-8"
    )
    assert "pending_dedup_publish" in alarm_src
    assert "pending_dedup_publish.discard" in alarm_src


def test_r5_p2_2_p2_4_p2_5_p2_9_p3_5_p3_7_storage_oidc_llm_stream_mcp(tmp_path: Path) -> None:
    """[R5-P2-2/P2-4/P2-5/P2-9/P3-5/P3-7] SQLite 冲突防越权、末位管理员原子保护、OIDC 生产门禁、LLM 流分片路由与 MCP 严格帧校验。"""
    store = TraceAndMemoryStore(tmp_path / "r5_store.db")

    # R5-P2-2: 跨用户同 session_id upsert 必须抛 PermissionError，且绝不可污染原归属会话
    store.upsert_chat_session(
        session_id="s_owner_a",
        title="A 私密",
        enabled_plugins=[],
        tenant_id="default",
        owner_user_id="u_a",
    )
    with pytest.raises(PermissionError):
        store.upsert_chat_session(
            session_id="s_owner_a",
            title="B 劫持",
            enabled_plugins=[],
            tenant_id="default",
            owner_user_id="u_b",
        )
    assert store.get_chat_session("s_owner_a", tenant_id="default")["title"] == "A 私密"  # type: ignore[index]

    # R5-P2-4: 原子最后一位活跃 platform_admin 保护
    store.create_user(
        user_id="u_only_admin",
        tenant_id="t_solo",
        username="solo_admin",
        display_name="Solo Admin",
        role="platform_admin",
        dept="admin",
        security_clearance=2,
        password_hash="hash_placeholder",
    )
    with pytest.raises(PermissionError, match="至少需保留一位"):
        store.update_user(user_id="u_only_admin", tenant_id="t_solo", role="engineer")
    with pytest.raises(PermissionError, match="至少需保留一位"):
        store.update_user(user_id="u_only_admin", tenant_id="t_solo", is_active=False)

    # R5-P3-5: release_idempotency_key 仅删除 __in_progress__ 占位，不误删已完成回执
    assert (
        store.claim_idempotency_key(
            idempotency_key="idem_r5_1",
            action_name="act",
            thread_id="th_r5",
            target_device="dev",
            tenant_id="default",
        )
        is True
    )
    assert store.release_idempotency_key(idempotency_key="idem_r5_1", tenant_id="default") is True
    assert (
        store.claim_idempotency_key(
            idempotency_key="idem_r5_1",
            action_name="act",
            thread_id="th_r5",
            target_device="dev",
            tenant_id="default",
        )
        is True
    )
    store.save_idempotency_result(
        idempotency_key="idem_r5_1",
        action_name="act",
        thread_id="th_r5",
        target_device="dev",
        result={"ok": True},
        tenant_id="default",
    )
    assert store.release_idempotency_key(idempotency_key="idem_r5_1", tenant_id="default") is False
    assert store.get_idempotency_result("idem_r5_1", tenant_id="default") == {"ok": True}

    # R5-P2-5: 生产安全基线拦截 oidc_allow_insecure_discovery=True
    insecure_settings = Settings(
        demo_mode=False,
        allow_dev_defaults=False,
        auth_mode="required",
        jwt_secret="A" * 40,
        secret_encryption_key="B" * 40,
        mcp_approval_secret="C" * 40,
        oidc_allow_insecure_discovery=True,
    )
    with pytest.raises(RuntimeError, match="OIDC_ALLOW_INSECURE_DISCOVERY"):
        insecure_settings.validate_production_security()

    # R5-P2-9: LLM 流式解析器正确隔离重复 index=0 的并行工具调用续传分片
    def _mk_chunk(tc_index: int, tc_id: str | None, name: str | None, arguments: str) -> Any:
        tc = SimpleNamespace(
            index=tc_index,
            id=tc_id,
            function=SimpleNamespace(name=name, arguments=arguments),
        )
        delta = SimpleNamespace(content=None, tool_calls=[tc])
        return SimpleNamespace(usage=None, choices=[SimpleNamespace(delta=delta)])

    fake_chunks = [
        _mk_chunk(0, "call_1", "tool_a", '{"a":'),
        _mk_chunk(0, None, None, "1}"),
        _mk_chunk(0, "call_2", "tool_b", '{"b":'),
        _mk_chunk(0, None, None, "2}"),
    ]

    class _FakeCompletions:
        def create(self, **kwargs: Any) -> Any:
            return iter(fake_chunks)

    gw = LLMGateway(settings=Settings(demo_mode=False, allow_dev_defaults=True))
    gw._get_local_client = lambda: SimpleNamespace(
        chat=SimpleNamespace(completions=_FakeCompletions())
    )  # type: ignore[method-assign]
    events_llm = list(
        gw._stream_agent_turn_local(
            messages=[{"role": "user", "content": "hi"}],
            sorted_tools=[
                {
                    "type": "function",
                    "function": {"name": "tool_a", "parameters": {"type": "object"}},
                }
            ],
            active_model="qwen3:8b",
            temperature=0.0,
            max_tokens=128,
            disable_thinking=True,
            cancel_check=None,
        )
    )
    tool_calls = [ev["call"] for ev in events_llm if ev.get("type") == "tool_call"]
    assert len(tool_calls) == 2
    assert tool_calls[0].name == "tool_a" and tool_calls[0].arguments == {"a": 1}
    assert tool_calls[1].name == "tool_b" and tool_calls[1].arguments == {"b": 2}

    # R5-P3-7: MCPHub 校验 JSON 顶层 dict 与 SSE expected_id
    mcp_src = inspect.getsource(MCPHub._parse_rpc_response)
    assert "isinstance(parsed, dict)" in mcp_src
    assert "expected_id" in mcp_src


def test_r5_p2_1_p2_16_p3_1_to_p3_3_api_auth_static_cache_and_tenant_isolation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """[R5-P2-1/P2-16/P3-1..3] 静态资产 no-cache、双凭据登出同时吊销 Cookie、API Key 权限收紧与无跨租户预言机。"""
    with _fresh_api_client(monkeypatch, tmp_path) as client:
        # R5-P2-16: /static/app.css 返回 Cache-Control: no-cache，vendor 静态资源不受影响
        r_css = client.get("/static/app.css")
        assert r_css.status_code == 200
        assert "no-cache" in r_css.headers.get("cache-control", "").lower()
        r_vendor = client.get("/static/vendor/chart.umd.min.js")
        assert r_vendor.status_code == 200
        assert "no-cache" not in r_vendor.headers.get("cache-control", "").lower()

        auth = AuthService(api_main.get_trace_store(), get_settings())
        _, tok_admin = auth.login("admin", "BoardOps#Admin2026")  # type: ignore[misc]
        _, tok_cookie = auth.login("oncall_lead", "BoardOps#Oncall2026")  # type: ignore[misc]
        _, tok_guest = auth.login("guest_user", "BoardOps#Guest2026")  # type: ignore[misc]

        # R5-P3-1: POST /auth/logout 同时带 Bearer 与 Cookie 时，两者 jti 必须全部吊销
        client.cookies.set("boardops_token", tok_cookie)
        r_out = client.post(
            "/auth/logout",
            headers={"Authorization": f"Bearer {tok_admin}"},
        )
        assert r_out.status_code == 200
        assert (
            client.get("/auth/me", headers={"Authorization": f"Bearer {tok_admin}"}).status_code
            == 401
        )
        assert (
            client.get("/auth/me", headers={"Authorization": f"Bearer {tok_cookie}"}).status_code
            == 401
        )
        client.cookies.clear()

        # R5-P3-2: 非 IAM Scope 的 API Key 不可读取 GET /auth/api-keys；guest 不可从 GET /plugins 看见租户 MCP
        _, tok_admin2 = auth.login("admin", "BoardOps#Admin2026")  # type: ignore[misc]
        r_mk = client.post(
            "/auth/api-keys",
            json={"name": "chat-only", "scopes": ["chat"]},
            headers={"Authorization": f"Bearer {tok_admin2}"},
        )
        assert r_mk.status_code == 200
        chat_key = r_mk.json()["plaintext_key"]
        assert (
            client.get(
                "/auth/api-keys", headers={"Authorization": f"Bearer {chat_key}"}
            ).status_code
            == 403
        )

        api_main.get_trace_store().upsert_runtime_mcp_server(
            server_id="mcp_secret_srv",
            tenant_id="default",
            name="internal-erp",
            url="http://ext-mcp-demo:8012/mcp",
            transport="streamable-http",
            owner_scope="tenant",
            owner_user_id="u_admin",
        )
        r_guest_pl = client.get("/plugins", headers={"Authorization": f"Bearer {tok_guest}"})
        assert r_guest_pl.status_code == 200
        assert r_guest_pl.json().get("runtime_mcp_servers") == []

        # R5-P2-1: /workspace/files 不因跨租户存在相同 session_id 而泄露 403 预言机
        api_main.get_trace_store().upsert_chat_session(
            session_id="sess_tenant_b_secret",
            title="Tenant B Secret",
            enabled_plugins=[],
            tenant_id="tenant_b",
            owner_user_id="u_tb",
        )
        r_ws = client.get(
            "/workspace/files?session_id=sess_tenant_b_secret",
            headers={"Authorization": f"Bearer {tok_admin2}"},
        )
        assert r_ws.status_code == 200
        assert r_ws.json()["files"] == []


def test_r5_p2_12_to_p2_15_p3_8_p3_9_ui_a11y_compose_nginx_and_ci_contracts() -> None:
    """[R5-P2-12..15/P3-8..9] Antigravity UI、Admin 无障碍与断网门禁、Compose 健康依赖、Nginx 与 CI JS 静态契约。"""
    from tests._ui_helpers import read_frontend_index_js

    idx_html = (PROJECT_ROOT / "ui" / "index.html").read_text(encoding="utf-8")
    adm_html = (PROJECT_ROOT / "ui" / "admin.html").read_text(encoding="utf-8")
    idx_js = read_frontend_index_js(PROJECT_ROOT)
    adm_js = (PROJECT_ROOT / "ui" / "static" / "admin.js").read_text(encoding="utf-8")
    app_css = (PROJECT_ROOT / "ui" / "static" / "app.css").read_text(encoding="utf-8")
    dist_compose = yaml.safe_load(
        (PROJECT_ROOT / "docker-compose.distributed.yml").read_text(encoding="utf-8")
    )
    single_compose = yaml.safe_load(
        (PROJECT_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    )
    nginx_conf = (PROJECT_ROOT / "deploy" / "nginx.conf").read_text(encoding="utf-8")
    ci_yml = (PROJECT_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")

    # Antigravity UI & A11y 契约
    assert 'id="cmd-palette-dialog"' in idx_html
    assert 'id="session-context-bar"' in idx_html
    assert 'id="inspector-resize-handle"' in idx_html
    assert 'id="inspector-rail"' in idx_html
    assert (
        ("lg:relative" in idx_html or "xl:relative" in idx_html)
        and "xl:static" not in idx_html
        and "lg:static" not in idx_html
    )
    assert (
        ".lg\\:relative" in app_css or ".xl\\:relative" in app_css
    ) and ".drawer-resize-handle" in app_css
    assert "session-select-btn" in idx_js
    assert '<div role="button" tabindex="0" class="session-row' not in idx_js
    assert "syncSidebarAria" in idx_js

    # Admin 无障碍、断网降级、防重入与 14 容器对齐
    assert (
        'role="tablist"' in adm_html
        and 'role="tab"' in adm_html
        and 'aria-selected="true"' in adm_html
    )
    assert "14 容器" in adm_html and "13 容器" not in adm_html
    assert "ADMIN_STATE.loading" in adm_js
    assert "apiFetch('/auth/me').catch(() => null)" in adm_js
    assert 'title="${esc(detailJson)}"' in adm_js

    # Compose 健康依赖与单机加固
    for svc in ("mcp-hw-tools", "boardops-api-1", "boardops-api-2", "ingest-worker"):
        dep_q = dist_compose["services"][svc]["depends_on"]["qdrant"]
        assert dep_q["condition"] == "service_healthy", f"{svc} qdrant must use service_healthy"
    for svc in ("boardops-api-1", "boardops-api-2"):
        dep_m = dist_compose["services"][svc]["depends_on"]["mcp-hw-tools"]
        assert dep_m["condition"] == "service_healthy", (
            f"{svc} mcp-hw-tools must use service_healthy"
        )
    assert "healthcheck" in single_compose["services"]["qdrant"]
    assert "ALL" in single_compose["services"]["boardops-api"].get("cap_drop", [])
    assert "no-new-privileges:true" in single_compose["services"]["boardops-api"].get(
        "security_opt", []
    )
    assert (
        single_compose["services"]["boardops-api"]["depends_on"]["qdrant"]["condition"]
        == "service_healthy"
    )

    # Nginx 防伪造代理头 & CI 前端 JS 门禁
    assert "proxy_set_header X-Forwarded-Host $http_host;" in nginx_conf
    assert "proxy_set_header X-Forwarded-Proto $scheme;" in nginx_conf
    assert "node --check ui/static/index.js" in ci_yml
    assert "node --check ui/static/admin.js" in ci_yml
