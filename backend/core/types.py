"""Core shared type definitions."""

from __future__ import annotations

from enum import Enum


class SourceType(str, Enum):
    """Supported source file types for ingestion."""

    UNKNOWN = "unknown"
    PDF = "pdf"
    IFC = "ifc"
    API = "api"
