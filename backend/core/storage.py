"""Local file storage helpers isolated from database concerns."""

from __future__ import annotations

import csv
import shutil
from pathlib import Path

from backend.core.paths import PROJECT_FILES_DIR
from backend.core.types import SourceType

# File storage is intentionally separated from DB metadata so we can swap local disk with
# S3/object storage later by changing only this module, not every caller.

_PROJECT_FILES_SUBDIR = "files"
_FILE_TYPE_DETECTION_SAMPLE_BYTES = 4096
_TEXT_ENCODING = "utf-8"
_CSV_SNIFFER_DELIMITERS = ",;\t|"
_IFC_MAGIC = "ISO-10303-21"


def _validate_filename(filename: str) -> str:
    """Validate and normalize a filename to prevent path traversal.

    Parameters:
        filename: User-supplied filename.

    Returns:
        A safe filename string.

    Side effects:
        None.
    """
    if not filename or filename.strip() == "":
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
    return PROJECT_FILES_DIR / str(project_id) / _PROJECT_FILES_SUBDIR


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

    output_path = output_dir / safe_filename
    output_path.write_bytes(content)
    return output_path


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
    file_path = _project_files_dir(project_id) / safe_filename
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
    file_path = _project_files_dir(project_id) / safe_filename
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
    shutil.rmtree(PROJECT_FILES_DIR / str(project_id), ignore_errors=True)


def detect_file_type(path: str | Path) -> SourceType:
    """Detect file type from extension and magic bytes.

    Parameters:
        path: File path to inspect.

    Returns:
        Detected source type enum (PDF/IFC/CSV/UNKNOWN).

    Side effects:
        Reads a small content sample from disk.
    """
    file_path = Path(path)
    if not file_path.exists():
        msg = f"File not found: {file_path}"
        raise FileNotFoundError(msg)

    sample = file_path.read_bytes()[:_FILE_TYPE_DETECTION_SAMPLE_BYTES]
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
    if suffix == ".csv":
        return SourceType.CSV

    decoded = sample.decode(_TEXT_ENCODING, errors="ignore")
    try:
        csv.Sniffer().sniff(decoded, delimiters=_CSV_SNIFFER_DELIMITERS)
        return SourceType.CSV
    except csv.Error:
        pass

    return SourceType.UNKNOWN
