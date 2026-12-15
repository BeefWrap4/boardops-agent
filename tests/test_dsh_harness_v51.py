"""BoardOps-Agent v5.1 · 对标 DeepSeek Harness (DSH) 全量升级验证（Phase 1 + Phase 2 + Phase 3）。"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from boardops.auth.models import Principal
from boardops.auth.service import AuthService
from boardops.config import Settings
from boardops.harness.compaction import (
    ToolResultPruner,
    auto_compact_messages,
    find_safe_compaction_cut,
    is_context_overflow_error,
    is_tool_pairing_balanced,
)
from boardops.harness.context import build_runtime_context_snapshot
from boardops.harness.hooks import PolicyHookEngine
from boardops.harness.loop import (
    UniversalAgentLoop,
    _partition_tool_batches,
)
from boardops.harness.registry import PluginRegistry
from boardops.harness.spill import SpillStore
from boardops.harness.tool_hub import ToolDescriptor, ToolHub
from boardops.llm.client import ToolCallChunk
from boardops.ops.audit_sink import WebhookSIEMAuditSink
from boardops.ops.trace_store import TraceAndMemoryStore
from boardops.plugins_builtin.boardops_adapters import register_boardops_domain_plugins
from boardops.plugins_builtin.oam_adapters import (
    register_oam_monotonic_guards,
    register_oam_ops_plugin,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _make_principal(
    *,
    user_id: str = "u_oncall",
    username: str = "oncall_lead",
    role: str = "oncall_admin",
    tenant_id: str = "default",
) -> Principal:
    return Principal(
        user_id=user_id,
        username=username,
        display_name=username,
        role=role,  # type: ignore[arg-type]
        dept="rf_hw",
        security_clearance=2,
        tenant_id=tenant_id,
        scopes=["chat", "rag", "tools:read", "tools:write"],
    )


def test_p1_spill_store_preserves_tail_and_workspace_slice_grep(tmp_path: Path) -> None:
    """Phase 1.1: 超长日志输出落盘至会话工作区，内联预览保留尾部看门狗堆栈，支持按行切片与 grep 回查。"""
    reg = PluginRegistry(PROJECT_ROOT / "plugins")
    hooks = PolicyHookEngine(reg)
    ws_root = tmp_path / "tenant" / "user" / "sess_spill"
    ws_root.mkdir(parents=True, exist_ok=True)

    head_line = "2026-12-06 00:00:01 [INFO] [RRU-02] patrol start ok"
    mid_noise = "\n".join(
        f"2026-12-06 00:{i // 60:02d}:{i % 60:02d} [DEBUG] heartbeat ok seq={i}" for i in range(450)
    )
    tail_error = (
        "2026-12-06 08:15:33 [CRITICAL] [RRU-02] WATCHDOG_WARM_RESET rss_mb=462.5 stack=0xdeadbeef"
    )
    giant_log = f"{head_line}\n{mid_noise}\n{tail_error}"
    assert len(giant_log) > hooks.MAX_TOOL_OUTPUT_CHARS

    desc = ToolDescriptor(
        full_name="boardops-diagnostics__inspect_device_logs",
        plugin="boardops-diagnostics",
        short_name="inspect_device_logs",
        description="test",
        trust_boundary="external",
    )
    out = hooks.run_post_tool_use(
        desc, giant_log, ["boardops-diagnostics"], workspace_root=ws_root, call_id="call_99"
    )
    assert out.truncated is True
    assert out.tainted is True
    assert out.spill_ref is not None
    assert out.spill_ref.locator.startswith("spill/inspect_device_logs_call_99_")
    # 头部、尾部关键异常、SpillLocator 与外源隔离边界必须同时保留
    assert "patrol start ok" in out.safe_content
    assert "WATCHDOG_WARM_RESET" in out.safe_content
    assert f"SpillLocator={out.spill_ref.locator}" in out.safe_content
    assert "<untrusted_tool_output" in out.safe_content

    # 验证落盘文件真实存在，且增强后的 read_workspace_file 可精确按行切片与 grep
    cfg = Settings(workspace_sandbox_dir=str(tmp_path), demo_mode=False)
    hub = ToolHub()
    register_oam_ops_plugin(hub, settings=cfg)
    p = _make_principal()
    # 将同一落盘文件放入 oam_adapters 对应会话工作区根目录
    from boardops.harness.sandbox import resolve_jailed_workspace_root

    adapter_ws = resolve_jailed_workspace_root(
        tmp_path, tenant_id=p.tenant_id, user_id=p.user_id, session_id="sess_s1"
    )
    spilled = SpillStore().save_text(
        adapter_ws, tool_name="inspect_device_logs", call_id="c1", content=giant_log
    )

    read_desc = hub.get("boardops-oam-ops__read_workspace_file")
    assert read_desc is not None
    grep_res = hub.invoke(
        read_desc,
        {"path": spilled.locator, "grep_pattern": "WATCHDOG_WARM_RESET"},
        {"principal": p, "session_id": "sess_s1"},
    )
    assert grep_res["ok"] is True
    assert grep_res["match_count"] == 1
    assert "0xdeadbeef" in grep_res["matches"][0]["text"]

    slice_res = hub.invoke(
        read_desc,
        {"path": spilled.locator, "start_line": 1, "end_line": 3},
        {"principal": p, "session_id": "sess_s1"},
    )
    assert slice_res["ok"] is True
    assert slice_res["start_line"] == 1
    assert "patrol start ok" in slice_res["content"]

    # Best-effort 降级：即使落盘目标异常也不抛出，仍返回头尾预览
    class _BrokenSpill(SpillStore):
        def save_text(self, *args: Any, **kwargs: Any) -> Any:
            raise OSError("ENOSPC simulated")

    hooks_broken = PolicyHookEngine(reg, spill_store=_BrokenSpill())
    out_fb = hooks_broken.run_post_tool_use(
        desc, giant_log, ["boardops-diagnostics"], workspace_root=ws_root, call_id="c2"
    )
    assert out_fb.spill_ref is None
    assert "WATCHDOG_WARM_RESET" in out_fb.safe_content


def test_p1_two_stage_compaction_tool_pairing_and_overflow_recovery(tmp_path: Path) -> None:
    """Phase 1.2: 确定性剪枝先于摘要、严格保持 tool_call/tool_result 配对不变式、支持上下文溢出原地自愈重试。"""
    msgs: list[dict[str, Any]] = [
        {"role": "system", "content": "L0_STABLE_PREFIX_IMMUTABLE"},
        {"role": "user", "content": "巡检站点日志"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "tc_1",
                    "type": "function",
                    "function": {"name": "inspect_device_logs", "arguments": "{}"},
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "tc_1",
            "name": "inspect_device_logs",
            "content": "HEAD_LOG " + ("X" * 3000) + " SpillLocator=spill/log_1.txt TAIL_LOG",
        },
        {"role": "assistant", "content": "已完成第一次巡检。"},
        {"role": "user", "content": "继续排查 HUB-01"},
        {"role": "assistant", "content": "正在分析 HUB-01。"},
        {"role": "user", "content": "给出结论"},
    ]
    # 严禁切在 assistant(tool_calls) 与 tool(tc_1) 之间（index=3）
    assert is_tool_pairing_balanced(msgs, 3) is False
    assert is_tool_pairing_balanced(msgs, 4) is True
    safe_cut = find_safe_compaction_cut(msgs, keep_tail_messages=2)
    assert safe_cut is not None and is_tool_pairing_balanced(msgs, safe_cut)

    # Stage 1: 剪枝后若低于水位，直接返回 pruned_only（0 LLM 成本）并保留 SpillLocator
    pruned_msgs, out1 = auto_compact_messages(
        msgs,
        budget_chars=2600,
        trigger="pressure",
        pruner=ToolResultPruner(max_tool_chars=500, protect_tail_messages=2),
    )
    assert out1.triggered is True
    assert out1.stage == "pruned_only"
    assert out1.pruned_entries == 1
    assert pruned_msgs[0]["content"] == "L0_STABLE_PREFIX_IMMUTABLE"
    assert "SpillLocator=spill/log_1.txt" in pruned_msgs[3]["content"]

    # Stage 2: 溢出触发时执行配对安全摘要，保留 L0 头节点且无孤儿 tool 消息
    ov_msgs, out2 = auto_compact_messages(msgs, budget_chars=1200, trigger="context_overflow")
    assert out2.triggered is True
    assert out2.stage in ("pruned_and_summarized", "summarized_only")
    assert ov_msgs[0]["content"] == "L0_STABLE_PREFIX_IMMUTABLE"
    assert all(not (m.get("role") == "tool" and i == 1) for i, m in enumerate(ov_msgs))
    assert (
        is_context_overflow_error(
            RuntimeError("This model's maximum context length is 8192 tokens")
        )
        is True
    )
    assert is_context_overflow_error(RuntimeError("Connection refused")) is False

    # 端到端溢出原地自愈测试：第 1 次 LLM 流抛上下文溢出 -> 自动压缩 -> 第 2 次成功返回且事件账本留痕 assistant/attempt
    store = TraceAndMemoryStore(tmp_path / "ov.db")
    reg = PluginRegistry(PROJECT_ROOT / "plugins")
    hub = ToolHub()
    hooks = PolicyHookEngine(reg)
    attempts = {"count": 0}

    class _OverflowOnceLLM:
        def generate_agent_turn_stream(self, messages: list[dict[str, Any]], **kwargs: Any):
            _ = (messages, kwargs)
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise RuntimeError("context_length_exceeded: prompt is too long")
            yield {"type": "token", "delta": "溢出自愈后回答成功"}
            yield {
                "type": "usage",
                "input_tokens": 120,
                "output_tokens": 30,
                "cached_tokens": 0,
                "model": "mock-m",
                "provider": "local",
            }

    loop = UniversalAgentLoop(
        registry=reg,
        tool_hub=hub,
        hook_engine=hooks,
        llm_gateway=_OverflowOnceLLM(),  # type: ignore[arg-type]
        store=store,
    )
    p = _make_principal()
    # 先写入多条历史让压缩具备可折叠范围
    store.upsert_chat_session(
        session_id="sess_ov",
        title="ov",
        enabled_plugins=[],
        tenant_id=p.tenant_id,
        owner_user_id=p.user_id,
        role=p.role,
    )
    for i in range(6):
        store.append_turn(
            "sess_ov",
            "user" if i % 2 == 0 else "assistant",
            f"历史诊断记录 {i} " + ("A" * 240),
            tenant_id=p.tenant_id,
            owner_user_id=p.user_id,
        )

    events = list(
        loop.stream_chat(session_id="sess_ov", message="总结根因", principal=p, enabled_plugins=[])
    )
    assert attempts["count"] == 2
    done_ev = [e for e in events if e.get("event") == "done"][-1]
    assert "溢出自愈后回答成功" in done_ev["answer"]
    ledger = store.list_session_events(
        "sess_ov", tenant_id=p.tenant_id, owner_user_id=p.user_id, role=p.role
    )
    ev_types = [e["event_type"] for e in ledger]
    assert "assistant/attempt" in ev_types
    assert "compaction/overflow_recovery" in ev_types


def test_p1_barrier_scheduler_monotonic_guards_and_permission_presets(tmp_path: Path) -> None:
    """Phase 1.3 & 1.4: 串并行屏障、宿主元数据不泄漏、权限预设确定性拦截、单调守卫不可被审批绕过。"""
    d_par1 = ToolDescriptor(
        full_name="p__r1",
        plugin="p",
        short_name="r1",
        description="r1",
        is_concurrency_safe=True,
        timeout_sec=5.0,
    )
    d_par2 = ToolDescriptor(
        full_name="p__r2",
        plugin="p",
        short_name="r2",
        description="r2",
        is_concurrency_safe=True,
        timeout_sec=5.0,
    )
    d_ser = ToolDescriptor(
        full_name="p__oam",
        plugin="p",
        short_name="oam",
        description="oam",
        is_concurrency_safe=False,
        timeout_sec=15.0,
    )
    # 宿主字段严禁进入模型可见 schema
    oai = d_ser.to_openai_tool()
    assert "is_concurrency_safe" not in str(oai)
    assert "timeout_sec" not in str(oai)

    batches = _partition_tool_batches(
        [
            (ToolCallChunk(call_id="1", name="p__r1", arguments={}), d_par1),
            (ToolCallChunk(call_id="2", name="p__r2", arguments={}), d_par2),
            (ToolCallChunk(call_id="3", name="p__oam", arguments={}), d_ser),
            (ToolCallChunk(call_id="4", name="p__r1", arguments={}), d_par1),
        ]
    )
    assert [(is_par, len(items)) for is_par, items in batches] == [(True, 2), (False, 1), (True, 1)]

    # 权限预设 + 单调守卫测试（OAM 领域单调守卫通过插件扩展槽位注册，微内核零领域硬编码）
    reg = PluginRegistry(PROJECT_ROOT / "plugins")
    hooks = PolicyHookEngine(reg)
    register_oam_monotonic_guards(hooks)
    p = _make_principal()
    d_upgrade = ToolDescriptor(
        full_name="boardops-oam-ops__oam_upgrade_standby_and_switch",
        plugin="boardops-oam-ops",
        short_name="oam_upgrade_standby_and_switch",
        description="upgrade",
        risk_level="write",
    )
    d_ws_write = ToolDescriptor(
        full_name="boardops-oam-ops__write_workspace_file",
        plugin="boardops-oam-ops",
        short_name="write_workspace_file",
        description="write report",
        risk_level="write",
    )

    # 1) readonly_patrol 强制确定性 block 任何写工具（不弹审批）
    g_ro = hooks.run_pre_tool_use(
        d_ws_write,
        {"path": "rep.md", "content": "hi"},
        principal=p,
        enabled_plugins=["boardops-oam-ops"],
        permission_preset="readonly_patrol",
    )
    assert g_ro.decision == "block"
    assert g_ro.hook_id == "permission_preset_readonly_patrol"

    # 2) lab_auto_review 放行隔离工作区报告写入，但设备换包仍须人工确认，污点态直接拒绝
    g_lab_ok = hooks.run_pre_tool_use(
        d_ws_write,
        {"path": "rep.md", "content": "hi"},
        principal=p,
        enabled_plugins=["boardops-oam-ops"],
        permission_preset="lab_auto_review",
    )
    assert g_lab_ok.decision == "allow"
    g_lab_taint = hooks.run_pre_tool_use(
        d_ws_write,
        {"path": "rep.md", "content": "hi"},
        principal=p,
        enabled_plugins=["boardops-oam-ops"],
        tainted_by_external=True,
        permission_preset="lab_auto_review",
    )
    assert g_lab_taint.decision == "block"
    g_lab_dev = hooks.run_pre_tool_use(
        d_upgrade,
        {"target_device": "RRU-02", "target_bank": "standby", "target_env": "lab"},
        principal=p,
        enabled_plugins=["boardops-oam-ops"],
        permission_preset="lab_auto_review",
    )
    assert g_lab_dev.decision == "interrupt"

    # 3) Monotonic Guards 禁止主区直写 & 禁止生产刷入未签名开发者包
    g_active = hooks.run_pre_tool_use(
        d_upgrade,
        {"target_device": "RRU-02", "target_bank": "active"},
        principal=p,
        enabled_plugins=["boardops-oam-ops"],
    )
    assert g_active.decision == "block" and g_active.event == "MonotonicGuard"

    g_prod_dev = hooks.run_pre_tool_use(
        d_upgrade,
        {
            "target_device": "RRU-02",
            "target_bank": "standby",
            "source_type": "developer_bundle",
            "target_env": "production",
        },
        principal=p,
        enabled_plugins=["boardops-oam-ops"],
    )
    assert g_prod_dev.decision == "block" and g_prod_dev.event == "MonotonicGuard"

    # 4) 即使检查点已落盘且管理员点击审批，resume_tool_checkpoint 也会被单调守卫硬拒
    store = TraceAndMemoryStore(tmp_path / "mono.db")
    AuthService(store, Settings(seed_default_users=True))
    hub = ToolHub()
    hub.register(d_upgrade, lambda args, ctx: {"ok": True})
    loop = UniversalAgentLoop(
        registry=reg, tool_hub=hub, hook_engine=hooks, llm_gateway=None, store=store
    )  # type: ignore[arg-type]
    store.create_tool_checkpoint(
        checkpoint_id="ckpt_mono_1",
        session_id="sess_m1",
        tenant_id="default",
        owner_user_id="u_oncall",
        plugin="boardops-oam-ops",
        tool_name=d_upgrade.full_name,
        arguments={"target_device": "RRU-02", "target_bank": "active"},
        risk_level="write",
        tainted=False,
        idempotency_key="idem_m1",
        loop_messages=[],
        pending_call_id="c_m1",
        acl={},
    )
    with pytest.raises(PermissionError, match="单调安全守卫拦截"):
        loop.resume_tool_checkpoint("ckpt_mono_1", principal=p, approved=True)

    # 5) 实测串行屏障不并发重叠 + 单工具独立超时生效
    active_cnt = {"now": 0, "max": 0}
    lock = threading.Lock()

    def _serial_tool(args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
        _ = (args, ctx)
        with lock:
            active_cnt["now"] += 1
            active_cnt["max"] = max(active_cnt["max"], active_cnt["now"])
        time.sleep(0.06)
        with lock:
            active_cnt["now"] -= 1
        return {"ok": True}

    hub2 = ToolHub()
    hub2.register(
        ToolDescriptor(
            full_name="p__serial_op",
            plugin="p",
            short_name="serial_op",
            description="serial",
            is_concurrency_safe=False,
            timeout_sec=5.0,
        ),
        _serial_tool,
    )

    class _TwoSerialCallsLLM:
        def __init__(self) -> None:
            self.step = 0

        def generate_agent_turn_stream(self, messages: list[dict[str, Any]], **kwargs: Any):
            _ = (messages, kwargs)
            self.step += 1
            if self.step == 1:
                yield {
                    "type": "tool_call",
                    "call": ToolCallChunk(call_id="s1", name="p__serial_op", arguments={}),
                }
                yield {
                    "type": "tool_call",
                    "call": ToolCallChunk(call_id="s2", name="p__serial_op", arguments={}),
                }
            else:
                yield {"type": "token", "delta": "done"}
            yield {
                "type": "usage",
                "input_tokens": 10,
                "output_tokens": 5,
                "cached_tokens": 0,
                "model": "m",
                "provider": "local",
            }

    loop2 = UniversalAgentLoop(
        registry=reg,
        tool_hub=hub2,
        hook_engine=hooks,
        llm_gateway=_TwoSerialCallsLLM(),
        store=store,
    )  # type: ignore[arg-type]
    # 手动允许插件 p
    loop2._filter_permitted_plugins = lambda principal, req: (["p"], {"p": "read-only"})  # type: ignore[method-assign]
    list(
        loop2.stream_chat(
            session_id="sess_ser", message="run serial", principal=p, enabled_plugins=["p"]
        )
    )
    assert active_cnt["max"] == 1


def test_p2_prompt_context_delta_and_domain_cards(tmp_path: Path) -> None:
    """Phase 2: PromptContext 尾差量注入不改写 L0 前缀且二轮复用；三类领域卡片仅信任 local_adapter。"""
    t1, h1 = build_runtime_context_snapshot(
        permission_preset="guarded_standard", active_plugins=["boardops-rag"]
    )
    _t2, h2 = build_runtime_context_snapshot(
        permission_preset="guarded_standard", active_plugins=["boardops-rag"]
    )
    _, h3 = build_runtime_context_snapshot(
        permission_preset="readonly_patrol", active_plugins=["boardops-rag"]
    )
    assert h1 == h2 and h1 != h3
    assert "RuntimeContext" in t1

    store = TraceAndMemoryStore(tmp_path / "rtctx.db")
    reg = PluginRegistry(PROJECT_ROOT / "plugins")
    hub = ToolHub()
    hooks = PolicyHookEngine(reg)
    seen_sys_prompts: list[str] = []
    seen_msg_counts: list[int] = []

    class _CaptureLLM:
        def generate_agent_turn_stream(self, messages: list[dict[str, Any]], **kwargs: Any):
            _ = kwargs
            seen_sys_prompts.append(messages[0]["content"])
            seen_msg_counts.append(
                sum(1 for m in messages if "[RuntimeContext 快照" in str(m.get("content") or ""))
            )
            yield {"type": "token", "delta": "ok"}
            yield {
                "type": "usage",
                "input_tokens": 50,
                "output_tokens": 10,
                "cached_tokens": 40,
                "model": "m",
                "provider": "local",
            }

    loop = UniversalAgentLoop(
        registry=reg, tool_hub=hub, hook_engine=hooks, llm_gateway=_CaptureLLM(), store=store
    )  # type: ignore[arg-type]
    p = _make_principal()
    list(
        loop.stream_chat(
            session_id="sess_kv",
            message="hi 1",
            principal=p,
            enabled_plugins=[],
            permission_preset="guarded_standard",
        )
    )
    evs2 = list(
        loop.stream_chat(
            session_id="sess_kv",
            message="hi 2",
            principal=p,
            enabled_plugins=[],
            permission_preset="guarded_standard",
        )
    )
    evs3 = list(
        loop.stream_chat(
            session_id="sess_kv",
            message="hi 3",
            principal=p,
            enabled_plugins=[],
            permission_preset="readonly_patrol",
        )
    )

    # L0 system prompt 始终字节一致
    assert seen_sys_prompts[0] == seen_sys_prompts[1] == seen_sys_prompts[2]
    # 第 1 轮注入 1 条快照；第 2 轮状态未变不重复注入；第 3 轮切权限预设差量追加 1 条
    assert seen_msg_counts == [1, 0, 1]
    tel2 = [e for e in evs2 if e.get("event") == "context_telemetry"][-1]["telemetry"]
    tel3 = [e for e in evs3 if e.get("event") == "context_telemetry"][-1]["telemetry"]
    assert tel2["runtime_context"]["reused"] is True
    assert tel3["runtime_context"]["reused"] is False

    # 领域卡片纯投影（经 ToolHub 扩展槽位由插件注册）+ 拒绝外部 MCP 伪造
    register_boardops_domain_plugins(
        hub,
        rag_engine=None,
        diagnosis_agent=None,
        mcp_client=None,
        scenarios={},
    )
    d_log = ToolDescriptor(
        full_name="boardops-diagnostics__inspect_device_logs",
        plugin="boardops-diagnostics",
        short_name="inspect_device_logs",
        description="log",
        ui_renderer="log_inspection_card",
        source_kind="local_adapter",
    )
    card_log = hub.project_ui_card(
        d_log,
        {
            "ok": True,
            "bundle_id": "site_rru_memleak_patrol",
            "overall_risk": "HIGH",
            "log_files_parsed": ["run.log", "os.log"],
            "findings": [{"severity": "HIGH", "module": "RRU-02", "summary": "RSS leak"}],
        },
        spill_locator="spill/log_1.txt",
    )
    assert (
        card_log is not None
        and card_log["card_kind"] == "log_inspection"
        and card_log["spill_locator"] == "spill/log_1.txt"
    )

    d_fake_mcp = d_log.model_copy(update={"source_kind": "mcp_http"})
    assert hub.project_ui_card(d_fake_mcp, {"ok": True, "bundle_id": "evil"}) is None


def test_p3_event_ledger_session_fork_and_fail_closed_redaction(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Phase 3: 会话事件账本、跨用户隔离的会话 Fork REST API、外发审计 Fail-Closed 脱敏瀑布。"""
    # 1) 外发审计脱敏瀑布：不修改原 dict、脱敏敏感键与 Bearer token、过滤器抛错 fail-closed 扣下
    sent: list[dict[str, Any]] = []

    def _fake_post(url: str, body: bytes, headers: dict[str, str]) -> int:
        import json

        _ = (url, headers)
        sent.append(json.loads(body.decode("utf-8")))
        return 200

    sink = WebhookSIEMAuditSink(
        webhook_url="https://siem.internal.local/events",
        batch_size=1,
        start_background_flusher=False,
        http_post_fn=_fake_post,
    )
    fake_bearer_key = "sk-" + "abcdef1234567890secret"
    orig_payload = {
        "actor": "admin",
        "password": "SuperSecretPassword123",
        "note": f"Bearer {fake_bearer_key}",
    }
    sink.emit("login", orig_payload)
    # 原 payload 绝未被改写
    assert orig_payload["password"] == "SuperSecretPassword123"
    assert len(sent) == 1
    out_p = sent[0]["events"][0]["payload"]
    assert out_p["password"] == "[REDACTED_SECRET_FIELD]"
    assert fake_bearer_key not in out_p["note"]

    # 挂载抛错过滤器 -> fail-closed 扣下该条且绝不向上抛异常
    def _boom_filter(env: dict[str, Any]) -> dict[str, Any]:
        _ = env
        raise RuntimeError("redaction regex crash")

    sink.register_redaction_filter(_boom_filter)
    sink.emit("login", {"actor": "admin", "note": "should_be_withheld"})
    assert len(sent) == 1
    assert sink.get_stats()["redaction_withheld"] == 1

    # 2) 会话事件账本与 Fork API + 跨用户隔离
    import boardops.api.main as api_main

    store = TraceAndMemoryStore(tmp_path / "fork.db")
    auth_svc = AuthService(
        store, Settings(seed_default_users=True, jwt_secret="v51-test-secret-key-32-chars-minimum")
    )
    monkeypatch.setattr(api_main, "get_trace_store", lambda: store)
    monkeypatch.setattr(api_main, "get_auth_service", lambda: auth_svc)

    res_a = auth_svc.login("oncall_lead", "BoardOps#Oncall2026")
    res_b = auth_svc.login("rf_eng", "BoardOps#Eng2026")
    assert res_a is not None and res_b is not None
    hdr_a = {"Authorization": f"Bearer {res_a[1]}"}
    hdr_b = {"Authorization": f"Bearer {res_b[1]}"}

    client = TestClient(api_main.app)
    store.upsert_chat_session(
        session_id="sess_src",
        title="现网排查主线",
        enabled_plugins=[],
        tenant_id="default",
        owner_user_id=res_a[0].user_id,
        role=res_a[0].role,
    )
    store.append_chat_message(
        "sess_src", "user", "检查 RRU-02 内存", tenant_id="default", owner_user_id=res_a[0].user_id
    )
    store.append_chat_message(
        "sess_src",
        "assistant",
        "发现 18.4 MB/h 泄漏",
        tenant_id="default",
        owner_user_id=res_a[0].user_id,
    )
    store.append_session_event(
        "sess_src",
        "turn/start",
        {"run_id": "r1"},
        tenant_id="default",
        owner_user_id=res_a[0].user_id,
    )

    # 他人尝试读取账本或分叉必须 404
    assert client.get("/chat/sessions/sess_src/events", headers=hdr_b).status_code == 404
    assert client.post("/chat/sessions/sess_src/fork", json={}, headers=hdr_b).status_code == 404

    # 本人查询账本与分叉成功
    r_ev = client.get("/chat/sessions/sess_src/events", headers=hdr_a)
    assert r_ev.status_code == 200 and r_ev.json()["count"] == 1

    r_fk = client.post(
        "/chat/sessions/sess_src/fork", json={"title": "假设换包分支"}, headers=hdr_a
    )
    assert r_fk.status_code == 200
    fk_data = r_fk.json()
    assert fk_data["parent_session_id"] == "sess_src"
    assert fk_data["inherited_messages"] == 2
    assert fk_data["message_count"] == 2
    fk_sid = fk_data["session_id"]

    r_fk_ev = client.get(f"/chat/sessions/{fk_sid}/events", headers=hdr_a)
    assert r_fk_ev.status_code == 200
    assert any(e["event_type"] == "session/forked" for e in r_fk_ev.json()["events"])


