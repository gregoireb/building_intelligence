"""File connectors used by tests/unit/test_parser_sandbox.py.

They live in an importable module because the sandbox child process rebuilds connectors from
`<module>:<class>`; each misbehaves in one way a hostile file could make a real parser misbehave.
"""

from __future__ import annotations

import json
import os
import signal
import time
from typing import Any

from backend.core.config import settings
from backend.core.types import SourceType
from backend.pipeline.connectors.base import Chunk, FileConnector, ValidationReport


class _Base(FileConnector):
    source_type = SourceType.PDF

    def validate(self, raw: dict[str, Any]) -> ValidationReport:
        return ValidationReport(is_valid=True)

    def to_chunks(self, raw: dict[str, Any]) -> list[Chunk]:
        return [
            Chunk(text=str(text), source_type=self.source_type, source_id=self.source_id, metadata={"n": i})
            for i, text in enumerate(raw.get("texts", []))
        ]


class EchoConnector(_Base):
    """Reads the file, prints noise to stdout, reports its environment and settings."""

    def extract(self) -> dict[str, Any]:
        print("noise a library might print")  # must not corrupt the result channel
        report = {
            "content": self.file_path.read_text(),
            "env": sorted(os.environ),
            "chunk_size": settings.CHUNK_SIZE,
            "ocr_lang": settings.OCR_LANG,
            "pid": os.getpid(),
        }
        return {"texts": [json.dumps(report)]}


class BusyConnector(_Base):
    def extract(self) -> dict[str, Any]:
        while True:
            pass


class SleepyConnector(_Base):
    def extract(self) -> dict[str, Any]:
        time.sleep(600)
        return {}


class MemoryHogConnector(_Base):
    def extract(self) -> dict[str, Any]:
        hoard = []
        while True:
            hoard.append(bytearray(64 * 1024 * 1024))


class CrashConnector(_Base):
    def extract(self) -> dict[str, Any]:
        os.kill(os.getpid(), signal.SIGSEGV)
        return {}


class HugeOutputConnector(_Base):
    def extract(self) -> dict[str, Any]:
        return {"texts": ["x" * (1024 * 1024)] * 4}


class FailingConnector(_Base):
    def extract(self) -> dict[str, Any]:
        raise ValueError("broken cross-reference table")
