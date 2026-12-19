"""Pydantic schemas for access information, memberships and tenant administration (ADR 0002)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, model_validator

TenantRoleName = Literal["tenant_admin", "auditor", "member"]
ProjectRoleName = Literal["project_manager", "inspector", "reviewer", "viewer"]


class TenantOption(BaseModel):
    """A tenant the caller may select with the `X-Tenant` header."""

    slug: str = Field(description="Value for the X-Tenant header.")
    name: str = Field(description="Display name (defaults to the slug).")


class TenantSummary(BaseModel):
    id: str
    slug: str
    name: str = Field(default="", description="Display name of the tenant.")


class TenantSettings(BaseModel):
    """The active tenant, as a tenant admin manages it."""

    id: str
    slug: str = Field(description="Immutable identifier (X-Tenant value); changed by operators only.")
    name: str


class TenantSettingsUpdate(BaseModel):
    name: str = Field(min_length=1, max_length=200, description="New display name (trimmed).")


class ProjectPermissions(BaseModel):
    project_id: int
    project_role: ProjectRoleName | None = Field(
        default=None, description="Role on the project; null when access comes from the tenant role."
    )
    permissions: list[str] = Field(description="Effective permissions; ':own' grants apply to own resources only.")


class MeAccess(BaseModel):
    """What the caller may do in the active tenant: input for a frontend `can()` helper.

    The frontend uses it only to hide or disable controls; the backend enforces every call.
    """

    user_id: str
    tenant: TenantSummary
    tenant_role: TenantRoleName
    can_create_projects: bool
    managed_by: Literal["app", "idp"]
    enforcement: Literal["off", "log", "enforce"]
    permissions: list[str] = Field(description="Tenant-level permissions (e.g. projects.create, audit.read).")
    projects: list[ProjectPermissions] = Field(description="Every project visible to the caller.")
    available_tenants: list[TenantOption] = Field(
        default_factory=list, description="Tenants the caller may switch to (the active one included)."
    )
    modules: list[str] = Field(
        default_factory=list, description="Module keys enabled for the tenant (core included), ADR 0003."
    )


class ProjectMember(BaseModel):
    user_id: str
    email: str | None = None
    display_name: str | None = None
    project_role: ProjectRoleName
    tenant_role: TenantRoleName
    status: Literal["active", "disabled"]
    granted_by: str | None = None
    granted_at: str


class ProjectMemberCreate(BaseModel):
    """Identify the tenant member by `user_id` or by `email` (exactly one of them)."""

    user_id: str | None = Field(default=None, description="Id of a member of the tenant (see GET /api/v1/admin/users).")
    email: str | None = Field(
        default=None,
        min_length=3,
        max_length=320,
        description="Email of a member of the tenant (for project managers, who cannot list the tenant's users).",
    )
    project_role: ProjectRoleName

    @model_validator(mode="after")
    def _one_identifier(self) -> ProjectMemberCreate:
        if (self.user_id is None) == (self.email is None):
            msg = "Give exactly one of user_id or email."
            raise ValueError(msg)
        return self


class ProjectMemberUpdate(BaseModel):
    project_role: ProjectRoleName


class ProjectRoleEntry(BaseModel):
    project_id: int
    project_role: ProjectRoleName


class TenantMember(BaseModel):
    user_id: str
    email: str | None = None
    display_name: str | None = None
    tenant_role: TenantRoleName
    can_create_projects: bool
    managed_by: Literal["app", "idp"]
    status: Literal["active", "disabled"]
    last_seen_at: str = ""
    project_roles: list[ProjectRoleEntry] = Field(default_factory=list)


class TenantMemberUpdate(BaseModel):
    """Fields left out are unchanged. Setting a role or the flag makes the membership app-managed
    (until an IdP role mapping matches the member's token again)."""

    tenant_role: TenantRoleName | None = None
    can_create_projects: bool | None = None
    status: Literal["active", "disabled"] | None = None


class RoleMapping(BaseModel):
    idp_value: str = Field(min_length=1, max_length=500, description="An entry of the token's groups or roles claim.")
    tenant_role: TenantRoleName
    can_create_projects: bool = False


class RoleMappingResponse(RoleMapping):
    created_by: str | None = None
    created_at: str = ""


class AuditEvent(BaseModel):
    id: int
    user_id: str | None = None
    email: str | None = Field(default=None, description="Set while the user is a member of the tenant.")
    action: str = Field(description="Permission or event name, e.g. files.delete, chat.export.")
    resource: str = Field(description="e.g. project:12/file:40, user:<id>, role_mapping:<value>.")
    outcome: Literal["allowed", "denied"]
    at: str
    request_id: str | None = None
    details: dict = Field(default_factory=dict)


class AuditRetention(BaseModel):
    """The tenant's audit log retention (events older than this are purged)."""

    retention_days: int = Field(description="Effective retention in days.")
    is_default: bool = Field(description="True when the tenant uses the deployment default.")
    default_days: int
    min_days: int
    max_days: int
    updated_by: str | None = None
    updated_at: str | None = None


class AuditRetentionUpdate(BaseModel):
    retention_days: int | None = Field(
        description="Retention in days within [min_days, max_days]; null restores the deployment default.",
    )
