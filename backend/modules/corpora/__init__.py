"""Corpora module: tenant-scoped licensed corpora, "bring your own norms" (ticket #85).

A tenant uploads norms it holds a licence for (DTU, Eurocodes, DIN, label referentials) into
corpora it owns; a project enables the corpora its assistant may retrieve from. Off by default:
a tenant admin enables it (Administration > Modules). While the module is disabled its routes
answer 404 and `vector_search` ignores corpora (the data is kept).

Retrieval is an extension of the core `vector_search` tool and grounded fallback
(`backend.rag.tooling.search_project_chunks`), not a separate tool: the model cannot choose
which corpora it searches; the server derives them from `project_corpora`.
"""

from __future__ import annotations

from backend.api.routes.corpora import project_router, router
from backend.modules.base import ModuleSpec

MODULE_KEY = "corpora"

MODULE = ModuleSpec(
    key=MODULE_KEY,
    name="Licensed corpora",
    version="1.0.0",
    description="Tenant-owned licensed norms corpora (DTU, Eurocodes, DIN, labels) searchable by enabled projects.",
    default_enabled=False,
    depends_on=("core",),
    routers=(router, project_router),
)
