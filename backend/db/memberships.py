"""Tenant and project memberships, IdP role mappings (ADR 0002).

Every function reads or writes tenant-owned tables (`tenant_memberships`,
`project_memberships`, `tenant_role_mappings`): call them inside `backend.db.tenancy.tenant_tx`,
row-level security then scopes them to the transaction's tenant.

`users` is shared across tenants. It is only ever read here joined to `tenant_memberships`, so a
tenant sees the profiles of its own members and nobody else's.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any
from uuid import UUID

from backend.core.rbac import (
    ProjectRole,
    TenantRole,
    parse_project_role,
    parse_tenant_role,
    strongest_tenant_role,
)
from backend.db.database import Connection
from backend.db.keyset import keyset_condition, limit_clause

# Member lists sort by name (email, else display name, case-insensitive), then user id: a total
# order usable as a keyset (`sort_key`, `user_id`).
_MEMBER_SORT_KEY = "lower(coalesce(u.email, u.display_name, ''))"

_MEMBER_COLUMNS = """
    m.user_id, u.email, u.display_name, m.tenant_role, m.can_create_projects, m.managed_by,
    m.status, m.created_at, m.updated_at, m.last_seen_at
"""


class MembershipError(Exception):
    """Base class for membership rule violations (the message is safe to return)."""


class LastTenantAdminError(MembershipError):
    """The change would leave the tenant without an active tenant admin."""


class NotATenantMemberError(MembershipError):
    """The user is not a member of the current tenant."""


class AlreadyAProjectMemberError(MembershipError):
    """The user already holds a role on the project."""


# --------------------------------------------------------------------------- tenant membership


def get_tenant_membership(conn: Connection, user_id: UUID) -> dict[str, Any] | None:
    """The current tenant's membership row of `user_id`, with the user's profile."""
    return conn.execute(
        f"SELECT {_MEMBER_COLUMNS} FROM tenant_memberships m JOIN users u ON u.id = m.user_id WHERE m.user_id = %s",
        (user_id,),
    ).fetchone()


def matching_role_mappings(conn: Connection, idp_values: Sequence[str]) -> list[dict[str, Any]]:
    """The current tenant's role mappings whose `idp_value` is among the token's groups/roles."""
    if not idp_values:
        return []
    return conn.execute(
        "SELECT idp_value, tenant_role, can_create_projects FROM tenant_role_mappings "
        "WHERE idp_value = ANY(%s) ORDER BY idp_value",
        (list(dict.fromkeys(idp_values)),),
    ).fetchall()


def derive_tenant_role(
    mappings: Sequence[dict[str, Any]],
) -> tuple[TenantRole, bool] | None:
    """Tenant role and create flag from matching mappings (strongest role wins), or None."""
    if not mappings:
        return None
    role = strongest_tenant_role(row["tenant_role"] for row in mappings) or TenantRole.MEMBER
    can_create = any(bool(row["can_create_projects"]) for row in mappings)
    return role, can_create


def sync_tenant_membership(
    conn: Connection,
    user_id: UUID,
    *,
    idp_values: Sequence[str] = (),
    asserted: tuple[TenantRole, bool] | None = None,
    provision: bool = True,
) -> dict[str, Any] | None:
    """Create or refresh the caller's membership in the current tenant and return it.

    Called on every authenticated request (the token already proved tenant membership):

    - `asserted` (development mode: AUTH_DEV_ROLES) or a matching `tenant_role_mappings` row for
      one of `idp_values` (token groups and roles): the IdP is authoritative, the role is
      (re)set from it and `managed_by` becomes `idp`.
    - No match, `managed_by = 'idp'`: the IdP no longer asserts the role; back to `member`.
    - No match, `managed_by = 'app'`: the role set by a tenant admin (API or CLI) is kept.

    First sight inserts a `member` row (JIT), unless `provision` is False (local accounts: they
    join a tenant only by accepting an invitation), which returns None instead. `status` is never
    changed here: a disabled member stays disabled. Writes happen only on change, or to refresh `last_seen_at` every 5 minutes.
    """
    desired = asserted if asserted is not None else derive_tenant_role(matching_role_mappings(conn, idp_values))
    row = get_tenant_membership(conn, user_id)
    if row is None and not provision:
        return None
    if row is None:
        role, can_create = desired or (TenantRole.MEMBER, False)
        conn.execute(
            """
            INSERT INTO tenant_memberships (user_id, tenant_role, can_create_projects, managed_by, last_seen_at)
            VALUES (%s, %s, %s, %s, now())
            ON CONFLICT (tenant_id, user_id) DO NOTHING
            """,
            (user_id, role.value, can_create, "idp" if desired else "app"),
        )
        return get_tenant_membership(conn, user_id)  # type: ignore[return-value]

    if desired is not None:
        role, can_create, managed_by = desired[0].value, desired[1], "idp"
    elif row["managed_by"] == "idp":
        role, can_create, managed_by = TenantRole.MEMBER.value, False, "idp"
    else:
        role, can_create, managed_by = row["tenant_role"], row["can_create_projects"], row["managed_by"]
    updated = conn.execute(
        """
        UPDATE tenant_memberships
        SET tenant_role = %s, can_create_projects = %s, managed_by = %s, last_seen_at = now(),
            updated_at = CASE WHEN tenant_role <> %s OR can_create_projects <> %s OR managed_by <> %s
                              THEN now() ELSE updated_at END
        WHERE user_id = %s
          AND (tenant_role <> %s OR can_create_projects <> %s OR managed_by <> %s
               OR last_seen_at IS NULL OR last_seen_at < now() - interval '5 minutes')
        """,
        (role, can_create, managed_by, role, can_create, managed_by, user_id, role, can_create, managed_by),
    ).rowcount
    return get_tenant_membership(conn, user_id) if updated else row  # type: ignore[return-value]


def upsert_tenant_membership(
    conn: Connection,
    user_id: UUID,
    tenant_role: TenantRole,
    *,
    can_create_projects: bool = False,
) -> dict[str, Any]:
    """Grant `tenant_role` to a user (administrator action: `managed_by = 'app'`, active)."""
    conn.execute(
        """
        INSERT INTO tenant_memberships (user_id, tenant_role, can_create_projects, managed_by, status)
        VALUES (%s, %s, %s, 'app', 'active')
        ON CONFLICT (tenant_id, user_id) DO UPDATE
        SET tenant_role = EXCLUDED.tenant_role, can_create_projects = EXCLUDED.can_create_projects,
            managed_by = 'app', status = 'active', updated_at = now()
        """,
        (user_id, tenant_role.value, can_create_projects),
    )
    return get_tenant_membership(conn, user_id)  # type: ignore[return-value]


def list_tenant_members(
    conn: Connection, *, limit: int | None = None, after: Sequence[Any] | None = None
) -> list[dict[str, Any]]:
    """Members of the current tenant with their profile and project roles, by name.

    `limit` / `after`: keyset page, rows after the `(sort_key, user_id)` key `after`.
    """
    keyset, keyset_params = keyset_condition((_MEMBER_SORT_KEY, "m.user_id"), after, descending=False)
    limit_sql, limit_params = limit_clause(limit)
    return conn.execute(
        f"""
        SELECT {_MEMBER_COLUMNS}, {_MEMBER_SORT_KEY} AS sort_key,
               COALESCE(jsonb_agg(jsonb_build_object('project_id', pm.project_id, 'project_role', pm.project_role)
                                  ORDER BY pm.project_id) FILTER (WHERE pm.project_id IS NOT NULL),
                        '[]'::jsonb) AS project_roles
        FROM tenant_memberships m
        JOIN users u ON u.id = m.user_id
        LEFT JOIN project_memberships pm ON pm.tenant_id = m.tenant_id AND pm.user_id = m.user_id
        WHERE {keyset}
        GROUP BY m.tenant_id, m.user_id, u.id
        ORDER BY {_MEMBER_SORT_KEY}, m.user_id
        {limit_sql}
        """,
        [*keyset_params, *limit_params],
    ).fetchall()


def _lock_active_admins(conn: Connection) -> set[UUID]:
    """Lock the active tenant admins' rows (serializes concurrent demotions) and return their ids."""
    rows = conn.execute(
        "SELECT user_id FROM tenant_memberships WHERE tenant_role = 'tenant_admin' AND status = 'active' FOR UPDATE"
    ).fetchall()
    return {row["user_id"] for row in rows}


