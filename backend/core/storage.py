"""Local file storage helpers isolated from database concerns."""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import unicodedata
import uuid
from collections.abc import Awaitable, Callable, Iterable
from pathlib import Path

from backend.core.paths import PROJECT_FILES_DIR
from backend.core.types import SourceType

# File storage is intentionally separated from DB metadata so we can swap local disk with
# S3/object storage later by changing only this module, not every caller.

_PROJECT_FILES_SUBDIR = "files"
_FILE_TYPE_DETECTION_SAMPLE_BYTES = 4096
_TEXT_ENCODING = "utf-8"
_IFC_MAGIC = "ISO-10303-21"
# PDF readers accept the header within the first 1024 bytes; IFC (STEP Part 21) starts with it.
_PDF_HEADER_WINDOW = 1024
_SNIFF_BYTES = 1024
_LEADING_NOISE = b"\xef\xbb\xbf \t\r\n"
# Extensions whose content is verified against their magic bytes.
EXTENSION_SOURCE_TYPES: dict[str, SourceType] = {".pdf": SourceType.PDF, ".ifc": SourceType.IFC}
_UNSAFE_FILENAME_CHARS = re.compile(r"[^\w.() -]+")
_MAX_NAME_COLLISIONS = 1000


class UploadRejectedError(ValueError):
    """An upload refused for a client-side reason; `status_code` is the HTTP status to return."""

    status_code = 400


class UploadTooLargeError(UploadRejectedError):
    status_code = 413


class UnsupportedUploadError(UploadRejectedError):
    status_code = 415


class StoragePathError(ValueError):
    """A computed path escapes the project storage directory."""


def sanitize_filename(filename: str, max_length: int = 200) -> str:
    """Turn a client-supplied filename into a safe single path component.

    Keeps only the last path segment (both `/` and `\\` separators), drops control and format
    characters, replaces anything outside letters/digits/`._-() ` with `_`, strips leading and
    trailing dots/spaces (no hidden files, no `..`) and caps the length, keeping the extension.
    """
    name = unicodedata.normalize("NFC", filename or "")
    name = name.replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(char for char in name if unicodedata.category(char)[0] != "C")
    name = _UNSAFE_FILENAME_CHARS.sub("_", name)
    name = re.sub(r"\s+", " ", name).strip(" .")
    stem, dot, suffix = name.rpartition(".")
    if not dot:
        stem, suffix = name, ""
    stem = stem.strip(" .")
    if not stem:
        raise UploadRejectedError("Invalid filename.")
    suffix = suffix[:16]
    keep = max(1, max_length - (len(suffix) + 1 if suffix else 0))
    stem = stem[:keep].rstrip(" .") or "file"
    return f"{stem}.{suffix}" if suffix else stem


def sniff_source_type(head: bytes) -> SourceType:
    """Identify PDF / IFC content from the first bytes of a file."""
    if b"%PDF-" in head[:_PDF_HEADER_WINDOW]:
        return SourceType.PDF
    if head.lstrip(_LEADING_NOISE)[: len(_IFC_MAGIC)].upper() == _IFC_MAGIC.encode("ascii"):
        return SourceType.IFC
    return SourceType.UNKNOWN


def _confined(base_dir: Path, candidate: Path) -> Path:
    """Return `candidate` resolved, or raise if it is not inside `base_dir`."""
    base = base_dir.resolve()
    resolved = candidate.resolve()
    if resolved.parent != base:
        raise StoragePathError("Path escapes the project storage directory.")
    return resolved


def _validate_filename(filename: str) -> str:
    """Validate and normalize a filename to prevent path traversal.

    Parameters:
        filename: User-supplied filename.

    Returns:
        A safe filename string.

    Side effects:
        None.
    """
    if not filename or filename.strip() == "" or filename in {".", ".."}:
        msg = "Filename must not be empty."
        raise ValueError(msg)

    normalized = Path(filename).name
    if normalized != filename:
        msg = "Filename must not contain directory components."
        raise ValueError(msg)
    return normalized


def _project_files_dir(project_id: int | str) -> Path:
    """Build the per-project file directory path.

    Parameters:
        project_id: Project identifier.

    Returns:
        The directory path for project files.

    Side effects:
        None.
    """
    project_key = str(project_id)
    if not project_key.isdigit():
        msg = "Project id must be a positive integer."
        raise StoragePathError(msg)
    return PROJECT_FILES_DIR / project_key / _PROJECT_FILES_SUBDIR


def save_file(project_id: int | str, filename: str, content: bytes) -> Path:
    """Persist an uploaded file to local project storage.

    Parameters:
        project_id: Parent project identifier.
        filename: Output filename.
        content: File content in bytes.

    Returns:
        The saved file path.

    Side effects:
        Creates project directories when missing and writes file bytes to disk.
    """
    safe_filename = _validate_filename(filename)
    output_dir = _project_files_dir(project_id)
    output_dir.mkdir(parents=True, exist_ok=True)

    if not isinstance(content, bytes):
        msg = "content must be bytes."
        raise TypeError(msg)

    output_path = _confined(output_dir, output_dir / safe_filename)
    output_path.write_bytes(content)
    return output_dir / safe_filename


def _candidate_names(filename: str) -> Iterable[str]:
    stem, dot, suffix = filename.rpartition(".")
    if not dot:
        stem, suffix = filename, ""
    yield filename
    for index in range(1, _MAX_NAME_COLLISIONS):
        yield f"{stem}-{index}.{suffix}" if suffix else f"{stem}-{index}"


