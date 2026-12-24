"""Answer provenance bundle (ticket #86): everything an inspector needs to justify one answer.

A bundle holds the question, the answer, its provenance record (model, prompts, retrieval, tool
calls), and every cited or retrieved source chunk with its file name, page, chunk id and content
hashes. Chunk hashes recorded at answer time are compared with the current chunk text, so a
source changed or deleted since the answer is flagged. `answer.support` repeats the answer
policy's status and the checks performed (`provenance.answer_support`, null for older answers).

Formats: JSON (`build_bundle`) or a zip (`bundle_zip`) with the JSON, the source chunk texts,
a README carrying the AI disclosure, and a SHA256SUMS file.
"""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from backend.core.config import settings
from backend.core.provenance import AI_DISCLOSURE
from backend.core.types import SourceType

BUNDLE_FORMAT = "building-intelligence/answer-provenance"
BUNDLE_FORMAT_VERSION = 2  # 2: `answer.support`

# Stored `sources[].source_type` values that reference a chunk id in `source_id`.
# `corpus_chunk`: a chunk of a licensed corpus (ids share the chunk sequence, see core/0014).
CHUNK_SOURCE_TYPES = frozenset({"chunk", "corpus_chunk"} | {member.value for member in SourceType})

FileHashResolver = Callable[[dict[str, Any]], tuple[str | None, str]]


def sha256_text(text: str) -> str:
    """Hex SHA-256 of a UTF-8 text."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    return value.isoformat() if isinstance(value, datetime) else str(value)


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def cited_chunk_ids(sources: list[dict[str, Any]]) -> list[int]:
    """Chunk ids cited by an answer (stored `sources` entries that reference a chunk)."""
    ids: list[int] = []
    for source in sources:
        if str(source.get("source_type")) in CHUNK_SOURCE_TYPES:
            chunk_id = _as_int(source.get("source_id"))
            if chunk_id is not None and chunk_id not in ids:
                ids.append(chunk_id)
    return ids


def retrieved_chunks(provenance: dict[str, Any] | None) -> dict[int, dict[str, Any]]:
    """Chunks recorded in the answer's provenance (id -> {sha256, distance})."""
    retrieval = (provenance or {}).get("retrieval")
    chunks = retrieval.get("chunks") if isinstance(retrieval, dict) else None
    recorded: dict[int, dict[str, Any]] = {}
    for item in chunks or []:
        if isinstance(item, dict) and (chunk_id := _as_int(item.get("id"))) is not None:
            recorded[chunk_id] = item
    return recorded


def bundle_chunk_ids(sources: list[dict[str, Any]], provenance: dict[str, Any] | None) -> list[int]:
    """Cited chunks first, then chunks retrieved but not cited."""
    ids = cited_chunk_ids(sources)
    ids.extend(chunk_id for chunk_id in retrieved_chunks(provenance) if chunk_id not in ids)
    return ids


def _source_entry(
    chunk_id: int,
    row: dict[str, Any] | None,
    cited: bool,
    recorded: dict[str, Any] | None,
    resolve_file_hash: FileHashResolver,
) -> dict[str, Any]:
    hash_at_answer = recorded.get("sha256") if recorded else None
    if row is None:
        return {
            "chunk_id": chunk_id,
            "cited": cited,
            "retrieved": recorded is not None,
            "available": False,
            "text": None,
            "text_sha256": None,
            "text_sha256_at_answer": hash_at_answer,
            "unchanged_since_answer": None,
            "distance": recorded.get("distance") if recorded else None,
            "file": None,
        }
    text = str(row.get("text") or "")
    metadata = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
    current_hash = sha256_text(text)
    file_entry = None
    if row.get("file_id") is not None:
        file_hash, file_hash_source = resolve_file_hash(row)
        file_entry = {
            "file_id": int(row["file_id"]),
            "filename": row.get("filename"),
            "file_type": row.get("file_type"),
            "uploaded_at": _iso(row.get("file_created_at")),
            "sha256": file_hash,
            "sha256_source": file_hash_source,
        }
    return {
        "chunk_id": chunk_id,
        "cited": cited,
        "retrieved": recorded is not None,
        "available": True,
        "source_type": row.get("source_type"),
        "page": metadata.get("page") if isinstance(metadata.get("page"), int) else None,
        "storey": metadata.get("storey") if isinstance(metadata.get("storey"), str) else None,
        "text": text,
        "text_sha256": current_hash,
        "text_sha256_at_answer": hash_at_answer,
        "unchanged_since_answer": (hash_at_answer == current_hash) if hash_at_answer else None,
        "distance": recorded.get("distance") if recorded else None,
        "file": file_entry,
        "corpus": _corpus_entry(row),
    }


def _corpus_entry(row: dict[str, Any]) -> dict[str, Any] | None:
    """Corpus and licence of a licensed-corpus chunk (None for project chunks)."""
    if row.get("corpus_id") is None:
        return None
    return {
        "corpus_id": int(row["corpus_id"]),
        "corpus_name": row.get("corpus_name"),
        "licence_name": row.get("licence_name"),
        "licensor": row.get("licensor"),
        "licence_expires_at": _iso(row.get("licence_expires_at")),
    }