def test_v51_dsh_frontend_contracts() -> None:
    """验证 v5.1 前端权限预设、分叉、领域卡片、事件账本及 DSH 字体/遮罩工艺契约。"""
    from tests._ui_helpers import read_frontend_index_js

    idx_html = (PROJECT_ROOT / "ui" / "index.html").read_text(encoding="utf-8")
    idx_js = read_frontend_index_js(PROJECT_ROOT)
    in_css = (PROJECT_ROOT / "ui" / "src" / "input.css").read_text(encoding="utf-8")
    tw_cfg = (PROJECT_ROOT / "ui" / "src" / "tailwind.config.js").read_text(encoding="utf-8")

    assert 'id="permission-preset-picker"' in idx_html
    assert 'id="fork-session-btn"' in idx_html
    assert 'id="session-trajectory-list"' in idx_html
    assert "backdrop-blur" not in idx_html
    assert "backdrop-filter: blur" not in in_css
    assert "ui-monospace, monospace" not in tw_cfg
    assert "ui-monospace, monospace" not in in_css
    assert "function renderDomainCard" in idx_js
    assert "function forkCurrentSession" in idx_js
    assert "function refreshSessionTrajectory" in idx_js
    assert "permission_preset:" in idx_js


def test_microkernel_extension_slots_context_provider_and_metadata(tmp_path: Path) -> None:
    """验证微内核净化后的插件扩展槽位：动态上下文提供者、Fail-Open、UI投影与元数据超时/自动审查标记不泄漏至模型。"""
    reg = PluginRegistry(PROJECT_ROOT / "plugins")
    hooks = PolicyHookEngine(reg)
    hub = ToolHub()
    register_oam_ops_plugin(
        hub, settings=Settings(workspace_sandbox_dir=str(tmp_path)), hook_engine=hooks
    )

    # 1) 插件注册的运行态上下文提供者仅在对应插件启用时采集，且故障提供者 Fail-Open 不拖垮链路
    assert hub.collect_runtime_telemetry(["boardops-rag"]) == []
    oam_lines = hub.collect_runtime_telemetry(["boardops-oam-ops"])
    assert len(oam_lines) == 1 and "site_telemetry:" in oam_lines[0]

    def _broken_provider() -> list[str]:
        raise RuntimeError("telemetry backend down")

    hub.register_context_provider("broken-plugin", _broken_provider)
    assert len(hub.collect_runtime_telemetry(["broken-plugin", "boardops-oam-ops"])) == 1

    # 2) 新增宿主元数据严禁泄漏至模型可见 OpenAI Tool Schema
    upg = hub.get("boardops-oam-ops__oam_upgrade_standby_and_switch")
    ws_w = hub.get("boardops-oam-ops__write_workspace_file")
    assert upg is not None and upg.timeout_config_key == "weblmt_timeout_sec"
    assert ws_w is not None and ws_w.lab_auto_review_safe is True
    for desc in (upg, ws_w):
        schema_str = str(desc.to_openai_tool())
        assert "timeout_config_key" not in schema_str
        assert "lab_auto_review_safe" not in schema_str

    # 3) 通过 register_oam_ops_plugin(..., hook_engine=hooks) 自动挂载 OAM 单调守卫
    p = _make_principal()
    blk = hooks.run_pre_tool_use(
        upg,
        {"target_device": "RRU-02", "target_bank": "active"},
        principal=p,
        enabled_plugins=["boardops-oam-ops"],
    )
    assert blk.decision == "block" and blk.event == "MonotonicGuard"
