"""Carbon module: embodied carbon (A1-A3) per material from IFC quantities (CSRD ESRS E1-6)."""

from __future__ import annotations

from backend.api.routes.carbon import router as carbon_router
from backend.modules.base import ON_CHUNKS_PERSISTED, ModuleSpec, ToolSpec
from backend.modules.carbon.hooks import on_chunks_persisted
from backend.modules.carbon.tools import carbon_summary_tool

MODULE = ModuleSpec(
    key="carbon",
    name="Carbon",
    version="1.0.0",
    description="Embodied carbon estimates from IFC models, carbon dashboard and assistant tool.",
    default_enabled=True,
    depends_on=("core",),
    routers=(carbon_router,),
    tools=(
        ToolSpec(
            name="carbon_summary",
            description="Embodied carbon aggregated by material.",
            permissions=("chat.ask", "carbon.read"),
            factory=carbon_summary_tool,
        ),
    ),
    hooks={ON_CHUNKS_PERSISTED: on_chunks_persisted},
)
