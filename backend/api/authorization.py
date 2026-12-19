"""Authorization dependencies: auth context, tenant and project permissions (ADR 0002).

Request flow::

    bearer token -> CurrentUser -> TenantContext (tenant resolution, JIT user)
        -> get_auth_context: tenant membership synced from IdP mappings / AUTH_DEV_ROLES
           -> AuthContext {tenant, user_id, tenant_role, can_create_projects, permissions}
        -> require_permission("projects.create")            tenant-level routes
        -> require_project_permission("files.upload")       /projects/{project_id}/... routes
           -> ProjectAccess {auth, project_id, project_role, permissions}

Every `/api/v1` route declares exactly one requirement dependency built here (`require_identity`,
`require_local_identity`, `require_tenant_member`, `require_permission`,
`require_project_permission`, or `require_anonymous` for the pre-login `/api/v1/auth` routes); the dependency
carries an `RbacRequirement` marker that the "no unguarded route" test reads.

Status codes: 404 when the project does not exist or is not visible to the user (no project
role and no tenant-wide role), 403 when it is visible but the permission is missing, 403 for a
disabled membership. `AUTH_ENFORCEMENT` (`off` / `log` / `enforce`) controls whether permission
denials are enforced, only logged and audited, or not checked at all; a disabled membership is
always refused.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Annotated, Any
from uuid import UUID

from fastapi import Depends, HTTPException, status

from backend.api.dependencies import CurrentUserDep, RequestConnection, TenantDep, require_local_session
from backend.core import rbac
from backend.core.auth import CurrentUser
from backend.core.config import settings
from backend.core.local_auth import has_second_factor
from backend.core.rbac import ProjectRole, TenantRole
from backend.db.audit import record_event
from backend.db.database import Connection
from backend.db.local_accounts import get_security_policy
from backend.db.memberships import get_project_role, sync_tenant_membership
from backend.db.tenancy import TenantContext, tenant_tx

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class RbacRequirement:
    """Marker attached to every requirement dependency (`scope`: public, identity, tenant or project).

    `permissions` are alternatives: any one of them is enough. Empty for `identity` (authenticated
    caller, no tenant) and for `require_tenant_member` (any active member of the tenant).
    """

    scope: str
    permissions: tuple[str, ...] = ()


RBAC_MARKER = "__rbac_requirement__"


@dataclass(frozen=True, slots=True)
class AuthContext:
    """The caller inside the resolved tenant, with their tenant role."""

    tenant: TenantContext
    user_id: UUID
    tenant_role: TenantRole
    can_create_projects: bool = False
    managed_by: str = "app"
    permissions: frozenset[str] = field(default_factory=frozenset)  # tenant-level permissions

    @property
    def tenant_id(self) -> UUID:
        return self.tenant.tenant_id

    @property
    def sees_all_projects(self) -> bool:
        return self.tenant_role in rbac.TENANT_WIDE_ROLES

    def project_permissions(self, project_role: ProjectRole | str | None) -> frozenset[str]:
        return rbac.permissions_for(self.tenant_role, project_role, can_create_projects=self.can_create_projects)


@dataclass(frozen=True, slots=True)
class ProjectAccess:
    """The caller's access to one visible project (returned by `require_project_permission`)."""

    auth: AuthContext
    project_id: int
    project_role: ProjectRole | None
    permissions: frozenset[str]

    @property
    def tenant(self) -> TenantContext:
        return self.auth.tenant

    @property
    def user_id(self) -> UUID:
        return self.auth.user_id

    def can(self, permission: str, *, owner_id: UUID | str | None = None) -> bool:
        """Whether the permission is granted (resolving `:own` grants against `owner_id`)."""
        return rbac.can(self.permissions, permission, owner_id=owner_id, user_id=self.user_id)

    def require(
        self,
        conn: Connection,
        permission: str,
        *,
        owner_id: UUID | str | None = None,
        resource: str | None = None,
    ) -> None:
        """Deny (per AUTH_ENFORCEMENT) unless `permission` is allowed on this resource."""
        if settings.AUTH_ENFORCEMENT == "off" or self.can(permission, owner_id=owner_id):
            return
        deny(
            conn,
            self.auth,
            permission,
            resource or project_resource(self.project_id),
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Permission denied: {permission}.",
        )

    def require_sign_off(
        self, conn: Connection, permission: str, *, author_ids: Iterable[UUID | str | None], resource: str
    ) -> None:
        """Separation of duties for verification approve/reject (reviewer role, never own work).

        Hook for the verification module: call it before recording an approval or rejection.
        Always enforced, whatever AUTH_ENFORCEMENT says: sign-off is a compliance control.
        """
        reason = rbac.sign_off_denial(self.permissions, permission, user_id=self.user_id, author_ids=author_ids)
        if reason is not None:
            deny(conn, self.auth, permission, resource, status_code=403, detail=reason, always=True)


def project_resource(project_id: int, *parts: str) -> str:
    """Audit resource string, e.g. `project:12/file:40`."""
    return "/".join([f"project:{project_id}", *parts])


