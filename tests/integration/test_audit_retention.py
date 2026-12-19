"""Audit log retention and export (ADR 0002; migration core/0016).

Database: `audit_events_purge` deletes only the transaction tenant's events older than its
retention (setting, default, 7-day floor) and audits itself; the runtime role still cannot
delete directly. Job: `audit_retention.purge` over every tenant, its advisory lock, the CLI.
API: retention read/update (permissions, bounds, audit), CSV / JSON Lines export (filters,
streaming, SHA-256 recorded in the log, CSV injection, permissions, tenant isolation).
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import uuid
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient

from backend import audit_maintenance
from backend.core import audit_retention
from backend.core.config import settings
from backend.db.audit import record_event
from backend.db.database import get_connection
from backend.db.tenancy import TenantContext, tenant_tx
from backend.main import app
from tests.conftest import ADMIN_ROLE, AUDITOR_ROLE, FakeOIDCProvider, SeededTenants, ThrowAwayDatabase

CANARY = "canary-audit-b-51c0"


def _event(conn: psycopg.Connection, tenant: TenantContext, action: str, age_days: float, resource: str = "r") -> int:
    with tenant_tx(conn, tenant):
        return conn.execute(
            "INSERT INTO audit_events (action, resource, outcome, at) "
            "VALUES (%s, %s, 'allowed', now() - make_interval(secs => %s)) RETURNING id",
            (action, resource, age_days * 86_400),
        ).fetchone()["id"]


def _actions(conn: psycopg.Connection, tenant: TenantContext) -> list[str]:
    with tenant_tx(conn, tenant):
        return [r["action"] for r in conn.execute("SELECT action FROM audit_events ORDER BY id").fetchall()]


# --------------------------------------------------------------------------- database


def test_purge_function_applies_the_tenant_retention_only_to_its_tenant(
    connection: psycopg.Connection, two_tenants: SeededTenants
) -> None:
    a, b = two_tenants.a, two_tenants.b
    for tenant in (a, b):
        _event(connection, tenant, "old.400", 400)
        _event(connection, tenant, "old.100", 100)
        _event(connection, tenant, "recent", 1)
    with tenant_tx(connection, a):
        connection.execute("INSERT INTO tenant_audit_settings (retention_days) VALUES (90)")
        row = connection.execute("SELECT * FROM audit_events_purge(365)").fetchone()
    assert (row["deleted"], row["retention_days"]) == (2, 90)
    assert _actions(connection, a) == ["recent", "audit.purge"]
    assert _actions(connection, b) == ["old.400", "old.100", "recent"]  # untouched

    with tenant_tx(connection, b):  # no setting: the default passed by the application
        row = connection.execute("SELECT * FROM audit_events_purge(365)").fetchone()
    assert (row["deleted"], row["retention_days"]) == (1, 365)
    with tenant_tx(connection, b):
        purge = connection.execute("SELECT details FROM audit_events WHERE action = 'audit.purge'").fetchone()
    assert purge["details"]["deleted"] == 1 and purge["details"]["retention_days"] == 365

    with tenant_tx(connection, b):  # nothing to delete: no event
        assert connection.execute("SELECT deleted FROM audit_events_purge(365)").fetchone()["deleted"] == 0
    assert _actions(connection, b).count("audit.purge") == 1


def test_purge_function_cannot_go_below_seven_days(connection: psycopg.Connection, two_tenants: SeededTenants) -> None:
    a = two_tenants.a
    _event(connection, a, "eight-days", 8)
    _event(connection, a, "six-days", 6)
    with tenant_tx(connection, a):
        row = connection.execute("SELECT * FROM audit_events_purge(0)").fetchone()
    assert (row["deleted"], row["retention_days"]) == (1, 7)
    assert _actions(connection, a) == ["six-days", "audit.purge"]
    with pytest.raises(psycopg.errors.CheckViolation), tenant_tx(connection, a):
        connection.execute("INSERT INTO tenant_audit_settings (retention_days) VALUES (1)")


def test_purge_needs_a_tenant_and_the_log_stays_append_only(
    empty_database: ThrowAwayDatabase, connection: psycopg.Connection, two_tenants: SeededTenants
) -> None:
    with pytest.raises(psycopg.errors.InsufficientPrivilege, match="needs a tenant"):
        connection.execute("SELECT * FROM audit_events_purge(30)")
    _event(connection, two_tenants.a, "old", 400)
    # The purge flag does not give the runtime role a DELETE privilege...
    with pytest.raises(psycopg.errors.InsufficientPrivilege), tenant_tx(connection, two_tenants.a):
        connection.execute("SELECT set_config('app.audit_purge', 'on', true)")
        connection.execute("DELETE FROM audit_events")
    # ...and the owner is still stopped by the trigger without it, also right after a purge.
    with get_connection(empty_database.owner_url) as owner:
        with pytest.raises(psycopg.errors.InsufficientPrivilege, match="append-only"):
            with tenant_tx(owner, two_tenants.a):
                owner.execute("SELECT * FROM audit_events_purge(30)")
                owner.execute("DELETE FROM audit_events")
        with pytest.raises(psycopg.errors.InsufficientPrivilege, match="append-only"), tenant_tx(owner, two_tenants.a):
            owner.execute("UPDATE audit_events SET outcome = 'denied'")
    with get_connection(empty_database.admin_url) as admin:
        public = admin.execute(
            "SELECT has_function_privilege('public', 'audit_events_purge(integer)', 'EXECUTE') AS ok"
        ).fetchone()
    assert public["ok"] is False


# --------------------------------------------------------------------------- job and CLI


def test_purge_job_covers_every_tenant_and_skips_when_locked(
    database_url: str, connection: psycopg.Connection, two_tenants: SeededTenants, monkeypatch, capsys  # noqa: ANN001
) -> None:
    monkeypatch.setattr(settings, "AUDIT_RETENTION_DEFAULT_DAYS", 30)
    for tenant in (two_tenants.a, two_tenants.b):
        _event(connection, tenant, "old", 31)
        _event(connection, tenant, "kept", 29)
    with get_connection(database_url) as holder:
        holder.execute("SELECT pg_advisory_lock(%s)", (audit_retention.AUDIT_PURGE_LOCK_KEY,))
        assert audit_retention.purge(database_url) is None
        assert audit_maintenance.main(["--database-url", database_url, "purge"]) == 0
        assert "Skipped" in capsys.readouterr().out
    results = {r.slug: r for r in audit_retention.purge(database_url)}
    assert results["tenant-a"].deleted == 1 and results["tenant-b"].deleted == 1
    assert results["tenant-a"].retention_days == 30
    for tenant in (two_tenants.a, two_tenants.b):
        assert _actions(connection, tenant) == ["kept", "audit.purge"]
    assert audit_maintenance.main(["--database-url", database_url, "purge"]) == 0
    assert "tenant-a: 0 event(s) deleted (retention 30 days)" in capsys.readouterr().out


# --------------------------------------------------------------------------- API


class Api:
    def __init__(self, client: TestClient, provider: FakeOIDCProvider) -> None:
        self.client = client
        self.admin = self.headers(provider, "admin-a", "org-a", [ADMIN_ROLE])
        self.auditor = self.headers(provider, "auditor-a", "org-a", [AUDITOR_ROLE])
        self.member = self.headers(provider, "member-a", "org-a", [])
        self.admin_b = self.headers(provider, "admin-b", "org-b", [ADMIN_ROLE])

    def headers(self, provider: FakeOIDCProvider, sub: str, tid: str, roles: list[str]) -> dict[str, str]:
        headers = {"Authorization": f"Bearer {provider.token(sub=sub, tid=tid, roles=roles)}"}
        assert self.client.get("/api/v1/me/access", headers=headers).status_code == 200
        return headers

    def events(self, action: str) -> list[dict[str, Any]]:
        response = self.client.get("/api/v1/admin/audit-events", params={"action": action}, headers=self.admin)
        assert response.status_code == 200, response.text
        return response.json()


@pytest.fixture()
def api(database_url: str, two_tenants: SeededTenants, oidc_provider: FakeOIDCProvider, monkeypatch):  # noqa: ANN001
    monkeypatch.setattr(settings, "AUDIT_PURGE_INTERVAL_SECONDS", 0)
    with TestClient(app) as client:
        yield Api(client, oidc_provider)


def test_retention_read_update_bounds_and_audit(api: Api, monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setattr(settings, "AUDIT_RETENTION_DEFAULT_DAYS", 365)
    monkeypatch.setattr(settings, "AUDIT_RETENTION_MIN_DAYS", 30)
    monkeypatch.setattr(settings, "AUDIT_RETENTION_MAX_DAYS", 3650)
    url = "/api/v1/admin/audit-retention"
    initial = api.client.get(url, headers=api.auditor)
    assert initial.status_code == 200
    assert initial.json() | {"updated_by": None} == {
        "retention_days": 365, "is_default": True, "default_days": 365, "min_days": 30, "max_days": 3650,
        "updated_by": None, "updated_at": None,
    }
    assert api.client.get(url, headers=api.member).status_code == 403
    assert api.client.put(url, json={"retention_days": 90}, headers=api.auditor).status_code == 403
    assert api.client.put(url, json={"retention_days": 90}, headers=api.member).status_code == 403
    for bad in (29, 3651):
        response = api.client.put(url, json={"retention_days": bad}, headers=api.admin)
        assert response.status_code == 422 and "between 30 and 3650" in response.text

    updated = api.client.put(url, json={"retention_days": 90}, headers=api.admin)
    assert updated.status_code == 200
    assert updated.json()["retention_days"] == 90 and updated.json()["is_default"] is False
    assert updated.json()["updated_by"] and updated.json()["updated_at"]
    assert api.client.get(url, headers=api.admin_b).json()["retention_days"] == 365  # tenant B unchanged

    reset = api.client.put(url, json={"retention_days": None}, headers=api.admin)
    assert reset.json()["retention_days"] == 365 and reset.json()["is_default"] is True
    changes = [e["details"] for e in api.events("tenant.manage_settings") if e["details"].get("change") == "audit_retention"]
    assert [(c["before"], c["after"]) for c in reversed(changes)] == [(365, 90), (90, 365)]


def _seed_export(database_url: str, tenants: SeededTenants) -> None:
    with get_connection(database_url) as conn:
        for tenant, prefix in ((tenants.a, "a"), (tenants.b, CANARY)):
            _event(conn, tenant, "files.delete", 10, f"{prefix}:old")
            _event(conn, tenant, "files.upload", 5, f"{prefix}:upload")
            _event(conn, tenant, "files.delete", 2, f"{prefix}:recent")
            with tenant_tx(conn, tenant):
                record_event(conn, "projects.update", "=HYPERLINK(\"http://evil\")", details={"name": "+cmd|calc"})


def test_export_jsonl_with_filters_is_audited_with_its_hash(api: Api, database_url: str, two_tenants: SeededTenants) -> None:
    _seed_export(database_url, two_tenants)
    response = api.client.get(
        "/api/v1/admin/audit-events/export",
        params={"format": "jsonl", "action": ["files.delete", "files.upload"]},
        headers=api.auditor,
    )
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("application/x-ndjson")
    assert "attachment" in response.headers["content-disposition"] and ".jsonl" in response.headers["content-disposition"]
    assert response.headers["cache-control"] == "no-store"
    export_id = response.headers["x-export-id"]
    records = [json.loads(line) for line in response.text.splitlines()]
    assert [r["resource"] for r in records] == ["a:old", "a:upload", "a:recent"]  # oldest first, A only
    assert set(records[0]) == {"id", "at", "user_id", "email", "action", "resource", "outcome", "request_id", "details"}
    assert CANARY not in response.text

    exports = [e for e in api.events("audit.export") if e["details"]["export_id"] == export_id]
    by_phase = {e["details"]["phase"]: e["details"] for e in exports}
    assert by_phase["started"]["format"] == "jsonl"
    assert by_phase["started"]["filters"]["actions"] == ["files.delete", "files.upload"]
    assert by_phase["completed"]["rows"] == 3
    assert by_phase["completed"]["sha256"] == hashlib.sha256(response.content).hexdigest()
    assert all(e["user_id"] for e in exports)

    # Date range (since inclusive, until exclusive) and outcome.
    since = records[1]["at"]
    ranged = api.client.get(
        "/api/v1/admin/audit-events/export",
        params={"format": "jsonl", "since": since, "action": "files.delete", "outcome": "allowed"},
        headers=api.admin,
    )
    assert [json.loads(line)["resource"] for line in ranged.text.splitlines()] == ["a:recent"]
    until = api.client.get(
        "/api/v1/admin/audit-events/export",
        params={"format": "jsonl", "until": since, "action": ["files.delete", "files.upload"]},
        headers=api.admin,
    )
    assert [json.loads(line)["resource"] for line in until.text.splitlines()] == ["a:old"]
    denied = api.client.get(
        "/api/v1/admin/audit-events/export", params={"format": "jsonl", "outcome": "denied"}, headers=api.admin
    )
    assert all(json.loads(line)["outcome"] == "denied" for line in denied.text.splitlines())


def test_export_csv_neutralizes_formulas(api: Api, database_url: str, two_tenants: SeededTenants) -> None:
    _seed_export(database_url, two_tenants)
    response = api.client.get(
        "/api/v1/admin/audit-events/export", params={"action": "projects.update"}, headers=api.admin
    )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    rows = list(csv.DictReader(io.StringIO(response.text)))
    assert len(rows) == 1
    assert rows[0]["resource"] == "'=HYPERLINK(\"http://evil\")"
    assert json.loads(rows[0]["details"]) == {"name": "+cmd|calc"}  # JSON cell starts with '{'
    assert CANARY not in response.text


def test_export_permissions_and_validation(api: Api) -> None:
    url = "/api/v1/admin/audit-events/export"
    assert api.client.get(url, headers=api.member).status_code == 403
    assert api.client.get(url, params={"format": "xml"}, headers=api.admin).status_code == 422
    bad_range = api.client.get(
        url, params={"since": "2026-02-01T00:00:00Z", "until": "2026-01-01T00:00:00Z"}, headers=api.admin
    )
    assert bad_range.status_code == 422
    too_many = api.client.get(url, params={"action": [f"a{i}" for i in range(51)]}, headers=api.admin)
    assert too_many.status_code == 422
    # A member's denied attempt is itself audited (as every denial).
    denied = [e for e in api.events("audit.read") if e["outcome"] == "denied"]
    assert denied


def test_export_is_frozen_at_its_start(api: Api, database_url: str, two_tenants: SeededTenants, monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setattr(audit_retention, "EXPORT_PAGE_SIZE", 2)
    with get_connection(database_url) as conn:
        for i in range(5):
            _event(conn, two_tenants.a, f"bulk.{i}", 1)
    response = api.client.get(
        "/api/v1/admin/audit-events/export", params={"format": "jsonl"}, headers=api.admin
    )
    lines = [json.loads(line) for line in response.text.splitlines()]
    ids = [r["id"] for r in lines]
    assert ids == sorted(ids) and len(set(ids)) == len(ids)
    # The export's own "started" event was written after its upper bound was taken.
    assert not any(r["action"] == "audit.export" and r["details"].get("export_id") == response.headers["x-export-id"] for r in lines)
    assert {f"bulk.{i}" for i in range(5)} <= {r["action"] for r in lines}


def test_retention_change_is_applied_by_the_next_purge(api: Api, database_url: str, two_tenants: SeededTenants) -> None:
    with get_connection(database_url) as conn:
        _event(conn, two_tenants.a, "old", 40)
        _event(conn, two_tenants.b, "old", 40)
    assert api.client.put(
        "/api/v1/admin/audit-retention", json={"retention_days": 30}, headers=api.admin
    ).status_code == 200
    results = {r.slug: r for r in audit_retention.purge(database_url)}
    assert results["tenant-a"].deleted == 1 and results["tenant-b"].deleted == 0
    purges = api.events("audit.purge")
    assert len(purges) == 1 and purges[0]["details"]["retention_days"] == 30
    assert api.client.get(
        "/api/v1/admin/audit-events", params={"action": "audit.purge"}, headers=api.admin_b
    ).json() == []


def test_export_id_header_is_a_uuid(api: Api) -> None:
    response = api.client.get("/api/v1/admin/audit-events/export", headers=api.admin)
    assert response.status_code == 200
    uuid.UUID(response.headers["x-export-id"])
    assert response.text.splitlines()[0] == ",".join(audit_retention.EXPORT_COLUMNS)
