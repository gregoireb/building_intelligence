"""Upload malware scanning through the API, against a fake clamd (and a real one when available).

A real ClamAV is used by `test_real_clamd_detects_eicar` only when `TEST_CLAMAV_HOST` is set
(`docker compose --profile clamav up -d clamav`, then TEST_CLAMAV_HOST=localhost).
"""

from __future__ import annotations

import asyncio
import os

import pytest
from fastapi.testclient import TestClient

from backend.core.config import settings
from backend.core.malware_scan import ClamdScanner
from backend.main import app
from tests.fake_clamd import MALWARE_MARKER, SIGNATURE, fake_clamd, unused_port

PDF_BYTES = b"%PDF-1.4\n% inspection report\n"


@pytest.fixture()
def upload_client(monkeypatch: pytest.MonkeyPatch, database_url: str, default_tenant):  # noqa: ANN001
    async def _no_ingestion(*_args, **_kwargs) -> None:
        return None

    monkeypatch.setattr("backend.api.routes.files._run_ingestion_task", _no_ingestion)
    monkeypatch.setattr(settings, "UPLOAD_SCAN", "clamav")
    monkeypatch.setattr(settings, "CLAMAV_TIMEOUT_SECONDS", 2.0)
    with fake_clamd() as (host, port, state):
        monkeypatch.setattr(settings, "CLAMAV_HOST", host)
        monkeypatch.setattr(settings, "CLAMAV_PORT", port)
        with TestClient(app) as test_client:
            project_id = int(test_client.post("/api/v1/projects", json={"name": "Scan"}).json()["id"])
            files_dir = (
                settings.STORAGE_ROOT / "tenants" / str(default_tenant.tenant_id) / "projects" / str(project_id) / "files"
            )
            yield test_client, project_id, files_dir, state


def _upload(test_client: TestClient, project_id: int, filename: str, content: bytes):
    return test_client.post(
        f"/api/v1/projects/{project_id}/files",
        files={"uploaded_file": (filename, content, "application/octet-stream")},
    )


def _upload_events(tenant_connection) -> list[dict]:  # noqa: ANN001
    return tenant_connection.execute(
        "SELECT action, outcome, resource, details FROM audit_events WHERE action = 'files.upload' ORDER BY id"
    ).fetchall()


def test_clean_upload_is_scanned_and_accepted(upload_client, tenant_connection) -> None:  # noqa: ANN001
    test_client, project_id, files_dir, state = upload_client

    response = _upload(test_client, project_id, "report.pdf", PDF_BYTES)

    assert response.status_code == 201
    assert state.scanned == [PDF_BYTES]
    assert (files_dir / f"{response.json()['id']}_report.pdf").read_bytes() == PDF_BYTES
    events = _upload_events(tenant_connection)
    assert [(e["outcome"], e["details"]["scan"]) for e in events] == [("allowed", "clean")]


def test_infected_upload_is_rejected_audited_and_not_stored(upload_client, tenant_connection) -> None:  # noqa: ANN001
    test_client, project_id, files_dir, _state = upload_client

    response = _upload(test_client, project_id, "evil.pdf", PDF_BYTES + MALWARE_MARKER)

    assert response.status_code == 422
    assert response.json()["detail"] == "File rejected: the malware scanner flagged it."
    assert SIGNATURE not in response.text  # scanner internals stay in the audit log
    assert test_client.get(f"/api/v1/projects/{project_id}/files").json() == []
    assert not files_dir.exists() or list(files_dir.iterdir()) == []  # temp file removed too
    [event] = _upload_events(tenant_connection)
    assert event["outcome"] == "denied"
    assert event["resource"] == f"project:{project_id}"
    assert event["details"]["reason"] == "malware"
    assert event["details"]["signature"] == SIGNATURE
    assert event["details"]["filename"] == "evil.pdf"
    assert len(event["details"]["sha256"]) == 64


