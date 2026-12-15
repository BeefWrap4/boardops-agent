"""BoardOps-Agent 标准 MCP 2.x 工具服务端（支持 stdio + 独立容器 Streamable HTTP 双模式）。

安全架构（读写隔离 + 审批令牌 + 写幂等）：
- 只读工具（Read-Only，任何诊断节点可直接调用）：
  1. query_board_alarms        : 获取单板仿真告警日志并执行确定性风暴去噪聚合
  2. parse_register_bits       : 十六进制寄存器位域精确解析（杜绝大模型算错位域）
  3. lookup_fault_tree         : 查询单板器件拓扑依赖与确定性故障树排查路径
  4. search_hardware_datasheet : 调用 V2/V3 混合 RAG（含 Chunk 级 ACL 前置过滤）检索芯片手册
- 高危写工具（Privileged Write，严格要求 oncall_admin 角色 + 有效 HMAC approval_token + idempotency_key）：
  5. sim_unlock_spi_lock       : 解除时钟芯片 SPI 写保护锁并触发 PLL 重锁（仿真写操作）
  6. sim_reset_power_rail      : 清除电源轨过流锁存 / I2C 死锁并执行软复位（仿真写操作）
  7. sim_retimer_cdr_retrain   : 重载高速 Retimer CTLE/DFE 参数并重训练 CDR（仿真写操作）

启动方式：
- 本地 stdio（Antigravity / Claude Desktop）：
    uv run --extra agent python -m boardops.tools.mcp_server
- 独立容器 Streamable HTTP（Phase 3 分布式部署）：
    uv run --extra agent --extra distributed python -m boardops.tools.mcp_server --transport streamable-http --host 0.0.0.0 --port 8010
"""

from __future__ import annotations

import argparse
import hmac
import threading
import uuid
from datetime import UTC, datetime
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

from boardops.config import get_settings
from boardops.ops.pg_store import PostgresTraceStore, create_trace_store
from boardops.ops.security import ACLContext, verify_acl_token, verify_approval_token
from boardops.ops.telemetry import init_telemetry, start_internal_metrics_server, trace_span
from boardops.ops.trace_store import TraceAndMemoryStore
from boardops.rag.hybrid_v2 import HybridRAGv2
from boardops.simulator.board_sim import aggregate_alarm_storm, build_builtin_scenarios
from boardops.tools.fault_tree import query_fault_tree
from boardops.tools.issue_triage import collect_issue_triage_evidence
from boardops.tools.log_inspector import inspect_log_bundle
from boardops.tools.oam_gateway import get_station_oam_gateway
from boardops.tools.register_tools import parse_register_hex

mcp = MCPServer("boardops-hardware-tools")

READ_ONLY_TOOLS = (
    "inspect_device_logs",
    "triage_issue_ticket",
    "oam_query_station_topology",
    "oam_inspect_module_banks",
    "oam_verify_firmware_package",
    "query_board_alarms",
    "parse_register_bits",
    "lookup_fault_tree",
    "search_hardware_datasheet",
)
PRIVILEGED_WRITE_TOOLS = (
    "oam_upgrade_standby_and_switch",
    "sim_unlock_spi_lock",
    "sim_reset_power_rail",
    "sim_retimer_cdr_retrain",
)

_SCENARIOS = build_builtin_scenarios()
_RAG_V2: HybridRAGv2 | None = None
_AUDIT_STORE: TraceAndMemoryStore | PostgresTraceStore | None = None
_SINGLETON_LOCK = threading.Lock()
_WRITE_EXEC_LOCK = threading.Lock()
_WRITE_EXEC_COUNTS: dict[str, int] = {}


def set_audit_store(store: TraceAndMemoryStore | PostgresTraceStore | None) -> None:
    """允许测试或 API 进程注入共享审计/幂等存储实例。"""
    global _AUDIT_STORE
    with _SINGLETON_LOCK:
        _AUDIT_STORE = store


def _get_audit_store() -> TraceAndMemoryStore | PostgresTraceStore:
    global _AUDIT_STORE
    with _SINGLETON_LOCK:
        if _AUDIT_STORE is None:
            _AUDIT_STORE = create_trace_store(get_settings())
        return _AUDIT_STORE


