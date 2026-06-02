"""Unit tests for Geoportail API connector."""

from __future__ import annotations

import json
from urllib.error import HTTPError

from backend.core.types import SourceType
from backend.pipeline.connectors.geoportail_connector import GeoportailConnector


class _FakeResponse:
    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def read(self) -> bytes:
        return json.dumps(self._payload).encode("utf-8")

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:  # noqa: ANN001
        return None


def _queue_urlopen(*payloads: dict):
    queue = list(payloads)

    def _fake_urlopen(*_args, **_kwargs):
        if not queue:
            msg = "No more fake payloads available."
            raise AssertionError(msg)
        return _FakeResponse(queue.pop(0))

    return _fake_urlopen


def test_geoportail_connector_success(monkeypatch) -> None:
    """Geoportail connector should return coordinates + cadastre + parcel geometry."""
    geocode_payload = {
        "count": 1,
        "results": [
            {
                "address": "12, Avenue de la Gare 1610 Luxembourg",
                "accuracy": 8,
                "ratio": 1.0,
                "geomlonlat": {"coordinates": [6.133074868, 49.604090295]},
                "parcel": {"key": "075D00142001319", "label": "Luxembourg, Basse Pétrusse(D), 142 / 1319"},
            }
        ],
    }
    parcel_payload = {
        "features": [
            {
                "id": "075D00142001319",
                "properties": {"objectid": 573958, "k_code_nature": 5025},
                "geometry": {
                    "type": "Polygon",
                    "coordinates": [
                        [
                            [6.133178479126449, 49.60412374438451],
                            [6.133150557143427, 49.60403024764559],
                            [6.132932189549428, 49.604056868502056],
                            [6.132520827797754, 49.60410764405824],
                            [6.132532471928108, 49.60413932107854],
                            [6.1325377801016625, 49.604157034959],
                            [6.132551155450961, 49.604201663146846],
                            [6.132960346101831, 49.604150671057006],
                            [6.133178479126449, 49.60412374438451],
                        ]
                    ],
                },
            }
        ]
    }
    monkeypatch.setattr(
        "backend.pipeline.connectors.geoportail_connector.urlopen",
        _queue_urlopen(geocode_payload, parcel_payload),
    )

    result = GeoportailConnector("12 rue de la Gare Luxembourg").run()
    assert result.status == "success"
    assert len(result.chunks) == 1
    metadata = result.chunks[0].metadata
    assert metadata["cadastral_reference"] == "075D00142001319"
    assert metadata["coordinates"] == [6.133074868, 49.604090295]
    assert metadata["parcel_objectid"] == 573958
    assert metadata["parcel_nature_code"] == 5025
    assert isinstance(metadata["surface_m2"], float)
    assert metadata["surface_m2"] > 0
    assert result.chunks[0].source_type == SourceType.API
    assert "coordinates: 49.604090295, 6.133074868" in result.chunks[0].text


def test_geoportail_connector_not_found(monkeypatch) -> None:
    """Connector should return invalid when no address match is found."""
    monkeypatch.setattr(
        "backend.pipeline.connectors.geoportail_connector.urlopen",
        _queue_urlopen({"count": 0, "results": []}),
    )

    result = GeoportailConnector("unknown address").run()
    assert result.status == "invalid"
    assert result.validation.errors


def test_geoportail_connector_warns_on_multiple_matches(monkeypatch) -> None:
    """Connector should keep first geocode result and warn when multiple matches exist."""
    payload = {
        "count": 2,
        "results": [
            {
                "address": "12, Avenue de la Gare 1610 Luxembourg",
                "geomlonlat": {"coordinates": [6.13, 49.60]},
                "parcel": {"key": "075D00142001319"},
            },
            {
                "address": "12, Rue de la Gare 4460 Belvaux",
                "geomlonlat": {"coordinates": [5.94, 49.51]},
            },
        ],
    }
    monkeypatch.setattr(
        "backend.pipeline.connectors.geoportail_connector.urlopen",
        _queue_urlopen(payload, {"features": []}),
    )

    result = GeoportailConnector("12 rue de la Gare Luxembourg").run()
    assert result.status == "success"
    assert result.validation.warnings
    assert any("only the first match was used" in warning for warning in result.validation.warnings)


