"""boardops-rd-assist 研发底软辅助插件适配器（5 大工具：C 源码定位 / Git 回归 / Bring-up 审校 / 符号地图 / 调试 Patch HITL）。"""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any

from boardops.auth.models import Principal
from boardops.config import Settings, get_settings
from boardops.harness.sandbox import resolve_jailed_path, resolve_jailed_workspace_root
from boardops.harness.tool_hub import ToolDescriptor, ToolHub

_MAX_PATCH_BYTES = 256 * 1024
_MAX_WORKSPACE_TOTAL_BYTES = 5 * 1024 * 1024
_MAX_WORKSPACE_FILE_COUNT = 50
from boardops.tools.code_investigator import (
    audit_register_init_table,
    generate_debug_cli_patch,
    locate_c_code_by_log_or_symbol,
    search_codebase_symbols,
    trace_git_regression,
)
from boardops.tools.register_loader import register_def_records_to_readonly_map

PROJECT_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_BSP_REPO_DIR = PROJECT_ROOT / "examples" / "sample_bsp_repo"


def _resolve_default_repo_root(settings: Settings | None = None) -> Path:
    cfg = settings or get_settings()
    configured = getattr(cfg, "rd_codebase_dir", None)
    if configured:
        p = Path(configured)
        if p.exists():
            return p
    return DEFAULT_BSP_REPO_DIR