def _get_rag_v2() -> HybridRAGv2:
    global _RAG_V2
    with _SINGLETON_LOCK:
        if _RAG_V2 is None:
            _RAG_V2 = HybridRAGv2()
        return _RAG_V2


def get_write_execution_count(action_key: str, *, tenant_id: str | None = None) -> int:
    """返回指定动作键在当前进程内的真实执行次数（用于单元测试与幂等核验）。"""
    with _WRITE_EXEC_LOCK:
        if tenant_id is not None:
            return _WRITE_EXEC_COUNTS.get(f"{tenant_id}:{action_key}", 0)
        if action_key in _WRITE_EXEC_COUNTS:
            return _WRITE_EXEC_COUNTS[action_key]
        return _WRITE_EXEC_COUNTS.get(f"default:{action_key}", 0)


# ==================== 只读工具（Read-Only） ====================


@mcp.tool()
def query_board_alarms(scenario_id: str) -> dict[str, Any]:
    """查询指定单板场景的原始告警日志，并返回确定性去噪、按首现时间排序的告警摘要。"""
    with trace_span("mcp.tool.query_board_alarms", {"scenario_id": scenario_id}):
        scenario = _SCENARIOS.get(scenario_id)
        if not scenario:
            return {"error": f"未知场景 ID: {scenario_id}", "available": sorted(_SCENARIOS)}
        summary = aggregate_alarm_storm(scenario.events)
        return {
            "scenario_id": scenario.scenario_id,
            "title": scenario.title,
            "summary": summary.model_dump(mode="json"),
        }


@mcp.tool()
def parse_register_bits(schema_id: str, hex_value: str) -> dict[str, Any]:
    """按芯片公开位域表精确解析十六进制寄存器值，输出每个 bit 的状态与异常清单。"""
    with trace_span(
        "mcp.tool.parse_register_bits",
        {"schema_id": schema_id, "hex_value": hex_value},
    ):
        result = parse_register_hex(schema_id, hex_value)
        return result.model_dump(mode="json")


@mcp.tool()
def lookup_fault_tree(
    primary_device: str,
    primary_alarm_code: str,
    decoded_anomalies: list[str],
    mode_pin_meaning: str = "",
) -> dict[str, Any]:
    """根据首因器件、告警码和异常位域，查询单板拓扑影响范围与标准硬件排障路径。"""
    with trace_span(
        "mcp.tool.lookup_fault_tree",
        {"primary_device": primary_device, "primary_alarm_code": primary_alarm_code},
    ):
        hint = query_fault_tree(
            primary_device,
            primary_alarm_code,
            decoded_anomalies,
            mode_pin_meaning=mode_pin_meaning,
        )
        return hint.model_dump(mode="json")


@mcp.tool()
def search_hardware_datasheet(
    query: str,
    top_k: int = 3,
    doc_types: list[str] | None = None,
    subsystems: list[str] | None = None,
    tenant_id: str = "default",
    user_dept: str = "guest",
    security_clearance: int = 0,
    acl_token: str = "",
) -> list[dict[str, Any]]:
    """调用 V2/V3 混合 RAG（含 Chunk 级 ACL 前置过滤，默认最小权限 guest/L0；提权检索需携带签名 acl_token）。"""
    eff_tenant = tenant_id
    eff_dept = user_dept
    eff_clr = int(security_clearance)
    needs_signed_acl = eff_tenant != "default" or eff_dept.strip().lower() != "guest" or eff_clr > 0
    if needs_signed_acl:
        cfg = get_settings()
        if not verify_acl_token(
            cfg.mcp_approval_secret,
            acl_token,
            tenant_id=eff_tenant,
            user_dept=eff_dept,
            security_clearance=eff_clr,
        ):
            # 未持合法服务端签名 ACL 信封时强制降级至最小权限 guest/L0（防独立 MCP 调用方伪造跨租户/L2 提权）
            eff_tenant = "default"
            eff_dept = "guest"
            eff_clr = 0
    with trace_span(
        "mcp.tool.search_hardware_datasheet",
        {"user_dept": eff_dept, "security_clearance": eff_clr},
    ):
        acl = ACLContext(
            tenant_id=eff_tenant,
            user_dept=eff_dept,
            security_clearance=eff_clr,
        )
        hits = _get_rag_v2().retrieve(
            query,
            top_k=top_k,
            use_reranker=False,
            doc_types=doc_types,
            subsystems=subsystems,
            acl_context=acl,
        )
        return [
            {
                "source_file": h.source_file,
                "doc_type": h.doc_type,
                "subsystem": h.subsystem,
                "source_locator": h.source_locator,
                "page": h.page,
                "section_title": h.section_title,
                "score": h.score,
                "excerpt": h.child_text[:800],
            }
            for h in hits
        ]


