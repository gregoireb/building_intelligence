"""The permission matrix in backend/core/rbac.py (ADR 0002, plan step 10)."""

from __future__ import annotations

import uuid

import pytest

from backend.core import rbac
from backend.core.rbac import ProjectRole, TenantRole

# Checked-in copy of the ADR 0002 matrix. Changing a grant means changing the ADR, this table
# and the code together.
#                                   admin  pm     insp   rev    viewer auditor
ADR_MATRIX: dict[str, tuple[str, str, str, str, str, str]] = {
    "audit.read":                  ("yes", "-",   "-",   "-",   "-",   "yes"),
    "carbon.manage_factors":       ("yes", "-",   "-",   "-",   "-",   "-"),
    "corpora.manage":              ("yes", "-",   "-",   "-",   "-",   "-"),
    "projects.create":             ("yes", "-",   "-",   "-",   "-",   "-"),
    "tenant.manage_modules":       ("yes", "-",   "-",   "-",   "-",   "-"),
    "tenant.manage_roles":         ("yes", "-",   "-",   "-",   "-",   "-"),
    "tenant.manage_settings":      ("yes", "-",   "-",   "-",   "-",   "-"),
    "tenant.manage_users":         ("yes", "-",   "-",   "-",   "-",   "-"),
    "projects.read":               ("yes", "yes", "yes", "yes", "yes", "yes"),
    "projects.update":             ("yes", "yes", "-",   "-",   "-",   "-"),
    "projects.delete":             ("yes", "yes", "-",   "-",   "-",   "-"),
    "projects.manage_members":     ("yes", "yes", "-",   "-",   "-",   "-"),
    "files.read":                  ("yes", "yes", "yes", "yes", "yes", "yes"),
    "files.upload":                ("yes", "yes", "yes", "-",   "-",   "-"),
    "files.delete":                ("yes", "yes", "own", "-",   "-",   "-"),
    "chat.ask":                    ("yes", "yes", "yes", "yes", "yes", "-"),
    "chat.read_own":               ("yes", "yes", "yes", "yes", "yes", "-"),
    "chat.read_all":               ("yes", "yes", "-",   "yes", "-",   "yes"),
    "chat.clear_own":              ("yes", "yes", "yes", "yes", "yes", "-"),
    "carbon.read":                 ("yes", "yes", "yes", "yes", "yes", "yes"),
    "carbon.export":               ("yes", "yes", "-",   "yes", "-",   "yes"),
    "carbon.recompute":            ("yes", "yes", "yes", "-",   "-",   "-"),
    "cadastre.read":               ("yes", "yes", "yes", "yes", "yes", "yes"),
    "cadastre.refresh":            ("yes", "yes", "-",   "-",   "-",   "-"),
    "verification.read":           ("yes", "yes", "yes", "yes", "yes", "yes"),
    "verification.submit":         ("yes", "yes", "yes", "-",   "-",   "-"),
    "verification.comment":        ("yes", "yes", "yes", "yes", "-",   "-"),
    "verification.approve":        ("-",   "-",   "-",   "yes", "-",   "-"),
    "verification.reject":         ("-",   "-",   "-",   "yes", "-",   "-"),
    "corpora.enable_for_project":  ("yes", "yes", "-",   "-",   "-",   "-"),
}  # fmt: skip
COLUMNS = ("tenant_admin", "project_manager", "inspector", "reviewer", "viewer", "auditor")


def test_matrix_matches_the_adr_snapshot() -> None:
    rows = {row["permission"]: tuple(row[c] for c in COLUMNS) for row in rbac.matrix_rows()}
    assert rows == ADR_MATRIX


def test_every_permission_is_known() -> None:
    assert set(ADR_MATRIX) == rbac.ALL_PERMISSIONS
    granted = set().union(*rbac.TENANT_ROLE_PERMISSIONS.values(), *rbac.PROJECT_ROLE_PERMISSIONS.values())
    assert {p.removesuffix(rbac.OWN_SUFFIX) for p in granted} <= rbac.ALL_PERMISSIONS


def test_auditor_is_read_only() -> None:
    perms = rbac.permissions_for(TenantRole.AUDITOR, can_create_projects=True)
    assert perms <= rbac.READ_ONLY_PERMISSIONS
    assert "projects.create" not in perms and "chat.ask" not in perms


def test_only_reviewers_hold_sign_off() -> None:
    for tenant_role in TenantRole:
        for project_role in (None, *ProjectRole):
            perms = rbac.permissions_for(tenant_role, project_role, can_create_projects=True)
            holds = bool(perms & rbac.SIGN_OFF_PERMISSIONS)
            assert holds == (project_role is ProjectRole.REVIEWER), (tenant_role, project_role)