def _guard_last_admin(conn: Connection, user_id: UUID, *, stays_admin: bool) -> None:
    admins = _lock_active_admins(conn)
    if user_id in admins and not stays_admin and not admins - {user_id}:
        raise LastTenantAdminError("The tenant must keep at least one active tenant admin.")


def update_tenant_membership(
    conn: Connection,
    user_id: UUID,
    *,
    tenant_role: TenantRole | None = None,
    can_create_projects: bool | None = None,
    status: str | None = None,
) -> dict[str, Any]:
    """Change a member's tenant role, create flag or status (administrator action).

    Sets `managed_by = 'app'` when the role or flag changes. Refuses to demote or disable the
    last active tenant admin.
    """
    row = get_tenant_membership(conn, user_id)
    if row is None:
        raise NotATenantMemberError("User is not a member of this tenant.")
    if status is not None and status not in {"active", "disabled"}:
        raise ValueError("status must be 'active' or 'disabled'.")
    new_role = tenant_role.value if tenant_role is not None else row["tenant_role"]
    new_status = status or row["status"]
    _guard_last_admin(conn, user_id, stays_admin=new_role == "tenant_admin" and new_status == "active")
    role_changed = tenant_role is not None or can_create_projects is not None
    conn.execute(
        """
        UPDATE tenant_memberships
        SET tenant_role = %s, can_create_projects = %s, status = %s,
            managed_by = CASE WHEN %s THEN 'app' ELSE managed_by END, updated_at = now()
        WHERE user_id = %s
        """,
        (
            new_role,
            row["can_create_projects"] if can_create_projects is None else can_create_projects,
            new_status,
            role_changed,
            user_id,
        ),
    )
    return get_tenant_membership(conn, user_id)  # type: ignore[return-value]