# ==================== 高危写工具（Privileged Write + 审批令牌 + 幂等） ====================


def _execute_privileged_write(
    *,
    action_name: str,
    target_device: str,
    thread_id: str,
    approval_token: str,
    idempotency_key: str,
    role: str,
    audit_detail: dict[str, Any],
    tenant_id: str = "default",
    extra_params: dict[str, Any] | None = None,
    exec_fn: Any = None,
) -> dict[str, Any]:
    """统一的高危硬件写工具鉴权、全参数 HMAC 审批核验与租户隔离强幂等执行入口。"""
    with trace_span(
        f"mcp.write.{action_name}",
        {
            "target_device": target_device,
            "thread_id": thread_id,
            "tenant_id": tenant_id,
            "role": role,
            "idempotency_key": idempotency_key,
        },
    ):
        if role not in ("oncall_admin", "platform_admin"):
            return {
                "authorized": False,
                "http_status": 403,
                "executed": False,
                "error": f"RBAC 拒绝：写操作 '{action_name}' 需要 oncall_admin/platform_admin 角色，当前为 '{role}'",
            }
        if not idempotency_key.strip():
            return {
                "authorized": False,
                "http_status": 400,
                "executed": False,
                "error": "高危写操作必须提供非空 idempotency_key 以防止重试导致重复硬件复位",
            }

        settings = get_settings()
        # 1. 先验签+过期+租户/上下文/具体硬件参数/幂等键绑定（不消耗单次 nonce），防止未认证探测幂等缓存
        valid, approver_or_err = verify_approval_token(
            settings.mcp_approval_secret,
            approval_token,
            thread_id=thread_id,
            action_name=action_name,
            target_device=target_device,
            idempotency_key=idempotency_key,
            tenant_id=tenant_id,
            extra_params=extra_params,
            consume_once=False,
        )
        if not valid:
            return {
                "authorized": False,
                "http_status": 403,
                "executed": False,
                "error": f"审批令牌核验失败：{approver_or_err}",
            }

        store = _get_audit_store()

        def _validate_cached_match(cached_obj: dict[str, Any]) -> dict[str, Any] | None:
            if (
                (cached_obj.get("action_name") and cached_obj.get("action_name") != action_name)
                or (
                    cached_obj.get("target_device")
                    and cached_obj.get("target_device") != target_device
                )
                or (cached_obj.get("thread_id") and cached_obj.get("thread_id") != thread_id)
                or (cached_obj.get("tenant_id") and cached_obj.get("tenant_id") != tenant_id)
            ):
                return {
                    "authorized": False,
                    "http_status": 409,
                    "executed": False,
                    "error": "幂等键冲突：该 idempotency_key 已绑定至其他租户、会话、动作或目标器件",
                }
            return None

        with _WRITE_EXEC_LOCK:
            # 2. 命中同一租户+idempotency_key 的合法网络重试 -> 直接返回幂等缓存（全字段一致性校验）
            try:
                cached = store.get_idempotency_result(idempotency_key, tenant_id=tenant_id)
            except TypeError:
                cached = store.get_idempotency_result(idempotency_key)
            if cached is not None:
                conflict = _validate_cached_match(cached)
                if conflict is not None:
                    return conflict
                return {
                    **cached,
                    "idempotent_replay": True,
                }
            # 3. 先原子认领幂等键（并发重放返回 409 / 命中缓存返回 replay），再原子消费单次 nonce（防提前烧毁 nonce 阻塞崩溃恢复）
            if hasattr(store, "claim_idempotency_key"):
                try:
                    claimed = store.claim_idempotency_key(
                        idempotency_key=idempotency_key,
                        action_name=action_name,
                        thread_id=thread_id,
                        target_device=target_device,
                        tenant_id=tenant_id,
                    )
                except TypeError:
                    claimed = store.claim_idempotency_key(
                        idempotency_key=idempotency_key,
                        action_name=action_name,
                        thread_id=thread_id,
                        target_device=target_device,
                    )
                if not claimed:
                    try:
                        cached_after = store.get_idempotency_result(
                            idempotency_key, tenant_id=tenant_id
                        )
                    except TypeError:
                        cached_after = store.get_idempotency_result(idempotency_key)
                    if cached_after is not None:
                        conflict = _validate_cached_match(cached_after)
                        if conflict is not None:
                            return conflict
                        return {**cached_after, "idempotent_replay": True}
                    return {
                        "authorized": False,
                        "http_status": 409,
                        "executed": False,
                        "error": "相同 idempotency_key 正在执行中，请勿并发重放",
                    }

            valid_once, once_err = verify_approval_token(
                settings.mcp_approval_secret,
                approval_token,
                thread_id=thread_id,
                action_name=action_name,
                target_device=target_device,
                idempotency_key=idempotency_key,
                tenant_id=tenant_id,
                extra_params=extra_params,
                consume_once=True,
                nonce_store=store,
            )
            if not valid_once:
                if hasattr(store, "release_idempotency_key"):
                    try:
                        store.release_idempotency_key(
                            idempotency_key=idempotency_key, tenant_id=tenant_id
                        )
                    except TypeError:
                        store.release_idempotency_key(idempotency_key=idempotency_key)
                return {
                    "authorized": False,
                    "http_status": 403,
                    "executed": False,
                    "error": f"审批令牌重放拦截：{once_err}",
                }

            counter_key = f"{tenant_id}:{action_name}:{idempotency_key}"
            if len(_WRITE_EXEC_COUNTS) >= 4096 and counter_key not in _WRITE_EXEC_COUNTS:
                _WRITE_EXEC_COUNTS.pop(next(iter(_WRITE_EXEC_COUNTS)))
            _WRITE_EXEC_COUNTS[counter_key] = _WRITE_EXEC_COUNTS.get(counter_key, 0) + 1
            exec_seq = _WRITE_EXEC_COUNTS[counter_key]

            final_audit = dict(audit_detail)
            exec_ok = True
            exec_error = ""
            exec_outcome: dict[str, Any] = {}
            if exec_fn is not None:
                exec_outcome = dict(exec_fn(approver_or_err))
                exec_ok = bool(exec_outcome.get("ok", True))
                exec_error = str(exec_outcome.get("error") or "")
                final_audit.update(exec_outcome)

            result = {
                "ok": exec_ok,
                "authorized": True,
                "http_status": 200 if exec_ok else 400,
                "executed": bool(exec_outcome.get("executed", exec_ok)),
                "idempotent_replay": False,
                "execution_id": f"exec_{uuid.uuid4().hex[:10]}",
                "execution_count": exec_seq,
                "action_name": action_name,
                "target_device": target_device,
                "thread_id": thread_id,
                "tenant_id": tenant_id,
                "approver": approver_or_err,
                "idempotency_key": idempotency_key,
                "executed_at": datetime.now(UTC).isoformat(),
                "hardware_audit": final_audit,
            }
            if exec_error:
                result["error"] = exec_error
            if "rolled_back" in exec_outcome:
                result["rolled_back"] = exec_outcome["rolled_back"]
            if "outcome" in exec_outcome:
                result["outcome"] = exec_outcome["outcome"]
            if "blocked_reason" in exec_outcome:
                result["blocked_reason"] = exec_outcome["blocked_reason"]
            try:
                store.save_idempotency_result(
                    idempotency_key=idempotency_key,
                    action_name=action_name,
                    thread_id=thread_id,
                    target_device=target_device,
                    result=result,
                    tenant_id=tenant_id,
                )
            except TypeError:
                store.save_idempotency_result(
                    idempotency_key=idempotency_key,
                    action_name=action_name,
                    thread_id=thread_id,
                    target_device=target_device,
                    result=result,
                )
            return result


