"""Module registry (ADR 0003, plan steps 14-16): manifests, validation, effective set, dispatch."""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from backend.core.types import SourceType
from backend.db.tenancy import TenantContext
from backend.modules import registry
from backend.modules.base import (
    ON_CHUNKS_PERSISTED,
    ON_PROJECT_CREATED,
    ChunksPersistedEvent,
    ModuleSpec,
    ProjectCreatedEvent,
    ToolSpec,
)
from backend.modules.carbon import hooks as carbon_hooks
from backend.pipeline.connectors.base import Chunk
from backend.pipeline.connectors.geoportail_connector import GeoportailConnector
from backend.pipeline.connectors.ifc_connector import IFCConnector
from backend.pipeline.connectors.pdf_connector import PDFConnector

TENANT = TenantContext(tenant_id=uuid4(), slug="t")


def _tool(name: str, *permissions: str) -> ToolSpec:
    return ToolSpec(
        name=name,
        description="",
        permissions=permissions or ("chat.ask",),
        factory=lambda ctx: None,
    )


@pytest.fixture()
def fake_modules(monkeypatch: pytest.MonkeyPatch):
    """core <- a <- b, plus c (off by default)."""
    modules = (
        ModuleSpec(key="core", name="Core", version="1", core=True),
        ModuleSpec(
            key="a", name="A", version="1", default_enabled=True, depends_on=("core",)
        ),
        ModuleSpec(
            key="b", name="B", version="1", default_enabled=True, depends_on=("a",)
        ),
        ModuleSpec(key="c", name="C", version="1"),
    )
    registry.validate(modules)
    monkeypatch.setattr(registry, "get_modules", lambda: modules)
    return modules


# --------------------------------------------------------------------------- manifests


def test_shipped_modules() -> None:
    modules = registry.get_modules()
    assert [m.key for m in modules] == ["core", "carbon", "cadastre", "corpora"]
    assert [m.key for m in modules if m.core] == ["core"]
    # No behaviour change by default; licensed corpora are opt-in per tenant.
    assert [m.key for m in modules if not m.default_enabled] == ["corpora"]
    assert registry.get_module("corpora").tools == ()  # extends vector_search, no own tool
    assert [t.name for t in registry.tool_specs(None)] == [
        "vector_search",
        "sql_query",
        "carbon_summary",
    ]
    assert registry.get_module("carbon").tools[0].permissions == (
        "chat.ask",
        "carbon.read",
    )
    assert set(registry.get_module("carbon").hooks) == {ON_CHUNKS_PERSISTED}
    assert set(registry.get_module("cadastre").hooks) == {ON_PROJECT_CREATED}


def test_every_api_router_belongs_to_one_module() -> None:
    routers = [id(router) for m in registry.get_modules() for router in m.routers]
    assert len(routers) == len(set(routers))
    assert "/api/v1/projects/{project_id}/carbon" in [
        r.prefix for r in registry.get_module("carbon").routers
    ]
    assert "/api/v1/projects/{project_id}/cadastre" in [
        r.prefix for r in registry.get_module("cadastre").routers
    ]


@pytest.mark.parametrize(
    ("modules", "message"),
    [
        (
            (
                ModuleSpec(key="x", name="X", version="1"),
                ModuleSpec(key="x", name="X", version="1"),
            ),
            "Duplicate module",
        ),
        ((ModuleSpec(key="Bad-Key", name="X", version="1"),), "Invalid module key"),
        (
            (ModuleSpec(key="x", name="X", version="1", depends_on=("y",)),),
            "depends on",
        ),
        (
            (
                ModuleSpec(key="x", name="X", version="1", tools=(_tool("t"),)),
                ModuleSpec(key="y", name="Y", version="1", tools=(_tool("t"),)),
            ),
            "Duplicate agent tool",
        ),
        (
            (
                ModuleSpec(
                    key="x", name="X", version="1", tools=(_tool("t", "nope.read"),)
                ),
            ),
            "unknown or no permissions",
        ),
        (
            (
                ModuleSpec(
                    key="x",
                    name="X",
                    version="1",
                    connectors={SourceType.PDF: PDFConnector},
                ),
                ModuleSpec(
                    key="y",
                    name="Y",
                    version="1",
                    connectors={SourceType.PDF: PDFConnector},
                ),
            ),
            "connector",
        ),
        (
            (ModuleSpec(key="x", name="X", version="1", hooks={"on_whatever": print}),),
            "unknown hooks",
        ),
    ],
)
def test_validate_rejects_inconsistent_registries(
    modules: tuple[ModuleSpec, ...], message: str
) -> None:
    with pytest.raises(registry.RegistryError, match=message):
        registry.validate(modules)


