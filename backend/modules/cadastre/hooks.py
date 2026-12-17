"""Cadastre hooks: Geoportail enrichment of new projects (moved from project creation, step 16)."""

from __future__ import annotations

import logging

from backend.db.database import get_db_connection
from backend.db.tenancy import TenantContext
from backend.modules.base import ProjectCreatedEvent
from backend.pipeline.orchestrator import embed_project_chunks, ingest_project_address

logger = logging.getLogger(__name__)


def embed_project_address_chunks(tenant: TenantContext, project_id: int) -> None:
    """Background job: embed the API chunks created during project creation.

    Receives the tenant explicitly (captured at enqueue time); the request is already over.
    """
    conn = get_db_connection()
    try:
        embed_project_chunks(project_id=project_id, conn=conn, tenant=tenant)
    except Exception as exc:  # noqa: BLE001 - a background job only logs
        logger.warning("Geoportail embedding failed for project %s: %s", project_id, exc)
    finally:
        conn.close()


def on_project_created(event: ProjectCreatedEvent) -> None:
    """Enrich a project that has an address from Geoportail, then embed the chunks in background.

    The Geoportail call runs outside any transaction; results persist in their own tenant
    transaction (`ingest_project_address`).
    """
    if not event.address or not event.address.strip():
        return
    result = ingest_project_address(
        project_id=event.project_id,
        address=event.address,
        conn=event.conn,
        tenant=event.tenant,
        embed_vectors=False,
    )
    if result.get("status") == "success" and int(result.get("chunk_count", 0)) > 0:
        event.defer(embed_project_address_chunks, event.tenant, event.project_id)