@mcp.tool()
def sim_unlock_spi_lock(
    target_device: str,
    thread_id: str,
    approval_token: str,
    idempotency_key: str,
    role: str = "viewer",
    register_addr: str = "0x143",
    tenant_id: str = "default",
) -> dict[str, Any]:
    """[高危写操作] 解除时钟芯片 SPI 写保护锁寄存器并触发 PLL 重锁（强制要求审批令牌与幂等键）。"""
    extra = {"register_addr": register_addr} if register_addr != "0x143" else None
    return _execute_privileged_write(
        action_name="sim_unlock_spi_lock",
        target_device=target_device,
        thread_id=thread_id,
        approval_token=approval_token,
        idempotency_key=idempotency_key,
        role=role,
        tenant_id=tenant_id,
        extra_params=extra,
        audit_detail={
            "operation": "SPI_WRITE_UNLOCK_AND_PLL_RELOCK",
            "register_addr": register_addr,
            "write_sequence": [
                f"{register_addr} <- 0x00 (clear SPI_LOCK)",
                "0x139 <- 0x03 (SYNC_MODE_SYSREF_ENABLE)",
                "readback 0x182 == 0x02 (PLL1_LD=1, PLL2_LD=1)",
            ],
            "post_check": "PLL_LOCKED",
        },
    )


