"""Tenant-scoped local file storage, isolated from database concerns (ADR 0001).

Layout under `settings.STORAGE_ROOT`:

    tenants/<tenant uuid>/projects/<project id>/files/<file id>_<sanitized name>
    tenants/<tenant uuid>/corpora/<corpus id>/files/<file id>_<sanitized name>   (licensed corpora)

The database stores that relative path as `files.storage_key` (`corpus_files.storage_key`). Every function takes the tenant
id first and resolves paths under `tenants/<tenant uuid>/`, refusing any key or computed path that
escapes it (traversal, symlinks, another tenant's key). The `file_id` prefix makes stored names
unique, so same-name uploads never overwrite each other.

Files stored before tenancy live in `projects/<project id>/files/<name>` (`legacy_*` helpers);
`python -m backend.db.relocate_files` moves them.

File storage is intentionally separated from DB metadata so local disk can be swapped for
object storage (one prefix per tenant) by changing only this module.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import shutil
import unicodedata
import uuid
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from backend.core.config import settings
from backend.core.types import SourceType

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
_TENANTS_DIRNAME = "tenants"
_PROJECTS_DIRNAME = "projects"
_CORPORA_DIRNAME = "corpora"
_LEGACY_PROJECTS_DIRNAME = "projects"
_CORPORA_DIRNAME = "corpora"


class UploadRejectedError(ValueError):
    """An upload refused for a client-side reason; `status_code` is the HTTP status to return."""

    status_code = 400


class UploadTooLargeError(UploadRejectedError):
    status_code = 413


class UnsupportedUploadError(UploadRejectedError):
    status_code = 415


class StoragePathError(ValueError):
    """A key or computed path escapes the tenant (or project) storage directory."""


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


def storage_root() -> Path:
    """Root of stored files (`settings.STORAGE_ROOT`), read at call time."""
    return Path(settings.STORAGE_ROOT)


def _tenant_key(tenant_id: UUID | str) -> str:
    try:
        return str(UUID(str(tenant_id)))
    except ValueError as exc:
        raise StoragePathError("Tenant id must be a UUID.") from exc


def _numeric_key(value: int | str, label: str) -> str:
    key = str(value)
    if not key.isdigit() or not key.isascii():
        msg = f"{label} must be a positive integer."
        raise StoragePathError(msg)
    return key


def _confined(base_dir: Path, candidate: Path) -> Path:
    """Return `candidate` resolved, or raise if it is not a direct child of `base_dir`."""
    base = base_dir.resolve()
    resolved = candidate.resolve()
    if resolved.parent != base:
        raise StoragePathError("Path escapes the project storage directory.")
    return resolved


def _validate_filename(filename: str) -> str:
    """Reject names that are empty or carry directory components (path traversal)."""
    if not filename or filename.strip() == "" or filename in {".", ".."}:
        msg = "Filename must not be empty."
        raise ValueError(msg)

    normalized = Path(filename).name
    if normalized != filename or "\\" in filename:
        msg = "Filename must not contain directory components."
        raise ValueError(msg)
    return normalized


def tenant_root(tenant_id: UUID | str) -> Path:
    """Directory holding every stored file of one tenant."""
    return storage_root() / _TENANTS_DIRNAME / _tenant_key(tenant_id)


def project_files_dir(tenant_id: UUID | str, project_id: int | str) -> Path:
    """`tenants/<tenant>/projects/<project>/files` under the storage root."""
    return tenant_root(tenant_id) / _PROJECTS_DIRNAME / _numeric_key(project_id, "Project id") / "files"


def corpus_files_dir(tenant_id: UUID | str, corpus_id: int | str) -> Path:
    """`tenants/<tenant>/corpora/<corpus>/files` under the storage root (licensed corpora)."""
    return tenant_root(tenant_id) / _CORPORA_DIRNAME / _numeric_key(corpus_id, "Corpus id") / "files"


def _owner_files_dir(tenant_id: UUID | str, owner_dir: str, owner_id: int | str) -> Path:
    if owner_dir == _CORPORA_DIRNAME:
        return corpus_files_dir(tenant_id, owner_id)
    return project_files_dir(tenant_id, owner_id)


def _build_key(tenant_id: UUID | str, owner_dir: str, owner_id: int | str, file_id: int | str, filename: str) -> str:
    if owner_dir not in {_PROJECTS_DIRNAME, _CORPORA_DIRNAME}:
        raise StoragePathError("Unknown storage owner.")
    label = "Corpus id" if owner_dir == _CORPORA_DIRNAME else "Project id"
    name = _validate_filename(filename)
    return "/".join(
        (
            _TENANTS_DIRNAME,
            _tenant_key(tenant_id),
            owner_dir,
            _numeric_key(owner_id, label),
            "files",
            f"{_numeric_key(file_id, 'File id')}_{name}",
        )
    )


def build_storage_key(tenant_id: UUID | str, project_id: int | str, file_id: int | str, filename: str) -> str:
    """Relative key `tenants/<t>/projects/<p>/files/<file id>_<name>` stored in `files.storage_key`."""
    return _build_key(tenant_id, _PROJECTS_DIRNAME, project_id, file_id, filename)


def build_corpus_storage_key(tenant_id: UUID | str, corpus_id: int | str, file_id: int | str, filename: str) -> str:
    """Relative key `tenants/<t>/corpora/<c>/files/<file id>_<name>` (`corpus_files.storage_key`)."""
    return _build_key(tenant_id, _CORPORA_DIRNAME, corpus_id, file_id, filename)


def resolve_storage_key(tenant_id: UUID | str, storage_key: str) -> Path:
    """Absolute path of `storage_key`, which must belong to `tenant_id`.

    Raises:
        StoragePathError: absolute key, `.`/`..` segments, backslashes, a key of another tenant,
            or a resolved path (symlinks included) outside the tenant directory.
    """
    prefix = f"{_TENANTS_DIRNAME}/{_tenant_key(tenant_id)}/"
    parts = storage_key.split("/") if storage_key else []
    if (
        not storage_key.startswith(prefix)
        or "\\" in storage_key
        or "\x00" in storage_key
        or any(part in {"", ".", ".."} for part in parts)
    ):
        raise StoragePathError("Storage key does not belong to this tenant.")
    root = tenant_root(tenant_id).resolve()
    resolved = (storage_root() / storage_key).resolve()
    if not resolved.is_relative_to(root) or resolved == root:
        raise StoragePathError("Storage key escapes the tenant storage directory.")
    return resolved


@dataclass(frozen=True)
class StagedUpload:
    """An accepted upload in a temporary file, waiting for its file id (`commit_upload`)."""

    tenant_id: str
    project_id: str  # owner id: a project id, or a corpus id when `owner_dir` is "corpora"
    filename: str  # sanitized display name
    source_type: SourceType
    temp_path: Path
    sha256: str | None = None  # hex SHA-256 of the stored bytes
    owner_dir: str = _PROJECTS_DIRNAME


async def save_upload(
    tenant_id: UUID | str,
    project_id: int | str,
    filename: str,
    read: Callable[[int], Awaitable[bytes]],
    *,
    max_bytes: int,
    allowed_extensions: Iterable[str],
    chunk_size: int = 1024 * 1024,
    max_filename_length: int = 200,
) -> StagedUpload:
    """Stream an upload to the tenant's project directory, validating name, size and content type.

    The body is copied chunk by chunk into a temporary file inside the project directory, so it is
    never held in memory. On any rejection nothing is left on disk. The caller then reserves a
    file id and calls `commit_upload` (or `discard_upload`).

    Raises:
        UploadRejectedError (400), UploadTooLargeError (413), UnsupportedUploadError (415).
    """
    return await _stage_upload(
        tenant_id,
        _PROJECTS_DIRNAME,
        project_id,
        filename,
        read,
        max_bytes=max_bytes,
        allowed_extensions=allowed_extensions,
        chunk_size=chunk_size,
        max_filename_length=max_filename_length,
    )


async def save_corpus_upload(
    tenant_id: UUID | str,
    corpus_id: int | str,
    filename: str,
    read: Callable[[int], Awaitable[bytes]],
    *,
    max_bytes: int,
    allowed_extensions: Iterable[str],
    chunk_size: int = 1024 * 1024,
    max_filename_length: int = 200,
) -> StagedUpload:
    """`save_upload` for a licensed corpus document (`tenants/<t>/corpora/<c>/files`)."""
    return await _stage_upload(
        tenant_id,
        _CORPORA_DIRNAME,
        corpus_id,
        filename,
        read,
        max_bytes=max_bytes,
        allowed_extensions=allowed_extensions,
        chunk_size=chunk_size,
        max_filename_length=max_filename_length,
    )


async def _stage_upload(
    tenant_id: UUID | str,
    owner_dir: str,
    owner_id: int | str,
    filename: str,
    read: Callable[[int], Awaitable[bytes]],
    *,
    max_bytes: int,
    allowed_extensions: Iterable[str],
    chunk_size: int,
    max_filename_length: int,
) -> StagedUpload:
    safe_filename = sanitize_filename(filename, max_filename_length)
    suffix = Path(safe_filename).suffix.lower()
    allowed = sorted({extension.lower() for extension in allowed_extensions})
    if suffix not in allowed:
        raise UnsupportedUploadError(f"File type not allowed. Accepted: {', '.join(allowed)}.")

    output_dir = _owner_files_dir(tenant_id, owner_dir, owner_id)
    output_dir.mkdir(parents=True, exist_ok=True)
    temp_path = _confined(output_dir, output_dir / f".upload-{uuid.uuid4().hex}.part")
    size = 0
    head = b""
    digest = hashlib.sha256()
    try:
        with open(temp_path, "xb") as handle:
            while chunk := await read(chunk_size):
                size += len(chunk)
                if size > max_bytes:
                    limit_mb = max_bytes / (1024 * 1024)
                    raise UploadTooLargeError(f"File too large (limit {limit_mb:g} MB).")
                if len(head) < _SNIFF_BYTES:
                    head += chunk[: _SNIFF_BYTES - len(head)]
                digest.update(chunk)
                await asyncio.to_thread(handle.write, chunk)
        if size == 0:
            raise UploadRejectedError("The uploaded file is empty.")

        detected = sniff_source_type(head)
        expected = EXTENSION_SOURCE_TYPES.get(suffix)
        if expected is not None and detected != expected:
            raise UnsupportedUploadError(
                f"File content does not match its extension (expected a valid {suffix} file)."
            )
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise
    return StagedUpload(
        _tenant_key(tenant_id), str(owner_id), safe_filename, detected, temp_path, digest.hexdigest(), owner_dir
    )


def commit_upload(staged: StagedUpload, file_id: int) -> tuple[str, Path]:
    """Give a staged upload its final name `<file_id>_<name>`; return (storage key, path)."""
    storage_key = _build_key(staged.tenant_id, staged.owner_dir, staged.project_id, file_id, staged.filename)
    final_path = resolve_storage_key(staged.tenant_id, storage_key)
    _confined(_owner_files_dir(staged.tenant_id, staged.owner_dir, staged.project_id), final_path)
    with open(final_path, "xb"):  # never overwrite: file ids are unique, so this only guards bugs
        pass
    os.replace(staged.temp_path, final_path)
    return storage_key, final_path


def discard_upload(staged: StagedUpload, storage_key: str | None = None) -> None:
    """Remove a staged upload (and its committed file, when the database insert failed)."""
    staged.temp_path.unlink(missing_ok=True)
    if storage_key:
        resolve_storage_key(staged.tenant_id, storage_key).unlink(missing_ok=True)


def save_file(
    tenant_id: UUID | str, project_id: int | str, file_id: int | str, filename: str, content: bytes
) -> tuple[str, Path]:
    """Write `content` as a stored project file; return (storage key, path)."""
    if not isinstance(content, bytes):
        msg = "content must be bytes."
        raise TypeError(msg)
    storage_key = build_storage_key(tenant_id, project_id, file_id, filename)
    output_dir = project_files_dir(tenant_id, project_id)
    output_dir.mkdir(parents=True, exist_ok=True)
    output_path = _confined(output_dir, resolve_storage_key(tenant_id, storage_key))
    output_path.write_bytes(content)
    return storage_key, output_path


def get_file_path(tenant_id: UUID | str, storage_key: str) -> Path:
    """Return the path of a stored file of `tenant_id`; raise FileNotFoundError when missing."""
    file_path = resolve_storage_key(tenant_id, storage_key)
    if not file_path.is_file():
        msg = f"File not found: {storage_key}"
        raise FileNotFoundError(msg)
    return file_path


def list_files(tenant_id: UUID | str, project_id: int | str) -> list[Path]:
    """List stored files of one project (temporary upload files excluded), by name."""
    directory = project_files_dir(tenant_id, project_id)
    if not directory.exists():
        return []
    return sorted(
        (item for item in directory.iterdir() if item.is_file() and not item.name.startswith(".upload-")),
        key=lambda p: p.name.lower(),
    )


def delete_file(tenant_id: UUID | str, storage_key: str) -> None:
    """Delete one stored file of `tenant_id` (no-op when already gone)."""
    resolve_storage_key(tenant_id, storage_key).unlink(missing_ok=True)


def delete_project(tenant_id: UUID | str, project_id: int | str) -> None:
    """Delete every stored file of one project: `tenants/<t>/projects/<p>` and its legacy folder."""
    project_dir = project_files_dir(tenant_id, project_id).parent
    if project_dir.resolve().is_relative_to(tenant_root(tenant_id).resolve()):
        shutil.rmtree(project_dir, ignore_errors=True)
    shutil.rmtree(legacy_project_files_dir(project_id).parent, ignore_errors=True)


def delete_corpus(tenant_id: UUID | str, corpus_id: int | str) -> None:
    """Delete every stored file of one licensed corpus: `tenants/<t>/corpora/<c>`."""
    corpus_dir = corpus_files_dir(tenant_id, corpus_id).parent
    if corpus_dir.resolve().is_relative_to(tenant_root(tenant_id).resolve()):
        shutil.rmtree(corpus_dir, ignore_errors=True)


# --------------------------------------------------------------------------- legacy layout


def legacy_project_files_dir(project_id: int | str) -> Path:
    """Pre-tenancy directory `projects/<project id>/files` under the storage root."""
    return storage_root() / _LEGACY_PROJECTS_DIRNAME / _numeric_key(project_id, "Project id") / "files"


def legacy_file_path(project_id: int | str, stored_path: str) -> Path:
    """Path of a pre-tenancy file: the name of `files.file_path` inside the legacy project folder.

    Only the last component of `stored_path` is used (rows hold absolute paths of the machine or
    container that stored them), and the result is confined to the legacy project folder.
    """
    name = _validate_filename(Path(str(stored_path).replace("\\", "/")).name)
    directory = legacy_project_files_dir(project_id)
    return _confined(directory, directory / name)


def delete_legacy_file(project_id: int | str, stored_path: str) -> None:
    """Delete a pre-tenancy file (no-op when missing)."""
    legacy_file_path(project_id, stored_path).unlink(missing_ok=True)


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
