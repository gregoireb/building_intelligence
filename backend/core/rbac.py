"""Role-based access control: roles and the permission matrix as code (ADR 0002).

Pure Python, no I/O. This module is the single source of truth for who may do what; the API
dependencies (`backend.api.authorization`), the agent tool filter (`backend.rag.chain`), the
`/api/v1/me/access` endpoint and the tests all read it.

Two scopes. A user has at most one tenant role (`tenant_memberships`) and at most one role per
project (`project_memberships`):

| Role              | Scope   | Summary                                                              |
|-------------------|---------|----------------------------------------------------------------------|
| `tenant_admin`    | tenant  | manages users, roles and modules; full access to every project      |
| `auditor`         | tenant  | read-only on every project, chat history and the audit log; exports |
| `member`          | tenant  | grants nothing by itself; `can_create_projects` allows creating      |
| `project_manager` | project | owns a project: edits it, manages members and files                 |
| `inspector`       | project | uploads files, asks the assistant, deletes own files                |
| `reviewer`        | project | reads everything, comments, approves/rejects (never own work)       |
| `viewer`          | project | reads project data and asks the assistant                           |

Permissions are `<module>.<action>` strings. A grant ending in `:own` (`files.delete:own`)
allows the action only on resources the user created; `can()` resolves it.

Project visibility: a user sees a project when they hold a project role on it, or a tenant-wide
role (`tenant_admin`, `auditor`). Otherwise endpoints answer 404, not 403.

Separation of duties: `verification.approve` / `verification.reject` come only from the
`reviewer` project role (not from `tenant_admin`), and never on the user's own work
(`sign_off_denial`).
"""

from __future__ import annotations

from collections.abc import Iterable
from enum import StrEnum
from uuid import UUID


class TenantRole(StrEnum):
    TENANT_ADMIN = "tenant_admin"
    AUDITOR = "auditor"
    MEMBER = "member"


class ProjectRole(StrEnum):
    PROJECT_MANAGER = "project_manager"
    INSPECTOR = "inspector"
    REVIEWER = "reviewer"
    VIEWER = "viewer"


OWN_SUFFIX = ":own"

# --------------------------------------------------------------------------- permissions
# Tenant-level permissions (not tied to a project).
PROJECTS_CREATE = "projects.create"
CORPORA_MANAGE = "corpora.manage"
CARBON_MANAGE_FACTORS = "carbon.manage_factors"  # emission-factor library of the tenant
TENANT_MANAGE_USERS = "tenant.manage_users"
TENANT_MANAGE_ROLES = "tenant.manage_roles"
TENANT_MANAGE_MODULES = "tenant.manage_modules"
TENANT_MANAGE_SETTINGS = "tenant.manage_settings"  # tenant display name
AUDIT_READ = "audit.read"

TENANT_PERMISSIONS: frozenset[str] = frozenset(
    {
        PROJECTS_CREATE,
        CORPORA_MANAGE,
        CARBON_MANAGE_FACTORS,
        TENANT_MANAGE_USERS,
        TENANT_MANAGE_ROLES,
        TENANT_MANAGE_MODULES,
        TENANT_MANAGE_SETTINGS,
        AUDIT_READ,
    }
)

# Project-level permissions, per module.
PROJECT_PERMISSIONS_BY_MODULE: dict[str, tuple[str, ...]] = {
    "projects": ("projects.read", "projects.update", "projects.delete", "projects.manage_members"),
    "files": ("files.read", "files.upload", "files.delete"),
    "chat": ("chat.ask", "chat.read_own", "chat.read_all", "chat.clear_own"),
    "carbon": ("carbon.read", "carbon.export", "carbon.recompute"),
    "cadastre": ("cadastre.read", "cadastre.refresh"),
    "verification": (
        "verification.read",
        "verification.submit",
        "verification.comment",
        "verification.approve",
        "verification.reject",
    ),
    "corpora": ("corpora.enable_for_project",),
}
PROJECT_PERMISSIONS: frozenset[str] = frozenset(p for perms in PROJECT_PERMISSIONS_BY_MODULE.values() for p in perms)
ALL_PERMISSIONS: frozenset[str] = TENANT_PERMISSIONS | PROJECT_PERMISSIONS