def test_geoportail_connector_http_error_returns_invalid(monkeypatch) -> None:
    """HTTP errors should be surfaced as validation errors, not hard crashes."""

    def _raise_http_error(*_args, **_kwargs):
        raise HTTPError(url="http://test", code=503, msg="Service Unavailable", hdrs=None, fp=None)

    monkeypatch.setattr("backend.pipeline.connectors.geoportail_connector.urlopen", _raise_http_error)

    result = GeoportailConnector("downstream outage").run()
    assert result.status == "invalid"
    assert any("Geoportail geocode HTTP error 503" in error for error in result.validation.errors)


def test_geoportail_connector_payload_uses_geocode_fields() -> None:
    """Geoportail request payload should target geocode query params."""
    payload = GeoportailConnector("10 rue de l'Alzette").request_payload()
    assert payload["queryString"] == "10 rue de l'Alzette"
    assert payload["returnParcelInfo"] == "true"


def test_geoportail_extract_success_has_consistent_api_error_key(monkeypatch) -> None:
    """extract() should always include api_error key, None on success."""
    geocode_payload = {
        "count": 1,
        "results": [{"address": "x", "geomlonlat": {"coordinates": [1.0, 2.0]}, "parcel": {"key": "001A00001005157"}}],
    }
    parcel_payload = {"features": [{"id": "001A00001005157", "properties": {}, "geometry": {"coordinates": []}}]}
    monkeypatch.setattr(
        "backend.pipeline.connectors.geoportail_connector.urlopen",
        _queue_urlopen(geocode_payload, parcel_payload),
    )
    raw = GeoportailConnector("consistent-shape").extract()
    assert "api_error" in raw
    assert raw["api_error"] is None
    assert "warnings" in raw


def test_geoportail_sanitizer_preserves_accents() -> None:
    """Accentuated letters should be preserved in sanitized address terms."""
    sanitized = GeoportailConnector._sanitize_free_text("12, rue de l'Église à Luxembourg")
    assert "Église à Luxembourg" in sanitized


def test_geoportail_polygon_coordinates_and_unknown_fields(monkeypatch) -> None:
    """Point coordinates should render correctly and nullable values as 'unknown'."""
    geocode_payload = {
        "count": 1,
        "results": [{"address": "No parcel", "geomlonlat": {"coordinates": [6.1301, 49.6102]}}],
    }
    monkeypatch.setattr(
        "backend.pipeline.connectors.geoportail_connector.urlopen",
        _queue_urlopen(geocode_payload),
    )

    result = GeoportailConnector("polygon case").run()
    assert result.status == "success"
    text = result.chunks[0].text
    assert "coordinates: 49.6102, 6.1301" in text
    assert "None" not in text
    assert "unknown" in text


def test_geoportail_parse_parcel_key() -> None:
    """Parcel key parser should split cadastral components properly."""
    parsed = GeoportailConnector._parse_parcel_key("075D00142001319")
    assert parsed == (75, "D", 142, 1319)


def test_geoportail_surface_estimation_for_polygon() -> None:
    """Surface estimator should produce a positive value for valid polygons."""
    coordinates = [
        [
            [6.133178479126449, 49.60412374438451],
            [6.133150557143427, 49.60403024764559],
            [6.132932189549428, 49.604056868502056],
            [6.132520827797754, 49.60410764405824],
            [6.132532471928108, 49.60413932107854],
            [6.1325377801016625, 49.604157034959],
            [6.132551155450961, 49.604201663146846],
            [6.132960346101831, 49.604150671057006],
            [6.133178479126449, 49.60412374438451],
        ]
    ]
    area = GeoportailConnector._compute_polygon_surface_m2(coordinates)
    assert isinstance(area, float)
    assert area > 0
