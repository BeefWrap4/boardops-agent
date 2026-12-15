"""BoardOps-Agent v5.2 · 模型感知上下文占比 + 持久化插件/内核配置 + 工具级细粒度开关与权限预设联动验证。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from boardops.auth.models import Principal
from boardops.auth.service import AuthService
from boardops.config import Settings
from boardops.harness.context import build_context_telemetry, get_model_context_window
from boardops.harness.hooks import PolicyHookEngine
from boardops.harness.loop import UniversalAgentLoop
from boardops.harness.plugin_settings import normalize_plugin_configs
from boardops.harness.registry import PluginRegistry
from boardops.harness.tool_hub import ToolDescriptor, ToolHub
from boardops.llm.client import ToolCallChunk
from boardops.ops.trace_store import TraceAndMemoryStore

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def test_model_aware_context_telemetry_avoids_44pct_empty_bias() -> None:
    """新对话 L0 前缀按真实模型上下文窗口计算，不再因硬编码 6400 字符虚报 44%。"""
    assert get_model_context_window("gemini-4-hydrogen", "gemini") == 128_000
    assert get_model_context_window("boardops-qwen3-8b:v2-dpo", "local") == 32_768

    fake_l0 = "S" * 2790
    tel_gemini = build_context_telemetry(
        stable_prefix=fake_l0,
        stable_prefix_hash="abc123456789",
        history=[],
        loaded_skills=[],
        model="gemini-4-hydrogen",
        provider="gemini",
    )
    assert tel_gemini["context_window_tokens"] == 128_000
    assert tel_gemini["utilization_pct"] < 2.0

    tel_busy = build_context_telemetry(
        stable_prefix=fake_l0,
        stable_prefix_hash="abc123456789",
        history=[],
        loaded_skills=[],
        model="gemini-4-hydrogen",
        provider="gemini",
        input_tokens=15_750,
        cached_tokens=12_000,
    )
    assert tel_busy["utilization_pct"] == 12.3
    assert tel_busy["estimated_tokens"] == 15_750
    assert tel_busy["kv_cache"]["hit_ratio_pct"] == 76.2

    # 显式传入 budget_chars 时保持完全向后兼容
    tel_compat = build_context_telemetry(
        stable_prefix=fake_l0,
        stable_prefix_hash="abc123456789",
        history=[],
        loaded_skills=[],
        budget_chars=6400,
    )
    assert tel_compat["utilization_pct"] == 43.6


def test_persistent_plugin_settings_api_revision_fence_and_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """插件页默认启停、内置内核参数、单工具禁用持久化落盘，带 revision 409 冲突栅栏与跨用户隔离。"""
    import boardops.api.main as api_main

    store = TraceAndMemoryStore(tmp_path / "settings.db")
    auth_svc = AuthService(
        store, Settings(seed_default_users=True, jwt_secret="v52-test-secret-key-32-chars-minimum")
    )
    monkeypatch.setattr(api_main, "get_trace_store", lambda: store)
    monkeypatch.setattr(api_main, "get_auth_service", lambda: auth_svc)

    res_a = auth_svc.login("oncall_lead", "BoardOps#Oncall2026")
    res_b = auth_svc.login("rf_eng", "BoardOps#Eng2026")
    assert res_a is not None and res_b is not None
    hdr_a = {"Authorization": f"Bearer {res_a[1]}"}
    hdr_b = {"Authorization": f"Bearer {res_b[1]}"}

    client = TestClient(api_main.app)

    # 1) 初始 GET /plugins 携带 builtin_configs、config_schema 与 tool_descriptors
    r0 = client.get("/plugins", headers=hdr_a)
    assert r0.status_code == 200
    d0 = r0.json()
    assert d0["settings_revision"] == 0
    assert len(d0["builtin_configs"]) >= 1
    assert any(
        p["name"] == "boardops-oam-ops" and len(p["tool_descriptors"]) > 0 for p in d0["plugins"]
    )

    # 2) 保存用户默认启用插件 + 禁用单个工具 + 越界参数自动钳制
    r1 = client.put(
        "/plugins/settings",
        json={
            "default_enabled_plugins": ["boardops-diagnostics", "boardops-rag"],
            "disabled_tools": ["boardops-oam-ops__rollback_module_bank"],
            "plugin_configs": {
                "harness": {
                    "max_agent_steps": 999,
                    "spill_max_inline_chars": 100,
                    "auto_compact_trigger_pct": 75,
                    "default_tool_timeout_sec": 40,
                },
                "boardops-rag": {"top_k": 9, "rerank_enabled": False},
            },
            "expected_revision": 0,
        },
        headers=hdr_a,
    )
    assert r1.status_code == 200
    saved = r1.json()
    assert saved["revision"] == 1
    assert saved["default_enabled_plugins"] == ["boardops-diagnostics", "boardops-rag"]
    assert saved["disabled_tools"] == ["boardops-oam-ops__rollback_module_bank"]
    assert saved["plugin_configs"]["harness"]["max_agent_steps"] == 16
    assert saved["plugin_configs"]["harness"]["spill_max_inline_chars"] == 2000
    assert saved["plugin_configs"]["harness"]["auto_compact_trigger_pct"] == 75
    assert saved["plugin_configs"]["boardops-rag"]["top_k"] == 9
    assert saved["plugin_configs"]["boardops-rag"]["rerank_enabled"] is False

    # 3) 刷新重新 GET /plugins 后配置保持持久化，不再回退默认值
    r_reload = client.get("/plugins", headers=hdr_a)
    assert r_reload.status_code == 200
    d_reload = r_reload.json()
    assert d_reload["settings_revision"] == 1
    assert d_reload["default_enabled"] == ["boardops-diagnostics", "boardops-rag"]
    assert d_reload["disabled_tools"] == ["boardops-oam-ops__rollback_module_bank"]

    # 4) 过期 revision 必须返回 409 Conflict
    r_stale = client.put(
        "/plugins/settings",
        json={"disabled_tools": [], "expected_revision": 0},
        headers=hdr_a,
    )
    assert r_stale.status_code == 409

    # 5) 跨用户完全隔离：rf_eng 仍保持自身初始默认，不受 oncall_lead 影响
    r_b = client.get("/plugins", headers=hdr_b)
    assert r_b.status_code == 200
    d_b = r_b.json()
    assert d_b["settings_revision"] == 0
    assert d_b["disabled_tools"] == []
    assert "boardops-oam-ops" in d_b["default_enabled"]


def test_runtime_loop_enforces_disabled_tools_and_custom_spill_threshold(tmp_path: Path) -> None:
    """持久化 disabled_tools 在模型可见工具列表中生效；自定义 spill_max_inline_chars 驱动 PostToolUse 落盘。"""
    store = TraceAndMemoryStore(tmp_path / "rt_cfg.db")
    reg = PluginRegistry(PROJECT_ROOT / "plugins")
    hub = ToolHub()
    hooks = PolicyHookEngine(reg)

    hub.register(
        ToolDescriptor(
            full_name="p__keep_tool",
            plugin="p",
            short_name="keep_tool",
            description="keep",
            risk_level="read",
        ),
        lambda args, ctx: {"payload": "X" * 3500},
    )
    hub.register(
        ToolDescriptor(
            full_name="p__muted_tool",
            plugin="p",
            short_name="muted_tool",
            description="muted",
            risk_level="read",
        ),
        lambda args, ctx: {"ok": True},
    )

    p = Principal(
        user_id="u_oncall",
        username="oncall_lead",
        display_name="Oncall",
        role="oncall_admin",
        tenant_id="default",
        dept="oncall",
        security_clearance=2,
        auth_source="jwt",
        scopes=["chat", "tools:read", "tools:write"],
    )
    store.save_user_plugin_settings(
        tenant_id=p.tenant_id,
        owner_user_id=p.user_id,
        role=p.role,
        disabled_tools=["p__muted_tool"],
        plugin_configs={"harness": {"spill_max_inline_chars": 2200, "max_agent_steps": 4}},
    )

    seen_tool_names: list[list[str]] = []
    turn_idx = {"n": 0}

    class _MockLLM:
        def generate_agent_turn_stream(self, messages: list[dict[str, Any]], **kwargs: Any):
            tools = kwargs.get("tools") or []
            seen_tool_names.append([t["function"]["name"] for t in tools])
            turn_idx["n"] += 1
            if turn_idx["n"] == 1:
                yield {
                    "type": "tool_call",
                    "call": ToolCallChunk(call_id="c1", name="p__keep_tool", arguments={}),
                }
                yield {
                    "type": "usage",
                    "input_tokens": 100,
                    "output_tokens": 20,
                    "cached_tokens": 0,
                    "model": "gemini-4-hydrogen",
                    "provider": "gemini",
                }
                return
            yield {"type": "token", "delta": "done"}
            yield {
                "type": "usage",
                "input_tokens": 150,
                "output_tokens": 20,
                "cached_tokens": 50,
                "model": "gemini-4-hydrogen",
                "provider": "gemini",
            }

    loop = UniversalAgentLoop(
        registry=reg,
        tool_hub=hub,
        hook_engine=hooks,
        llm_gateway=_MockLLM(),  # type: ignore[arg-type]
        store=store,
    )
    loop._filter_permitted_plugins = lambda principal, req: (["p"], {"p": "read-only"})  # type: ignore[method-assign]
    loop._resolve_workspace_root = lambda principal, sid: tmp_path / "ws"  # type: ignore[method-assign]

    events = list(
        loop.stream_chat(
            session_id="sess_cfg",
            message="run",
            principal=p,
            enabled_plugins=["p"],
            provider="gemini",
            model="gemini-4-hydrogen",
        )
    )
    assert "p__keep_tool" in seen_tool_names[0]
    assert "p__muted_tool" not in seen_tool_names[0]

    # 3500 字符超过自定义 2200 阈值 -> 应触发 Spill 落盘并写入事件账本
    ledger = store.list_session_events(
        "sess_cfg", tenant_id=p.tenant_id, owner_user_id=p.user_id, role=p.role
    )
    tool_res_ev = [e for e in ledger if e["event_type"] == "tool/result"][-1]
    assert tool_res_ev["payload"]["truncated"] is True
    assert tool_res_ev["payload"]["spill_locator"] is not None

    # 上下文遥测基于真实模型窗口 128k 计算
    tel = [e for e in events if e.get("event") == "context_telemetry"][-1]["telemetry"]
    assert tel["context_window_tokens"] == 128_000
    assert tel["utilization_pct"] < 5.0


def test_v52_frontend_contracts() -> None:
    """校验 v5.2 前端空白上下文隐藏、DSH 插件详情配置页与权限预设联动契约。"""
    from tests._ui_helpers import read_frontend_index_js

    idx_html = (PROJECT_ROOT / "ui" / "index.html").read_text(encoding="utf-8")
    idx_js = read_frontend_index_js(PROJECT_ROOT)

    assert 'id="compact-composer-btn" type="button" hidden' in idx_html
    assert 'id="tools-menu-btn"' not in idx_html
    assert 'id="builtin-config-list"' in idx_html
    assert 'id="plugin-detail-view"' in idx_html
    assert 'id="plugins-preset-pill"' in idx_html
    assert "function resetContextTelemetryUI()" in idx_js
    assert "function savePluginSettings(" in idx_js
    assert "function openPluginDetail(" in idx_js
    assert "function getToolPresetPolicy(" in idx_js
    assert (
        normalize_plugin_configs({"harness": {"max_agent_steps": 1}})["harness"]["max_agent_steps"]
        == 2
    )
