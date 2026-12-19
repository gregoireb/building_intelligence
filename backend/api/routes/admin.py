"""Tenant administration API (ADR 0002, plan step 12): members, tenant roles, IdP role mappings,
tenant settings (display name).

Users are shared across tenants; these endpoints only ever list users through the current
tenant's memberships (row-level security), so an admin sees their own tenant's members only.
OIDC members appear on their first sign-in (the token asserts the tenant); use
`python -m backend.tenants add-member` to grant a role before a first sign-in. Local accounts
(LOCAL_AUTH_ENABLED) join through invitations (`/admin/invitations`): the invitee receives a
one-time link through the notifier, never through this API.
"""

from __future__ import annotations

from typing import Annotated, Any
from uuid import UUID, uuid4

from datetime import datetime, timezone

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import StreamingResponse

from backend.api.authorization import AuthContext, require_permission
from backend.api.dependencies import RequestConnection
from backend.api.pagination import PageRequest, page_params
from backend.api.schemas.auth import Invitation, InvitationCreate, SecurityPolicy, SecurityPolicyUpdate
from backend.api.schemas.access import (
    AuditEvent,
    AuditRetention,
    AuditRetentionUpdate,
    ProjectRoleEntry,
    RoleMapping,
    RoleMappingResponse,
    TenantMember,
    TenantMemberUpdate,
    TenantSettings,
    TenantSettingsUpdate,
)
from backend.core import audit_retention, local_auth
from backend.core.config import settings
from backend.core.notifier import get_notifier
from backend.core.rbac import TenantRole
from backend.db import local_accounts
from backend.db.audit import list_events, record_event, set_retention_setting
from backend.db.database import iso_timestamp, json_value
from backend.db.memberships import (
    LastTenantAdminError,
    NotATenantMemberError,
    delete_role_mapping,
    get_tenant_membership,
    list_role_mappings,
    list_tenant_members,
    remove_tenant_member,
    update_tenant_membership,
    upsert_role_mapping,
)
from backend.db.tenancy import get_current_tenant, rename_current_tenant, tenant_tx

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])
ManageUsers = Annotated[AuthContext, Depends(require_permission("tenant.manage_users"))]
ManageRoles = Annotated[AuthContext, Depends(require_permission("tenant.manage_roles"))]
AuditRead = Annotated[AuthContext, Depends(require_permission("audit.read"))]
ManageSettings = Annotated[AuthContext, Depends(require_permission("tenant.manage_settings"))]


def _to_member(row: dict[str, Any]) -> TenantMember:
    return TenantMember(
        user_id=str(row["user_id"]),
        email=row.get("email"),
        display_name=row.get("display_name"),
        tenant_role=row["tenant_role"],
        can_create_projects=bool(row["can_create_projects"]),
        managed_by=row["managed_by"],
        status=row["status"],
        last_seen_at=iso_timestamp(row.get("last_seen_at")),
        project_roles=[ProjectRoleEntry.model_validate(item) for item in json_value(row.get("project_roles"), [])],
    )


def _to_mapping(row: dict[str, Any]) -> RoleMappingResponse:
    return RoleMappingResponse(
        idp_value=row["idp_value"],
        tenant_role=row["tenant_role"],
        can_create_projects=bool(row["can_create_projects"]),
        created_by=str(row["created_by"]) if row.get("created_by") else None,
        created_at=iso_timestamp(row.get("created_at")),
    )


def _parse_user_id(value: str) -> UUID:
    try:
        return UUID(value)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="User not found.") from exc


def _members(conn: RequestConnection, auth: AuthContext) -> list[TenantMember]:
    with tenant_tx(conn, auth.tenant, read_only=True):
        return [_to_member(row) for row in list_tenant_members(conn)]


def _member(conn: RequestConnection, auth: AuthContext, user_id: UUID) -> TenantMember:
    for member in _members(conn, auth):
        if member.user_id == str(user_id):
            return member
    raise HTTPException(status_code=404, detail="User not found.")