# --------------------------------------------------------------------------- denials


DenialListener = Callable[[Connection, AuthContext, str, str, int, bool], None]
_denial_listeners: list[DenialListener] = []


def add_denial_listener(listener: DenialListener) -> None:
    """Register a callback run on every denial (the audit log registers itself)."""
    if listener not in _denial_listeners:
        _denial_listeners.append(listener)


def _audit_denial(
    conn: Connection | None, auth: AuthContext, permission: str, resource: str, status_code: int, enforced: bool
) -> None:
    """Append a `denied` audit event in its own tenant transaction (the request is failing)."""
    if conn is None:
        return
    with tenant_tx(conn, auth.tenant):
        record_event(
            conn,
            permission,
            resource,
            outcome="denied",
            details={"status": status_code, "enforced": enforced, "tenant_role": auth.tenant_role.value},
        )


def deny(
    conn: Connection,
    auth: AuthContext,
    permission: str,
    resource: str,
    *,
    status_code: int,
    detail: str,
    always: bool = False,
) -> None:
    """Record a denied decision, then raise unless AUTH_ENFORCEMENT is `log` (or `off`).

    `always=True` raises in every mode (disabled membership, separation of duties).
    Call it outside any transaction on `conn`: the denial is audited in its own `tenant_tx`.
    """
    enforced = always or settings.AUTH_ENFORCEMENT == "enforce"
    logger.warning(
        "RBAC %s: user=%s tenant=%s role=%s permission=%s resource=%s",
        "denied" if enforced else "would deny (AUTH_ENFORCEMENT=log)",
        auth.user_id,
        auth.tenant.slug,
        auth.tenant_role.value,
        permission,
        resource,
    )
    for listener in (_audit_denial, *_denial_listeners):
        try:
            listener(conn, auth, permission, resource, status_code, enforced)
        except Exception:  # noqa: BLE001 - recording a denial must never turn it into a 500
            logger.exception("Denial listener failed.")
    if enforced:
        raise HTTPException(status_code=status_code, detail=detail)


# --------------------------------------------------------------------------- auth context


def _dev_tenant_role(roles: Iterable[str]) -> tuple[TenantRole, bool]:
    role = rbac.strongest_tenant_role(roles) or TenantRole.MEMBER
    return role, role is not TenantRole.AUDITOR


def get_auth_context(user: CurrentUserDep, tenant: TenantDep, conn: RequestConnection) -> AuthContext:
    """Resolve the caller's tenant role (membership row, synced from the token on each request).

    Real tokens: `tenant_role_mappings` matched against the token's `roles` and `groups`.
    Development mode (AUTH_ENABLED=false): the dev user's roles (AUTH_DEV_ROLES).
    Local accounts: the membership created by the accepted invitation (never provisioned here).
    """
    if tenant.user_id is None:  # pragma: no cover - get_tenant_context always provisions the user
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Unknown user.")
    asserted = None if settings.AUTH_ENABLED else _dev_tenant_role(user.roles)
    local = user.auth_method == "local"
    mfa_missing = False
    with tenant_tx(conn, tenant):
        row = sync_tenant_membership(
            conn, tenant.user_id, idp_values=[*user.roles, *user.groups], asserted=asserted, provision=not local
        )
        if local and row is not None and not has_second_factor(user.claims.get("amr")):
            mfa_missing = bool(get_security_policy(conn)["mfa_required"])
    if mfa_missing:
        _refuse_without_mfa(conn, tenant, tenant.user_id)
    if row is None:  # local account without (or removed from) membership: invitations only
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="No access to a tenant with this identity.")
    role = rbac.parse_tenant_role(row["tenant_role"]) or TenantRole.MEMBER
    can_create = bool(row["can_create_projects"])
    auth = AuthContext(
        tenant=tenant,
        user_id=tenant.user_id,
        tenant_role=role,
        can_create_projects=can_create,
        managed_by=str(row["managed_by"]),
        permissions=rbac.tenant_permissions(role, can_create_projects=can_create),
    )
    if row["status"] != "active":
        deny(
            conn,
            auth,
            "tenant.access",
            f"tenant:{tenant.slug}",
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your access to this tenant is disabled.",
            always=True,
        )
    return auth


def _refuse_without_mfa(conn: Connection, tenant: TenantContext, user_id: UUID) -> None:
    """403 `mfa_required`: the tenant's policy requires a second factor this session lacks.

    Local accounts only (OIDC providers enforce their own MFA). The SPA sends the user to the
    enrolment screen (or the second login step) on this error.
    """
    try:
        with tenant_tx(conn, tenant):
            record_event(
                conn, "tenant.access", f"tenant:{tenant.slug}", outcome="denied", details={"reason": "mfa_required"}
            )
    except Exception:  # noqa: BLE001 - auditing must not turn the denial into a 500
        logger.exception("Could not audit an MFA policy denial.")
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail={
            "error": "mfa_required",
            "message": "This organization requires two-factor authentication. Set it up in your account security settings.",
        },
    )