def build_bundle(
    *,
    project: dict[str, Any],
    answer: dict[str, Any],
    question: dict[str, Any] | None,
    provenance: dict[str, Any] | None,
    sources: list[dict[str, Any]],
    chunk_rows: list[dict[str, Any]],
    resolve_file_hash: FileHashResolver,
    exported_by: str | None,
    exported_at: datetime | None = None,
) -> dict[str, Any]:
    """Assemble the JSON bundle of one assistant answer.

    Parameters:
        project: project row (id, name).
        answer / question: chat message rows (question None when not found).
        provenance: the answer's provenance record (legacy records included).
        sources: the answer's stored `sources`.
        chunk_rows: `get_chunks_with_files` rows for `bundle_chunk_ids(sources, provenance)`.
        resolve_file_hash: returns (sha256, how it was obtained) for a chunk row's file.
        exported_by: user id of the caller.
    """
    ai_generated = bool((provenance or {}).get("ai_generated", True))
    rows_by_id = {int(row["id"]): row for row in chunk_rows}
    cited = set(cited_chunk_ids(sources))
    recorded = retrieved_chunks(provenance)
    chunk_entries = [
        _source_entry(chunk_id, rows_by_id.get(chunk_id), chunk_id in cited, recorded.get(chunk_id), resolve_file_hash)
        for chunk_id in bundle_chunk_ids(sources, provenance)
    ]
    other_sources = [
        source
        for source in sources
        if not (str(source.get("source_type")) in CHUNK_SOURCE_TYPES and _as_int(source.get("source_id")) is not None)
    ]
    answer_text = str(answer.get("content") or "")
    support = (provenance or {}).get("answer_support")
    support = support if isinstance(support, dict) else None
    return {
        "bundle_metadata": {
            "format": BUNDLE_FORMAT,
            "format_version": BUNDLE_FORMAT_VERSION,
            "contains_ai_generated_content": ai_generated,
            "disclosure": AI_DISCLOSURE if ai_generated else "This reply is a fixed system message, not AI-generated.",
            "exported_at": (exported_at or datetime.now(tz=timezone.utc)).isoformat(),
            "exported_by": exported_by,
            "system": settings.APP_NAME,
            "system_version": settings.APP_VERSION,
        },
        "project": {"id": int(project["id"]), "name": project.get("name")},
        "question": (
            {
                "message_id": int(question["id"]),
                "content": str(question.get("content") or ""),
                "content_sha256": sha256_text(str(question.get("content") or "")),
                "asked_at": _iso(question.get("created_at")),
                "asked_by": str(question["user_id"]) if question.get("user_id") else None,
            }
            if question
            else None
        ),
        "answer": {
            "message_id": int(answer["id"]),
            "content": answer_text,
            "content_sha256": sha256_text(answer_text),
            "answered_at": _iso(answer.get("created_at")),
            "thread_owner": str(answer["user_id"]) if answer.get("user_id") else None,
            "provenance": provenance,
            "support": support,
        },
        "sources": chunk_entries,
        "other_sources": other_sources,
    }


def bundle_filename(project_id: int, message_id: int, extension: str) -> str:
    """Download file name of a bundle."""
    return f"project-{project_id}-answer-{message_id}-provenance.{extension}"


def _support_line(support: dict[str, Any] | None) -> str:
    """README line of the answer policy's status."""
    if not support:
        return "not recorded"
    line = str(support.get("status"))
    if support.get("abstained"):
        line += " (abstained: no project source supports an answer)"
    if support.get("reason"):
        line += f"; reason: {support['reason']}"
    return line


def bundle_zip(bundle: dict[str, Any]) -> bytes:
    """Zip archive: bundle.json, sources/chunk-<id>.txt, README.txt and SHA256SUMS."""
    files: dict[str, bytes] = {
        "bundle.json": json.dumps(bundle, ensure_ascii=False, indent=2, default=str).encode("utf-8"),
    }
    for source in bundle["sources"]:
        if source.get("available"):
            header = (
                f"# chunk {source['chunk_id']}"
                f" | file: {(source.get('file') or {}).get('filename') or '-'}"
                f" | page: {source.get('page') if source.get('page') is not None else '-'}"
                f" | sha256: {source['text_sha256']}\n\n"
            )
            files[f"sources/chunk-{source['chunk_id']}.txt"] = (header + str(source["text"])).encode("utf-8")
    metadata = bundle["bundle_metadata"]
    files["README.txt"] = (
        f"Answer provenance bundle ({metadata['format']} v{metadata['format_version']})\n"
        f"System: {metadata['system']} {metadata['system_version']}\n"
        f"Exported at: {metadata['exported_at']}\n"
        f"AI-generated content: {'yes' if metadata['contains_ai_generated_content'] else 'no'}\n"
        f"Answer support: {_support_line(bundle['answer'].get('support'))}\n\n"
        f"{metadata['disclosure']}\n\n"
        "bundle.json holds the question, the answer, its provenance record and the sources.\n"
        "sources/ holds the text of each source chunk. SHA256SUMS lists the hash of every file.\n"
    ).encode("utf-8")
    sums = "".join(f"{hashlib.sha256(data).hexdigest()}  {name}\n" for name, data in sorted(files.items()))
    files["SHA256SUMS"] = sums.encode("utf-8")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return buffer.getvalue()