def remove_tenant_member(conn: Connection, user_id: UUID) -> None:
    """Remove a user from the tenant (project memberships cascade). Keeps the last admin.

    The user regains a plain `member` row on their next request while their token still asserts
    the tenant: to keep someone out, disable them (`status = 'disabled'`) or remove them in the IdP.
    """
    if get_tenant_membership(conn, user_id) is None:
        raise NotATenantMemberError("User is not a member of this tenant.")
    _guard_last_admin(conn, user_id, stays_admin=False)
    conn.execute("DELETE FROM tenant_memberships WHERE user_id = %s", (user_id,))


# --------------------------------------------------------------------------- project membership


def get_project_role(conn: Connection, project_id: int, user_id: UUID) -> ProjectRole | None:
    """The user's role on a project of the current tenant, or None."""
    row = conn.execute(
        "SELECT project_role FROM project_memberships WHERE project_id = %s AND user_id = %s",
        (project_id, user_id),
    ).fetchone()
    return parse_project_role(row["project_role"]) if row else None


def project_roles_for_user(conn: Connection, user_id: UUID) -> dict[int, ProjectRole]:
    """All project roles of a user in the current tenant, by project id."""
    rows = conn.execute(
        "SELECT project_id, project_role FROM project_memberships WHERE user_id = %s", (user_id,)
    ).fetchall()
    return {int(row["project_id"]): ProjectRole(row["project_role"]) for row in rows}


def list_project_members(
    conn: Connection, project_id: int, *, limit: int | None = None, after: Sequence[Any] | None = None
) -> list[dict[str, Any]]:
    """Members of one project with their profile and tenant role, by name.

    `limit` / `after`: keyset page, rows after the `(sort_key, user_id)` key `after`.
    """
    keyset, keyset_params = keyset_condition((_MEMBER_SORT_KEY, "pm.user_id"), after, descending=False)
    limit_sql, limit_params = limit_clause(limit)
    return conn.execute(
        f"""
        SELECT pm.user_id, u.email, u.display_name, pm.project_role, pm.granted_by, pm.granted_at,
               m.tenant_role, m.status, {_MEMBER_SORT_KEY} AS sort_key
        FROM project_memberships pm
        JOIN tenant_memberships m ON m.tenant_id = pm.tenant_id AND m.user_id = pm.user_id
        JOIN users u ON u.id = pm.user_id
        WHERE pm.project_id = %s AND {keyset}
        ORDER BY {_MEMBER_SORT_KEY}, pm.user_id
        {limit_sql}
        """,
        [project_id, *keyset_params, *limit_params],
    ).fetchall()