# Write actions (never granted to auditors; audited when performed).
READ_ONLY_PERMISSIONS: frozenset[str] = frozenset(
    {
        "projects.read",
        "files.read",
        "chat.read_own",
        "chat.read_all",
        "carbon.read",
        "carbon.export",
        "cadastre.read",
        "verification.read",
        AUDIT_READ,
    }
)
SIGN_OFF_PERMISSIONS: frozenset[str] = frozenset({"verification.approve", "verification.reject"})

_READ_EVERYTHING = frozenset(
    {"projects.read", "files.read", "carbon.read", "cadastre.read", "verification.read"}
)

# --------------------------------------------------------------------------- the matrix
TENANT_ROLE_PERMISSIONS: dict[TenantRole, frozenset[str]] = {
    # Everything on every project of the tenant, except sign-off (separation of duties).
    TenantRole.TENANT_ADMIN: (ALL_PERMISSIONS - SIGN_OFF_PERMISSIONS),
    TenantRole.AUDITOR: _READ_EVERYTHING | {"chat.read_all", "carbon.export", AUDIT_READ},
    TenantRole.MEMBER: frozenset(),
}

PROJECT_ROLE_PERMISSIONS: dict[ProjectRole, frozenset[str]] = {
    ProjectRole.PROJECT_MANAGER: _READ_EVERYTHING
    | {
        "projects.update",
        "projects.delete",
        "projects.manage_members",
        "files.upload",
        "files.delete",
        "chat.ask",
        "chat.read_own",
        "chat.read_all",
        "chat.clear_own",
        "carbon.export",
        "carbon.recompute",
        "cadastre.refresh",
        "verification.submit",
        "verification.comment",
        "corpora.enable_for_project",
    },
    ProjectRole.INSPECTOR: _READ_EVERYTHING
    | {
        "files.upload",
        "files.delete" + OWN_SUFFIX,
        "chat.ask",
        "chat.read_own",
        "chat.clear_own",
        "carbon.recompute",
        "verification.submit",
        "verification.comment",
    },
    ProjectRole.REVIEWER: _READ_EVERYTHING
    | {
        "chat.ask",
        "chat.read_own",
        "chat.read_all",
        "chat.clear_own",
        "carbon.export",
        "verification.comment",
        "verification.approve",
        "verification.reject",
    },
    ProjectRole.VIEWER: _READ_EVERYTHING | {"chat.ask", "chat.read_own", "chat.clear_own"},
}

# Tenant roles that see every project of the tenant.
TENANT_WIDE_ROLES: frozenset[TenantRole] = frozenset({TenantRole.TENANT_ADMIN, TenantRole.AUDITOR})
# Strongest first: used when several IdP mappings match one token.
TENANT_ROLE_PRECEDENCE: tuple[TenantRole, ...] = (TenantRole.TENANT_ADMIN, TenantRole.AUDITOR, TenantRole.MEMBER)


def parse_tenant_role(value: str | TenantRole | None) -> TenantRole | None:
    """Return the TenantRole for `value`, or None when it is not a tenant role."""
    try:
        return TenantRole(value) if value is not None else None
    except ValueError:
        return None


def parse_project_role(value: str | ProjectRole | None) -> ProjectRole | None:
    """Return the ProjectRole for `value`, or None when it is not a project role."""
    try:
        return ProjectRole(value) if value is not None else None
    except ValueError:
        return None


def strongest_tenant_role(roles: Iterable[str | TenantRole]) -> TenantRole | None:
    """The highest-precedence tenant role among `roles` (unknown values are ignored)."""
    parsed = {parse_tenant_role(role) for role in roles} - {None}
    for role in TENANT_ROLE_PRECEDENCE:
        if role in parsed:
            return role
    return None


def tenant_permissions(tenant_role: str | TenantRole | None, *, can_create_projects: bool = False) -> frozenset[str]:
    """Tenant-level permissions of a tenant role (no project context)."""
    role = parse_tenant_role(tenant_role)
    if role is None:
        return frozenset()
    perms = TENANT_ROLE_PERMISSIONS[role] & TENANT_PERMISSIONS
    # The flag lets a plain member create projects; auditors stay read-only.
    if can_create_projects and role is TenantRole.MEMBER:
        perms = perms | {PROJECTS_CREATE}
    return perms