@mcp.tool()
def sim_reset_power_rail(
    target_device: str,
    thread_id: str,
    approval_token: str,
    idempotency_key: str,
    role: str = "viewer",
    rail_name: str = "VCC_CORE_0V85",
    tenant_id: str = "default",
) -> dict[str, Any]:
    """[高危写操作] 清除 PMBus 过流锁存 / 解除 I2C 死锁并对指定电源轨执行受控软复位。"""
    extra = {"rail_name": rail_name} if rail_name != "VCC_CORE_0V85" else None
    return _execute_privileged_write(
        action_name="sim_reset_power_rail",
        target_device=target_device,
        thread_id=thread_id,
        approval_token=approval_token,
        idempotency_key=idempotency_key,
        role=role,
        tenant_id=tenant_id,
        extra_params=extra,
        audit_detail={
            "operation": "PMBUS_CLEAR_FAULTS_AND_RAIL_SOFT_RESET",
            "rail_name": rail_name,
            "write_sequence": [
                "PMBus CLEAR_FAULTS (0x03)",
                f"OPERATION <- 0x80 (re-enable {rail_name})",
                "readback STATUS_WORD == 0x0000 (PG_ALL=1)",
            ],
            "post_check": "POWER_GOOD_RESTORED",
        },
    )


@mcp.tool()
def sim_retimer_cdr_retrain(
    target_device: str,
    thread_id: str,
    approval_token: str,
    idempotency_key: str,
    role: str = "viewer",
    channel_id: int = 0,
    tenant_id: str = "default",
) -> dict[str, Any]:
    """[高危写操作] 重载 DS125DF1610 高速 Retimer CTLE/DFE 均衡参数并触发 CDR 重训练。"""
    extra = {"channel_id": int(channel_id)} if int(channel_id) != 0 else None
    return _execute_privileged_write(
        action_name="sim_retimer_cdr_retrain",
        target_device=target_device,
        thread_id=thread_id,
        approval_token=approval_token,
        idempotency_key=idempotency_key,
        role=role,
        tenant_id=tenant_id,
        extra_params=extra,
        audit_detail={
            "operation": "RETIMER_CTLE_DFE_RETRAIN",
            "channel_id": channel_id,
            "write_sequence": [
                f"CH{channel_id} 0x2F <- 0x56 (adapt mode 3)",
                f"CH{channel_id} 0x0A <- 0x1C -> 0x10 (CDR reset pulse)",
                "readback 0x02 == 0x18 (SIG_DET=1, CDR_LOCK=1)",
            ],
            "post_check": "CDR_LOCKED",
        },
    )


