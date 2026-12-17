"""Core module: projects, members, files (PDF and IFC ingestion), chat, access and tenant admin.

Always enabled. Its agent tools are the generic ones (`vector_search`, `sql_query`).
"""

from __future__ import annotations

from pathlib import Path

from backend.api.routes.admin import router as admin_router
from backend.api.routes.chat import router as chat_router
from backend.api.routes.files import router as files_router
from backend.api.routes.me import router as me_router
from backend.api.routes.members import router as members_router
from backend.api.routes.modules import router as modules_router
from backend.api.routes.projects import router as projects_router
from backend.core.types import SourceType
from backend.modules.base import ModuleSpec, ToolSpec
from backend.modules.core.tools import sql_query_tool, vector_search_tool
from backend.pipeline.connectors.base import DataConnector
from backend.pipeline.connectors.ifc_connector import IFCConnector
from backend.pipeline.connectors.pdf_connector import PDFConnector


def _require_path(file_path: Path | None, label: str) -> Path:
    if file_path is None:
        raise ValueError(f"file_path is required for {label} ingestion.")
    return file_path


def pdf_connector(*, file_path: Path | None = None, address: str | None = None) -> DataConnector:
    return PDFConnector(file_path=_require_path(file_path, "PDF"))


def ifc_connector(*, file_path: Path | None = None, address: str | None = None) -> DataConnector:
    return IFCConnector(file_path=_require_path(file_path, "IFC"))


MODULE = ModuleSpec(
    key="core",
    name="Core",
    version="1.0.0",
    description="Projects, members, file ingestion (PDF, IFC), assistant chat and tenant administration.",
    core=True,
    default_enabled=True,
    routers=(
        me_router,
        projects_router,
        members_router,
        files_router,
        chat_router,
        modules_router,
        admin_router,
    ),
    tools=(
        ToolSpec(
            name="vector_search",
            description="Semantic search over the project's chunks.",
            permissions=("chat.ask",),
            factory=vector_search_tool,
        ),
        ToolSpec(
            name="sql_query",
            description="Structured project metrics (areas, volumes, years, address).",
            permissions=("chat.ask",),
            factory=sql_query_tool,
        ),
    ),
    connectors={SourceType.PDF: pdf_connector, SourceType.IFC: ifc_connector},
)