def test_magic_bytes_are_checked_before_the_scan(upload_client) -> None:  # noqa: ANN001
    test_client, project_id, _files_dir, state = upload_client

    assert _upload(test_client, project_id, "fake.pdf", b"MZ\x90\x00 executable").status_code == 415
    assert _upload(test_client, project_id, "model.ifc", PDF_BYTES).status_code == 415
    assert state.scanned == []


def test_scanner_down_fails_closed_when_configured(
    upload_client, tenant_connection, monkeypatch: pytest.MonkeyPatch  # noqa: ANN001
) -> None:
    test_client, project_id, files_dir, _state = upload_client
    monkeypatch.setattr(settings, "CLAMAV_PORT", unused_port())
    monkeypatch.setattr(settings, "UPLOAD_SCAN_ON_ERROR", "reject")

    response = _upload(test_client, project_id, "report.pdf", PDF_BYTES)

    assert response.status_code == 503
    assert "unavailable" in response.json()["detail"]
    assert not files_dir.exists() or list(files_dir.iterdir()) == []
    [event] = _upload_events(tenant_connection)
    assert (event["outcome"], event["details"]["reason"]) == ("denied", "scanner_unavailable")


def test_scanner_down_fails_closed_by_default_in_prod(upload_client, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN001
    test_client, project_id, _files_dir, state = upload_client
    state.mode = "hang"
    monkeypatch.setattr(settings, "CLAMAV_TIMEOUT_SECONDS", 0.5)
    monkeypatch.setattr(settings, "ENVIRONMENT", "prod")  # UPLOAD_SCAN_ON_ERROR=auto

    assert _upload(test_client, project_id, "report.pdf", PDF_BYTES).status_code == 503


def test_scanner_down_accepts_unscanned_in_dev(
    upload_client, tenant_connection, monkeypatch: pytest.MonkeyPatch  # noqa: ANN001
) -> None:
    test_client, project_id, _files_dir, _state = upload_client
    monkeypatch.setattr(settings, "CLAMAV_PORT", unused_port())  # UPLOAD_SCAN_ON_ERROR=auto, ENVIRONMENT=test

    response = _upload(test_client, project_id, "report.pdf", PDF_BYTES)

    assert response.status_code == 201
    [event] = _upload_events(tenant_connection)
    assert (event["outcome"], event["details"]["scan"]) == ("allowed", "unscanned")


def test_scan_disabled_records_not_scanned(upload_client, tenant_connection, monkeypatch) -> None:  # noqa: ANN001
    test_client, project_id, _files_dir, state = upload_client
    monkeypatch.setattr(settings, "UPLOAD_SCAN", "none")

    assert _upload(test_client, project_id, "report.pdf", PDF_BYTES + MALWARE_MARKER).status_code == 201
    assert state.scanned == []
    [event] = _upload_events(tenant_connection)
    assert event["details"]["scan"] == "not_scanned"


@pytest.mark.skipif(not os.getenv("TEST_CLAMAV_HOST"), reason="set TEST_CLAMAV_HOST to test against a real clamd")
def test_real_clamd_detects_eicar(tmp_path) -> None:  # noqa: ANN001
    # Built at runtime so the test source itself is not flagged by antivirus software.
    eicar = b"X5O!P%@AP[4\\PZX54(P^)7CC)7}$" + b"EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*"
    scanner = ClamdScanner(os.environ["TEST_CLAMAV_HOST"], int(os.getenv("TEST_CLAMAV_PORT", "3310")), 30)
    infected, clean = tmp_path / "eicar.com", tmp_path / "clean.pdf"
    infected.write_bytes(eicar)
    clean.write_bytes(PDF_BYTES)

    assert asyncio.run(scanner.ping())
    assert asyncio.run(scanner.scan(clean)).clean
    verdict = asyncio.run(scanner.scan(infected))
    infected.unlink()
    assert not verdict.clean and "Eicar" in (verdict.signature or "")