def get_project_member(conn: Connection, project_id: int, user_id: UUID) -> dict[str, Any] | None:
    """One project member (see `list_project_members`), or None."""
    for row in list_project_members(conn, project_id):
        if row["user_id"] == user_id:
            return row
    return None


def add_project_member(conn: Connection, project_id: int, user_id: UUID, project_role: ProjectRole) -> None:
    """Give a tenant member a role on a project (`granted_by` is the transaction's user)."""
    if get_tenant_membership(conn, user_id) is None:
        raise NotATenantMemberError("User is not a member of this tenant.")
    inserted = conn.execute(
        """
        INSERT INTO project_memberships (project_id, user_id, project_role) VALUES (%s, %s, %s)
        ON CONFLICT (tenant_id, project_id, user_id) DO NOTHING
        """,
        (project_id, user_id, project_role.value),
    ).rowcount
    if not inserted:
        raise AlreadyAProjectMemberError("User already has a role on this project.")


def set_project_role(conn: Connection, project_id: int, user_id: UUID, project_role: ProjectRole) -> bool:
    """Change a project member's role; False when the user is not a member of the project."""
    return bool(
        conn.execute(
            """
            UPDATE project_memberships
            SET project_role = %s, granted_by = app_current_user(), granted_at = now()
            WHERE project_id = %s AND user_id = %s
            """,
            (project_role.value, project_id, user_id),
        ).rowcount
    )


def remove_project_member(conn: Connection, project_id: int, user_id: UUID) -> bool:
    """Remove a user's role on a project; False when there was none."""
    return bool(
        conn.execute(
            "DELETE FROM project_memberships WHERE project_id = %s AND user_id = %s", (project_id, user_id)
        ).rowcount
    )


# --------------------------------------------------------------------------- IdP role mappings


def list_role_mappings(
    conn: Connection, *, limit: int | None = None, after: Sequence[Any] | None = None
) -> list[dict[str, Any]]:
    """The current tenant's IdP group/role -> tenant role mappings, by IdP value (unique).

    `limit` / `after`: keyset page, rows after the `(idp_value,)` key `after`.
    """
    keyset, keyset_params = keyset_condition(("idp_value",), after, descending=False)
    limit_sql, limit_params = limit_clause(limit)
    return conn.execute(
        "SELECT idp_value, tenant_role, can_create_projects, created_by, created_at "
        f"FROM tenant_role_mappings WHERE {keyset} ORDER BY idp_value {limit_sql}",
        [*keyset_params, *limit_params],
    ).fetchall()


def upsert_role_mapping(
    conn: Connection, idp_value: str, tenant_role: TenantRole | str, *, can_create_projects: bool = False
) -> dict[str, Any]:
    """Map an IdP group/role value to a tenant role (applied at each member's next request)."""
    value = (idp_value or "").strip()
    role = parse_tenant_role(tenant_role)
    if not value:
        raise ValueError("idp_value must not be empty.")
    if role is None:
        raise ValueError(f"Unknown tenant role '{tenant_role}'.")
    return conn.execute(
        """
        INSERT INTO tenant_role_mappings (idp_value, tenant_role, can_create_projects) VALUES (%s, %s, %s)
        ON CONFLICT (tenant_id, idp_value) DO UPDATE
        SET tenant_role = EXCLUDED.tenant_role, can_create_projects = EXCLUDED.can_create_projects
        RETURNING idp_value, tenant_role, can_create_projects, created_by, created_at
        """,
        (value, role.value, can_create_projects),
    ).fetchone()


def delete_role_mapping(conn: Connection, idp_value: str) -> bool:
    """Delete one mapping; False when it did not exist."""
    return bool(conn.execute("DELETE FROM tenant_role_mappings WHERE idp_value = %s", (idp_value,)).rowcount)
