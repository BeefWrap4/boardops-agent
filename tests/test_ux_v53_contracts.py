"""BoardOps-Agent v5.3 · DSH 体验对标优化全量契约测试（Phase A + B + C）。"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from boardops.auth.models import Principal
from boardops.auth.service import AuthService
from boardops.config import Settings
from boardops.harness.hooks import PolicyHookEngine
from boardops.harness.loop import UniversalAgentLoop
from boardops.harness.registry import PluginRegistry
from boardops.harness.tool_hub import ToolDescriptor, ToolHub
from boardops.llm.client import ToolCallChunk
from boardops.ops.trace_store import TraceAndMemoryStore

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def test_session_pin_pending_approval_count_and_loaded_skills_rehydration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 v5.3 会话置顶排序、待审批计数、挂起检查点恢复与 loaded_skills 持久化回显。"""
    import boardops.api.main as api_main

    store = TraceAndMemoryStore(tmp_path / "v53.db")
    auth_svc = AuthService(
        store,
        Settings(seed_default_users=True, jwt_secret="v53-test-secret-key-32-chars-minimum"),
    )
    monkeypatch.setattr(api_main, "get_trace_store", lambda: store)
    monkeypatch.setattr(api_main, "get_auth_service", lambda: auth_svc)

    res = auth_svc.login("oncall_lead", "BoardOps#Oncall2026")
    assert res is not None
    principal, token = res
    hdr = {"Authorization": f"Bearer {token}"}
    client = TestClient(api_main.app)

    s1 = store.upsert_chat_session(
        session_id="sess_v53_old",
        title="旧会话-待置顶",
        enabled_plugins=["boardops-oam-ops"],
        tenant_id=principal.tenant_id,
        owner_user_id=principal.user_id,
        role=principal.role,
    )
    s2 = store.upsert_chat_session(
        session_id="sess_v53_new",
        title="新会话-带审批与技能",
        enabled_plugins=["boardops-oam-ops"],
        tenant_id=principal.tenant_id,
        owner_user_id=principal.user_id,
        role=principal.role,
    )

    # 写入携带 loaded_skills 的持久化消息 + 一个 pending 审批检查点
    store.append_chat_message(
        s2["session_id"],
        "user",
        "请巡检并升级备区",
        tenant_id=principal.tenant_id,
        owner_user_id=principal.user_id,
    )
    store.append_chat_message(
        s2["session_id"],
        "assistant",
        "已读取巡检规范并拦截写操作",
        meta={"model": "gemini-4-hydrogen", "loaded_skills": ["oam-log-inspection"]},
        tenant_id=principal.tenant_id,
        owner_user_id=principal.user_id,
    )
    store.create_tool_checkpoint(
        checkpoint_id="ckpt_v53_demo",
        session_id=s2["session_id"],
        tenant_id=principal.tenant_id,
        owner_user_id=principal.user_id,
        plugin="boardops-oam-ops",
        tool_name="boardops-oam-ops__upgrade_module_bank",
        arguments={"node_id": "HUB-01", "target_bank": "bank_b"},
        risk_level="high",
        tainted=True,
        idempotency_key="idem_v53_demo",
        loop_messages=[],
        pending_call_id="call_v53_up",
        acl={},
    )

    # 置顶旧会话 s1 -> 应排在第一位
    r_pin = client.patch(
        f"/chat/sessions/{s1['session_id']}",
        json={"pinned": True, "title": "已置顶-关键故障单"},
        headers=hdr,
    )
    assert r_pin.status_code == 200
    assert r_pin.json()["pinned"] is True
    assert r_pin.json()["title"] == "已置顶-关键故障单"

    r_list = client.get("/chat/sessions", headers=hdr)
    assert r_list.status_code == 200
    sessions = r_list.json()
    assert len(sessions) == 2
    assert sessions[0]["session_id"] == s1["session_id"]
    assert sessions[0]["pinned"] is True
    assert sessions[0]["pending_approval_count"] == 0
    assert sessions[1]["session_id"] == s2["session_id"]
    assert sessions[1]["pending_approval_count"] == 1

    # 重新打开 s2 应恢复 loaded_skills 与 pending_checkpoints
    r_msgs = client.get(f"/chat/sessions/{s2['session_id']}/messages", headers=hdr)
    assert r_msgs.status_code == 200
    payload = r_msgs.json()
    assert "oam-log-inspection" in payload["context_telemetry"]["loaded_skills"]
    assert len(payload["pending_checkpoints"]) == 1
    assert payload["pending_checkpoints"][0]["checkpoint_id"] == "ckpt_v53_demo"

    # 取消置顶
    r_unpin = client.patch(
        f"/chat/sessions/{s1['session_id']}",
        json={"pinned": False},
        headers=hdr,
    )
    assert r_unpin.status_code == 200
    assert r_unpin.json()["pinned"] is False