def _reserve_unique_path(output_dir: Path, filename: str) -> Path:
    """Atomically create an empty file with `filename` or the first free `-N` variant."""
    for name in _candidate_names(filename):
        candidate = _confined(output_dir, output_dir / name)
        try:
            with open(candidate, "xb"):
                return candidate
        except FileExistsError:
            continue
    raise UploadRejectedError("Too many files with the same name.")


async def save_upload(
    project_id: int | str,
    filename: str,
    read: Callable[[int], Awaitable[bytes]],
    *,
    max_bytes: int,
    allowed_extensions: Iterable[str],
    chunk_size: int = 1024 * 1024,
    max_filename_length: int = 200,
) -> tuple[Path, SourceType]:
    """Stream an upload to project storage, validating name, size and content type.

    The body is copied chunk by chunk into a temporary file inside the project directory, so it is
    never held in memory. The file only gets its final (unique, sanitized) name once its size and
    magic bytes are accepted; on any failure nothing is left on disk.

    Returns:
        The stored path and the content type detected from its magic bytes.

    Raises:
        UploadRejectedError (400), UploadTooLargeError (413), UnsupportedUploadError (415).
    """
    safe_filename = sanitize_filename(filename, max_filename_length)
    suffix = Path(safe_filename).suffix.lower()
    allowed = sorted({extension.lower() for extension in allowed_extensions})
    if suffix not in allowed:
        raise UnsupportedUploadError(f"File type not allowed. Accepted: {', '.join(allowed)}.")

    output_dir = _project_files_dir(project_id)
    output_dir.mkdir(parents=True, exist_ok=True)
    temp_path = _confined(output_dir, output_dir / f".upload-{uuid.uuid4().hex}.part")
    size = 0
    head = b""
    try:
        with open(temp_path, "xb") as handle:
            while chunk := await read(chunk_size):
                size += len(chunk)
                if size > max_bytes:
                    limit_mb = max_bytes / (1024 * 1024)
                    raise UploadTooLargeError(f"File too large (limit {limit_mb:g} MB).")
                if len(head) < _SNIFF_BYTES:
                    head += chunk[: _SNIFF_BYTES - len(head)]
                await asyncio.to_thread(handle.write, chunk)
        if size == 0:
            raise UploadRejectedError("The uploaded file is empty.")

        detected = sniff_source_type(head)
        expected = EXTENSION_SOURCE_TYPES.get(suffix)
        if expected is not None and detected != expected:
            raise UnsupportedUploadError(
                f"File content does not match its extension (expected a valid {suffix} file)."
            )

        final_path = _reserve_unique_path(output_dir, safe_filename)
        os.replace(temp_path, final_path)
        return output_dir / final_path.name, detected
    finally:
        temp_path.unlink(missing_ok=True)


def get_file_path(project_id: int | str, filename: str) -> Path:
    """Return the path of a stored project file.

    Parameters:
        project_id: Parent project identifier.
        filename: Target filename.

    Returns:
        The resolved file path.

    Side effects:
        None.
    """
    safe_filename = _validate_filename(filename)
    directory = _project_files_dir(project_id)
    _confined(directory, directory / safe_filename)
    file_path = directory / safe_filename
    if not file_path.exists():
        msg = f"File not found: {file_path}"
        raise FileNotFoundError(msg)
    return file_path


def list_files(project_id: int | str) -> list[Path]:
    """List stored files for one project.

    Parameters:
        project_id: Parent project identifier.

    Returns:
        A sorted list of file paths.

    Side effects:
        None.
    """
    directory = _project_files_dir(project_id)
    if not directory.exists():
        return []
    return sorted((item for item in directory.iterdir() if item.is_file()), key=lambda p: p.name.lower())


def delete_file(project_id: int | str, filename: str) -> None:
    """Delete one stored project file.

    Parameters:
        project_id: Parent project identifier.
        filename: Target filename.

    Returns:
        None.

    Side effects:
        Removes a file from disk.
    """
    safe_filename = _validate_filename(filename)
    directory = _project_files_dir(project_id)
    file_path = _confined(directory, directory / safe_filename)
    file_path.unlink(missing_ok=True)


def delete_project(project_id: int | str) -> None:
    """Delete all storage content for one project.

    Parameters:
        project_id: Target project identifier.

    Returns:
        None.

    Side effects:
        Removes the entire on-disk project folder recursively when present.
    """
    project_dir = _project_files_dir(project_id).parent
    shutil.rmtree(project_dir, ignore_errors=True)


def detect_file_type(path: str | Path) -> SourceType:
    """Detect file type from extension and magic bytes.

    Parameters:
        path: File path to inspect.

    Returns:
        Detected source type enum (PDF/IFC/UNKNOWN).

    Side effects:
        Reads a small content sample from disk.
    """
    file_path = Path(path)
    if not file_path.exists():
        msg = f"File not found: {file_path}"
        raise FileNotFoundError(msg)

    with open(file_path, "rb") as handle:
        sample = handle.read(_FILE_TYPE_DETECTION_SAMPLE_BYTES)
    suffix = file_path.suffix.lower()
    upper_text_sample = sample.decode(_TEXT_ENCODING, errors="ignore").upper()

    if sample.startswith(b"%PDF-"):
        return SourceType.PDF
    if _IFC_MAGIC in upper_text_sample:
        return SourceType.IFC

    if suffix == ".pdf":
        return SourceType.PDF
    if suffix == ".ifc":
        return SourceType.IFC
    return SourceType.UNKNOWN
