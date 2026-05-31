"""Abstract connector contract for extracting heterogeneous source data.

Pattern:
    Each new source type implements one connector class with three core steps:
    `extract` -> `validate` -> `to_chunks`.
    The `run` method orchestrates these steps and returns a normalized result.

Example:
    ```python
    from backend.core.types import SourceType

    class MyConnector(DataConnector):
        source_type = SourceType.UNKNOWN

        def extract(self) -> dict[str, Any]:
            return {"records": [...]}

        def validate(self, raw: dict[str, Any]) -> ValidationReport:
            return ValidationReport(is_valid=True)

        def to_chunks(self, raw: dict[str, Any]) -> list[Chunk]:
            return [Chunk(text="...", source_type=self.source_type, source_id=self.source_id)]
    ```
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
from hashlib import sha1
from pathlib import Path
from typing import Any

from backend.core.types import SourceType


class ConnectorStatus(str, Enum):
    """Canonical connector execution statuses."""

    SUCCESS = "success"
    PARTIAL = "partial"
    INVALID = "invalid"
    ERROR = "error"


@dataclass(slots=True)
class Chunk:
    """Normalized textual unit ready for downstream embedding and retrieval.

    Attributes:
        text: Chunk text content.
        source_type: Canonical source type enum (e.g., SourceType.PDF).
        source_id: Stable source identifier (filepath, row id, external id).
        metadata: Source-specific structured context.
        embedding: Optional normalized embedding vector computed downstream.
        chunk_id: Deterministic chunk hash, auto-generated when omitted.
    """

    text: str
    source_type: SourceType
    source_id: str
    metadata: dict[str, Any] = field(default_factory=dict)
    embedding: list[float] | None = None
    chunk_id: str = ""

    def __post_init__(self) -> None:
        """Generate a deterministic chunk identifier when none is provided."""
        if not self.chunk_id:
            signature = f"{self.source_type}|{self.source_id}|{self.text}|{self._metadata_fingerprint()}"
            self.chunk_id = sha1(signature.encode("utf-8")).hexdigest()

    def _metadata_fingerprint(self) -> str:
        """Build a stable metadata representation for chunk hash generation."""
        items = sorted((str(key), repr(value)) for key, value in self.metadata.items())
        return "|".join(f"{key}:{value}" for key, value in items)


@dataclass(slots=True)
class ValidationReport:
    """Validation outcome for one extracted source payload.

    Attributes:
        is_valid: Global validity flag for extracted content.
        errors: Blocking validation errors.
        warnings: Non-blocking quality warnings.
        stats: Additional validation statistics/metrics.
    """

    is_valid: bool
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    stats: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ExtractionResult:
    """Result envelope returned by connector execution.

    Attributes:
        status: Execution status (`success`, `partial`, `invalid`, or `error`).
        chunks: Produced normalized chunks.
        validation: Validation report from the `validate` step.
        error_message: Optional connector-level error details.
    """

    status: ConnectorStatus
    chunks: list[Chunk] = field(default_factory=list)
    validation: ValidationReport = field(default_factory=lambda: ValidationReport(is_valid=True))
    error_message: str | None = None


class DataConnector(ABC):
    """Abstract base class for all data connectors.

    Subclasses implement source-specific extraction/validation/chunking, while this base
    class guarantees a shared lifecycle and normalized output structure.
    """

    source_type: SourceType = SourceType.UNKNOWN

    def __init__(self, source_id: str) -> None:
        """Initialize a connector with a stable source identifier."""
        self.source_id = source_id

    @abstractmethod
    def extract(self) -> dict[str, Any]:
        """Extract raw source data.

        Returns:
            Source-specific raw payload, usually a dictionary.
        """

    @abstractmethod
    def validate(self, raw: dict[str, Any]) -> ValidationReport:
        """Validate extracted source data.

        Parameters:
            raw: Raw payload produced by `extract`.

        Returns:
            Validation report with blocking errors and quality warnings.
        """

    @abstractmethod
    def to_chunks(self, raw: dict[str, Any]) -> list[Chunk]:
        """Convert extracted source data into normalized chunk objects.

        Parameters:
            raw: Raw payload produced by `extract`.

        Returns:
            A list of `Chunk` objects ready for embedding/storage.
        """

    def run(self) -> ExtractionResult:
        """Run extract/validate/chunk lifecycle and return a normalized result.

        Returns:
            `ExtractionResult` with status and connector output.

        Side effects:
            Executes source-dependent extraction logic and may read files/services based on subclass.
        """
        try:
            raw = self.extract()
            validation = self.validate(raw)
            chunks = self.to_chunks(raw)
            if validation.is_valid:
                return ExtractionResult(status=ConnectorStatus.SUCCESS, chunks=chunks, validation=validation)

            if chunks:
                return ExtractionResult(
                    status=ConnectorStatus.PARTIAL,
                    chunks=chunks,
                    validation=validation,
                    error_message="Validation failed.",
                )

            return ExtractionResult(
                status=ConnectorStatus.INVALID,
                chunks=[],
                validation=validation,
                error_message="Validation failed.",
            )
        except Exception as exc:
            message = str(exc)
            return ExtractionResult(
                status=ConnectorStatus.ERROR,
                chunks=[],
                validation=ValidationReport(is_valid=False, errors=[message]),
                error_message=message,
            )


class FileConnector(DataConnector):
    """Mixin base for connectors that read from a local file path."""

    def __init__(self, file_path: str | Path) -> None:
        """Initialize file connector with source identifier derived from path."""
        self.file_path = Path(file_path)
        super().__init__(source_id=str(self.file_path))

    def _assert_exists(self) -> None:
        """Ensure the configured file exists before extraction starts.

        Raises:
            FileNotFoundError: If the file path does not exist or is not a file.
        """
        if not self.file_path.exists() or not self.file_path.is_file():
            msg = f"Source file does not exist: {self.file_path}"
            raise FileNotFoundError(msg)
