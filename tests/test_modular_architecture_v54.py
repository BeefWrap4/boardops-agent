"""四柱中长期架构重构验证：APIRouter 领域拆分、双编排收敛、StorageRepository 双仓储协议与前端原生 ES Modules。"""

from __future__ import annotations

from pathlib import Path

import pytest

from boardops.api.main import app
from boardops.api.routers import ALL_ROUTERS
from boardops.auth.models import Principal
from boardops.harness.hooks import PolicyHookEngine
from boardops.harness.loop import UniversalAgentLoop
from boardops.harness.registry import PluginRegistry
from boardops.harness.tool_hub import ToolHub
from boardops.ops.pg_repos import PgChatRepoMixin, PgHarnessRepoMixin, PgIamRepoMixin
from boardops.ops.pg_store import PostgresTraceStore
from boardops.ops.sqlite_repos import (
    SqliteChatRepoMixin,
    SqliteHarnessRepoMixin,
    SqliteIamRepoMixin,
)
from boardops.ops.store_protocol import StorageRepository
from boardops.ops.trace_store import TraceAndMemoryStore

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def test_pillar1_api_routers_split_and_route_coverage() -> None:
    """Pillar 1: 验证 7 个领域 APIRouter 完整挂载且关键业务路由零丢失。"""
    assert len(ALL_ROUTERS) == 7
    paths = set(app.openapi()["paths"].keys())
    expected = {
        "/health",
        "/oam/topology",
        "/rag/v2/query/stream",
        "/agent/diagnose",
        "/ops/overview",
        "/auth/login",
        "/iam/users",
        "/plugins",
        "/plugins/settings",
        "/chat/stream",
        "/chat/sessions/{session_id}/approve",
        "/chat/sessions/{session_id}/fork",
        "/workspace/files",
    }
    assert expected.issubset(paths), f"Missing mounted routes: {expected - paths}"
    assert len(paths) >= 65


def test_pillar2_universal_loop_fastpath_and_approval_delegators(tmp_path: Path) -> None:
    """Pillar 2: 验证双编排路径收敛至 UniversalAgentLoop 可插拔委托槽位（含会话同步、配额与审批分流）。"""
    store = TraceAndMemoryStore(tmp_path / "delegator.db")
    reg = PluginRegistry(PROJECT_ROOT / "plugins")
    loop = UniversalAgentLoop(
        registry=reg,
        tool_hub=ToolHub(),
        hook_engine=PolicyHookEngine(reg),
        llm_gateway=None,  # type: ignore[arg-type]
        store=store,
    )
    principal = Principal(
        user_id="u_oncall",
        username="oncall_lead",
        display_name="Oncall Lead",
        role="oncall_admin",
        dept="rf_hw",
        security_clearance=2,
        tenant_id="default",
        scopes=["chat", "rag", "tools:read", "tools:write"],
    )

    # 1) 注册快路径委托器：命中 /fast 路由并由微内核统一补充 FinOps quota
    loop.register_fastpath_delegator(
        "demo_fastpath",
        lambda ctx: str(ctx.get("message") or "").startswith("/fast"),
        lambda ctx: iter(
            [
                {"event": "token", "delta": "fastpath-ok"},
                {"event": "done", "answer": "fastpath-ok", "model": ctx["model"]},
            ]
        ),
    )
    events = list(
        loop.stream_chat(
            session_id="sess_fp_1",
            message="/fast check",
            principal=principal,
            enabled_plugins=[],
            permission_preset="guarded_standard",
        )
    )
    done_ev = [e for e in events if e.get("event") == "done"][-1]
    assert done_ev["answer"] == "fastpath-ok"
    assert "quota" in done_ev

    # 2) 注册非 ckpt_ 审批委托器：统一通过 resume_in_chat_approval 派发
    loop.register_approval_delegator(
        "workflow_thread",
        lambda tid: tid.startswith("th_"),
        lambda ctx: {
            "status": "delegated_ok",
            "thread_id": ctx["target_id"],
            "approved": ctx["approved"],
        },
    )
    res = loop.resume_in_chat_approval(
        "th_abc123",
        session_id="sess_fp_1",
        principal=principal,
        approved=True,
    )
    assert res["status"] == "delegated_ok" and res["thread_id"] == "th_abc123"

    with pytest.raises(KeyError):
        loop.resume_in_chat_approval(
            "unknown_id",
            session_id="sess_fp_1",
            principal=principal,
            approved=True,
        )


