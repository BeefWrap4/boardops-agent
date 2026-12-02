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


def _has_scope(principal: Principal, required: str) -> bool:
    return "*" in principal.scopes or required in principal.scopes


def get_role_policy(role: RoleName) -> RolePolicy:
    return ROLE_POLICIES.get(role, ROLE_POLICIES["guest"])


def can_access_admin(principal: Principal) -> bool:
    return get_role_policy(principal.role).allow_admin_observability and _has_scope(principal, "admin:read")


def can_manage_iam(principal: Principal) -> bool:
    return get_role_policy(principal.role).allow_iam_manage and _has_scope(principal, "iam:write")


def can_use_plugin(principal: Principal, plugin_name: str, access_mode: str) -> bool:
    """判断主体是否有权启用某个插件：guest/viewer 仅允许只读插件。"""
    pol = get_role_policy(principal.role)
    if access_mode == "read-only":
        return True
    if not pol.allow_write_plugins:
        return False
    # 具备写入/受控能力的插件对 engineer 及以上开放（但实际写工具仍受 PreToolUse 严格校验）
    _ = plugin_name
    return True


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
) -> Literal["allow", "ask_user", "block"]:
    """统一五维 RBAC + 污点感知的工具执行决策。"""
    pol = get_role_policy(principal.role)
    if risk_level == "read":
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
) -> bool:
    """校验当前已认证主体是否有权点击对话内 [批准并执行]。"""
    pol = get_role_policy(principal.role)
    if risk_level == "read":
        return True
    if pol.allow_approve_high_risk:
        return True
    return bool(
        risk_level == "write"
        and pol.allow_approve_personal_sandbox
        and plugin_name == "core-workspace-sandbox"
    )


def attenuate_principal_for_subagent(
    parent: Principal,
    *,
    read_only: bool = True,
) -> Principal:
    """子代理权限衰减铁律：继承父级身份与租户，但权限只能收窄，绝不提权。"""
    if read_only:
        narrowed_role: RoleName = "viewer" if parent.role != "guest" else "guest"
        return parent.model_copy(
            update={
                "role": narrowed_role,
                "scopes": ["chat", "rag", "tools:read"],
            }
        )
    return parent.model_copy(
        update={
            "scopes": [s for s in parent.scopes if s not in {"iam:write", "admin:read"}]
            or ["chat", "rag", "tools:read"],
        }
    )
