"""Geoportail Luxembourg connector for per-building enrichment by address."""

from __future__ import annotations

import json
import math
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
    """Query Geoportail APIs and extract cadastral metadata for an address."""

    source_type = SourceType.API

    def __init__(
        self,
        address: str,
        geocode_url: str | None = None,
        parcels_url: str | None = None,
    ) -> None:
        """Initialize connector for one address lookup against Geoportail APIs."""
        super().__init__(source_id=f"geoportail:{address}")
        self.address = address
        self.geocode_url = geocode_url or settings.GEOPORTAIL_GEOCODE_URL
        self.parcels_url = parcels_url or settings.GEOPORTAIL_PARCELS_URL

    def request_payload(self) -> dict[str, Any]:
        return {
            "queryString": self._sanitize_free_text(self.address),
            "returnParcelInfo": "true",
        }

    def extract(self) -> dict[str, Any]:
        warnings: list[str] = []
        try:
            geocode_payload = self._fetch_json(self.geocode_url, self.request_payload())
        except HTTPError as exc:
            return {
                "building": {},
                "match_count": 0,
                "api_error": f"Geoportail geocode HTTP error {exc.code}: {exc.reason}",
            }
        except URLError as exc:
            return {
                "building": {},
                "match_count": 0,
                "api_error": f"Geoportail geocode network error: {exc.reason}",
            }
        except json.JSONDecodeError:
            return {
                "building": {},
                "match_count": 0,
                "api_error": "Geoportail geocode returned invalid JSON.",
            }

        results = geocode_payload.get("results", [])
        if not isinstance(results, list):
            results = []
        count_raw = geocode_payload.get("count")
        match_count = int(count_raw) if isinstance(count_raw, (int, float)) else len(results)

        record: dict[str, Any] = {}
        if results:
            candidate = results[0] if isinstance(results[0], dict) else {}
            geomlonlat = candidate.get("geomlonlat") if isinstance(candidate.get("geomlonlat"), dict) else {}
            coordinates = geomlonlat.get("coordinates")
            parcel_info = candidate.get("parcel") if isinstance(candidate.get("parcel"), dict) else {}
            parcel_key_raw = parcel_info.get("key")
            parcel_key = str(parcel_key_raw).strip() if parcel_key_raw is not None else None
            parcel_label = parcel_info.get("label")

            record = {
                "address": candidate.get("address") or candidate.get("name") or self.address,
                "usage": None,
                "surface_m2": None,
                "coordinates": coordinates,
                "cadastral_reference": parcel_key,
                "year_built": None,
                "parcel_key": parcel_key,
                "parcel_label": parcel_label,
                "parcel_objectid": None,
                "parcel_nature_code": None,
                "parcel_geometry": None,
                "geocode_accuracy": candidate.get("accuracy"),
                "geocode_ratio": candidate.get("ratio"),
            }

            parsed_parcel = self._parse_parcel_key(parcel_key) if parcel_key else None
            if parcel_key and parsed_parcel:
                kg, section, principal_number, secondary_number = parsed_parcel
                parcel_params = {
                    "f": "json",
                    "k_katastergemeinde": kg,
                    "k_sektion": section,
                    "k_hauptnummer": principal_number,
                    "k_zweitnummer": secondary_number,
                    "limit": 1,
                }
                try:
                    parcel_payload = self._fetch_json(self.parcels_url, parcel_params)
                    features = parcel_payload.get("features", [])
                    if isinstance(features, list) and features:
                        feature = features[0] if isinstance(features[0], dict) else {}
                        properties = feature.get("properties", {}) if isinstance(feature.get("properties"), dict) else {}
                        geometry = feature.get("geometry", {}) if isinstance(feature.get("geometry"), dict) else {}
                        parcel_geometry = geometry.get("coordinates")
                        record["cadastral_reference"] = feature.get("id") or parcel_key
                        record["parcel_objectid"] = properties.get("objectid")
                        record["parcel_nature_code"] = properties.get("k_code_nature")
                        record["usage"] = properties.get("k_code_nature")
                        record["parcel_geometry"] = parcel_geometry
                        record["surface_m2"] = self._compute_polygon_surface_m2(parcel_geometry)
                    else:
                        warnings.append(f"No parcel polygon found for cadastral reference: {parcel_key}.")
                except HTTPError as exc:
                    warnings.append(f"Geoportail parcels HTTP error {exc.code}: {exc.reason}.")
                except URLError as exc:
                    warnings.append(f"Geoportail parcels network error: {exc.reason}.")
                except json.JSONDecodeError:
                    warnings.append("Geoportail parcels returned invalid JSON.")
            elif parcel_key:
                warnings.append(f"Unable to parse cadastral reference format: {parcel_key}.")
            else:
                warnings.append("No cadastral reference returned by geocode API.")

        return {
            "building": record,
            "match_count": match_count,
            "api_error": None,
            "warnings": warnings,
        }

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
        raw_warnings = raw.get("warnings", [])
        if isinstance(raw_warnings, list):
            warnings.extend(str(item) for item in raw_warnings if str(item).strip())
        if match_count > 1:
            warnings.append(
                f"{match_count} buildings matched address '{self.address}'; only the first match was used."
            )

        has_cadastre = bool(building.get("cadastral_reference"))
        has_geometry = building.get("parcel_geometry") is not None
        return ValidationReport(
            is_valid=True,
            errors=[],
            warnings=warnings,
            stats={
                "matches": match_count or 1,
                "has_cadastral_reference": has_cadastre,
                "has_parcel_geometry": has_geometry,
            },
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
    def _sanitize_free_text(value: str) -> str:
        """Sanitize user text for safe query-string usage while preserving accents."""
        cleaned = re.sub(r"[^0-9A-Za-zÀ-ÖØ-öø-ÿ\s,.'/\-]", " ", value)
        return re.sub(r"\s+", " ", cleaned).strip()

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
    def _parse_parcel_key(parcel_key: str) -> tuple[int, str, int, int] | None:
        """Parse cadastral key like `075D00142001319` into parcel query parameters."""
        match = re.match(r"^(\d{3})([A-Z])(\d{5})(\d{6})$", parcel_key.strip().upper())
        if not match:
            return None
        return int(match.group(1)), match.group(2), int(match.group(3)), int(match.group(4))

    @staticmethod
    def _is_lon_lat_pair(value: Any) -> bool:
        return (
            isinstance(value, (list, tuple))
            and len(value) >= 2
            and isinstance(value[0], (int, float))
            and isinstance(value[1], (int, float))
        )

    @classmethod
    def _extract_outer_ring(cls, coordinates: Any) -> list[list[float]] | None:
        """Extract the outer ring from Polygon or MultiPolygon GeoJSON coordinates."""
        if not isinstance(coordinates, (list, tuple)) or not coordinates:
            return None

        # Polygon: [[[lon, lat], ...], ...]
        polygon_candidate = coordinates[0]
        if isinstance(polygon_candidate, (list, tuple)) and polygon_candidate:
            first = polygon_candidate[0]
            if cls._is_lon_lat_pair(first):
                return [[float(pt[0]), float(pt[1])] for pt in polygon_candidate if cls._is_lon_lat_pair(pt)]

        # MultiPolygon: [[[[lon, lat], ...], ...], ...]
        multipolygon_candidate = coordinates[0]
        if isinstance(multipolygon_candidate, (list, tuple)) and multipolygon_candidate:
            ring_candidate = multipolygon_candidate[0]
            if isinstance(ring_candidate, (list, tuple)) and ring_candidate and cls._is_lon_lat_pair(ring_candidate[0]):
                return [[float(pt[0]), float(pt[1])] for pt in ring_candidate if cls._is_lon_lat_pair(pt)]

        return None

    @classmethod
    def _compute_polygon_surface_m2(cls, coordinates: Any) -> float | None:
        """Approximate parcel surface in square meters from WGS84 coordinates."""
        ring = cls._extract_outer_ring(coordinates)
        if not ring or len(ring) < 3:
            return None

        earth_radius_m = 6_378_137.0
        mean_lat_rad = math.radians(sum(point[1] for point in ring) / len(ring))
        mean_lon_rad = math.radians(sum(point[0] for point in ring) / len(ring))

        xy: list[tuple[float, float]] = []
        for lon, lat in ring:
            lon_rad = math.radians(lon)
            lat_rad = math.radians(lat)
            x_coord = earth_radius_m * (lon_rad - mean_lon_rad) * math.cos(mean_lat_rad)
            y_coord = earth_radius_m * (lat_rad - mean_lat_rad)
            xy.append((x_coord, y_coord))

        area = 0.0
        for index, (x1, y1) in enumerate(xy):
            x2, y2 = xy[(index + 1) % len(xy)]
            area += (x1 * y2) - (x2 * y1)
        return abs(area) / 2.0

    def _fetch_json(self, base_url: str, params: dict[str, Any]) -> dict[str, Any]:
        query = urlencode(params)
        url = f"{base_url}?{query}"
        with urlopen(url, timeout=settings.GEOPORTAIL_TIMEOUT_SECONDS) as response:  # noqa: S310
            return json.loads(response.read().decode(_TEXT_ENCODING))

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
