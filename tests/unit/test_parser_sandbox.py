"""Unit tests for sandboxed parsing (backend/pipeline/sandbox.py).

The misbehaving connectors live in tests/unit/sandbox_connectors.py, which the child process
imports by name.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import time
from pathlib import Path

import pytest

from backend.core.config import settings
from backend.core.types import SourceType
from backend.eval.corpus import write_text_pdf
from backend.pipeline.connectors.base import ConnectorStatus, ExtractionResult, FileConnector, ValidationReport
from backend.pipeline.connectors.pdf_connector import PDFConnector
from backend.pipeline.sandbox import (
    SandboxError,
    connector_spec,
    decode_result,
    encode_result,
    run_connector,
    run_sandboxed,
)
from tests.unit import sandbox_connectors as fakes


@pytest.fixture()
def source(tmp_path: Path) -> Path:
    path = tmp_path / "input.pdf"
    path.write_text("file content")
    return path


def _run(connector, timeout: float = 60) -> ExtractionResult:
    return asyncio.run(run_sandboxed(connector, timeout))


def test_result_crosses_the_boundary_and_stdout_noise_is_ignored(source: Path, monkeypatch) -> None:
    monkeypatch.setattr(settings, "CHUNK_SIZE", 321)
    monkeypatch.setattr(settings, "OCR_LANG", "deu")
    monkeypatch.setenv("MISTRAL_API_KEY", "sk-should-not-leak")
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:secret@db/x")

    result = _run(fakes.EchoConnector(source))

    assert result.status == ConnectorStatus.SUCCESS
    report = json.loads(result.chunks[0].text)
    assert report["content"] == "file content"
    assert report["pid"] != os.getpid()  # parsed in another process
    # Parsing settings are forwarded; secrets of the parent's environment are not.
    assert (report["chunk_size"], report["ocr_lang"]) == (321, "deu")
    assert "MISTRAL_API_KEY" not in report["env"]
    assert "DATABASE_URL" not in report["env"]
    assert result.chunks[0].source_type == SourceType.PDF
    assert result.chunks[0].metadata == {"n": 0}


def test_real_pdf_connector_runs_in_the_sandbox(tmp_path: Path) -> None:
    path = tmp_path / "report.pdf"
    write_text_pdf(["Corrosion observed on the north balcony rebar."], path)
    in_process = PDFConnector(path).run()

    result = _run(PDFConnector(path))

    assert result.status == ConnectorStatus.SUCCESS
    assert [chunk.text for chunk in result.chunks] == [chunk.text for chunk in in_process.chunks]
    assert "Corrosion" in result.chunks[0].text
    assert result.chunks[0].metadata["page"] == in_process.chunks[0].metadata["page"]


@pytest.mark.skipif(shutil.which("tesseract") is None, reason="Tesseract is not installed")
def test_ocr_rendering_path_runs_in_the_sandbox(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "scan.pdf"
    write_text_pdf(["Spalling observed on the parking slab."], path, font_size=24)
    monkeypatch.setattr(settings, "OCR_QUALITY_THRESHOLD", 1.1)  # forwarded: forces OCR in the child
    monkeypatch.setattr(settings, "OCR_LANG", "eng")

    result = _run(PDFConnector(path))

    assert result.status == ConnectorStatus.SUCCESS
    assert result.chunks[0].metadata["ocr_fallback"] is True
    assert "spalling" in result.chunks[0].text.lower()


def test_parser_exception_becomes_an_error_result(source: Path) -> None:
    result = _run(fakes.FailingConnector(source))
    assert result.status == ConnectorStatus.ERROR
    assert result.error_message == "broken cross-reference table"


def test_crashing_parser_does_not_take_the_caller_down(source: Path) -> None:
    result = _run(fakes.CrashConnector(source))
    assert result.status == ConnectorStatus.ERROR
    assert result.error_message == "Parser process crashed."


def test_cpu_time_limit(source: Path, monkeypatch) -> None:
    monkeypatch.setattr(settings, "PARSER_SANDBOX_CPU_SECONDS", 1)
    started = time.monotonic()

    result = _run(fakes.BusyConnector(source), timeout=60)

    assert result.status == ConnectorStatus.ERROR
    assert result.error_message == "Parser CPU time limit exceeded."
    assert time.monotonic() - started < 30


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="RLIMIT_AS is only enforced on Linux")
def test_memory_limit(source: Path, monkeypatch) -> None:
    monkeypatch.setattr(settings, "PARSER_SANDBOX_MEMORY_MB", 768)
    result = _run(fakes.MemoryHogConnector(source))
    assert result.status == ConnectorStatus.ERROR
    assert result.error_message in {"Parser ran out of memory.", "Parsing failed (resource limit reached?)."}


def test_wall_clock_timeout_kills_the_child(source: Path, tmp_path: Path, monkeypatch) -> None:
    spawned: list[int] = []
    real_exec = asyncio.create_subprocess_exec

    async def _spy(*args, **kwargs):
        process = await real_exec(*args, **kwargs)
        spawned.append(process.pid)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _spy)
    started = time.monotonic()

    with pytest.raises(asyncio.TimeoutError):
        _run(fakes.SleepyConnector(source), timeout=1.5)

    assert time.monotonic() - started < 20
    with pytest.raises(ProcessLookupError):
        os.kill(spawned[0], 0)  # killed and reaped


def test_oversized_output_is_refused(source: Path, monkeypatch) -> None:
    monkeypatch.setattr(settings, "PARSER_SANDBOX_MAX_OUTPUT_MB", 1)
    result = _run(fakes.HugeOutputConnector(source))
    assert result.status == ConnectorStatus.ERROR
    assert result.error_message == "Parser output too large."


def test_local_connector_classes_cannot_be_sandboxed(source: Path) -> None:
    class LocalConnector(fakes.EchoConnector):
        pass

    with pytest.raises(SandboxError):
        connector_spec(LocalConnector(source))
    result = _run(LocalConnector(source))
    assert result.status == ConnectorStatus.ERROR
    assert "cannot be sandboxed" in (result.error_message or "")


def test_run_connector_uses_a_thread_when_disabled_or_not_a_file(source: Path, monkeypatch) -> None:
    monkeypatch.setattr(settings, "PARSER_SANDBOX_ENABLED", False)
    result = asyncio.run(run_connector(fakes.EchoConnector(source), 30))
    assert json.loads(result.chunks[0].text)["pid"] == os.getpid()

    monkeypatch.setattr(settings, "PARSER_SANDBOX_ENABLED", True)
    sandboxed = asyncio.run(run_connector(fakes.EchoConnector(source), 30))
    assert json.loads(sandboxed.chunks[0].text)["pid"] != os.getpid()


def test_decode_result_round_trip_and_source_type_from_parent(source: Path) -> None:
    original = fakes.EchoConnector(source).run()
    payload = json.loads(json.dumps(encode_result(original)))
    payload["chunks"][0]["source_type"] = "ifc"  # ignored: the parent decides

    decoded = decode_result(payload, SourceType.PDF, str(source))

    assert decoded.status == original.status
    assert [chunk.chunk_id for chunk in decoded.chunks] == [chunk.chunk_id for chunk in original.chunks]
    assert decoded.chunks[0].source_type == SourceType.PDF


@pytest.mark.parametrize(
    "payload",
    [
        [],
        {"status": "owned", "validation": {"is_valid": True}, "chunks": []},
        {"status": "success", "validation": {"is_valid": "yes"}, "chunks": []},
        {"status": "success", "validation": {"is_valid": True}, "chunks": [{"text": 1}]},
        {"status": "success", "validation": {"is_valid": True}, "chunks": [{"text": "a", "metadata": []}]},
        {"status": "success", "validation": {"is_valid": True, "errors": [1]}, "chunks": []},
        {"status": "success", "chunks": []},
    ],
)
def test_decode_result_rejects_malformed_payloads(payload) -> None:
    with pytest.raises((ValueError, TypeError, KeyError)):
        decode_result(payload, SourceType.PDF, "x")


def test_file_connector_interface_is_unchanged() -> None:
    # Sandboxing wraps `run()`; connectors still implement only extract / validate / to_chunks.
    assert FileConnector.__abstractmethods__ == frozenset({"extract", "validate", "to_chunks"})
    assert ValidationReport(is_valid=True).errors == []