# --------------------------------------------------------------------------- tenant settings


@router.get("/tenant", response_model=TenantSettings)
def get_tenant_settings(conn: RequestConnection, auth: ManageSettings) -> TenantSettings:
    """The active tenant (id, slug, display name)."""
    with tenant_tx(conn, auth.tenant, read_only=True):
        row = get_current_tenant(conn)
    if row is None or row["id"] != auth.tenant_id:  # pragma: no cover - resolved for this request
        raise HTTPException(status_code=404, detail="Tenant not found.")
    return TenantSettings(id=str(row["id"]), slug=str(row["slug"]), name=str(row["name"]))


@router.patch("/tenant", response_model=TenantSettings)
def patch_tenant_settings(
    payload: TenantSettingsUpdate, conn: RequestConnection, auth: ManageSettings
) -> TenantSettings:
    """Rename the active tenant (display name only; the slug is immutable). Audited."""
    try:
        with tenant_tx(conn, auth.tenant):
            before = conn.execute("SELECT name FROM tenants WHERE id = %s", (auth.tenant_id,)).fetchone()
            row = rename_current_tenant(conn, payload.name)
            if row is None:  # pragma: no cover - tenant_tx always sets the tenant
                raise HTTPException(status_code=404, detail="Tenant not found.")
            record_event(
                conn,
                "tenant.manage_settings",
                f"tenant:{auth.tenant.slug}",
                details={"change": "rename", "before": before["name"] if before else None, "after": row["name"]},
            )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return TenantSettings(id=str(row["id"]), slug=str(row["slug"]), name=str(row["name"]))


# --------------------------------------------------------------------------- users


UsersPage = Annotated[PageRequest, Depends(page_params("tenant_users", ("str", "uuid")))]


@router.get("/users", response_model=list[TenantMember])
def get_tenant_users(
    request: Request, response: Response, conn: RequestConnection, auth: ManageUsers, page: UsersPage
) -> list[TenantMember]:
    """List the tenant's members by name with their tenant role and project roles (keyset-paginated)."""
    with tenant_tx(conn, auth.tenant, read_only=True):
        rows = list_tenant_members(conn, limit=page.fetch_limit, after=page.after)
    rows = page.finish(rows, lambda row: (row["sort_key"], row["user_id"]), request, response)
    return [_to_member(row) for row in rows]


@router.get("/users/{user_id}", response_model=TenantMember)
def get_tenant_user(user_id: str, conn: RequestConnection, auth: ManageUsers) -> TenantMember:
    """One member of the tenant."""
    return _member(conn, auth, _parse_user_id(user_id))


@router.patch("/users/{user_id}", response_model=TenantMember)
def patch_tenant_user(
    user_id: str, payload: TenantMemberUpdate, conn: RequestConnection, auth: ManageRoles
) -> TenantMember:
    """Change a member's tenant role, project-creation flag or status (active/disabled).

    409 when the change would leave the tenant without an active tenant admin. A role set here
    is overridden at the member's next request if an IdP role mapping matches their token.
    """
    member_id = _parse_user_id(user_id)
    try:
        with tenant_tx(conn, auth.tenant):
            before = get_tenant_membership(conn, member_id)
            update_tenant_membership(
                conn,
                member_id,
                tenant_role=TenantRole(payload.tenant_role) if payload.tenant_role else None,
                can_create_projects=payload.can_create_projects,
                status=payload.status,
            )
            record_event(
                conn,
                "tenant.manage_roles",
                f"user:{member_id}",
                details={
                    "changes": payload.model_dump(exclude_none=True),
                    "before": {k: before[k] for k in ("tenant_role", "can_create_projects", "status")} if before else None,
                },
            )
    except NotATenantMemberError as exc:
        raise HTTPException(status_code=404, detail="User not found.") from exc
    except LastTenantAdminError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return _member(conn, auth, member_id)