def test_step_io_redaction_timing_loaded_skills_and_artifacts(tmp_path: Path) -> None:
    """验证工具 step 携带脱敏 IN/OUT 预览与 call_id、done 携带 timing/artifacts、loaded_skills 准确记录。"""
    store = TraceAndMemoryStore(tmp_path / "loop_v53.db")
    reg = PluginRegistry(PROJECT_ROOT / "plugins")
    hub = ToolHub()
    hooks = PolicyHookEngine(reg)

    hub.register(
        ToolDescriptor(
            full_name="p__inspect_secret",
            plugin="p",
            short_name="inspect_secret",
            description="inspect with secret redaction",
            risk_level="read",
        ),
        lambda args, ctx: {
            "result": "ok",
            "leaked_token": "Bearer eyJhbGciOiJIUzI1NiJ9.secretpayload.sig",
        },
    )
    hub.register(
        ToolDescriptor(
            full_name="builtin__load_skill",
            plugin="builtin",
            short_name="load_skill",
            description="load skill",
            risk_level="read",
        ),
        lambda args, ctx: {"skill": args.get("name", "oam-log-inspection"), "content": "checklist"},
    )
    hub.register(
        ToolDescriptor(
            full_name="builtin__write_workspace_file",
            plugin="builtin",
            short_name="write_workspace_file",
            description="write workspace report",
            risk_level="write",
        ),
        lambda args, ctx: {"written": True, "path": "report.md", "bytes": 128, "ok": True},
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

    fake_api_key = "sk-" + "supersecret1234567890abcdef"
    turn_idx = {"n": 0}

    class _MockLLM:
        def generate_agent_turn_stream(self, messages: list[dict[str, Any]], **kwargs: Any):
            turn_idx["n"] += 1
            if turn_idx["n"] == 1:
                yield {
                    "type": "tool_call",
                    "call": ToolCallChunk(
                        call_id="call_v53_1",
                        name="p__inspect_secret",
                        arguments={"api_key": fake_api_key},
                    ),
                }
                yield {
                    "type": "tool_call",
                    "call": ToolCallChunk(
                        call_id="call_v53_2",
                        name="builtin__load_skill",
                        arguments={"name": "oam-log-inspection"},
                    ),
                }
                yield {
                    "type": "tool_call",
                    "call": ToolCallChunk(
                        call_id="call_v53_3",
                        name="builtin__write_workspace_file",
                        arguments={"path": "report.md", "content": "# 巡检报告"},
                    ),
                }
                yield {
                    "type": "usage",
                    "input_tokens": 200,
                    "output_tokens": 40,
                    "cached_tokens": 100,
                    "model": "gemini-4-hydrogen",
                    "provider": "gemini",
                }
                return
            yield {"type": "token", "delta": "1. 第一项\n   - 子项 A\n2. 第二项"}
            yield {
                "type": "usage",
                "input_tokens": 260,
                "output_tokens": 50,
                "cached_tokens": 150,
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
    loop._filter_permitted_plugins = lambda principal, req: (["p"], {"p": "read-write"})  # type: ignore[method-assign]
    loop._resolve_workspace_root = lambda principal, sid: tmp_path / "ws"  # type: ignore[method-assign]

    events = list(
        loop.stream_chat(
            session_id="sess_v53_loop",
            message="巡检并写报告",
            principal=p,
            enabled_plugins=["p"],
            provider="gemini",
            model="gemini-4-hydrogen",
            permission_preset="lab_auto_review",
        )
    )

    step_evs = [e for e in events if e.get("event") == "step"]
    secret_step = next(s for s in step_evs if s.get("call_id") == "call_v53_1")
    assert fake_api_key not in secret_step.get("input_preview", "")
    assert "secretpayload" not in secret_step.get("output_preview", "")

    done_ev = [e for e in events if e.get("event") == "done"][-1]
    assert isinstance(done_ev.get("timing"), dict)
    assert "model_ms" in done_ev["timing"] and "tool_ms" in done_ev["timing"]
    assert any(a.get("path") == "report.md" for a in (done_ev.get("artifacts") or []))
    assert "oam-log-inspection" in done_ev["context_telemetry"]["loaded_skills"]


def test_v53_frontend_css_and_manifest_contracts() -> None:
    """校验 v5.3 全量前端契约（零原生输入框 select、CSP 零内联 style、窄轨、审批接管与轨迹账本）。"""
    for pname in ("boardops-diagnostics", "boardops-oam-ops", "boardops-rag"):
        manifest = json.loads(
            (PROJECT_ROOT / "plugins" / pname / "plugin.json").read_text(encoding="utf-8")
        )
        assert manifest["version"] == "5.3.0"

    from tests._ui_helpers import read_frontend_index_js

    idx_html = (PROJECT_ROOT / "ui" / "index.html").read_text(encoding="utf-8")
    idx_css = (PROJECT_ROOT / "ui" / "src" / "input.css").read_text(encoding="utf-8")
    idx_js = read_frontend_index_js(PROJECT_ROOT)

    # 严格 CSP：index.html 零内联 style= 属性；已精简重复的「上下文洞察」一级侧栏视图
    assert 'style="' not in idx_html
    assert 'id="nav-view-insights"' not in idx_html
    assert 'id="view-insights"' not in idx_html
    assert 'id="insp-rtctx-status"' in idx_html
    assert 'id="drawer-open-trajectory-btn"' in idx_html
    assert "v6.0" in idx_html

    # 输入区（composer-shell）内零原生 <select>
    m_shell = re.search(r'<div id="composer-shell"[\s\S]*?</section>', idx_html)
    assert m_shell is not None
    assert "<select" not in m_shell.group(0)

    # Phase A + B + C 关键 DOM 契约
    for dom_id in (
        "composer-approval-panel",
        "approval-takeover-reject",
        "approval-takeover-approve",
        "session-tab-chat",
        "session-tab-trajectory",
        "session-trajectory-panel",
        "site-context-popover",
        "preset-menu-popover",
        "model-menu-popover",
        "composer-ctx-ring",
        "context-meter-popover",
        "composer-telemetry-bar",
        "telemetry-stats-popover",
        "telemetry-tokens-popover",
        "turn-usage-popover",
        "session-row-menu-popover",
        "rail-expand-btn",
        "ws-mode-md",
        "ws-mode-raw",
    ):
        assert f'id="{dom_id}"' in idx_html, f"Missing DOM id: {dom_id}"

    # CSS 容器查询、嵌套列表、代码块换行与 56px 窄轨
    for css_tok in (
        "container-type: inline-size",
        "@container (max-width: 560px)",
        ".dsh-approval-panel",
        ".sidebar-collapsed-rail",
        "pre.code-wrapped",
        "list-style-type: circle",
    ):
        assert css_tok in idx_css, f"Missing CSS token: {css_tok}"

    # JS 关键函数与真实后端事件账本映射
    for js_tok in (
        "function showApprovalTakeover(",
        "function clearApprovalTakeover(",
        "function renderToolStepRow(",
        "function renderArtifactsBlock(",
        "function openSessionTrajectory(",
        "function formatHumanEventEntry(",
        "function selectModelByKey(",
        "function setPermissionPreset(",
        "function togglePinSession(",
        "function openSessionRowMenu(",
        "function syncPluginConfigFormDirty(",
        "function renderWorkspacePreviewContent(",
        "'tool/call'",
        "'tool/result'",
        "'approval/asked'",
        "'runtime_context/snapshot'",
    ):
        assert js_tok in idx_js, f"Missing JS contract: {js_tok}"