# --------------------------------------------------------------------------- enablement


def test_effective_modules_defaults_overrides_and_dependencies(fake_modules) -> None:  # noqa: ANN001
    assert registry.effective_modules({}) == {"core", "a", "b"}
    assert registry.effective_modules({"c": True}) == {"core", "a", "b", "c"}
    assert registry.effective_modules({"b": False}) == {"core", "a"}
    # A module whose dependency is off is off too; core cannot be switched off by a row.
    assert registry.effective_modules({"a": False, "core": False}) == {"core"}
    assert registry.effective_modules({"gone": True}) == {"core", "a", "b"}


def test_check_toggle(fake_modules) -> None:  # noqa: ANN001
    current = frozenset({"core", "a", "b"})
    with pytest.raises(registry.CoreModuleError):
        registry.check_toggle("core", False, current)
    assert registry.check_toggle("core", True, current).key == "core"
    with pytest.raises(registry.UnknownModuleError):
        registry.check_toggle("nope", True, current)
    with pytest.raises(registry.ModuleDependencyError, match="Disable b before 'a'"):
        registry.check_toggle("a", False, current)
    with pytest.raises(registry.ModuleDependencyError, match="Enable a before 'b'"):
        registry.check_toggle("b", True, frozenset({"core"}))
    assert registry.check_toggle("b", False, current).key == "b"


# --------------------------------------------------------------------------- tools, connectors


def test_tools_follow_enabled_modules() -> None:
    assert [t.name for t in registry.tool_specs({"core"})] == [
        "vector_search",
        "sql_query",
    ]
    assert [t.name for t in registry.tool_specs({"core", "carbon"})][
        -1
    ] == "carbon_summary"


def test_connectors_follow_enabled_modules(tmp_path: Path) -> None:
    pdf = registry.connector_factory(SourceType.PDF, {"core"})(
        file_path=tmp_path / "a.pdf", address=None
    )
    ifc = registry.connector_factory(SourceType.IFC, {"core"})(
        file_path=tmp_path / "a.ifc", address=None
    )
    api = registry.connector_factory(SourceType.API, {"core", "cadastre"})(
        file_path=None, address=" 1 Rue A "
    )
    assert (
        isinstance(pdf, PDFConnector)
        and isinstance(ifc, IFCConnector)
        and isinstance(api, GeoportailConnector)
    )
    with pytest.raises(ValueError, match="Unsupported source type: api"):
        registry.connector_factory(SourceType.API, {"core", "carbon"})
    with pytest.raises(ValueError, match="address is required"):
        registry.connector_factory(SourceType.API, None)(file_path=None, address=" ")
    with pytest.raises(ValueError, match="file_path is required for PDF"):
        registry.connector_factory(SourceType.PDF, None)(file_path=None, address=None)


# --------------------------------------------------------------------------- hooks


