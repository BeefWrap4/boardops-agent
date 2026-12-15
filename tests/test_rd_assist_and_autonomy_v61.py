"""M2 综合单元测试：boardops-rd-assist 5 大研发工具、5 路问题单归因、三角色 RBAC 拦截与无 / 自主选插件契约。"""

from __future__ import annotations

from pathlib import Path

import pytest

from boardops.auth.models import Principal
from boardops.auth.rbac import can_approve_tool, can_use_plugin
from boardops.config import Settings
from boardops.harness.registry import PluginRegistry
from boardops.harness.tool_hub import ToolHub
from boardops.plugins_builtin.rd_assist_adapters import register_rd_assist_plugin
from boardops.tools.code_investigator import (
    audit_register_init_table,
    generate_debug_cli_patch,
    locate_c_code_by_log_or_symbol,
    search_codebase_symbols,
    trace_git_regression,
)
from scripts.setup_sample_codebases import setup_sample_bsp_repo

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def test_rd_assist_code_git_bringup_and_debug_patch_e2e(tmp_path: Path) -> None:
    """验证 M2.1 + M2.2：C 符号定位、Git 回归归因、Bring-up 审校、防注入与调试 Patch HITL 落盘。"""
    repo = setup_sample_bsp_repo(tmp_path / "bsp_repo", force=True)

    # 1. C 源码定位：精准锁定告警宏所在文件、行号与所属函数
    loc = locate_c_code_by_log_or_symbol("ALM_CPRI_FRAME_LOSS", repo_root=repo)
    assert loc["match_count"] >= 1
    assert any(
        m["file"] == "services/alarm/alarm_daemon.c" and m["function"] == "alarm_daemon_poll_once"
        for m in loc["matches"]
    )

    # 2. Git 回归追溯：精准找到引入内存泄漏与 FPGA 超时缩短的 Commit
    git_mem = trace_git_regression("services/alarm/alarm_daemon.c", repo_root=repo)
    assert git_mem["commit_count"] >= 2
    assert "fast-return" in git_mem["commits"][0]["subject"].lower()

    git_fpga = trace_git_regression("FPGA_DONE_TIMEOUT_MS", repo_root=repo)
    assert git_fpga["commit_count"] >= 1
    assert "timeout" in git_fpga["commits"][0]["subject"].lower()

    # 安全红线：阻断 Git 选项注入与路径穿越
    with pytest.raises(ValueError):
        trace_git_regression("--exec=whoami", repo_root=repo)
    with pytest.raises(PermissionError):
        audit_register_init_table("../../etc/passwd", repo_root=repo)

    # 3. 新板 Bring-up 寄存器初始化表交叉审校：同时拦出提前加锁 0x143 与误写只读 0x182
    audit = audit_register_init_table("drivers/clock/lmk04828_init.c", repo_root=repo)
    assert audit["passed"] is False
    rule_ids = {f["rule_id"] for f in audit["findings"]}
    assert "RO_REGISTER_WRITE" in rule_ids
    assert "WRITE_AFTER_SPI_LOCK" in rule_ids

    # 4. 符号地图扫描
    syms = search_codebase_symbols("cli", repo_root=repo)
    assert syms["file_count"] == 1
    assert "show_cpri_opt_power" in syms["modules"][0]["debug_commands"]

    # 5. 测试分支调试回显命令 Patch Diff 生成（绝不直接改写主干原文件）
    orig_cli = (repo / "cli" / "debug_cmd_registry.c").read_text(encoding="utf-8")
    patch = generate_debug_cli_patch(
        "show_fpga_boot_stat",
        "Dump FPGA DONE pin timeout counter and boot status",
        ["fpga_done", "boot_ms"],
        repo_root=repo,
    )
    assert 'REGISTER_DEBUG_CMD("show_fpga_boot_stat"' in patch["unified_diff"]
    assert patch["target_branch"] == "test_debug_branch"
    assert (repo / "cli" / "debug_cmd_registry.c").read_text(encoding="utf-8") == orig_cli

    # 通过 ToolHub 执行受控写工具：补丁应安全落盘至用户隔离工作区
    hub = ToolHub()
    cfg = Settings(allow_dev_defaults=True, workspace_sandbox_dir=tmp_path / "workspaces")
    register_rd_assist_plugin(hub, settings=cfg, repo_root=repo)
    rd_principal = Principal(
        user_id="u_rd1",
        username="rd_dev",
        display_name="RD Dev",
        role="engineer",
        dept="rd",
        security_clearance=2,
        tenant_id="default",
        scopes=["chat", "rag", "tools:read", "tools:write"],
    )
    desc = hub.get("boardops-rd-assist__generate_debug_cli_patch")
    assert desc is not None
    out = hub.invoke(
        desc,
        {
            "command_name": "show_pll_lock_cnt",
            "description": "Display PLL1/PLL2 lock counters",
            "query_fields": ["pll1_cnt", "pll2_cnt"],
        },
        {"principal": rd_principal, "approved_by": "rd_dev"},
    )
    assert out["ok"] is True
    assert out["workspace_patch_path"] == "patches/debug_cli_show_pll_lock_cnt.patch"
    saved_patches = list((tmp_path / "workspaces").rglob("debug_cli_show_pll_lock_cnt.patch"))
    assert len(saved_patches) == 1
    assert 'REGISTER_DEBUG_CMD("show_pll_lock_cnt"' in saved_patches[0].read_text(encoding="utf-8")