def can_see_project(tenant_role: str | TenantRole | None, project_role: str | ProjectRole | None) -> bool:
    """Whether a project is visible at all (404 otherwise)."""
    return parse_project_role(project_role) is not None or parse_tenant_role(tenant_role) in TENANT_WIDE_ROLES


def permissions_for(
    tenant_role: str | TenantRole | None,
    project_role: str | ProjectRole | None = None,
    *,
    can_create_projects: bool = False,
) -> frozenset[str]:
    """Effective permissions of a user on one project (or tenant-level only when no project role).

    Union of the tenant role's grants and the project role's grants. Grants may end in `:own`.
    """
    t_role = parse_tenant_role(tenant_role)
    p_role = parse_project_role(project_role)
    perms: set[str] = set(tenant_permissions(t_role, can_create_projects=can_create_projects))
    if t_role is not None:
        perms |= TENANT_ROLE_PERMISSIONS[t_role] - TENANT_PERMISSIONS
    if p_role is not None:
        perms |= PROJECT_ROLE_PERMISSIONS[p_role]
    # A full grant makes the matching `:own` grant redundant.
    perms -= {p + OWN_SUFFIX for p in perms if not p.endswith(OWN_SUFFIX)}
    return frozenset(perms)


def has_grant(permissions: Iterable[str], permission: str) -> bool:
    """True when `permission` is granted fully or only on own resources (`:own`)."""
    perms = permissions if isinstance(permissions, (set, frozenset)) else set(permissions)
    return permission in perms or permission + OWN_SUFFIX in perms


def can(
    permissions: Iterable[str],
    permission: str,
    *,
    owner_id: UUID | str | None = None,
    user_id: UUID | str | None = None,
) -> bool:
    """Whether `permission` is allowed, resolving `:own` grants against the resource owner.

    A full grant allows the action on any resource. A `:own` grant allows it only when both ids
    are known and equal (resources without an owner, e.g. legacy rows, are never "own").
    """
    perms = permissions if isinstance(permissions, (set, frozenset)) else set(permissions)
    if permission in perms:
        return True
    if permission + OWN_SUFFIX in perms:
        return owner_id is not None and user_id is not None and str(owner_id) == str(user_id)
    return False


def sign_off_denial(
    permissions: Iterable[str],
    permission: str,
    *,
    user_id: UUID | str | None,
    author_ids: Iterable[UUID | str | None],
) -> str | None:
    """Separation-of-duties check for verification sign-off; returns why it is denied, or None.

    - Only `verification.approve` / `verification.reject` are sign-off actions.
    - The permission comes from the `reviewer` project role only: `tenant_admin` alone is not
      enough (a tenant admin must assign themselves the reviewer role, which is audited).
    - A reviewer never signs off work they authored (any of `author_ids`: the submitter, the
      uploader of the reviewed files, the author of the findings).
    """
    if permission not in SIGN_OFF_PERMISSIONS:
        msg = f"{permission} is not a sign-off permission."
        raise ValueError(msg)
    if not can(permissions, permission):
        return "Sign-off requires the reviewer role on this project."
    if user_id is None:
        return "Sign-off requires an identified user."
    if any(author is not None and str(author) == str(user_id) for author in author_ids):
        return "Separation of duties: you cannot sign off your own work."
    return None


def matrix_rows() -> list[dict[str, object]]:
    """The permission matrix as rows (`permission`, then one column per role), for docs/tests."""
    columns: list[tuple[str, frozenset[str]]] = [
        (TenantRole.TENANT_ADMIN.value, permissions_for(TenantRole.TENANT_ADMIN)),
        *((role.value, permissions_for(None, role)) for role in ProjectRole),
        (TenantRole.AUDITOR.value, permissions_for(TenantRole.AUDITOR)),
    ]
    rows: list[dict[str, object]] = []
    ordered = [*sorted(TENANT_PERMISSIONS)]
    for perms in PROJECT_PERMISSIONS_BY_MODULE.values():
        ordered.extend(perms)
    for permission in ordered:
        row: dict[str, object] = {"permission": permission}
        for name, perms in columns:
            row[name] = "yes" if permission in perms else ("own" if permission + OWN_SUFFIX in perms else "-")
        rows.append(row)
    return rows
