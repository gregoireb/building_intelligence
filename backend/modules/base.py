"""Module contract (ADR 0003): what a module declares and the context it receives.

A module is a feature owned end to end: its API routers, agent tools, ingestion connectors and
pipeline hooks. Modules are declared as `ModuleSpec`s and listed in `backend.modules.registry`;
each tenant enables the non-core ones it uses (`tenant_modules`, see `backend.db.modules`).

Pure declarations, no I/O: importing this file never imports a module's implementation.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from backend.core.types import SourceType

if TYPE_CHECKING:
    from fastapi import APIRouter
    from langchain_core.tools import BaseTool

    from backend.db.database import Connection
    from backend.db.tenancy import TenantContext
    from backend.pipeline.connectors.base import Chunk, DataConnector

# Hook points fired by the registry, for enabled modules only.
ON_PROJECT_CREATED = "on_project_created"
ON_CHUNKS_PERSISTED = "on_chunks_persisted"
HOOK_NAMES: frozenset[str] = frozenset({ON_PROJECT_CREATED, ON_CHUNKS_PERSISTED})


@dataclass(frozen=True, slots=True)
class ToolContext:
    """What an agent tool factory receives: the request's connection, tenant and project.

    The scope comes from the authenticated request only and is captured by the tool closure;
    it is never part of a tool's argument schema (ADR 0001, plan step 1).
    """

    conn: Connection
    tenant: TenantContext
    project_id: int
    # The tenant's enabled module keys (None: unknown, tools read them when they need them).
    modules: frozenset[str] | None = None


@dataclass(frozen=True, slots=True)
class ToolSpec:
    """One agent tool of a module.

    `permissions`: every one of them is required on the project for the tool to be offered to
    the model (ADR 0002: tools inherit their module's permissions).
    """

    name: str
    description: str
    permissions: tuple[str, ...]
    factory: Callable[[ToolContext], BaseTool]


@dataclass(frozen=True, slots=True)
class ProjectCreatedEvent:
    """`on_project_created`: fired after the project row committed, outside any transaction.

    `defer(func, *args)` schedules work after the response is sent (FastAPI background task).
    A failing hook is logged and never fails the project creation.
    """

    conn: Connection
    tenant: TenantContext
    project_id: int
    address: str | None
    defer: Callable[..., None]


@dataclass(frozen=True, slots=True)
class ChunksPersistedEvent:
    """`on_chunks_persisted`: fired inside the ingestion `tenant_tx` that stored the chunks.

    Hook writes commit or roll back with the chunks; an exception fails the ingestion.
    """

    conn: Connection
    tenant: TenantContext
    project_id: int
    file_id: int | None
    source_type: SourceType
    chunks: Sequence[Chunk]


# `factory(file_path=..., address=...)` builds the connector for one ingestion.
ConnectorFactory = Callable[..., "DataConnector"]
Hook = Callable[[Any], None]


@dataclass(frozen=True, slots=True)
class ModuleSpec:
    """A module manifest.

    - `core`: always enabled, cannot be disabled; its routes are never module-gated.
    - `default_enabled`: effective state for a tenant without a `tenant_modules` row.
    - `depends_on`: modules that must be enabled for this one to be enabled.
    - `routers`: mounted under `/api/v1` behind authentication; non-core routers answer 404 for
      tenants that have the module disabled.
    - `connectors`: ingestion connectors by source type (one module per source type).
    - `hooks`: hook name (`HOOK_NAMES`) -> callable receiving the matching event.
    - `migrations_dir`: reserved; schema migrations stay under `backend/db/migrations/core` for now.
    """

    key: str
    name: str
    version: str
    description: str = ""
    core: bool = False
    default_enabled: bool = False
    depends_on: tuple[str, ...] = ()
    routers: tuple[APIRouter, ...] = ()
    tools: tuple[ToolSpec, ...] = ()
    connectors: Mapping[SourceType, ConnectorFactory] = field(default_factory=dict)
    hooks: Mapping[str, Hook] = field(default_factory=dict)
    migrations_dir: Path | None = None