def test_three_role_rbac_and_autonomous_plugin_routing() -> None:
    """验证 M2.3 + M2.4：三角色插件越权拦截（ops 禁挂研发代码插件）与无 / 自然语言交由 LLM 自主决策。"""
    rd_user = Principal(
        user_id="u_rd",
        username="rd_eng",
        display_name="RD",
        role="engineer",
        dept="rd",
        security_clearance=2,
        tenant_id="default",
        scopes=["chat", "rag", "tools:read", "tools:write"],
    )
    ops_user = Principal(
        user_id="u_ops",
        username="ops_oncall",
        display_name="OPS",
        role="viewer",
        dept="ops",
        security_clearance=1,
        tenant_id="default",
        scopes=["chat", "rag", "tools:read"],
    )
    ops_escalated_dept = rd_user.model_copy(update={"dept": "ops"})

    # 研发可使用并审批个人工作区 debug patch；运维无论角色如何均严禁启用 boardops-rd-assist
    assert can_use_plugin(rd_user, "boardops-rd-assist", "read-write-guarded") is True
    assert (
        can_approve_tool(
            rd_user, "write", "boardops-rd-assist", tool_name="generate_debug_cli_patch"
        )
        is True
    )
    assert can_use_plugin(ops_user, "boardops-rd-assist", "read-write-guarded") is False
    assert can_use_plugin(ops_escalated_dept, "boardops-rd-assist", "read-write-guarded") is False

    # 无 / 命令的自然语言不强制锁定插件（交由大模型在全部已启用插件间自主决策）
    reg = PluginRegistry(PROJECT_ROOT / "plugins")
    all_plugins = reg.default_enabled_plugins()
    assert "boardops-rd-assist" in all_plugins
    pinned_nl, cmd_nl, rest_nl = reg.match_slash_command(
        "请帮我查一下 LMK04828 0x182 失锁怎么回事", all_plugins
    )
    assert pinned_nl is None and cmd_nl is None and "0x182" in rest_nl

    # 显式 /code 或 /bringup 命令精准锁定 boardops-rd-assist
    pinned_code, cmd_code, rest_code = reg.match_slash_command(
        "/code ALM_CPRI_FRAME_LOSS", all_plugins
    )
    assert (
        pinned_code == "boardops-rd-assist"
        and cmd_code == "/code"
        and rest_code == "ALM_CPRI_FRAME_LOSS"
    )

    pinned_bu, cmd_bu, rest_bu = reg.match_slash_command(
        "/bringup drivers/clock/lmk04828_init.c", all_plugins
    )
    assert (
        pinned_bu == "boardops-rd-assist" and cmd_bu == "/bringup" and "lmk04828_init.c" in rest_bu
    )
