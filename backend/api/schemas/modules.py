"""Pydantic schemas for modules and their per-tenant enablement (ADR 0003)."""

from __future__ import annotations

from pydantic import BaseModel, Field


class ModuleInfo(BaseModel):
    key: str
    name: str
    version: str
    description: str = ""
    core: bool = Field(description="Core modules are always enabled.")
    default_enabled: bool = Field(description="State for a tenant that never changed it.")
    depends_on: list[str] = Field(default_factory=list)
    enabled: bool = Field(description="Effective state for the current tenant.")
    tools: list[str] = Field(
        default_factory=list, description="Agent tools the module contributes."
    )


class ModuleToggle(BaseModel):
    enabled: bool
