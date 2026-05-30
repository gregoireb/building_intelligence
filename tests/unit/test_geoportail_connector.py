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


def test_geoportail_connector_success(monkeypatch) -> None:
    """Geoportail connector should produce one API chunk when a feature is found."""
    payload = {
        "features": [
            {
                "properties": {
                    "usage": "residential",
                    "surface": 182.3,
                    "cadastre": "A-1234/5678",
                    "annee_construction": 1968,
                },
                "geometry": {"coordinates": [6.13, 49.61]},
            }
        ]
    }
    monkeypatch.setattr(
        "backend.pipeline.connectors.geoportail_connector.urlopen",
        lambda *_args, **_kwargs: _FakeResponse(payload),
    )

    result = GeoportailConnector("10 rue de l'Alzette").run()
    assert result.status == "success"
    assert len(result.chunks) == 1
    assert result.chunks[0].metadata["cadastral_reference"] == "A-1234/5678"
    assert result.chunks[0].metadata["year_built"] == 1968
    assert result.chunks[0].source_type == SourceType.API
    assert "year built: 1968" in result.chunks[0].text
    assert "coordinates: 49.61, 6.13" in result.chunks[0].text


def test_geoportail_connector_not_found(monkeypatch) -> None:
    """Geoportail connector should return invalid when no feature matches the address."""
    monkeypatch.setattr(
        "backend.pipeline.connectors.geoportail_connector.urlopen",
        lambda *_args, **_kwargs: _FakeResponse({"features": []}),
    )

    result = GeoportailConnector("unknown address").run()
    assert result.status == "invalid"
    assert result.validation.errors


def test_geoportail_connector_warns_on_multiple_matches(monkeypatch) -> None:
    """Connector should keep first feature but warn when multiple buildings match."""
    payload = {
        "features": [
            {"properties": {"usage": "residential"}, "geometry": {"coordinates": [6.1, 49.6]}},
            {"properties": {"usage": "office"}, "geometry": {"coordinates": [6.2, 49.7]}},
        ]
    }
    monkeypatch.setattr(
        "backend.pipeline.connectors.geoportail_connector.urlopen",
        lambda *_args, **_kwargs: _FakeResponse(payload),
    )

    result = GeoportailConnector("multi").run()
    assert result.status == "success"
    assert result.validation.warnings
    assert "only the first match was used" in result.validation.warnings[0]


def test_geoportail_connector_http_error_returns_invalid(monkeypatch) -> None:
    """HTTP errors should be surfaced as validation errors, not hard crashes."""
    def _raise_http_error(*_args, **_kwargs):
        raise HTTPError(url="http://test", code=503, msg="Service Unavailable", hdrs=None, fp=None)

    monkeypatch.setattr("backend.pipeline.connectors.geoportail_connector.urlopen", _raise_http_error)

    result = GeoportailConnector("downstream outage").run()
    assert result.status == "invalid"
    assert any("Geoportail HTTP error 503" in error for error in result.validation.errors)


def test_geoportail_connector_payload_has_maxfeatures() -> None:
    """Geoportail request should cap matches to avoid unbounded feature returns."""
    payload = GeoportailConnector("10 rue de l'Alzette").request_payload()
    assert "MAXFEATURES" in payload
    assert int(payload["MAXFEATURES"]) >= 1


def test_geoportail_extract_success_has_consistent_api_error_key(monkeypatch) -> None:
    """extract() should always include api_error key, None on success."""
    payload = {"features": [{"properties": {}, "geometry": {"coordinates": [1.0, 2.0]}}]}
    monkeypatch.setattr(
        "backend.pipeline.connectors.geoportail_connector.urlopen",
        lambda *_args, **_kwargs: _FakeResponse(payload),
    )
    raw = GeoportailConnector("consistent-shape").extract()
    assert "api_error" in raw
    assert raw["api_error"] is None


def test_geoportail_sanitizer_preserves_accents() -> None:
    """Accentuated letters should be preserved in sanitized address terms."""
    sanitized = GeoportailConnector._sanitize_cql_like_term("12, rue de l'Église à Luxembourg")
    assert "Église à Luxembourg" in sanitized


def test_geoportail_polygon_coordinates_and_unknown_fields(monkeypatch) -> None:
    """Polygon coordinates should render as lat/lon and nullable fields as 'unknown'."""
    payload = {
        "features": [
            {
                "properties": {},
                "geometry": {
                    "coordinates": [
                        [[6.1301, 49.6102], [6.1310, 49.6105], [6.1301, 49.6102]],
                    ]
                },
            }
        ]
    }
    monkeypatch.setattr(
        "backend.pipeline.connectors.geoportail_connector.urlopen",
        lambda *_args, **_kwargs: _FakeResponse(payload),
    )

    result = GeoportailConnector("polygon case").run()
    assert result.status == "success"
    text = result.chunks[0].text
    assert "coordinates: 49.6102, 6.1301" in text
    assert "None" not in text
    assert "unknown" in text
