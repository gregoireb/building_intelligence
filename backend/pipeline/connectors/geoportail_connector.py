"""Geoportail Luxembourg connector for per-building enrichment by address."""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import urlopen

from backend.core.config import settings
from backend.core.types import SourceType
from backend.pipeline.connectors.api_connector import APIConnector
from backend.pipeline.connectors.base import Chunk, ValidationReport

_TEXT_ENCODING = "utf-8"


class GeoportailConnector(APIConnector):
    """Query geoportail.lu WFS API and extract core building metadata."""

    source_type = SourceType.API

    def __init__(self, address: str, typename: str | None = None) -> None:
        """Initialize connector for one address lookup against geoportail WFS."""
        super().__init__(source_id=f"geoportail:{address}")
        self.address = address
        self.typename = typename or settings.GEOPORTAIL_WFS_TYPENAME

    def request_payload(self) -> dict[str, Any]:
        safe_address = self._sanitize_cql_like_term(self.address)
        return {
            "SERVICE": "WFS",
            "VERSION": "1.1.0",
            "REQUEST": "GetFeature",
            "TYPENAME": self.typename,
            "OUTPUTFORMAT": "application/json",
            "CQL_FILTER": f"strToLowerCase(adresse) like '%{safe_address.lower()}%'",
            "MAXFEATURES": settings.GEOPORTAIL_MAX_FEATURES,
        }

    def extract(self) -> dict[str, Any]:
        params = urlencode(self.request_payload())
        url = f"{settings.GEOPORTAIL_WFS_URL}?{params}"
        try:
            with urlopen(url, timeout=settings.GEOPORTAIL_TIMEOUT_SECONDS) as response:  # noqa: S310
                payload = json.loads(response.read().decode(_TEXT_ENCODING))
        except HTTPError as exc:
            return {
                "building": {},
                "match_count": 0,
                "api_error": f"Geoportail HTTP error {exc.code}: {exc.reason}",
            }
        except URLError as exc:
            return {
                "building": {},
                "match_count": 0,
                "api_error": f"Geoportail network error: {exc.reason}",
            }
        except json.JSONDecodeError:
            return {
                "building": {},
                "match_count": 0,
                "api_error": "Geoportail returned invalid JSON.",
            }

        features = payload.get("features", [])
        match_count = len(features)
        record: dict[str, Any] = {}
        if features:
            properties = features[0].get("properties", {}) or {}
            geometry = features[0].get("geometry", {}) or {}
            record = {
                "address": self.address,
                "usage": properties.get("usage") or properties.get("affectation"),
                "surface_m2": properties.get("surface") or properties.get("surf_bat"),
                "coordinates": geometry.get("coordinates"),
                "cadastral_reference": properties.get("cadastre") or properties.get("reference"),
                "year_built": properties.get("annee_construction") or properties.get("year_built"),
            }
        return {"building": record, "match_count": match_count, "api_error": None}

    def validate(self, raw: dict[str, Any]) -> ValidationReport:
        api_error = raw.get("api_error")
        if api_error:
            return ValidationReport(
                is_valid=False,
                errors=[str(api_error)],
                warnings=[],
                stats={"matches": 0},
            )

        building = raw.get("building", {})
        match_count = int(raw.get("match_count", 0))
        if not building:
            return ValidationReport(
                is_valid=False,
                errors=[f"No geoportail building found for address: {self.address}."],
                warnings=[],
                stats={"matches": 0},
            )

        warnings: list[str] = []
        if match_count > 1:
            warnings.append(
                f"{match_count} buildings matched address '{self.address}'; only the first match was used."
            )

        return ValidationReport(
            is_valid=True,
            errors=[],
            warnings=warnings,
            stats={"matches": match_count or 1},
        )

    def to_chunks(self, raw: dict[str, Any]) -> list[Chunk]:
        building = raw.get("building", {})
        if not building:
            return []

        address_text = self._format_field(building.get("address"))
        usage_text = self._format_field(building.get("usage"))
        surface_text = self._format_field(building.get("surface_m2"), unit="m2")
        cadastral_text = self._format_field(building.get("cadastral_reference"))
        year_built_text = self._format_field(building.get("year_built"))
        coordinates_text = self._format_coordinates(building.get("coordinates"))
        text = (
            f"Building at {address_text}; usage: {usage_text}; surface: {surface_text}; "
            f"cadastral reference: {cadastral_text}; year built: {year_built_text}; "
            f"coordinates: {coordinates_text}."
        )
        return [
            Chunk(
                text=text,
                source_type=self.source_type,
                source_id=self.source_id,
                metadata=building,
            )
        ]

    @staticmethod
    def _sanitize_cql_like_term(value: str) -> str:
        """Sanitize user text before injecting it into a CQL LIKE expression."""
        cleaned = re.sub(r"[^0-9A-Za-zÀ-ÖØ-öø-ÿ\s,.'/\-]", " ", value)
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
        return cleaned.replace("'", "''")

    @staticmethod
    def _format_coordinates(coordinates: Any) -> str:
        """Serialize Point or Polygon coordinates into a stable `lat, lon` string."""
        # Point: [lon, lat]
        if (
            isinstance(coordinates, (list, tuple))
            and len(coordinates) >= 2
            and isinstance(coordinates[0], (int, float))
            and isinstance(coordinates[1], (int, float))
        ):
            lon = float(coordinates[0])
            lat = float(coordinates[1])
            return f"{lat}, {lon}"

        # Polygon: [[[lon, lat], ...]]
        # MVP approximation: we use the first outer-ring vertex as a representative point.
        # This is not a geometric centroid and may be offset for large/irregular footprints.
        if (
            isinstance(coordinates, (list, tuple))
            and coordinates
            and isinstance(coordinates[0], (list, tuple))
            and coordinates[0]
            and isinstance(coordinates[0][0], (list, tuple))
            and len(coordinates[0][0]) >= 2
            and isinstance(coordinates[0][0][0], (int, float))
            and isinstance(coordinates[0][0][1], (int, float))
        ):
            lon = float(coordinates[0][0][0])
            lat = float(coordinates[0][0][1])
            return f"{lat}, {lon}"

        return "unknown"

    @staticmethod
    def _format_field(value: Any, unit: str | None = None) -> str:
        """Render nullable values safely for chunk text."""
        if value is None:
            return "unknown"
        if isinstance(value, str):
            candidate = value.strip()
            if not candidate:
                return "unknown"
            return candidate
        if isinstance(value, (int, float)):
            return f"{value} {unit}" if unit else str(value)
        return f"{value} {unit}" if unit else str(value)