@mcp.tool()
def inspect_device_logs(bundle_id: str = "") -> dict[str, Any]:
    """确定性巡检四类现网离线日志（run/alarm/blackbox/os），输出噪音折叠率、隐患清单与行号溯源。"""
    with trace_span("mcp.tool.inspect_device_logs", {"bundle_id": bundle_id}):
        return inspect_log_bundle(bundle_id=bundle_id or None)


@mcp.tool()
def triage_issue_ticket(
    ticket_id: str = "",
    symptom: str = "",
    target_module: str = "",
    log_bundle_id: str = "",
) -> dict[str, Any]:
    """针对测试/现网反馈问题单执行多源取证（四类日志 + OAM 只读回显 + 主备版本 + 位域解码）。"""
    with trace_span(
        "mcp.tool.triage_issue_ticket", {"ticket_id": ticket_id, "target_module": target_module}
    ):
        return collect_issue_triage_evidence(
            ticket_id=ticket_id or None,
            symptom=symptom or None,
            target_module=target_module or None,
            log_bundle_id=log_bundle_id or None,
        )


@mcp.tool()
def oam_query_station_topology(
    command: str = "DSP TOPO",
    module_id: str = "",
    owner: str = "oam_agent",
) -> dict[str, Any]:
    """通过受控站级 OAM / WebLMT 维护网关执行白名单只读命令（自动申请与释放并发会话租约）。"""
    with trace_span(
        "mcp.tool.oam_query_station_topology", {"command": command, "module_id": module_id}
    ):
        return get_station_oam_gateway().query_station_oam(
            command=command,
            module_id=module_id or None,
            owner=owner,
        )


@mcp.tool()
def oam_inspect_module_banks(module_id: str, owner: str = "oam_agent") -> dict[str, Any]:
    """查询目标 BBU/HUB/RRU 模块当前 Active 主区与 Standby 备区固件版本及健康状态。"""
    with trace_span("mcp.tool.oam_inspect_module_banks", {"module_id": module_id}):
        return get_station_oam_gateway().inspect_module_banks(module_id=module_id, owner=owner)


@mcp.tool()
def oam_verify_firmware_package(
    module_id: str,
    source_type: str = "artifact_portal",
    package_id: str = "",
    portal_url: str = "",
    version: str = "",
    sha256: str = "",
    filename: str = "",
) -> dict[str, Any]:
    """校验待更换固件版本包（支持白名单内网制品库拉取与开发者本地自打包双来源校验）。"""
    with trace_span(
        "mcp.tool.oam_verify_firmware_package", {"module_id": module_id, "source_type": source_type}
    ):
        return get_station_oam_gateway().verify_firmware_package(
            module_id=module_id,
            source_type=source_type,
            package_id=package_id or None,
            portal_url=portal_url or None,
            version=version or None,
            sha256=sha256 or None,
            filename=filename or None,
        )