def register_rd_assist_plugin(
    tool_hub: ToolHub,
    *,
    settings: Settings | None = None,
    repo_root: Path | None = None,
) -> None:
    """将 boardops-rd-assist 的 4 个只读代码/Git/Bring-up 工具与 1 个受控写调试 Patch 工具注册至 ToolHub。"""

    def _repo(ctx: dict[str, Any]) -> Path:
        override = ctx.get("rd_repo_root")
        if override:
            return Path(str(override))
        return repo_root or _resolve_default_repo_root(settings)

    def _workspace_base() -> Path:
        cfg = settings or get_settings()
        base = (
            Path(tempfile.gettempdir()) / "boardops_workspaces"
            if cfg.demo_mode
            else Path(cfg.workspace_sandbox_dir)
        )
        base.mkdir(parents=True, exist_ok=True)
        return base

    def _locate_code(args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
        query = str(args.get("query") or "").strip()
        max_matches = min(20, max(1, int(args.get("max_matches", 10) or 10)))
        res = locate_c_code_by_log_or_symbol(query, repo_root=_repo(ctx), max_matches=max_matches)
        return {"ok": True, **res}

    tool_hub.register(
        ToolDescriptor(
            full_name="boardops-rd-assist__locate_c_code_by_log_or_symbol",
            plugin="boardops-rd-assist",
            short_name="locate_c_code_by_log_or_symbol",
            description="根据日志关键字、告警宏（如 ALM_CPRI_FRAME_LOSS）、函数名或寄存器地址在授权嵌入式 C 代码仓中精准定位文件、行号与所属函数。",
            input_schema={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "要定位的日志关键字、告警宏、函数名或寄存器地址",
                    },
                    "max_matches": {"type": "integer", "description": "最大返回命中数（默认 10）"},
                },
                "required": ["query"],
            },
            risk_level="read",
            source_kind="local_adapter",
            is_concurrency_safe=True,
            timeout_sec=15.0,
        ),
        _locate_code,
    )

    def _trace_git(args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
        target = str(args.get("symbol_or_path") or "").strip()
        max_commits = min(10, max(1, int(args.get("max_commits", 5) or 5)))
        res = trace_git_regression(target, repo_root=_repo(ctx), max_commits=max_commits)
        return {"ok": True, **res}

    tool_hub.register(
        ToolDescriptor(
            full_name="boardops-rd-assist__trace_git_regression",
            plugin="boardops-rd-assist",
            short_name="trace_git_regression",
            description="只读追溯引入特定代码符号、宏或 C 源文件变更的 Git 提交历史与精简 Diff，用于定位版本回归真凶。",
            input_schema={
                "type": "object",
                "properties": {
                    "symbol_or_path": {
                        "type": "string",
                        "description": "相对文件路径（如 services/alarm/alarm_daemon.c）或代码符号（如 FPGA_DONE_TIMEOUT_MS）",
                    },
                    "max_commits": {"type": "integer", "description": "最多追溯提交数（默认 5）"},
                },
                "required": ["symbol_or_path"],
            },
            risk_level="read",
            source_kind="local_adapter",
            is_concurrency_safe=True,
            timeout_sec=20.0,
        ),
        _trace_git,
    )

    def _audit_bringup(args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
        rel_path = str(args.get("file_path") or "drivers/clock/lmk04828_init.c").strip()
        proj_defs = ctx.get("project_register_defs") or []
        extra_ro = register_def_records_to_readonly_map(proj_defs) if proj_defs else None
        res = audit_register_init_table(
            rel_path,
            repo_root=_repo(ctx),
            extra_readonly_registers=extra_ro,
        )
        return {"ok": True, **res}

    tool_hub.register(
        ToolDescriptor(
            full_name="boardops-rd-assist__audit_register_init_table",
            plugin="boardops-rd-assist",
            short_name="audit_register_init_table",
            description="自动审校新板 Bring-up C 驱动寄存器初始化表，确定性拦截写只读状态寄存器（如 0x182/0x184）、提前置位 SPI 锁（0x143）及重复覆写冲突。",
            input_schema={
                "type": "object",
                "properties": {
                    "file_path": {
                        "type": "string",
                        "description": "C 驱动初始化表相对路径，如 drivers/clock/lmk04828_init.c",
                    }
                },
                "required": ["file_path"],
            },
            risk_level="read",
            source_kind="local_adapter",
            is_concurrency_safe=True,
            timeout_sec=15.0,
        ),
        _audit_bringup,
    )

    def _search_symbols(args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
        flt = str(args.get("module_filter") or "").strip()
        res = search_codebase_symbols(flt, repo_root=_repo(ctx))
        return {"ok": True, **res}

    tool_hub.register(
        ToolDescriptor(
            full_name="boardops-rd-assist__search_codebase_symbols",
            plugin="boardops-rd-assist",
            short_name="search_codebase_symbols",
            description="扫描授权嵌入式 C 代码仓，列出模块驱动函数、已注册调试命令（REGISTER_DEBUG_CMD）与告警上报宏分布。",
            input_schema={
                "type": "object",
                "properties": {
                    "module_filter": {
                        "type": "string",
                        "description": "可选路径过滤关键字，如 clock / alarm / cli",
                    },
                },
            },
            risk_level="read",
            source_kind="local_adapter",
            is_concurrency_safe=True,
            timeout_sec=15.0,
        ),
        _search_symbols,
    )

    def _gen_debug_patch(args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
        cmd_name = str(args.get("command_name") or "").strip()
        desc = str(args.get("description") or "").strip()
        raw_fields = args.get("query_fields")
        fields = [str(f) for f in raw_fields] if isinstance(raw_fields, list) else ["status"]
        target_file = str(args.get("target_file") or "cli/debug_cmd_registry.c").strip()

        patch_res = generate_debug_cli_patch(
            cmd_name,
            desc,
            fields,
            repo_root=_repo(ctx),
            target_file=target_file,
        )
        # 审批通过后将补丁草稿安全写入当前用户的隔离工作区（与 oam_adapters 同口径限额与防符号链接），绝不直接改动源码主干
        principal = ctx.get("principal")
        if not isinstance(principal, Principal):
            raise PermissionError("生成工作区补丁必须提供可信认证主体（Principal）。")
        sid = str(ctx.get("session_id") or "default")
        ws_root = resolve_jailed_workspace_root(
            _workspace_base(),
            tenant_id=principal.tenant_id,
            user_id=principal.user_id,
            session_id=sid,
        )
        raw_bytes = patch_res["unified_diff"].encode("utf-8")
        if len(raw_bytes) > _MAX_PATCH_BYTES:
            raise ValueError(f"补丁文件超出单文件安全上限（{_MAX_PATCH_BYTES // 1024} KiB）")
        out_path = resolve_jailed_path(ws_root, f"patches/{patch_res['patch_filename']}")
        if out_path.is_symlink():
            raise PermissionError("禁止向符号链接写入补丁文件")
        existing_files = [p for p in ws_root.rglob("*") if not p.is_symlink() and p.is_file()]
        if not out_path.exists() and len(existing_files) >= _MAX_WORKSPACE_FILE_COUNT:
            raise ValueError(f"工作区文件数已达上限（{_MAX_WORKSPACE_FILE_COUNT}）")
        cur_total = sum(p.stat().st_size for p in existing_files if p != out_path)
        if cur_total + len(raw_bytes) > _MAX_WORKSPACE_TOTAL_BYTES:
            raise ValueError(
                f"工作区总容量超出上限（{_MAX_WORKSPACE_TOTAL_BYTES // (1024 * 1024)} MiB）"
            )
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(raw_bytes)
        rel_patch = str(out_path.relative_to(ws_root)).replace("\\", "/")
        return {
            "ok": True,
            **patch_res,
            "written": True,
            "path": rel_patch,
            "bytes_written": len(raw_bytes),
            "workspace_patch_path": rel_patch,
            "approved_by": ctx.get("approved_by", ""),
        }

    tool_hub.register(
        ToolDescriptor(
            full_name="boardops-rd-assist__generate_debug_cli_patch",
            plugin="boardops-rd-assist",
            short_name="generate_debug_cli_patch",
            description="按代码库既有 REGISTER_DEBUG_CMD 规范生成面向测试分支的 C 调试回显命令 Unified Diff 补丁，经人工审批后写入个人隔离工作区（绝不直接修改主干源码）。",
            input_schema={
                "type": "object",
                "properties": {
                    "command_name": {
                        "type": "string",
                        "description": "新调试命令名（小写下划线），如 show_fpga_boot_stat",
                    },
                    "description": {"type": "string", "description": "命令用途说明"},
                    "query_fields": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "需要打印回显的寄存器或遥测字段列表",
                    },
                    "target_file": {
                        "type": "string",
                        "description": "目标注册表 C 文件（默认 cli/debug_cmd_registry.c）",
                    },
                },
                "required": ["command_name", "description"],
            },
            risk_level="write",
            source_kind="local_adapter",
            is_concurrency_safe=False,
            timeout_sec=20.0,
            lab_auto_review_safe=True,
        ),
        _gen_debug_patch,
    )