@router.delete("/users/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_tenant_user(user_id: str, conn: RequestConnection, auth: ManageUsers) -> None:
    """Remove a member and their project roles (409 for the last tenant admin).

    While their token still asserts the tenant they come back as a plain member at the next
    sign-in: disable them (PATCH status=disabled) to keep them out.
    """
    member_id = _parse_user_id(user_id)
    try:
        with tenant_tx(conn, auth.tenant):
            remove_tenant_member(conn, member_id)
            record_event(conn, "tenant.manage_users", f"user:{member_id}", details={"change": "remove"})
    except NotATenantMemberError as exc:
        raise HTTPException(status_code=404, detail="User not found.") from exc
    except LastTenantAdminError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


# --------------------------------------------------------------------------- IdP role mappings


MappingsPage = Annotated[PageRequest, Depends(page_params("role_mappings", ("str",)))]


@router.get("/role-mappings", response_model=list[RoleMappingResponse])
def get_role_mappings(
    request: Request, response: Response, conn: RequestConnection, auth: ManageRoles, page: MappingsPage
) -> list[RoleMappingResponse]:
    """IdP group/role claim values mapped to tenant roles, by IdP value (keyset-paginated)."""
    with tenant_tx(conn, auth.tenant, read_only=True):
        rows = list_role_mappings(conn, limit=page.fetch_limit, after=page.after)
    rows = page.finish(rows, lambda row: (row["idp_value"],), request, response)
    return [_to_mapping(row) for row in rows]


@router.post("/role-mappings", response_model=RoleMappingResponse)
def post_role_mapping(payload: RoleMapping, conn: RequestConnection, auth: ManageRoles) -> RoleMappingResponse:
    """Create or replace the mapping of one IdP value (applies at each member's next request)."""
    try:
        with tenant_tx(conn, auth.tenant):
            row = upsert_role_mapping(
                conn, payload.idp_value, payload.tenant_role, can_create_projects=payload.can_create_projects
            )
            record_event(
                conn, "tenant.manage_roles", f"role_mapping:{payload.idp_value}", details=payload.model_dump()
            )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return _to_mapping(row)


@router.delete("/role-mappings", status_code=status.HTTP_204_NO_CONTENT)
def delete_role_mapping_route(
    conn: RequestConnection,
    auth: ManageRoles,
    idp_value: Annotated[str, Query(min_length=1, description="The mapped IdP value (may contain '/').")],
) -> None:
    """Delete one mapping. Members whose role came from it fall back to `member` at their next request."""
    with tenant_tx(conn, auth.tenant):
        if not delete_role_mapping(conn, idp_value):
            raise HTTPException(status_code=404, detail="Role mapping not found.")
        record_event(conn, "tenant.manage_roles", f"role_mapping:{idp_value}", details={"change": "delete"})


# --------------------------------------------------------------------------- audit log


AuditPage = Annotated[PageRequest, Depends(page_params("audit_events", ("int",)))]


@router.get("/audit-events", response_model=list[AuditEvent])
def get_audit_events(
    request: Request,
    response: Response,
    conn: RequestConnection,
    auth: AuditRead,
    page: AuditPage,
    before_id: Annotated[
        int | None,
        Query(ge=1, description="Deprecated, use `cursor`: the smallest id already seen.", deprecated=True),
    ] = None,
    action: Annotated[str | None, Query(max_length=100)] = None,
    user_id: Annotated[str | None, Query()] = None,
    outcome: Annotated[str | None, Query(pattern="^(allowed|denied)$")] = None,
) -> list[AuditEvent]:
    """The tenant's audit log, newest first (tenant admins and auditors).

    Keyset-paginated (`limit`, `cursor`; next page in the X-Next-Cursor header). `cursor` takes
    precedence over the older `before_id`.
    """
    user_filter = _parse_user_id(user_id) if user_id else None
    before = page.after[0] if page.after else before_id
    with tenant_tx(conn, auth.tenant, read_only=True):
        rows = list_events(
            conn, limit=page.fetch_limit, before_id=before, action=action, user_id=user_filter, outcome=outcome
        )
    rows = page.finish(rows, lambda row: (row["id"],), request, response)
    return [
        AuditEvent(
            id=int(row["id"]),
            user_id=str(row["user_id"]) if row["user_id"] else None,
            email=row.get("email"),
            action=row["action"],
            resource=row["resource"],
            outcome=row["outcome"],
            at=iso_timestamp(row["at"]),
            request_id=row.get("request_id"),
            details=json_value(row.get("details"), {}),
        )
        for row in rows
    ]


def _utc(value: datetime | None) -> datetime | None:
    """Naive datetimes are read as UTC."""
    return value.replace(tzinfo=timezone.utc) if value is not None and value.tzinfo is None else value


EXPORT_MEDIA_TYPES = {"csv": "text/csv; charset=utf-8", "jsonl": "application/x-ndjson"}


@router.get(
    "/audit-events/export",
    response_class=StreamingResponse,
    responses={200: {"content": {"text/csv": {}, "application/x-ndjson": {}}}},
)
def export_audit_events(
    conn: RequestConnection,
    auth: AuditRead,
    format: Annotated[str, Query(pattern="^(csv|jsonl)$", description="csv or jsonl (JSON Lines).")] = "csv",  # noqa: A002
    since: Annotated[datetime | None, Query(description="Inclusive lower bound on `at` (ISO-8601).")] = None,
    until: Annotated[datetime | None, Query(description="Exclusive upper bound on `at` (ISO-8601).")] = None,
    action: Annotated[list[str] | None, Query(description="Event types to keep, e.g. files.delete (repeatable).")] = None,
    outcome: Annotated[str | None, Query(pattern="^(allowed|denied)$")] = None,
) -> StreamingResponse:
    """Stream the tenant's audit log, oldest first, as CSV or JSON Lines (tenant admins, auditors).

    The export covers the events that existed when it started. It is audited twice: an
    `audit.export` event when it starts (filters, `X-Export-Id`) and one when it ends with the
    row count and the SHA-256 of the exported bytes, to verify a file against the log later.
    CSV cells starting with a formula character are prefixed with `'`.
    """
    since, until = (_utc(value) for value in (since, until))
    if since and until and since >= until:
        raise HTTPException(status_code=422, detail="since must be before until.")
    actions = tuple(dict.fromkeys(a for a in (action or []) if a))
    if len(actions) > 50 or any(len(a) > 100 for a in actions):
        raise HTTPException(status_code=422, detail="At most 50 action filters of up to 100 characters.")
    filters = audit_retention.ExportFilters(since=since, until=until, actions=actions, outcome=outcome)
    export_id = str(uuid4())
    max_id = audit_retention.start_export(conn, auth.tenant, format, filters, export_id)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    filename = f"audit-{auth.tenant.slug}-{stamp}.{format}"
    return StreamingResponse(
        audit_retention.export_stream(auth.tenant, format, filters, export_id, max_id),
        media_type=EXPORT_MEDIA_TYPES[format],
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Export-Id": export_id,
            "Cache-Control": "no-store",
        },
    )


