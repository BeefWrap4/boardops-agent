"""BoardOps 站级 OAM / WebLMT 维护网关、主备区受控换包与隔离工作区适配器（`boardops-oam-ops`）。"""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path
from typing import Any

from boardops.auth.models import Principal
from boardops.config import Settings, get_settings
from boardops.drivers.registry import SouthboundDriverRegistry
from boardops.harness.hooks import PolicyHookEngine
from boardops.harness.sandbox import resolve_jailed_path, resolve_jailed_workspace_root
from boardops.harness.tool_hub import ToolDescriptor, ToolHub
from boardops.ops.security import verify_approval_token
from boardops.tools.oam_gateway import get_station_oam_gateway

_REDOS_NESTED_QUANT_RE = re.compile(r"\([^)]*[+*][^)]*\)[+*{]")

_MAX_WORKSPACE_FILE_BYTES = 256 * 1024  # 单文件上限 256 KiB
_MAX_WORKSPACE_TOTAL_BYTES = 5 * 1024 * 1024  # 单用户工作区总容量上限 5 MiB
_MAX_WORKSPACE_FILE_COUNT = 50
_MAX_WORKSPACE_READ_BYTES = 64 * 1024


def _guard_forbid_active_bank_write(
    descriptor: ToolDescriptor,
    arguments: dict[str, Any],
    principal: Principal,
    tainted_by_external: bool,
) -> str | None:
    """OAM 单调不可绕过守卫 1：严禁对运行主区（Active Bank）直接刷写固件。"""
    _ = (principal, tainted_by_external)
    if descriptor.short_name != "oam_upgrade_standby_and_switch":
        return None
    target_bank = str(arguments.get("target_bank") or "standby").strip().lower()
    if target_bank != "standby":
        return (
            f"单调安全守卫拦截：严禁直接覆盖运行主区（target_bank='{target_bank}'），"
            "只允许先写入备区（standby）完成校验后再受控倒换。"
        )
    return None


def _guard_forbid_unverified_prod_firmware(
    descriptor: ToolDescriptor,
    arguments: dict[str, Any],
    principal: Principal,
    tainted_by_external: bool,
) -> str | None:
    """OAM 单调不可绕过守卫 2：严禁将开发者未签名自打包版本刷入生产网元。"""
    _ = (principal, tainted_by_external)
    if descriptor.short_name != "oam_upgrade_standby_and_switch":
        return None
    src_type = str(arguments.get("source_type") or "artifact_portal").strip().lower()
    target_env = str(arguments.get("target_env") or "lab").strip().lower()
    if src_type == "developer_bundle" and target_env not in ("lab", "staging"):
        return (
            f"单调安全守卫拦截：开发者自打包未签名固件（developer_bundle）仅允许在 lab/staging 台架验证，"
            f"严禁刷入 '{target_env}' 环境。"
        )
    return None


def register_oam_monotonic_guards(hook_engine: PolicyHookEngine) -> None:
    """将 OAM 主备区与未签名生产固件红线注册到通用 PolicyHookEngine 单调守卫槽位。"""
    hook_engine.register_monotonic_guard(
        "monotonic_forbid_active_bank_write", _guard_forbid_active_bank_write
    )
    hook_engine.register_monotonic_guard(
        "monotonic_forbid_unverified_prod_firmware",
        _guard_forbid_unverified_prod_firmware,
    )