AuthDep = Annotated[AuthContext, Depends(get_auth_context)]


# --------------------------------------------------------------------------- requirements


def _mark(dependency: Callable[..., Any], requirement: RbacRequirement) -> Callable[..., Any]:
    setattr(dependency, RBAC_MARKER, requirement)
    return dependency


def _check_known(permissions: tuple[str, ...]) -> None:
    unknown = [p for p in permissions if p not in rbac.ALL_PERMISSIONS]
    if unknown:
        msg = f"Unknown permission(s): {', '.join(unknown)}"
        raise ValueError(msg)


def require_identity() -> Callable[..., CurrentUser]:
    """Authenticated caller only, no tenant (the identity part of `/me`)."""

    def _require_identity(user: CurrentUserDep) -> CurrentUser:
        return user

    return _mark(_require_identity, RbacRequirement("identity"))


def require_anonymous() -> Callable[..., None]:
    """No authentication: the pre-login endpoints under `/api/v1/auth` (login, refresh, reset,
    invitation acceptance). They carry their own protections (rate limits, CSRF, one-time
    tokens); the route registry test only allows this marker under `/api/v1/auth/`."""

    def _require_anonymous() -> None:
        return None

    return _mark(_require_anonymous, RbacRequirement("public"))


def require_local_identity() -> Callable[..., CurrentUser]:
    """A caller signed in with a local account whose session is still open (no tenant)."""

    def _require_local_identity(user: CurrentUserDep, conn: RequestConnection) -> CurrentUser:
        if user.auth_method != "local":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail="Only local accounts have a password here."
            )
        require_local_session(conn, user)
        return user

    return _mark(_require_local_identity, RbacRequirement("identity"))


def require_tenant_member() -> Callable[..., AuthContext]:
    """Any active member of the resolved tenant (routes that filter their output by role)."""

    def _require_tenant_member(auth: AuthDep) -> AuthContext:
        return auth

    return _mark(_require_tenant_member, RbacRequirement("tenant"))


def require_permission(*permissions: str) -> Callable[..., AuthContext]:
    """A tenant-level permission (any of `permissions`), e.g. `projects.create`, `audit.read`."""
    if not permissions:
        raise ValueError("require_permission needs at least one permission.")
    _check_known(permissions)

    def _require_permission(auth: AuthDep, conn: RequestConnection) -> AuthContext:
        if settings.AUTH_ENFORCEMENT != "off" and not any(rbac.has_grant(auth.permissions, p) for p in permissions):
            deny(
                conn,
                auth,
                permissions[0],
                f"tenant:{auth.tenant.slug}",
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Permission denied: {' or '.join(permissions)}.",
            )
        return auth

    return _mark(_require_permission, RbacRequirement("tenant", tuple(permissions)))


def load_project_access(conn: Connection, auth: AuthContext, project_id: int) -> ProjectAccess | None:
    """The caller's access to a project, or None when the project does not exist in the tenant.

    Existence is checked with `app_project_exists` (a boolean only): project-membership RLS
    hides the row from non-members, and the caller still audits a hidden project as a denial.
    """
    with tenant_tx(conn, auth.tenant, read_only=True):
        if not conn.execute("SELECT app_project_exists(%s) AS ok", (project_id,)).fetchone()["ok"]:
            return None
        role = get_project_role(conn, project_id, auth.user_id)
    return ProjectAccess(auth=auth, project_id=project_id, project_role=role, permissions=auth.project_permissions(role))


def require_project_permission(*permissions: str) -> Callable[..., ProjectAccess]:
    """A permission (any of `permissions`) on the `{project_id}` of the path.

    `:own` grants pass this check; the route then calls `ProjectAccess.require(..., owner_id=)`
    on the concrete resource.
    """
    if not permissions:
        raise ValueError("require_project_permission needs at least one permission.")
    _check_known(permissions)

    def _require_project_permission(project_id: int, auth: AuthDep, conn: RequestConnection) -> ProjectAccess:
        access = load_project_access(conn, auth, project_id)
        if access is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project not found.")
        if settings.AUTH_ENFORCEMENT == "off":
            return access
        resource = project_resource(project_id)
        if not rbac.can_see_project(auth.tenant_role, access.project_role):
            # Same answer as a missing project: existence is not revealed.
            deny(conn, auth, permissions[0], resource, status_code=status.HTTP_404_NOT_FOUND, detail="Project not found.")
        elif not any(rbac.has_grant(access.permissions, p) for p in permissions):
            deny(
                conn,
                auth,
                permissions[0],
                resource,
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Permission denied: {' or '.join(permissions)}.",
            )
        return access

    return _mark(_require_project_permission, RbacRequirement("project", tuple(permissions)))


def requirement_of(dependency: Callable[..., Any]) -> RbacRequirement | None:
    """The RBAC marker of a dependency callable, if any."""
    return getattr(dependency, RBAC_MARKER, None)
