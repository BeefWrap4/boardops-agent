"""五维 RBAC 策略矩阵与子代理权限衰减（Privilege Attenuation）执行器。"""

from __future__ import annotations

from typing import Literal

from boardops.auth.models import Principal, RiskLevel, RoleName, RolePolicy

ROLE_POLICIES: dict[RoleName, RolePolicy] = {
    "guest": RolePolicy(
        role="guest",
        label="外部访客（L0 公开只读）",
        max_clearance=0,
        allow_write_plugins=False,
        allow_external_mcp_user=False,
        allow_external_mcp_tenant=False,
        allow_write_tools=False,
        allow_approve_personal_sandbox=False,
        allow_approve_high_risk=False,
        allow_memory_write=False,
        allow_admin_observability=False,
        allow_iam_manage=False,
    ),
    "viewer": RolePolicy(
        role="viewer",
        label="只读审计/成员（部门只读）",
        max_clearance=1,
        allow_write_plugins=False,
        allow_external_mcp_user=False,
        allow_external_mcp_tenant=False,
        allow_write_tools=False,
        allow_approve_personal_sandbox=False,
        allow_approve_high_risk=False,
        allow_memory_write=False,
        allow_admin_observability=False,
        allow_iam_manage=False,
    ),
    "engineer": RolePolicy(
        role="engineer",
        label="研发工程师（本部门 L2 + 个人沙箱）",
        max_clearance=2,
        allow_write_plugins=True,
        allow_external_mcp_user=True,
        allow_external_mcp_tenant=False,
        allow_write_tools=True,
        allow_approve_personal_sandbox=True,
        allow_approve_high_risk=False,
        allow_memory_write=True,
        allow_admin_observability=False,
        allow_iam_manage=False,
    ),
    "oncall_admin": RolePolicy(
        role="oncall_admin",
        label="值班专家（L2 全插件 + 高危对话审批）",
        max_clearance=2,
        allow_write_plugins=True,
        allow_external_mcp_user=True,
        allow_external_mcp_tenant=True,
        allow_write_tools=True,
        allow_approve_personal_sandbox=True,
        allow_approve_high_risk=True,
        allow_memory_write=True,
        allow_admin_observability=True,
        allow_iam_manage=False,
    ),
    "platform_admin": RolePolicy(
        role="platform_admin",
        label="平台管理员（全局观测 + 静态 IAM 治理）",
        max_clearance=2,
        allow_write_plugins=True,
        allow_external_mcp_user=True,
        allow_external_mcp_tenant=True,
        allow_write_tools=True,
        allow_approve_personal_sandbox=True,
        allow_approve_high_risk=True,
        allow_memory_write=True,
        allow_admin_observability=True,
        allow_iam_manage=True,
    ),
}


VALID_API_KEY_SCOPES: frozenset[str] = frozenset(
    {
        "chat",
        "rag",
        "tools:read",
        "tools:write",
        "mcp:connect",
        "admin:read",
        "iam:write",
        "*",
    }
)


def has_scope(principal: Principal, required: str) -> bool:
    return "*" in principal.scopes or required in principal.scopes


def _has_scope(principal: Principal, required: str) -> bool:
    return has_scope(principal, required)


def get_role_policy(role: RoleName) -> RolePolicy:
    return ROLE_POLICIES.get(role, ROLE_POLICIES["guest"])


def can_access_admin(principal: Principal) -> bool:
    return get_role_policy(principal.role).allow_admin_observability and _has_scope(
        principal, "admin:read"
    )


def can_manage_iam(principal: Principal) -> bool:
    return get_role_policy(principal.role).allow_iam_manage and _has_scope(principal, "iam:write")


def is_system_operator(principal: Principal, *, system_tenant: str = "default") -> bool:
    """判断主体是否为集群级系统运维管理员（仅限系统租户内的 platform_admin + iam:write，防止普通租户管理员影响全局共享控制面）。"""
    return can_manage_iam(principal) and principal.tenant_id == system_tenant