def _to_retention(policy: audit_retention.RetentionPolicy) -> AuditRetention:
    return AuditRetention(
        retention_days=policy.retention_days,
        is_default=policy.is_default,
        default_days=settings.AUDIT_RETENTION_DEFAULT_DAYS,
        min_days=settings.AUDIT_RETENTION_MIN_DAYS,
        max_days=settings.AUDIT_RETENTION_MAX_DAYS,
        updated_by=str(policy.updated_by) if policy.updated_by else None,
        updated_at=iso_timestamp(policy.updated_at) or None,
    )


@router.get("/audit-retention", response_model=AuditRetention)
def get_audit_retention(conn: RequestConnection, auth: AuditRead) -> AuditRetention:
    """The tenant's audit log retention and the bounds an admin may choose from."""
    with tenant_tx(conn, auth.tenant, read_only=True):
        return _to_retention(audit_retention.current_policy(conn))


@router.put("/audit-retention", response_model=AuditRetention)
def put_audit_retention(
    payload: AuditRetentionUpdate, conn: RequestConnection, auth: ManageSettings
) -> AuditRetention:
    """Set the tenant's audit retention in days (null: deployment default). Audited.

    Takes effect at the next purge run (AUDIT_PURGE_INTERVAL_SECONDS or the CLI).
    """
    try:
        days = None if payload.retention_days is None else audit_retention.validate_retention_days(payload.retention_days)
    except audit_retention.RetentionOutOfBoundsError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    with tenant_tx(conn, auth.tenant):
        before = audit_retention.current_policy(conn)
        set_retention_setting(conn, days)
        after = audit_retention.current_policy(conn)
        record_event(
            conn,
            "tenant.manage_settings",
            f"tenant:{auth.tenant.slug}",
            details={
                "change": "audit_retention",
                "before": before.retention_days,
                "after": after.retention_days,
                "is_default": after.is_default,
            },
        )
    return _to_retention(after)