def test_member_gets_nothing_but_the_create_flag() -> None:
    assert rbac.permissions_for(TenantRole.MEMBER) == frozenset()
    assert rbac.permissions_for(TenantRole.MEMBER, can_create_projects=True) == {"projects.create"}
    assert rbac.permissions_for(None) == frozenset()
    assert rbac.permissions_for("superuser", "owner") == frozenset()  # unknown roles grant nothing


def test_tenant_and_project_roles_combine() -> None:
    perms = rbac.permissions_for(TenantRole.TENANT_ADMIN, ProjectRole.REVIEWER)
    assert {"verification.approve", "tenant.manage_users", "files.delete"} <= perms
    member_inspector = rbac.permissions_for(TenantRole.MEMBER, ProjectRole.INSPECTOR)
    assert "files.delete:own" in member_inspector and "files.delete" not in member_inspector
    # A full grant replaces the :own grant.
    assert "files.delete:own" not in rbac.permissions_for(TenantRole.TENANT_ADMIN, ProjectRole.INSPECTOR)


def test_visibility() -> None:
    assert rbac.can_see_project(TenantRole.TENANT_ADMIN, None)
    assert rbac.can_see_project(TenantRole.AUDITOR, None)
    assert not rbac.can_see_project(TenantRole.MEMBER, None)
    assert rbac.can_see_project(TenantRole.MEMBER, ProjectRole.VIEWER)
    assert not rbac.can_see_project(None, "nonsense")


def test_own_grants_need_matching_owner() -> None:
    me, other = uuid.uuid4(), uuid.uuid4()
    perms = rbac.permissions_for(TenantRole.MEMBER, ProjectRole.INSPECTOR)
    assert rbac.can(perms, "files.delete", owner_id=me, user_id=me)
    assert rbac.can(perms, "files.delete", owner_id=str(me), user_id=me)
    assert not rbac.can(perms, "files.delete", owner_id=other, user_id=me)
    assert not rbac.can(perms, "files.delete", owner_id=None, user_id=me)  # legacy rows: no owner
    assert not rbac.can(perms, "files.delete", owner_id=me, user_id=None)
    assert rbac.has_grant(perms, "files.delete")
    assert not rbac.can(perms, "projects.delete", owner_id=me, user_id=me)


def test_strongest_tenant_role() -> None:
    assert rbac.strongest_tenant_role(["member", "auditor"]) is TenantRole.AUDITOR
    assert rbac.strongest_tenant_role(["auditor", "tenant_admin", "x"]) is TenantRole.TENANT_ADMIN
    assert rbac.strongest_tenant_role(["x"]) is None


# --- separation of duties --------------------------------------------------------------------


def test_reviewer_cannot_sign_off_own_work() -> None:
    me, author = uuid.uuid4(), uuid.uuid4()
    reviewer = rbac.permissions_for(TenantRole.MEMBER, ProjectRole.REVIEWER)
    assert rbac.sign_off_denial(reviewer, "verification.approve", user_id=me, author_ids=[author]) is None
    assert rbac.sign_off_denial(reviewer, "verification.reject", user_id=me, author_ids=[author, None]) is None
    reason = rbac.sign_off_denial(reviewer, "verification.approve", user_id=me, author_ids=[author, me])
    assert reason and "own work" in reason


@pytest.mark.parametrize("project_role", [None, *[r for r in ProjectRole if r is not ProjectRole.REVIEWER]])
def test_tenant_admin_cannot_sign_off_without_reviewer_role(project_role: ProjectRole | None) -> None:
    perms = rbac.permissions_for(TenantRole.TENANT_ADMIN, project_role)
    reason = rbac.sign_off_denial(perms, "verification.approve", user_id=uuid.uuid4(), author_ids=[uuid.uuid4()])
    assert reason and "reviewer role" in reason


def test_tenant_admin_with_reviewer_role_can_sign_off_others_work() -> None:
    me = uuid.uuid4()
    perms = rbac.permissions_for(TenantRole.TENANT_ADMIN, ProjectRole.REVIEWER)
    assert rbac.sign_off_denial(perms, "verification.approve", user_id=me, author_ids=[uuid.uuid4()]) is None
    assert rbac.sign_off_denial(perms, "verification.approve", user_id=me, author_ids=[me]) is not None


def test_sign_off_check_rejects_other_permissions() -> None:
    with pytest.raises(ValueError):
        rbac.sign_off_denial(frozenset(), "files.delete", user_id=None, author_ids=[])
