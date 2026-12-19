"""Keyset pagination of the /api/v1 list endpoints (`limit`, `cursor`, X-Next-Cursor / Link).

For every paginated list: page size, cursor round-trip (walking every page returns each row once,
in order), the configured maximum and default, bad cursors, and tenant isolation (a cursor never
reaches another tenant's rows).
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from backend.api.pagination import NEXT_CURSOR_HEADER
from backend.core.config import settings
from backend.core.rbac import ProjectRole
from tests.conftest import ADMIN_ROLE, FakeOIDCProvider
from tests.integration import test_auth_sessions_api, test_local_auth_api, test_rbac_api
from tests.integration.test_local_auth_api import Env, bearer
from tests.integration.test_rbac_api import World

world = test_rbac_api.world
env = test_local_auth_api.env


def walk(client: Any, url: str, headers: dict[str, str], limit: int, **params: Any) -> list[list[dict[str, Any]]]:
    """Every page of `url`, following X-Next-Cursor; checks the headers of each page."""
    pages: list[list[dict[str, Any]]] = []
    cursor = None
    for _ in range(100):
        query = {**params, "limit": limit, **({"cursor": cursor} if cursor else {})}
        response = client.get(url, params=query, headers=headers)
        assert response.status_code == 200, response.text
        page = response.json()
        assert isinstance(page, list) and len(page) <= limit
        pages.append(page)
        cursor = response.headers.get(NEXT_CURSOR_HEADER)
        if cursor is None:
            assert "link" not in response.headers
            return pages
        assert len(page) == limit
        link = response.headers["link"]
        assert link.startswith(f"<{url}?") and link.endswith('>; rel="next"') and f"cursor={cursor}" in link
    raise AssertionError("pagination does not terminate")


def flat(pages: list[list[dict[str, Any]]]) -> list[dict[str, Any]]:
    return [row for page in pages for row in page]


def b_admin(provider: FakeOIDCProvider) -> dict[str, str]:
    return {"Authorization": f"Bearer {provider.token(sub='boss-b', tid='org-b', roles=[ADMIN_ROLE])}"}


# --------------------------------------------------------------------------- projects


def test_projects_pages_round_trip_newest_first(world: World) -> None:
    client = world.client
    for index in range(4):
        assert client.post("/api/v1/projects", json={"name": f"P{index}"}, headers=world.admin).status_code == 201
    everything = client.get("/api/v1/projects", headers=world.admin)
    assert NEXT_CURSOR_HEADER not in everything.headers  # 5 projects < default limit
    expected = [p["id"] for p in everything.json()]
    assert len(expected) == 5

    pages = walk(client, "/api/v1/projects", world.admin, 2)
    assert [len(page) for page in pages] == [2, 2, 1]
    assert [p["id"] for p in flat(pages)] == expected
    created = [p["created_at"] for p in flat(pages)]
    assert created == sorted(created, reverse=True)

    # Exactly a multiple of the page size: the last full page has no next cursor.
    assert [len(page) for page in walk(client, "/api/v1/projects", world.admin, 5)] == [5]


def test_projects_pages_respect_visibility(world: World) -> None:
    """A project-scoped user only ever pages through their own projects."""
    client = world.client
    extra = [client.post("/api/v1/projects", json={"name": f"X{i}"}, headers=world.admin).json()["id"] for i in range(3)]
    world.grant(world.pam_id, ProjectRole.VIEWER, extra[0])
    world.grant(world.pam_id, ProjectRole.VIEWER, extra[2])
    ids = [p["id"] for p in flat(walk(client, "/api/v1/projects", world.pam, 1))]
    assert ids == [extra[2], extra[0], world.project]


def test_limit_bounds_and_default_come_from_config(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    client = world.client
    for index in range(3):
        client.post("/api/v1/projects", json={"name": f"L{index}"}, headers=world.admin)
    too_big = client.get("/api/v1/projects", params={"limit": settings.PAGINATION_MAX_LIMIT + 1}, headers=world.admin)
    assert too_big.status_code == 422
    assert client.get("/api/v1/projects", params={"limit": 0}, headers=world.admin).status_code == 422
    assert client.get("/api/v1/projects", params={"limit": settings.PAGINATION_MAX_LIMIT}, headers=world.admin).status_code == 200

    monkeypatch.setattr(settings, "PAGINATION_MAX_LIMIT", 3)
    monkeypatch.setattr(settings, "PAGINATION_DEFAULT_LIMIT", 2)
    refused = client.get("/api/v1/projects", params={"limit": 4}, headers=world.admin)
    assert refused.status_code == 422 and "at most 3" in refused.json()["detail"]
    default_page = client.get("/api/v1/projects", headers=world.admin)
    assert len(default_page.json()) == 2 and NEXT_CURSOR_HEADER in default_page.headers
    # The max applies to every list, the audit log included.
    assert client.get("/api/v1/admin/audit-events", params={"limit": 4}, headers=world.admin).status_code == 422


@pytest.mark.parametrize(
    "cursor",
    ["not-a-cursor", "eyJrIjoicHJvamVjdHMifQ", "e30", "W10", "eyJrIjoicHJvamVjdHMiLCJ2IjpbMSwyXX0", "%%%"],
)
def test_malformed_cursor_is_refused(world: World, cursor: str) -> None:
    response = world.client.get("/api/v1/projects", params={"cursor": cursor}, headers=world.admin)
    assert response.status_code == 400 and response.json()["detail"] == "Invalid cursor."


def test_cursor_of_another_list_is_refused(world: World) -> None:
    client = world.client
    for index in range(2):
        world.upload(world.admin)
    files = client.get(f"/api/v1/projects/{world.project}/files", params={"limit": 1}, headers=world.admin)
    cursor = files.headers[NEXT_CURSOR_HEADER]
    assert client.get("/api/v1/projects", params={"cursor": cursor}, headers=world.admin).status_code == 400
    too_long = client.get("/api/v1/projects", params={"cursor": "a" * 2000}, headers=world.admin)
    assert too_long.status_code == 422


def test_cursor_never_crosses_tenants(world: World, oidc_provider: FakeOIDCProvider) -> None:
    client = world.client
    for index in range(3):
        client.post("/api/v1/projects", json={"name": f"A{index}"}, headers=world.admin)
    boss = b_admin(oidc_provider)
    b_project = client.post("/api/v1/projects", json={"name": "B only"}, headers=boss).json()["id"]

    a_ids = {p["id"] for p in flat(walk(client, "/api/v1/projects", world.admin, 1))}
    assert b_project not in a_ids and len(a_ids) == 4
    # Tenant A's cursor, replayed by tenant B, pages through B's rows only.
    cursor = client.get("/api/v1/projects", params={"limit": 1}, headers=world.admin).headers[NEXT_CURSOR_HEADER]
    replayed = client.get("/api/v1/projects", params={"cursor": cursor, "limit": 10}, headers=boss)
    assert replayed.status_code == 200 and {p["id"] for p in replayed.json()} <= {b_project}
    b_events = client.get("/api/v1/admin/audit-events", params={"limit": 1}, headers=boss).json()
    a_events = flat(walk(client, "/api/v1/admin/audit-events", world.admin, 3))
    assert not {e["id"] for e in b_events} & {e["id"] for e in a_events}


# --------------------------------------------------------------------------- project sub-resources


def test_files_pages_round_trip(world: World) -> None:
    for _ in range(4):
        assert world.upload(world.admin).status_code == 201
    url = f"/api/v1/projects/{world.project}/files"
    expected = [f["id"] for f in world.client.get(url, headers=world.admin).json()]
    pages = walk(world.client, url, world.admin, 2)
    assert [len(page) for page in pages] == [2, 2, 1]
    assert [f["id"] for f in flat(pages)] == expected == sorted(expected, reverse=True)


def test_chat_pages_start_from_the_latest_messages(world: World) -> None:
    url = f"/api/v1/projects/{world.project}/chat"
    for index in range(3):
        assert world.client.post(url, json={"question": f"Q{index}?"}, headers=world.pam).status_code == 200
    full = world.client.get(url, headers=world.pam).json()
    assert len(full) == 6 and [m["id"] for m in full] == sorted(m["id"] for m in full)

    pages = walk(world.client, url, world.pam, 4)
    assert [len(page) for page in pages] == [4, 2]
    assert pages[0] == full[2:]  # latest messages first, oldest first within the page
    assert pages[1] == full[:2]
    assert [m["id"] for page in reversed(pages) for m in page] == [m["id"] for m in full]

    # scope=all pages too; the export stays complete.
    every = flat(walk(world.client, url, world.admin, 1, scope="all"))
    assert sorted(m["id"] for m in every) == sorted(m["id"] for m in full)
    export = world.client.get(f"{url}/export", headers=world.pam).json()
    assert [m["id"] for m in export["messages"]] == [m["id"] for m in full]


def test_project_members_pages_round_trip(world: World) -> None:
    for name in ("m-carol", "m-alice", "m-bob"):
        headers = {"Authorization": f"Bearer {world.provider.token(sub=name, tid='org-a', roles=[])}"}
        world.grant(world.user_id(headers), ProjectRole.VIEWER)
    url = f"/api/v1/projects/{world.project}/members"
    expected = [m["user_id"] for m in world.client.get(url, headers=world.admin).json()]
    assert len(expected) >= 5
    pages = walk(world.client, url, world.pam, 2)
    assert [m["user_id"] for m in flat(pages)] == expected
    assert len(set(expected)) == len(expected)


# --------------------------------------------------------------------------- tenant administration


def test_admin_users_pages_round_trip(world: World, oidc_provider: FakeOIDCProvider) -> None:
    for name in ("u-zed", "u-amy", "u-kim"):
        world.user_id({"Authorization": f"Bearer {world.provider.token(sub=name, tid='org-a', roles=[])}"})
    world.user_id(b_admin(oidc_provider))  # a member of tenant B only
    expected = [u["user_id"] for u in world.client.get("/api/v1/admin/users", headers=world.admin).json()]
    pages = walk(world.client, "/api/v1/admin/users", world.admin, 2)
    assert [u["user_id"] for u in flat(pages)] == expected
    assert len(expected) == len(set(expected)) >= 6


def test_role_mappings_pages_round_trip(world: World) -> None:
    url = "/api/v1/admin/role-mappings"
    for value in ("group/c", "group/a", "group/b"):
        assert world.client.post(url, json={"idp_value": value, "tenant_role": "member"}, headers=world.admin).status_code == 200
    values = [m["idp_value"] for m in flat(walk(world.client, url, world.admin, 2))]
    assert values == sorted(values) and {"group/a", "group/b", "group/c"} <= set(values)
    assert len(values) == len(set(values))


def test_audit_events_cursor_and_legacy_before_id(world: World) -> None:
    url = "/api/v1/admin/audit-events"
    for index in range(3):
        world.client.post("/api/v1/projects", json={"name": f"Audited {index}"}, headers=world.admin)
    expected = [e["id"] for e in world.client.get(url, headers=world.admin).json()]
    pages = walk(world.client, url, world.admin, 2)
    assert [e["id"] for e in flat(pages)] == expected == sorted(expected, reverse=True)
    filtered = flat(walk(world.client, url, world.admin, 1, action="projects.create"))
    assert len(filtered) == 4 and {e["action"] for e in filtered} == {"projects.create"}

    first = world.client.get(url, params={"limit": 2}, headers=world.admin)
    legacy = world.client.get(url, params={"limit": 2, "before_id": first.json()[-1]["id"]}, headers=world.admin).json()
    assert [e["id"] for e in legacy] == expected[2:4]
    # Next-page links drop `before_id` (the cursor takes over).
    paged = world.client.get(url, params={"limit": 1, "before_id": expected[0]}, headers=world.admin)
    assert "before_id" not in paged.headers["link"]


def test_invitations_pages_round_trip(world: World) -> None:
    url = "/api/v1/admin/invitations"
    for index in range(3):
        response = world.client.post(url, json={"email": f"page{index}@example.com"}, headers=world.admin)
        assert response.status_code == 201
    expected = [i["id"] for i in world.client.get(url, headers=world.admin).json()]
    assert len(expected) == 4
    assert [i["id"] for i in flat(walk(world.client, url, world.admin, 3))] == expected


# --------------------------------------------------------------------------- sessions (local accounts)


def test_sessions_pages_round_trip(env: Env) -> None:
    env.member("ada@example.com")
    access = None
    for index in range(3):
        access = test_auth_sessions_api.sign_in(
            test_auth_sessions_api.device(f"192.0.2.{index + 10}"), "ada@example.com"
        )["access_token"]
    own = env.client.get("/api/v1/auth/sessions", headers=bearer(access)).json()
    assert len(own) == 4
    pages = walk(env.client, "/api/v1/auth/sessions", bearer(access), 3)
    assert [s["id"] for s in flat(pages)] == [s["id"] for s in own]
    assert [s["created_at"] for s in own] == sorted((s["created_at"] for s in own), reverse=True)

    users = env.client.get("/api/v1/admin/users", headers=env.admin_a).json()
    ada = next(u["user_id"] for u in users if u["email"] == "ada@example.com")
    url = f"/api/v1/admin/users/{ada}/sessions"
    assert [s["id"] for s in flat(walk(env.client, url, env.admin_a, 1))] == [s["id"] for s in own]
    # Tenant B's admin cannot page through tenant A's member's sessions.
    assert env.client.get(url, params={"limit": 1}, headers=env.admin_b).status_code == 404
    assert env.client.get(f"/api/v1/admin/users/{uuid.uuid4()}/sessions", headers=env.admin_a).status_code == 404