# --------------------------------------------------------------------------- invitations (local accounts)


def _local_auth_on() -> None:
    if not settings.local_auth_enabled:
        raise HTTPException(status_code=404, detail="Local accounts are disabled.")


def _to_invitation(row: dict[str, Any]) -> Invitation:
    if row.get("accepted_at"):
        state = "accepted"
    elif row.get("revoked_at"):
        state = "revoked"
    elif row["expires_at"] <= datetime.now(timezone.utc):
        state = "expired"
    else:
        state = "pending"
    return Invitation(
        id=str(row["id"]),
        email=row["email"],
        tenant_role=row["tenant_role"],
        can_create_projects=bool(row["can_create_projects"]),
        status=state,
        invited_by=str(row["invited_by"]) if row.get("invited_by") else None,
        created_at=iso_timestamp(row.get("created_at")),
        expires_at=iso_timestamp(row.get("expires_at")),
        accepted_at=iso_timestamp(row.get("accepted_at")),
        accepted_by=str(row["accepted_by"]) if row.get("accepted_by") else None,
    )


InvitationsPage = Annotated[PageRequest, Depends(page_params("invitations", ("datetime", "uuid")))]


@router.get("/invitations", response_model=list[Invitation])
def get_invitations(
    request: Request, response: Response, conn: RequestConnection, auth: ManageUsers, page: InvitationsPage
) -> list[Invitation]:
    """The tenant's invitations of local accounts, newest first (tokens are never returned).

    Keyset-paginated (`limit`, `cursor`; next page in the X-Next-Cursor header).
    """
    _local_auth_on()
    with tenant_tx(conn, auth.tenant, read_only=True):
        rows = local_accounts.list_invitations(conn, limit=page.fetch_limit, after=page.after)
    rows = page.finish(rows, lambda row: (row["created_at"], row["id"]), request, response)
    return [_to_invitation(row) for row in rows]


@router.post("/invitations", response_model=Invitation, status_code=status.HTTP_201_CREATED)
def post_invitation(
    payload: InvitationCreate, background: BackgroundTasks, conn: RequestConnection, auth: ManageUsers
) -> Invitation:
    """Invite an email into the tenant with a tenant role (an open invitation for it is replaced).

    The one-time link (LOCAL_AUTH_INVITATION_TTL_SECONDS) goes to the invitee through the
    notifier. Accepting it creates the local account, or adds an existing one to the tenant.
    """
    _local_auth_on()
    row, notification = local_auth.invite(
        conn,
        auth.tenant,
        email=payload.email,
        tenant_role=TenantRole(payload.tenant_role),
        can_create_projects=payload.can_create_projects,
        tenant_name=local_auth.tenant_display_name(conn, auth.tenant.slug),
    )
    background.add_task(get_notifier().send, notification)
    return _to_invitation(row)