def test_pillar3_storage_repository_protocol_and_mixin_parity(tmp_path: Path) -> None:
    """Pillar 3: 验证双存储后端满足统一 StorageRepository 协议且三域子仓储 Mixin 装配完整。"""
    sq = TraceAndMemoryStore(tmp_path / "proto.db")
    try:
        assert isinstance(sq, StorageRepository)
        assert issubclass(
            TraceAndMemoryStore, (SqliteChatRepoMixin, SqliteIamRepoMixin, SqliteHarnessRepoMixin)
        )
        assert issubclass(PostgresTraceStore, (PgChatRepoMixin, PgIamRepoMixin, PgHarnessRepoMixin))
        # 验证 PG 类具备 StorageRepository 协议声明的全部公共方法（无需实时 PG 连接）
        proto_methods = [
            name
            for name, val in StorageRepository.__dict__.items()
            if not name.startswith("_") and callable(val)
        ]
        missing_pg = [
            m for m in proto_methods if not callable(getattr(PostgresTraceStore, m, None))
        ]
        assert not missing_pg, f"PostgresTraceStore missing protocol methods: {missing_pg}"
    finally:
        sq.close()


def test_pillar4_frontend_native_es_modules_structure() -> None:
    """Pillar 4: 验证 v7.0 统一 React 19 + TypeScript 5 模块化 SPA 架构与旧版双前端彻底退役。"""
    spa_html = (PROJECT_ROOT / "ui" / "static" / "studio" / "index.html").read_text(
        encoding="utf-8"
    )
    assert '<script type="module"' in spa_html
    assert 'style="' not in spa_html

    # 旧版双轨静态前端文件必须彻底退役，杜绝补丁式双界面并存
    for retired in (
        PROJECT_ROOT / "ui" / "index.html",
        PROJECT_ROOT / "ui" / "admin.html",
        PROJECT_ROOT / "ui" / "static" / "index.js",
        PROJECT_ROOT / "ui" / "static" / "admin.js",
        PROJECT_ROOT / "ui" / "static" / "app.css",
        PROJECT_ROOT / "ui" / "static" / "app",
        PROJECT_ROOT / "ui" / "src",
    ):
        assert not retired.exists(), f"Legacy UI path must be retired: {retired}"

    # 统一 React+TS 工作台核心模块化组件拆分契约
    comp_dir = PROJECT_ROOT / "web" / "src" / "components"
    expected_components = {
        "Sidebar.tsx",
        "ChatWorkbench.tsx",
        "MarkdownRenderer.tsx",
        "TrajectoryView.tsx",
        "KnowledgeBasePanel.tsx",
        "LogInspectorPanel.tsx",
        "ModelProvidersPanel.tsx",
        "PluginSettingsPanel.tsx",
        "DifyBridgePanel.tsx",
        "OpsMetricsPanel.tsx",
        "IamAdminPanel.tsx",
        "AccountSettingsDialog.tsx",
        "SetupWizard.tsx",
        "Modals.tsx",
    }
    actual_components = {p.name for p in comp_dir.glob("*.tsx")}
    assert expected_components.issubset(actual_components), (
        f"Missing unified SPA components: {expected_components - actual_components}"
    )

    app_lines = (PROJECT_ROOT / "web" / "src" / "App.tsx").read_text(encoding="utf-8").splitlines()
    assert len(app_lines) < 700, (
        f"Entry App.tsx should stay lean with component decomposition, got {len(app_lines)} lines"
    )
