"""BoardOps-Agent v4.0 企业级双模真鉴权、五维 RBAC 与多租户身份子系统。"""

from boardops.auth.models import (
    ApiKeyRecord,
    IamAuditRecord,
    Principal,
    RoleName,
    RolePolicy,
    TenantRecord,
    UserRecord,
)
from boardops.auth.providers import (
    DemoImpersonateProvider,
    IdentityProvider,
    LocalPasswordProvider,
    OIDCIdentityProvider,
)
from boardops.auth.rbac import (
    ROLE_POLICIES,
    attenuate_principal_for_subagent,
    can_access_admin,
    can_approve_tool,
    can_connect_external_mcp,
    can_manage_iam,
    can_use_plugin,
    evaluate_tool_risk,
    get_role_policy,
    has_scope,
    is_system_operator,
)
from boardops.auth.service import AuthService

__all__ = [
    "ROLE_POLICIES",
    "ApiKeyRecord",
    "AuthService",
    "DemoImpersonateProvider",
    "IamAuditRecord",
    "IdentityProvider",
    "LocalPasswordProvider",
    "OIDCIdentityProvider",
    "Principal",
    "RoleName",
    "RolePolicy",
    "TenantRecord",
    "UserRecord",
    "attenuate_principal_for_subagent",
    "can_access_admin",
    "can_approve_tool",
    "can_connect_external_mcp",
    "can_manage_iam",
    "can_use_plugin",
    "evaluate_tool_risk",
    "get_role_policy",
    "has_scope",
    "is_system_operator",
]