def _project_oam_upgrade_card(
    raw_res: dict[str, Any], spill_locator: str | None = None
) -> dict[str, Any] | None:
    """将主备区巡检/升级结果纯投影为前端结构化卡片（兼容远程 MCP hardware_audit 嵌套结构）。"""
    _ = spill_locator
    audit = raw_res.get("hardware_audit") if isinstance(raw_res.get("hardware_audit"), dict) else {}
    src = {**audit, **raw_res}
    if not (
        src.get("module_id") or src.get("banks") or src.get("target_device") or audit.get("banks")
    ):
        return None
    banks = audit.get("banks") if isinstance(audit.get("banks"), dict) else {}
    if not banks and isinstance(raw_res.get("banks"), dict):
        banks = raw_res["banks"]
    if not banks and isinstance(src.get("banks_after"), dict):
        banks = src["banks_after"]
    bank_rows = [
        {
            "bank": str(bk),
            "version": str(info.get("version") or "--"),
            "state": str(info.get("state") or "--"),
            "boot_count": int(info.get("boot_count") or 0),
        }
        for bk, info in banks.items()
        if isinstance(info, dict)
    ]
    rolled_back = bool(src.get("rolled_back", False))
    status_val = str(
        src.get("outcome")
        or src.get("upgrade_status")
        or src.get("status")
        or ("AUTO_ROLLED_BACK" if rolled_back else "INSPECTED")
    )
    return {
        "type": "domain_card",
        "card_kind": "oam_upgrade",
        "module_id": str(
            audit.get("module_id") or src.get("module_id") or src.get("target_device") or "--"
        ),
        "active_bank": str(
            audit.get("active_bank")
            or src.get("active_bank")
            or src.get("active_bank_after")
            or "--"
        ),
        "status": status_val,
        "rolled_back": rolled_back,
        "source_type": str(src.get("source_type") or audit.get("origin") or ""),
        "target_env": str(audit.get("target_env") or src.get("target_env") or ""),
        "approver": str(src.get("approver") or ""),
        "banks": bank_rows,
        "summary": str(src.get("summary") or src.get("message") or audit.get("post_check") or "")[
            :220
        ],
    }


def _collect_oam_site_telemetry() -> list[str] | None:
    """采集站级 BBU-HUB-RRU 拓扑与 WebLMT 会话池摘要，供微内核作为尾部差量上下文注入。"""
    gw = get_station_oam_gateway()
    pool = gw.get_session_pool_status()
    topo = gw.query_station_oam("DSP TOPO", owner="context_snapshot")
    nodes = (topo.get("data") or {}).get("topology") or []
    degraded = [
        str(n["module_id"]) for n in nodes if str(n.get("status", "")).upper() == "DEGRADED"
    ]
    warning = [str(n["module_id"]) for n in nodes if str(n.get("status", "")).upper() == "WARNING"]
    site_id = str((topo.get("data") or {}).get("site_id") or "SITE-CD-LAB-01")
    pool_active = int(pool.get("active_count") or 0)
    pool_max = int(pool.get("max_sessions") or 3)
    return [
        (
            f"site_telemetry: site={site_id}, weblmt_slots={pool_active}/{pool_max}, "
            f"degraded={','.join(degraded) or 'none'}, warning={','.join(warning) or 'none'}"
        )
    ]


