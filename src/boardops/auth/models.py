"""企业级 IAM / RBAC 核心强类型数据模型。"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from boardops.ops.security import ACLContext

RoleName = Literal["platform_admin", "oncall_admin", "engineer", "viewer", "guest"]
RiskLevel = Literal["read", "write", "destructive"]


class Principal(BaseModel):
    """服务端验签派生的不可伪造主体身份（严禁由客户端请求体伪造）。"""

    user_id: str
    tenant_id: str = "default"
    username: str
    display_name: str
    role: RoleName = "guest"
    dept: str = "guest"
    security_clearance: int = 0
    auth_method: Literal["jwt", "api_key", "demo_jwt", "oidc_jwt"] = "jwt"
    scopes: list[str] = Field(default_factory=lambda: ["*"])
    quota_daily_tokens: int | None = None

    def to_acl_context(self) -> ACLContext:
        """将可信 Principal 映射为数据面 Qdrant / Redis 5D Cache 使用的 ACLContext。"""
        legacy_role = (
            "oncall_admin" if self.role in {"platform_admin", "oncall_admin"} else "viewer"
        )
        return ACLContext(
            tenant_id=self.tenant_id,
            user_dept=self.dept,
            security_clearance=self.security_clearance,
            role=legacy_role,
        )


class RolePolicy(BaseModel):
    """五维 RBAC 角色策略描述。"""

    role: RoleName
    label: str
    max_clearance: int
    allow_write_plugins: bool
    allow_external_mcp_user: bool
    allow_external_mcp_tenant: bool
    allow_write_tools: bool
    allow_approve_personal_sandbox: bool
    allow_approve_high_risk: bool
    allow_memory_write: bool
    allow_admin_observability: bool
    allow_iam_manage: bool


class TenantRecord(BaseModel):
    tenant_id: str
    name: str
    quota_rpm: int = 120
    quota_daily_tokens: int = 500_000
    allowed_models: list[str] = Field(default_factory=lambda: ["*"])
    created_at: str = ""


class UserRecord(BaseModel):
    user_id: str
    tenant_id: str = "default"
    username: str
    display_name: str
    role: RoleName = "viewer"
    dept: str = "general"
    security_clearance: int = 0
    quota_daily_tokens: int | None = None
    is_active: bool = True
    created_at: str = ""
    last_login_at: str = ""


class ApiKeyRecord(BaseModel):
    key_id: str
    user_id: str
    tenant_id: str
    name: str
    key_prefix: str
    scopes: list[str] = Field(default_factory=lambda: ["chat", "rag", "tools:read"])
    expires_at: str = ""
    revoked_at: str = ""
    last_used_at: str = ""
    created_at: str = ""


class IamAuditRecord(BaseModel):
    audit_id: str
    actor_user_id: str
    tenant_id: str
    action: str
    target_id: str
    detail: dict[str, Any] = Field(default_factory=dict)
    created_at: str = ""