@mcp.tool()
def oam_upgrade_standby_and_switch(
    target_device: str,
    thread_id: str,
    approval_token: str,
    idempotency_key: str,
    role: str = "viewer",
    target_bank: str = "standby",
    target_env: str = "lab",
    source_type: str = "artifact_portal",
    package_id: str = "",
    portal_url: str = "",
    version: str = "",
    sha256: str = "",
    filename: str = "",
    tenant_id: str = "default",
) -> dict[str, Any]:
    """[高危写操作] 对 BBU/HUB/RRU 模块执行防变砖主备区换包、切区重启健康自检与失败自动回滚。"""
    extra: dict[str, Any] = {}
    if target_bank != "standby":
        extra["target_bank"] = target_bank
    if target_env != "lab":
        extra["target_env"] = target_env
    if source_type != "artifact_portal":
        extra["source_type"] = source_type
    if package_id:
        extra["package_id"] = package_id
    if portal_url:
        extra["portal_url"] = portal_url
    if version:
        extra["version"] = version
    if sha256:
        extra["sha256"] = sha256
    if filename:
        extra["filename"] = filename

    return _execute_privileged_write(
        action_name="oam_upgrade_standby_and_switch",
        target_device=target_device,
        thread_id=thread_id,
        approval_token=approval_token,
        idempotency_key=idempotency_key,
        role=role,
        tenant_id=tenant_id,
        extra_params=extra or None,
        audit_detail={"operation": "OAM_STANDBY_BANK_UPGRADE_AND_SWITCH"},
        exec_fn=lambda approver: get_station_oam_gateway().execute_standby_upgrade_and_switch(
            module_id=target_device,
            target_bank=target_bank,
            target_env=target_env,
            source_type=source_type,
            package_id=package_id or None,
            portal_url=portal_url or None,
            version=version or None,
            sha256=sha256 or None,
            filename=filename or None,
            approver=approver,
        ),
    )


@mcp.custom_route("/health", methods=["GET"])
async def _mcp_health(request: Request) -> JSONResponse:
    del request
    return JSONResponse(
        {
            "status": "ok",
            "service": "mcp-hw-tools",
            "transport": "streamable-http",
            "read_tools": list(READ_ONLY_TOOLS),
            "write_tools": list(PRIVILEGED_WRITE_TOOLS),
        }
    )


class _MCPBearerAuthMiddleware(BaseHTTPMiddleware):
    """内部硬件 MCP Server 传输层服务间 Bearer 鉴权中间件（Fail-Closed + 恒定时间验签）。"""

    async def dispatch(self, request: Request, call_next):
        if request.url.path == "/health":
            return await call_next(request)
        cfg = get_settings()
        expected = cfg.mcp_auth_token.strip()
        if not expected or (not cfg.allow_dev_defaults and len(expected) < 32):
            if cfg.allow_dev_defaults and not expected:
                return await call_next(request)
            return JSONResponse(
                {
                    "error": "Service misconfigured: MCP_AUTH_TOKEN (>=32 chars) is required (Fail-Closed)"
                },
                status_code=503,
            )
        provided = (request.headers.get("authorization") or "").strip()
        if not hmac.compare_digest(provided, f"Bearer {expected}"):
            return JSONResponse(
                {"error": "Unauthorized: missing or invalid MCP service Bearer token"},
                status_code=401,
            )
        return await call_next(request)


def build_mcp_http_app():
    """构建无状态 JSON Streamable HTTP ASGI 应用（未配置服务间 Token 时自动启用 DNS Rebinding 防护）。"""
    cfg = get_settings()
    enable_rebinding_guard = not bool(cfg.mcp_auth_token.strip())
    app = mcp.streamable_http_app(
        streamable_http_path="/mcp",
        json_response=True,
        stateless_http=True,
        host="0.0.0.0",
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=enable_rebinding_guard
        ),
    )
    app.add_middleware(_MCPBearerAuthMiddleware)
    init_telemetry(app, service_name="boardops-mcp-hw-tools")
    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="BoardOps-Agent MCP 2.x Hardware Tools Server")
    parser.add_argument(
        "--transport",
        choices=("stdio", "streamable-http"),
        default="stdio",
        help="传输模式：stdio（桌面客户端）或 streamable-http（独立微服务容器）",
    )
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8010)
    args = parser.parse_args()

    if args.transport == "streamable-http":
        import uvicorn

        cfg = get_settings()
        if not cfg.allow_dev_defaults and len(cfg.mcp_auth_token.strip()) < 32:
            raise RuntimeError(
                "安全配置拦截：启动远程硬件 MCP Server 必须配置至少 32 字符的 MCP_AUTH_TOKEN（本地开发可设 ALLOW_DEV_DEFAULTS=true）。"
            )
        if cfg.metrics_port > 0:
            start_internal_metrics_server(cfg.metrics_port)
        uvicorn.run(build_mcp_http_app(), host=args.host, port=args.port)
    else:
        mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