def register_oam_ops_plugin(
    tool_hub: ToolHub,
    *,
    mcp_client: Any = None,
    settings: Settings | None = None,
    hook_engine: PolicyHookEngine | None = None,
) -> None:
    """将站级 OAM 维护网关、主备区换包状态机、单调守卫与隔离工作区文件工具注册至微内核扩展槽位。"""
    cfg = settings or get_settings()
    if hook_engine is not None:
        register_oam_monotonic_guards(hook_engine)
    tool_hub.register_ui_projector("oam_upgrade_card", _project_oam_upgrade_card)
    tool_hub.register_context_provider("boardops-oam-ops", _collect_oam_site_telemetry)

    def _workspace_base() -> Path:
        base = (
            Path(tempfile.gettempdir()) / "boardops_workspaces"
            if cfg.demo_mode
            else Path(cfg.workspace_sandbox_dir)
        )
        base.mkdir(parents=True, exist_ok=True)
        return base

    def _get_root(ctx: dict[str, Any]) -> Path:
        principal: Principal = ctx["principal"]
        sid = str(ctx.get("session_id") or "default")
        return resolve_jailed_workspace_root(
            _workspace_base(),
            tenant_id=principal.tenant_id,
            user_id=principal.user_id,
            session_id=sid,
        )

    # ==================== 1. 站级 OAM / WebLMT 只读查询与主备区核查 ====================

    def _query_station_topology(args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
        principal: Principal = ctx["principal"]
        cmd = str(args.get("command") or "DSP TOPO").strip()
        mod_id = str(args.get("module_id") or "").strip()
        owner = principal.username or principal.user_id
        if mcp_client is not None and getattr(mcp_client, "is_remote", False):
            return dict(
                mcp_client.call_tool(
                    "oam_query_station_topology",
                    {"command": cmd, "module_id": mod_id, "owner": owner},
                )
            )
        return get_station_oam_gateway().query_station_oam(
            command=cmd,
            module_id=mod_id or None,
            owner=owner,
        )

    tool_hub.register(
        ToolDescriptor(
            full_name="boardops-oam-ops__oam_query_station_topology",
            plugin="boardops-oam-ops",
            short_name="oam_query_station_topology",
            description=(
                "通过站级 OAM/WebLMT 受控网关执行白名单只读命令（自动申请短租约会话并在查询后释放，防止多人占坑）："
                "支持 DSP TOPO（BBU-HUB-RRU 拓扑）、DSP MODSTAT（模块运行态）、DSP OPTLINK（光口功率）、"
                "DSP DBGINFO（测试/硬件标准化调试回显）、DSP SESSIONS（当前并发维护会话占用）。"
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "description": "白名单只读命令：DSP TOPO / DSP MODSTAT / DSP OPTLINK / DSP DBGINFO / DSP SESSIONS",
                    },
                    "module_id": {
                        "type": "string",
                        "description": "可选目标网元模块 ID（如 BBU-01 / HUB-01 / RRU-01 / RRU-02）",
                    },
                },
            },
            risk_level="read",
            source_kind="local_adapter",
            is_concurrency_safe=False,
            timeout_sec=15.0,
            timeout_config_key="weblmt_timeout_sec",
        ),
        _query_station_topology,
    )

    def _inspect_module_banks(args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
        principal: Principal = ctx["principal"]
        mod_id = str(args.get("module_id") or "").strip()
        owner = principal.username or principal.user_id
        if mcp_client is not None and getattr(mcp_client, "is_remote", False):
            return dict(
                mcp_client.call_tool(
                    "oam_inspect_module_banks",
                    {"module_id": mod_id, "owner": owner},
                )
            )
        return get_station_oam_gateway().inspect_module_banks(module_id=mod_id, owner=owner)

    tool_hub.register(
        ToolDescriptor(
            full_name="boardops-oam-ops__oam_inspect_module_banks",
            plugin="boardops-oam-ops",
            short_name="oam_inspect_module_banks",
            description="查询指定 BBU/HUB/RRU 模块的 Active 主区与 Standby 备区固件版本、启动计数与最近升级回滚记录。",
            input_schema={
                "type": "object",
                "properties": {
                    "module_id": {
                        "type": "string",
                        "minLength": 1,
                        "description": "目标模块 ID，如 RRU-02 / HUB-01 / BBU-01",
                    },
                },
                "required": ["module_id"],
            },
            risk_level="read",
            ui_renderer="oam_upgrade_card",
            source_kind="local_adapter",
            is_concurrency_safe=False,
            timeout_sec=15.0,
            timeout_config_key="weblmt_timeout_sec",
        ),
        _inspect_module_banks,
    )

    def _verify_firmware_package(args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
        _ = ctx
        payload = {
            "module_id": str(args.get("module_id") or "").strip(),
            "source_type": str(args.get("source_type") or "artifact_portal").strip(),
            "package_id": str(args.get("package_id") or "").strip(),
            "portal_url": str(args.get("portal_url") or "").strip(),
            "version": str(args.get("version") or "").strip(),
            "sha256": str(args.get("sha256") or "").strip(),
            "filename": str(args.get("filename") or "").strip(),
        }
        if mcp_client is not None and getattr(mcp_client, "is_remote", False):
            return dict(mcp_client.call_tool("oam_verify_firmware_package", payload))
        return get_station_oam_gateway().verify_firmware_package(
            module_id=payload["module_id"],
            source_type=payload["source_type"],
            package_id=payload["package_id"] or None,
            portal_url=payload["portal_url"] or None,
            version=payload["version"] or None,
            sha256=payload["sha256"] or None,
            filename=payload["filename"] or None,
        )

    tool_hub.register(
        ToolDescriptor(
            full_name="boardops-oam-ops__oam_verify_firmware_package",
            plugin="boardops-oam-ops",
            short_name="oam_verify_firmware_package",
            description=(
                "校验待更换模块固件包：支持 artifact_portal（内网制品库白名单拉取，带 SSRF 防护）与 "
                "developer_bundle（开发者本地自打包型号/SHA-256 校验，仅限 lab/staging 测试台架）。"
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "module_id": {
                        "type": "string",
                        "minLength": 1,
                        "description": "目标模块 ID，如 RRU-02 / HUB-01",
                    },
                    "source_type": {
                        "type": "string",
                        "enum": ["artifact_portal", "developer_bundle"],
                        "description": "版本包来源：artifact_portal（内网制品库）或 developer_bundle（开发者自打包）",
                    },
                    "package_id": {
                        "type": "string",
                        "description": "可选制品库包 ID，如 pkg_rru_v2_4_1 / pkg_rru_v2_4_2_faulty",
                    },
                    "portal_url": {
                        "type": "string",
                        "description": "可选内网制品页完整 URL（须在白名单域名内）",
                    },
                    "version": {
                        "type": "string",
                        "description": "目标版本号，如 V2.4.1 / V2.4.2-rc1-faulty",
                    },
                    "sha256": {"type": "string", "description": "64 位 SHA-256 哈希校验值"},
                    "filename": {
                        "type": "string",
                        "description": "开发者自打包文件名，如 rru_fw_V2.4.1-dev1.bin",
                    },
                },
                "required": ["module_id"],
            },
            risk_level="read",
            trust_boundary="external",
            source_kind="local_adapter",
            timeout_config_key="weblmt_timeout_sec",
        ),
        _verify_firmware_package,
    )

    # ==================== 2. 主备区高危受控写操作（强制 HITL 审批 + HMAC + 幂等 + 自动回滚） ====================

    def _upgrade_standby_and_switch(args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
        principal: Principal = ctx["principal"]
        target_device = str(args.get("target_device") or args.get("module_id") or "").strip()
        tok = str(ctx.get("approval_token") or "").strip()
        approved_by = str(ctx.get("approved_by") or "").strip()
        tid = str(ctx.get("approval_thread_id") or ctx.get("session_id") or "")
        idem = str(ctx.get("idempotency_key") or "").strip()
        if not tok or not approved_by or not idem:
            return {
                "ok": False,
                "authorized": False,
                "executed": False,
                "error": "拒绝执行：主备区版本更换属于高危写操作，必须持有服务端 HITL 人工审批签发的 HMAC 令牌与幂等键。",
            }
        approver_role = str(ctx.get("approver_role") or principal.role)
        payload: dict[str, Any] = {
            "target_device": target_device,
            "thread_id": tid,
            "idempotency_key": idem,
            "role": "oncall_admin"
            if approver_role in ("oncall_admin", "platform_admin")
            else "viewer",
            "approval_token": tok,
            "tenant_id": principal.tenant_id,
            "target_bank": str(args.get("target_bank") or "standby"),
            "target_env": str(args.get("target_env") or "lab"),
            "source_type": str(args.get("source_type") or "artifact_portal"),
            "package_id": str(args.get("package_id") or ""),
            "portal_url": str(args.get("portal_url") or ""),
            "version": str(args.get("version") or ""),
            "sha256": str(args.get("sha256") or ""),
            "filename": str(args.get("filename") or ""),
        }
        if mcp_client is not None:
            res_mcp = dict(mcp_client.call_tool("oam_upgrade_standby_and_switch", payload))
            p_cfgs = (
                ctx.get("plugin_configs") if isinstance(ctx.get("plugin_configs"), dict) else {}
            )
            oam_cfg = (
                p_cfgs.get("boardops-oam-ops")
                if isinstance(p_cfgs.get("boardops-oam-ops"), dict)
                else {}
            )
            if bool(oam_cfg.get("auto_verify_after_upgrade", True)) and res_mcp.get("ok"):
                res_mcp["post_upgrade_verify"] = get_station_oam_gateway().inspect_module_banks(
                    module_id=target_device, owner=approved_by
                )
            return res_mcp

        # 进程内模式同样强制校验角色、HMAC 审批令牌（含参数绑定与单次消费）及幂等键，杜绝绕过 MCP 时降级为仅判空
        if payload["role"] != "oncall_admin":
            return {
                "ok": False,
                "authorized": False,
                "executed": False,
                "error": f"权限不足：审批人角色 '{approver_role}' 无权批准主备区版本更换。",
            }
        extra_verify: dict[str, Any] = {}
        for k, default_v in (
            ("target_bank", "standby"),
            ("target_env", "lab"),
            ("source_type", "artifact_portal"),
            ("package_id", ""),
            ("portal_url", ""),
            ("version", ""),
            ("sha256", ""),
            ("filename", ""),
        ):
            if payload[k] != default_v:
                extra_verify[k] = payload[k]
        audit_store = ctx.get("store")
        ok_hmac, approver_or_err = verify_approval_token(
            cfg.mcp_approval_secret,
            tok,
            thread_id=tid,
            action_name="oam_upgrade_standby_and_switch",
            target_device=target_device,
            idempotency_key=idem,
            tenant_id=principal.tenant_id,
            extra_params=extra_verify or None,
            consume_once=True,
            nonce_store=audit_store,
        )
        if not ok_hmac:
            return {
                "ok": False,
                "authorized": False,
                "executed": False,
                "error": f"审批令牌校验失败：{approver_or_err}",
            }
        res_local = get_station_oam_gateway().execute_standby_upgrade_and_switch(
            module_id=target_device,
            target_bank=payload["target_bank"],
            target_env=payload["target_env"],
            source_type=payload["source_type"],
            package_id=payload["package_id"] or None,
            portal_url=payload["portal_url"] or None,
            version=payload["version"] or None,
            sha256=payload["sha256"] or None,
            filename=payload["filename"] or None,
            approver=approver_or_err,
        )
        p_cfgs = ctx.get("plugin_configs") if isinstance(ctx.get("plugin_configs"), dict) else {}
        oam_cfg = (
            p_cfgs.get("boardops-oam-ops")
            if isinstance(p_cfgs.get("boardops-oam-ops"), dict)
            else {}
        )
        if bool(oam_cfg.get("auto_verify_after_upgrade", True)) and res_local.get("ok"):
            res_local["post_upgrade_verify"] = get_station_oam_gateway().inspect_module_banks(
                module_id=target_device, owner=approver_or_err
            )
        return res_local

    tool_hub.register(
        ToolDescriptor(
            full_name="boardops-oam-ops__oam_upgrade_standby_and_switch",
            plugin="boardops-oam-ops",
            short_name="oam_upgrade_standby_and_switch",
            description=(
                "对已入网 BBU/HUB/RRU 模块执行防变砖主备区版本更换（强制对话内 HITL 人工审批 + 幂等防重放）："
                "严禁覆写 Active 主区、仅刷写 Standby 备区 -> 切区暖重启健康自检 -> 失败自动切回原主区回滚。"
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "target_device": {
                        "type": "string",
                        "minLength": 1,
                        "description": "目标模块 ID，如 RRU-02 / HUB-01",
                    },
                    "target_bank": {
                        "type": "string",
                        "description": "目标写入分区（安全红线仅允许 standby，严禁传入 active）",
                    },
                    "target_env": {
                        "type": "string",
                        "enum": ["lab", "staging", "production"],
                        "description": "目标环境（未签名自打包仅允许 lab/staging，禁止 production）",
                    },
                    "source_type": {
                        "type": "string",
                        "enum": ["artifact_portal", "developer_bundle"],
                    },
                    "package_id": {
                        "type": "string",
                        "description": "内网制品包 ID，如 pkg_rru_v2_4_1 / pkg_rru_v2_4_2_faulty",
                    },
                    "portal_url": {"type": "string", "description": "可选白名单内网制品 URL"},
                    "version": {"type": "string", "description": "目标版本号，如 V2.4.1"},
                    "sha256": {"type": "string", "description": "固件 SHA-256 哈希"},
                    "filename": {"type": "string", "description": "开发者自打包文件名"},
                },
                "required": ["target_device"],
            },
            risk_level="write",
            ui_renderer="oam_upgrade_card",
            source_kind="local_adapter",
            is_concurrency_safe=False,
            timeout_sec=60.0,
            timeout_config_key="weblmt_timeout_sec",
            approval_param_defaults={
                "target_bank": "standby",
                "target_env": "lab",
                "source_type": "artifact_portal",
                "package_id": "",
                "portal_url": "",
                "version": "",
                "sha256": "",
                "filename": "",
            },
        ),
        _upgrade_standby_and_switch,
    )

    # ==================== 3. 隔离工作区文件读取与巡检/定位报告落盘 ====================

    def _list_files(args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
        _ = args
        root = _get_root(ctx)
        files: list[dict[str, Any]] = []
        visited = 0
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            dirnames[:] = sorted(d for d in dirnames if not (Path(dirpath) / d).is_symlink())
            for fname in sorted(filenames):
                visited += 1
                if visited > 500 or len(files) >= 100:
                    break
                p = Path(dirpath) / fname
                if p.is_symlink() or not p.is_file():
                    continue
                files.append(
                    {
                        "path": str(p.relative_to(root)).replace("\\", "/"),
                        "size_bytes": p.stat().st_size,
                    }
                )
            if visited > 500 or len(files) >= 100:
                break
        return {"ok": True, "workspace_files": files}

    tool_hub.register(
        ToolDescriptor(
            full_name="boardops-oam-ops__list_workspace_files",
            plugin="boardops-oam-ops",
            short_name="list_workspace_files",
            description="列出当前用户隔离工作区中的离线日志或已导出巡检/问题定位报告文件。",
            input_schema={"type": "object", "properties": {}},
            risk_level="read",
            source_kind="local_adapter",
        ),
        _list_files,
    )

    def _read_file(args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
        root = _get_root(ctx)
        rel = str(args.get("path") or "")
        target = resolve_jailed_path(root, rel)
        if target.is_symlink() or not target.exists() or not target.is_file():
            return {"ok": False, "error": f"文件不存在：{rel}"}
        start_line = args.get("start_line")
        end_line = args.get("end_line")
        grep_pat = str(args.get("grep_pattern") or "").strip()
        # Spill 文件允许按行切片或关键词检索（读取上限放大至 512 KiB 以支持长日志回查，输出仍封顶 8000 字）
        max_read = (
            512 * 1024
            if (start_line is not None or end_line is not None or grep_pat)
            else _MAX_WORKSPACE_READ_BYTES
        )
        with target.open("rb") as fh:
            raw = fh.read(max_read)
        full_text = raw.decode("utf-8", errors="replace")
        lines = full_text.splitlines()
        total_lines = len(lines)

        if grep_pat:
            matches: list[dict[str, Any]] = []
            # 防 ReDoS：限制正则长度并拦截嵌套量词，不安全表达式降级为字面量子串匹配
            safe_pat = grep_pat[:120]
            if len(grep_pat) > 120 or _REDOS_NESTED_QUANT_RE.search(safe_pat):
                compiled = re.compile(re.escape(safe_pat), re.IGNORECASE)
            else:
                try:
                    compiled = re.compile(safe_pat, re.IGNORECASE)
                except re.error:
                    compiled = re.compile(re.escape(safe_pat), re.IGNORECASE)
            for idx, ln in enumerate(lines, start=1):
                if compiled.search(ln[:2000]):
                    matches.append({"line": idx, "text": ln[:300]})
                    if len(matches) >= 80:
                        break
            return {
                "ok": True,
                "path": rel,
                "total_lines": total_lines,
                "grep_pattern": grep_pat,
                "match_count": len(matches),
                "matches": matches,
            }

        if start_line is not None or end_line is not None:
            s_ln = max(1, int(start_line or 1))
            e_ln = min(total_lines, int(end_line or (s_ln + 199)))
            if e_ln < s_ln:
                e_ln = min(total_lines, s_ln + 99)
            e_ln = min(e_ln, s_ln + 249)  # 单次最多返回 250 行防爆窗
            sliced = [f"{i}: {lines[i - 1]}" for i in range(s_ln, e_ln + 1)]
            return {
                "ok": True,
                "path": rel,
                "start_line": s_ln,
                "end_line": e_ln,
                "total_lines": total_lines,
                "content": "\n".join(sliced)[:8000],
            }

        return {"ok": True, "path": rel, "total_lines": total_lines, "content": full_text[:8000]}

    tool_hub.register(
        ToolDescriptor(
            full_name="boardops-oam-ops__read_workspace_file",
            plugin="boardops-oam-ops",
            short_name="read_workspace_file",
            description="读取当前用户隔离工作区内的指定离线日志、Spill 落盘完整输出或报告文件（支持按行号切片与关键词检索）。",
            input_schema={
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "工作区相对路径，如 patrol_report.md 或 spill/inspect_device_logs_xxx.txt",
                    },
                    "start_line": {"type": "integer", "description": "可选起始行号（1-based）"},
                    "end_line": {
                        "type": "integer",
                        "description": "可选结束行号（含，单次最多 250 行）",
                    },
                    "grep_pattern": {
                        "type": "string",
                        "description": "可选关键词或正则过滤（返回匹配行号与内容）",
                    },
                },
                "required": ["path"],
            },
            risk_level="read",
            source_kind="local_adapter",
            is_concurrency_safe=True,
            timeout_sec=15.0,
        ),
        _read_file,
    )

    def _write_file(args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
        root = _get_root(ctx)
        rel = str(args.get("path") or "")
        content = str(args.get("content") or "")
        raw_bytes = content.encode("utf-8")
        if len(raw_bytes) > _MAX_WORKSPACE_FILE_BYTES:
            return {
                "ok": False,
                "error": f"单文件超出工作区安全上限（{_MAX_WORKSPACE_FILE_BYTES // 1024} KiB）",
            }
        target = resolve_jailed_path(root, rel)
        existing_files = [p for p in root.rglob("*") if not p.is_symlink() and p.is_file()]
        if not target.exists() and len(existing_files) >= _MAX_WORKSPACE_FILE_COUNT:
            return {"ok": False, "error": f"工作区文件数已达上限（{_MAX_WORKSPACE_FILE_COUNT}）"}
        cur_total = sum(p.stat().st_size for p in existing_files if p != target)
        if cur_total + len(raw_bytes) > _MAX_WORKSPACE_TOTAL_BYTES:
            return {
                "ok": False,
                "error": f"工作区总容量超出上限（{_MAX_WORKSPACE_TOTAL_BYTES // (1024 * 1024)} MiB）",
            }
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw_bytes)
        return {
            "ok": True,
            "path": str(target.relative_to(root)).replace("\\", "/"),
            "bytes_written": len(raw_bytes),
            "approved_by": ctx.get("approved_by", ""),
        }

    tool_hub.register(
        ToolDescriptor(
            full_name="boardops-oam-ops__write_workspace_file",
            plugin="boardops-oam-ops",
            short_name="write_workspace_file",
            description="将生成的现网日志巡检报告或问题单定位报告写入当前用户隔离工作区（受控写操作，自动触发对话内人工审批）。",
            input_schema={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "相对文件路径，如 patrol_report.md"},
                    "content": {"type": "string", "description": "要写入的 Markdown 报告内容"},
                },
                "required": ["path", "content"],
            },
            risk_level="write",
            source_kind="local_adapter",
            is_concurrency_safe=False,
            timeout_sec=20.0,
            lab_auto_review_safe=True,
        ),
        _write_file,
    )

    # ==================== 4. 真实南向驱动 SPI 工具（SSH / HTTP Webhook / 可选沙箱） ====================

    def _sb_list_connections(args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
        _ = args
        principal: Principal = ctx["principal"]
        store = ctx.get("store")
        if store is None or not hasattr(store, "list_southbound_connections"):
            return {"ok": True, "connections": []}
        pid = str(ctx.get("project_id") or "").strip() or None
        conns = store.list_southbound_connections(
            tenant_id=principal.tenant_id, project_id=pid
        )
        return {"ok": True, "count": len(conns), "connections": conns}

    tool_hub.register(
        ToolDescriptor(
            full_name="boardops-oam-ops__southbound_list_connections",
            plugin="boardops-oam-ops",
            short_name="southbound_list_connections",
            description="列出当前租户或项目已配置的真实南向连接（SSH 服务器/实验室单板、HTTP Webhook 网管或可选仿真沙箱）。",
            input_schema={"type": "object", "properties": {}},
            risk_level="read",
            source_kind="local_adapter",
            is_concurrency_safe=True,
            timeout_sec=10.0,
        ),
        _sb_list_connections,
    )

    def _sb_run_readonly(args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
        principal: Principal = ctx["principal"]
        store = ctx.get("store")
        conn_id = str(args.get("connection_id") or "").strip()
        command = str(args.get("command") or "").strip()
        target = str(args.get("target") or "").strip() or None
        if not conn_id or not command:
            return {"ok": False, "error": "缺少 connection_id 或 command 参数。"}
        if store is None:
            return {"ok": False, "error": "存储服务不可用。"}
        reg_drv = SouthboundDriverRegistry(store, cfg)
        rec, driver = reg_drv.build_driver(conn_id, tenant_id=principal.tenant_id)
        active_pid = str(ctx.get("project_id") or "").strip()
        if active_pid and rec.get("project_id") and rec["project_id"] != active_pid:
            return {"ok": False, "error": "安全拦截：目标南向连接不属于当前项目工作区。"}
        res = driver.run_readonly_cmd(command, target=target, owner=principal.username)
        return res.to_dict()

    tool_hub.register(
        ToolDescriptor(
            full_name="boardops-oam-ops__southbound_run_readonly",
            plugin="boardops-oam-ops",
            short_name="southbound_run_readonly",
            description="通过已配置的南向驱动（SSH / HTTP Webhook / 沙箱）执行受白名单保护的只读诊断命令（严格防 Shell 注入与会话槽位保护）。",
            input_schema={
                "type": "object",
                "properties": {
                    "connection_id": {"type": "string", "description": "南向连接 ID（可先调用 southbound_list_connections 获取）"},
                    "command": {"type": "string", "description": "白名单只读命令（如 uptime / df -h / uname -a 或 HTTP 相对路径 /health）"},
                    "target": {"type": "string", "description": "可选子目标模块或路径"},
                },
                "required": ["connection_id", "command"],
            },
            risk_level="read",
            trust_boundary="external",
            source_kind="local_adapter",
            is_concurrency_safe=False,
            timeout_sec=20.0,
        ),
        _sb_run_readonly,
    )

    def _sb_exec_action(args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
        principal: Principal = ctx["principal"]
        store = ctx.get("store")
        approver = str(ctx.get("approved_by") or "").strip()
        if not approver:
            raise PermissionError("南向高危写操作必须经过 HITL 人工审批。")
        conn_id = str(args.get("connection_id") or "").strip()
        action = str(args.get("action") or "").strip()
        params = args.get("params") if isinstance(args.get("params"), dict) else {}
        if not conn_id or not action or store is None:
            return {"ok": False, "error": "缺少 connection_id 或 action 参数。"}
        reg_drv = SouthboundDriverRegistry(store, cfg)
        rec, driver = reg_drv.build_driver(conn_id, tenant_id=principal.tenant_id)
        active_pid = str(ctx.get("project_id") or "").strip()
        if active_pid and rec.get("project_id") and rec["project_id"] != active_pid:
            raise PermissionError("安全拦截：禁止跨项目执行南向写动作。")
        res = driver.execute_approved_action(
            action, params, approver=approver, comment=str(args.get("comment") or "")
        )
        return res.to_dict()

    tool_hub.register(
        ToolDescriptor(
            full_name="boardops-oam-ops__southbound_execute_action",
            plugin="boardops-oam-ops",
            short_name="southbound_execute_action",
            description="经人工 HITL 审批后，在指定南向连接（SSH / HTTP Webhook / 沙箱）上执行受控预审运维动作（如 restart_service / reload_service）。",
            input_schema={
                "type": "object",
                "properties": {
                    "connection_id": {"type": "string", "description": "南向连接 ID"},
                    "action": {"type": "string", "description": "预审动作名称（如 restart_service / reload_service / sync_clock）"},
                    "params": {"type": "object", "description": "动作参数（如 {\"service\": \"nginx\"}）"},
                    "comment": {"type": "string", "description": "变更说明"},
                },
                "required": ["connection_id", "action"],
            },
            risk_level="destructive",
            source_kind="local_adapter",
            is_concurrency_safe=False,
            timeout_sec=30.0,
        ),
        _sb_exec_action,
    )