@router.delete("/invitations/{invitation_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_invitation(invitation_id: str, conn: RequestConnection, auth: ManageUsers) -> None:
    """Revoke a pending invitation (404 when unknown, accepted or already revoked)."""
    _local_auth_on()
    try:
        parsed = UUID(invitation_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="Invitation not found.") from exc
    with tenant_tx(conn, auth.tenant):
        row = local_accounts.revoke_invitation(conn, parsed)
        if row is None:
            raise HTTPException(status_code=404, detail="Invitation not found.")
        record_event(
            conn, "tenant.manage_users", f"invitation:{parsed}", details={"change": "revoke_invitation", "email": row["email"]}
        )


# --------------------------------------------------------------------------- MFA (local accounts)


@router.delete("/users/{user_id}/mfa", status_code=status.HTTP_204_NO_CONTENT)
def reset_user_mfa(user_id: str, conn: RequestConnection, auth: ManageUsers) -> None:
    """Reset a member's second factor (lost device): removes it and ends every session.

    The user then signs in with the password alone and enrols again. Refused (`409`) for the
    caller's own account (use the account settings) and for a user who is also an active member
    of another tenant (a tenant admin must not weaken another tenant's protection: use
    `python -m backend.tenants reset-local-mfa`). `404` for non-members and non-local accounts.
    """
    _local_auth_on()
    parsed = _parse_user_id(user_id)
    with tenant_tx(conn, auth.tenant, read_only=True):
        membership = get_tenant_membership(conn, parsed)
    if membership is None or local_accounts.credential_by_user(conn, parsed) is None:
        raise HTTPException(status_code=404, detail="User not found.")
    if parsed == auth.user_id:
        raise HTTPException(status_code=409, detail="Manage your own two-factor authentication in your account settings.")
    other_tenants = [row for row in local_accounts.member_tenant_policies(conn, parsed) if row["tenant_id"] != auth.tenant_id]
    if other_tenants:
        raise HTTPException(
            status_code=409,
            detail="This user is a member of other organizations: an operator must reset their MFA.",
        )
    found = local_auth.reset_mfa(conn, parsed)
    with tenant_tx(conn, auth.tenant):
        record_event(
            conn, "tenant.manage_users", f"user:{parsed}", details={"change": "reset_mfa", "had_factor": found}
        )


def _to_policy(row: dict[str, Any]) -> SecurityPolicy:
    return SecurityPolicy(
        mfa_required=bool(row["mfa_required"]),
        updated_by=str(row["updated_by"]) if row.get("updated_by") else None,
        updated_at=iso_timestamp(row.get("updated_at")) or None,
    )


@router.get("/security-policy", response_model=SecurityPolicy)
def get_security_policy(conn: RequestConnection, auth: ManageUsers) -> SecurityPolicy:
    """The tenant's security policy for local accounts."""
    _local_auth_on()
    with tenant_tx(conn, auth.tenant, read_only=True):
        return _to_policy(local_accounts.get_security_policy(conn))


@router.put("/security-policy", response_model=SecurityPolicy)
def put_security_policy(payload: SecurityPolicyUpdate, conn: RequestConnection, auth: ManageUsers) -> SecurityPolicy:
    """Require (or stop requiring) MFA for the tenant's local accounts. Sessions without a second
    factor then get `403 mfa_required` on this tenant's routes until the user enrols; OIDC users
    are not affected (their identity provider enforces MFA)."""
    _local_auth_on()
    with tenant_tx(conn, auth.tenant):
        before = local_accounts.get_security_policy(conn)
        row = local_accounts.set_security_policy(conn, mfa_required=payload.mfa_required)
        record_event(
            conn,
            "tenant.security_policy",
            f"tenant:{auth.tenant.slug}",
            details={"mfa_required": {"from": bool(before["mfa_required"]), "to": payload.mfa_required}},
        )
    return _to_policy(row)
