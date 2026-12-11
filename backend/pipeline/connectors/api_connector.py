"""Base classes for API-backed data connectors."""

from __future__ import annotations

from abc import ABC
from typing import Any

from backend.core.types import SourceType
from backend.pipeline.connectors.base import DataConnector


class APIConnector(DataConnector, ABC):
    """Abstract base for connectors that query remote HTTP APIs."""

    source_type = SourceType.API

    def __init__(self, source_id: str) -> None:
        super().__init__(source_id=source_id)

    def request_payload(self) -> dict[str, Any]:
        """Optional helper for subclasses building request parameters."""
        return {}