def can_use_plugin(principal: Principal, plugin_name: str, access_mode: str) -> bool:
    """判断主体（角色 + API Key Scope）是否有权启用某个插件：guest/viewer 仅允许只读内置插件。"""
    pol = get_role_policy(principal.role)
    if plugin_name.startswith(("mcp-", "mcp_")):
        if not (pol.allow_external_mcp_user or pol.allow_external_mcp_tenant):
            return False
        return _has_scope(principal, "tools:read")
    if plugin_name == "boardops-rag" and not _has_scope(principal, "rag"):
        return False
    if plugin_name == "boardops-rd-assist":
        # 运维/访客/只读审计角色严禁挂载研发代码仓与调试 Patch 插件（三角色越权红线）
        if principal.role in ("guest", "viewer") or principal.dept.strip().lower() == "ops":
            return False
        if not _has_scope(principal, "tools:read"):
            return False
        return pol.allow_write_plugins
    if plugin_name in ("boardops-diagnostics", "boardops-oam-ops") and not _has_scope(
        principal, "tools:read"
    ):
        return False
    if access_mode == "read-only":
        return True
    return pol.allow_write_plugins


def can_connect_external_mcp(principal: Principal, owner_scope: Literal["user", "tenant"]) -> bool:
    pol = get_role_policy(principal.role)
    if not (_has_scope(principal, "mcp:connect") or _has_scope(principal, "tools:write")):
        return False
    if owner_scope == "tenant":
        return pol.allow_external_mcp_tenant
    return pol.allow_external_mcp_user


def evaluate_tool_risk(
    principal: Principal,
    risk_level: RiskLevel,
    plugin_name: str,
    *,
    tainted_by_external: bool = False,
    required_scope: str | None = None,
) -> Literal["allow", "ask_user", "block"]:
    """统一五维 RBAC + 污点感知的工具执行决策。"""
    pol = get_role_policy(principal.role)
    if required_scope and not _has_scope(principal, required_scope):
        return "block"
    if risk_level == "read":
        if plugin_name == "boardops-rag" and not _has_scope(principal, "rag"):
            return "block"
        if plugin_name != "builtin" and not _has_scope(principal, "tools:read"):
            return "block"
        return "allow"
    if not pol.allow_write_tools:
        return "block"
    # API Key 作用域校验：如果仅含 tools:read 而不含 * / tools:write，禁止写操作
    if "*" not in principal.scopes and "tools:write" not in principal.scopes:
        return "block"
    # 污点隔离强策略：接触外部不可信数据后，直接阻断破坏性操作，写操作强制 HITL 审批
    if tainted_by_external and risk_level == "destructive":
        return "block"
    _ = plugin_name
    return "ask_user"


def can_approve_tool(
    principal: Principal,
    risk_level: RiskLevel,
    plugin_name: str,
    *,
    tool_name: str | None = None,
) -> bool:
    """校验当前已认证主体（角色 + API Key 作用域）是否有权点击对话内 [批准并执行]。"""
    pol = get_role_policy(principal.role)
    if risk_level == "read":
        return True
    if not _has_scope(principal, "tools:write"):
        return False
    if pol.allow_approve_high_risk:
        return True
    is_personal_workspace_write = bool(
        tool_name is not None
        and (
            tool_name in ("write_workspace_file", "generate_debug_cli_patch")
            or tool_name.endswith(("__write_workspace_file", "__generate_debug_cli_patch"))
        )
    )
    return bool(
        risk_level == "write"
        and (
            (
                pol.allow_approve_personal_sandbox
                and plugin_name in ("boardops-oam-ops", "boardops-rd-assist")
                and is_personal_workspace_write
            )
            or (pol.allow_memory_write and plugin_name == "builtin")
        )
    )


def attenuate_principal_for_subagent(
    parent: Principal,
    *,
    read_only: bool = True,
) -> Principal:
    """子代理权限衰减铁律：继承父级身份与租户，但角色与 Scope 严格取交集只降不升。"""
    ro_allowed = ("chat", "rag", "tools:read")
    non_admin_allowed = ("chat", "rag", "tools:read", "tools:write", "mcp:connect")
    if read_only:
        narrowed_role: RoleName = "viewer" if parent.role != "guest" else "guest"
        narrowed_clearance = min(
            parent.security_clearance, get_role_policy(narrowed_role).max_clearance
        )
        narrowed_dept = "general" if parent.dept.lower() == "admin" else parent.dept
        if "*" in parent.scopes:
            narrowed_scopes = list(ro_allowed)
        else:
            narrowed_scopes = [s for s in ro_allowed if s in parent.scopes]
        return parent.model_copy(
            update={
                "role": narrowed_role,
                "dept": narrowed_dept,
                "security_clearance": narrowed_clearance,
                "scopes": narrowed_scopes,
            }
        )
    if "*" in parent.scopes:
        narrowed_scopes = list(non_admin_allowed)
    else:
        narrowed_scopes = [s for s in parent.scopes if s not in {"iam:write", "admin:read", "*"}]
    return parent.model_copy(
        update={
            "scopes": narrowed_scopes,
        }
    )