def test_project_created_hooks_run_for_enabled_modules_and_never_raise(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    calls: list[str] = []

    def _boom(event: ProjectCreatedEvent) -> None:
        calls.append("a")
        raise RuntimeError("geoportail down")

    modules = (
        ModuleSpec(key="core", name="Core", version="1", core=True),
        ModuleSpec(key="a", name="A", version="1", hooks={ON_PROJECT_CREATED: _boom}),
        ModuleSpec(
            key="b",
            name="B",
            version="1",
            hooks={ON_PROJECT_CREATED: lambda e: calls.append("b")},
        ),
    )
    monkeypatch.setattr(registry, "get_modules", lambda: modules)
    event = ProjectCreatedEvent(
        conn=None, tenant=TENANT, project_id=1, address="x", defer=lambda *a: None
    )
    with caplog.at_level(logging.ERROR):
        registry.dispatch_project_created(event, {"core", "a", "b"})
    assert calls == ["a", "b"]
    assert "on_project_created failed" in caplog.text
    calls.clear()
    registry.dispatch_project_created(event, {"core", "b"})
    assert calls == ["b"]


def test_cadastre_hook_enriches_and_defers_embedding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from backend.modules.cadastre import hooks

    seen: list[tuple] = []
    monkeypatch.setattr(
        hooks,
        "ingest_project_address",
        lambda **kw: (
            seen.append(("ingest", kw["address"]))
            or {"status": "success", "chunk_count": 2}
        ),
    )
    deferred: list[tuple] = []
    event = ProjectCreatedEvent(
        conn=None,
        tenant=TENANT,
        project_id=7,
        address="1 Rue A",
        defer=lambda f, *a: deferred.append((f, a)),
    )
    registry.dispatch_project_created(event, {"core", "cadastre"})
    assert seen == [("ingest", "1 Rue A")]
    assert deferred == [(hooks.embed_project_address_chunks, (TENANT, 7))]

    seen.clear()
    registry.dispatch_project_created(event, {"core", "carbon"})  # cadastre disabled
    registry.dispatch_project_created(
        ProjectCreatedEvent(
            conn=None, tenant=TENANT, project_id=8, address=" ", defer=print
        ),
        {"core", "cadastre"},
    )
    assert seen == []


def test_carbon_hook_only_for_ifc_and_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    inserted: list[dict] = []
    recalculated: list[list[int]] = []

    def _create(**kw):  # noqa: ANN003, ANN202
        inserted.append(kw)
        return len(inserted)

    monkeypatch.setattr(carbon_hooks, "create_carbon_report", _create)
    monkeypatch.setattr(carbon_hooks, "recalculate", lambda conn, report_ids: recalculated.append(list(report_ids)))
    chunks = [
        Chunk(
            text="wall",
            source_type=SourceType.IFC,
            source_id="w",
            metadata={"guid": "w", "ifc_type": "IfcWall", "volume_m3": 2, "materials": ["Concrete"]},
        ),
        Chunk(
            text="door",
            source_type=SourceType.IFC,
            source_id="d",
            metadata={"guid": "d", "ifc_type": "IfcDoor", "area_m2": 1.5},
        ),
        Chunk(text="not an element", source_type=SourceType.IFC, source_id="x", metadata={}),
    ]

    def _event(
        source_type: SourceType, file_id: int | None = 3
    ) -> ChunksPersistedEvent:
        return ChunksPersistedEvent(
            conn=SimpleNamespace(),
            tenant=TENANT,
            project_id=1,
            file_id=file_id,
            source_type=source_type,
            chunks=chunks,
        )

    registry.dispatch_chunks_persisted(_event(SourceType.IFC), {"core"})
    registry.dispatch_chunks_persisted(_event(SourceType.PDF), {"core", "carbon"})
    registry.dispatch_chunks_persisted(_event(SourceType.IFC, None), {"core", "carbon"})
    assert inserted == []
    registry.dispatch_chunks_persisted(_event(SourceType.IFC), {"core", "carbon"})
    # Quantities are stored per element (no carbon from the connector), then computed.
    assert [
        (r["material"], r["volume_m3"], r["area_m2"], r["ifc_type"], r["file_id"])
        for r in inserted
    ] == [("Concrete", 2.0, None, "IfcWall", 3), ("unknown", None, 1.5, "IfcDoor", 3)]
    assert recalculated == [[1, 2]]
