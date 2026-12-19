"""Sandboxed parsing of untrusted files (docs/security.md, "Sandboxed parsing").

`run_connector` runs a connector's `run()` lifecycle. File connectors (PDF, IFC) run in a child
process (`python -m backend.pipeline.sandbox`) when PARSER_SANDBOX_ENABLED, so a malicious or
huge file can at worst kill that child, never the API worker:

- **CPU time**: RLIMIT_CPU = PARSER_SANDBOX_CPU_SECONDS (SIGXCPU, then SIGKILL);
- **memory**: RLIMIT_AS = PARSER_SANDBOX_MEMORY_MB (Linux; macOS does not enforce it);
- **file writes**: RLIMIT_FSIZE = PARSER_SANDBOX_MAX_FILE_WRITE_MB, no core dumps;
- **wall clock**: the caller's timeout (PIPELINE_TIMEOUT_SECONDS); the whole process group
  (Tesseract included) is killed past it;
- **output**: at most PARSER_SANDBOX_MAX_OUTPUT_MB of JSON is read back.

The child gets a minimal environment (no database URL, API keys or other secrets from the
parent's environment), a private temporary working directory, and the parsing settings in its job.
Its result travels back as **JSON, never pickle**: a parser exploited inside the child cannot
make the API process execute code by crafting its answer, and the answer is validated field by
field. This contains resource exhaustion and parser crashes; it is not a privilege boundary (the
child runs as the same user; the non-root, read-only container is the next layer).

The connector interface is unchanged: the child rebuilds the connector as
`<module>.<class>(file_path=...)`, so a sandboxed connector class must be importable at module
level and constructible from its file path, like `PDFConnector` and `IFCConnector`.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import os
import signal
import sys
import tempfile
from contextlib import suppress
from pathlib import Path
from typing import Any

from backend.core.config import settings
from backend.core.paths import REPO_ROOT
from backend.pipeline.connectors.base import (
    Chunk,
    ConnectorStatus,
    DataConnector,
    ExtractionResult,
    FileConnector,
    ValidationReport,
)

logger = logging.getLogger(__name__)

# Settings the parsers read, forwarded to the child (it does not see the parent's in-memory values).
FORWARDED_SETTINGS = ("OCR_QUALITY_THRESHOLD", "OCR_DPI", "OCR_LANG", "CHUNK_SIZE", "CHUNK_OVERLAP", "LOG_LEVEL")
# Environment variables passed through to the child; everything else (secrets included) is dropped.
_ENV_ALLOW_LIST = (
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TESSDATA_PREFIX",
    "LD_LIBRARY_PATH",
    "SYSTEMROOT",
)
# Neutral values so the child's Settings() validates whatever the .env file says about features
# it does not use (auth, Redis).
_CHILD_ENV_OVERRIDES = {
    "AUTH_ENABLED": "false",
    "LOCAL_AUTH_ENABLED": "false",
    "LOCAL_AUTH_NOTIFIER": "none",
    "RATE_LIMIT_STORE": "memory",
    "UPLOAD_SCAN": "none",
    "PARSER_SANDBOX_ENABLED": "false",
    "PYTHONDONTWRITEBYTECODE": "1",
    "PYTHONUNBUFFERED": "1",
    "OMP_NUM_THREADS": "1",
    "OPENBLAS_NUM_THREADS": "1",
    "OMP_THREAD_LIMIT": "1",  # Tesseract
}
_STDERR_TAIL_BYTES = 8192
_READ_BYTES = 64 * 1024
_CPU_GRACE_SECONDS = 5  # hard RLIMIT_CPU (SIGKILL) after the soft one (SIGXCPU)
_SIGNAL_MESSAGES = {
    getattr(signal, "SIGXCPU", None): "Parser CPU time limit exceeded.",
    signal.SIGKILL: "Parser process killed (resource limit reached).",
    signal.SIGSEGV: "Parser process crashed.",
    getattr(signal, "SIGXFSZ", None): "Parser file size limit exceeded.",
    signal.SIGABRT: "Parser process aborted.",
}


class SandboxError(RuntimeError):
    """The connector cannot run in the sandbox (not importable, bad result)."""


def _error_result(message: str) -> ExtractionResult:
    return ExtractionResult(
        status=ConnectorStatus.ERROR,
        chunks=[],
        validation=ValidationReport(is_valid=False, errors=[message]),
        error_message=message,
    )


def connector_spec(connector: DataConnector) -> str:
    """`module:QualName` of the connector class, which the child imports."""
    cls = type(connector)
    if "<locals>" in cls.__qualname__ or cls.__module__ == "__main__":
        msg = f"Connector {cls.__qualname__} is not importable at module level and cannot be sandboxed."
        raise SandboxError(msg)
    return f"{cls.__module__}:{cls.__qualname__}"


def _child_env(work_dir: str) -> dict[str, str]:
    env = {name: os.environ[name] for name in _ENV_ALLOW_LIST if name in os.environ}
    env.update(_CHILD_ENV_OVERRIDES)
    env["ENVIRONMENT"] = settings.ENVIRONMENT
    env["PYTHONPATH"] = str(REPO_ROOT)
    env["TMPDIR"] = env["TEMP"] = env["TMP"] = work_dir
    return env


def _limits() -> dict[str, int]:
    return {
        "cpu_seconds": settings.PARSER_SANDBOX_CPU_SECONDS,
        "memory_bytes": settings.PARSER_SANDBOX_MEMORY_MB * 1024 * 1024,
        "file_write_bytes": settings.PARSER_SANDBOX_MAX_FILE_WRITE_MB * 1024 * 1024,
    }


async def run_connector(connector: DataConnector, timeout: float) -> ExtractionResult:
    """Run `connector.run()` with a wall-clock `timeout` (raises asyncio.TimeoutError).

    File connectors run in the sandboxed child process when PARSER_SANDBOX_ENABLED; other
    connectors (API calls) and a disabled sandbox use a worker thread of this process.
    """
    if settings.PARSER_SANDBOX_ENABLED and isinstance(connector, FileConnector):
        return await run_sandboxed(connector, timeout)
    return await asyncio.wait_for(asyncio.to_thread(connector.run), timeout=timeout)


async def _read_capped(stream: asyncio.StreamReader, cap: int) -> tuple[bytes, bool]:
    """Read until EOF; stop at `cap` bytes and report the overflow."""
    buffer = bytearray()
    while chunk := await stream.read(_READ_BYTES):
        if len(buffer) + len(chunk) > cap:
            return bytes(buffer), True
        buffer += chunk
    return bytes(buffer), False


async def _read_tail(stream: asyncio.StreamReader) -> bytes:
    tail = b""
    while chunk := await stream.read(_READ_BYTES):
        tail = (tail + chunk)[-_STDERR_TAIL_BYTES:]
    return tail


def _kill_group(process: asyncio.subprocess.Process) -> None:
    if process.returncode is not None:
        return
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGKILL)
    with suppress(ProcessLookupError):
        process.kill()


async def run_sandboxed(connector: FileConnector, timeout: float) -> ExtractionResult:
    """Run a file connector in the resource-limited child process (see module docstring)."""
    try:
        spec = connector_spec(connector)
    except SandboxError as exc:
        return _error_result(str(exc))
    job = {
        "connector": spec,
        "file_path": str(Path(connector.file_path).resolve()),
        "settings": {name: getattr(settings, name) for name in FORWARDED_SETTINGS},
        "limits": _limits(),
    }
    max_output = settings.PARSER_SANDBOX_MAX_OUTPUT_MB * 1024 * 1024

    with tempfile.TemporaryDirectory(prefix="bi-parse-") as work_dir:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-P",  # no script/cwd directory on sys.path
            "-m",
            "backend.pipeline.sandbox",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_child_env(work_dir),
            cwd=work_dir,
            start_new_session=True,  # own process group: Tesseract is killed with it
        )
        try:

            async def _exchange() -> tuple[tuple[bytes, bool], bytes]:
                assert process.stdin is not None and process.stdout is not None and process.stderr is not None
                process.stdin.write(json.dumps(job).encode("utf-8"))
                with suppress(ConnectionError):
                    await process.stdin.drain()
                process.stdin.close()
                stdout_task = asyncio.ensure_future(_read_capped(process.stdout, max_output))
                stderr_task = asyncio.ensure_future(_read_tail(process.stderr))
                try:
                    output = await stdout_task
                    if output[1]:
                        _kill_group(process)
                    stderr_tail = await stderr_task
                    await process.wait()
                finally:
                    stdout_task.cancel()
                    stderr_task.cancel()
                return output, stderr_tail

            (stdout, overflow), stderr_tail = await asyncio.wait_for(_exchange(), timeout=timeout)
        finally:
            _kill_group(process)  # timeout or cancellation: no orphan parser keeps running
            with suppress(ProcessLookupError):
                await process.wait()

    stderr_text = stderr_tail.decode("utf-8", errors="replace")
    if overflow:
        logger.warning("Parser output of %s exceeded PARSER_SANDBOX_MAX_OUTPUT_MB.", spec)
        return _error_result("Parser output too large.")
    returncode = process.returncode or 0
    if returncode != 0:
        if returncode < 0:
            message = _SIGNAL_MESSAGES.get(-returncode, f"Parser process killed by signal {-returncode}.")
        else:
            message = f"Parser process failed (exit code {returncode})."
        logger.warning("%s %s; stderr tail:\n%s", spec, message, stderr_text)
        return _error_result(message)
    if stderr_text.strip():
        logger.debug("Parser %s stderr:\n%s", spec, stderr_text)
    try:
        return decode_result(json.loads(stdout), connector.source_type, connector.source_id)
    except (ValueError, TypeError, KeyError) as exc:
        logger.warning("Parser %s returned an invalid result: %s", spec, exc)
        return _error_result("Parser returned an invalid result.")


# --------------------------------------------------------------------------- result encoding


def encode_result(result: ExtractionResult) -> dict[str, Any]:
    """JSON-ready form of an ExtractionResult (child side)."""
    return {
        "status": result.status.value,
        "error_message": result.error_message,
        "validation": {
            "is_valid": result.validation.is_valid,
            "errors": list(result.validation.errors),
            "warnings": list(result.validation.warnings),
            "stats": dict(result.validation.stats),
        },
        "chunks": [
            {"text": chunk.text, "source_id": chunk.source_id, "metadata": chunk.metadata, "chunk_id": chunk.chunk_id}
            for chunk in result.chunks
        ],
    }


def _expect(value: Any, kind: type | tuple[type, ...], label: str) -> Any:
    if not isinstance(value, kind) or isinstance(value, bool) and kind is not bool:
        msg = f"{label}: unexpected type {type(value).__name__}."
        raise TypeError(msg)
    return value


def _string_list(value: Any, label: str) -> list[str]:
    return [_expect(item, str, label) for item in _expect(value, list, label)]


def decode_result(payload: Any, source_type: Any, source_id: str) -> ExtractionResult:
    """Validate the child's JSON and rebuild the ExtractionResult (parent side).

    The source type and id come from the parent's connector, never from the child.
    """
    payload = _expect(payload, dict, "result")
    status = ConnectorStatus(_expect(payload["status"], str, "status"))
    error_message = payload.get("error_message")
    if error_message is not None:
        _expect(error_message, str, "error_message")
    validation = _expect(payload["validation"], dict, "validation")
    report = ValidationReport(
        is_valid=_expect(validation["is_valid"], bool, "is_valid"),
        errors=_string_list(validation.get("errors", []), "errors"),
        warnings=_string_list(validation.get("warnings", []), "warnings"),
        stats=_expect(validation.get("stats", {}), dict, "stats"),
    )
    chunks = []
    for item in _expect(payload["chunks"], list, "chunks"):
        item = _expect(item, dict, "chunk")
        chunks.append(
            Chunk(
                text=_expect(item["text"], str, "chunk.text"),
                source_type=source_type,
                source_id=_expect(item.get("source_id", source_id), str, "chunk.source_id"),
                metadata=_expect(item.get("metadata", {}), dict, "chunk.metadata"),
                chunk_id=_expect(item.get("chunk_id", ""), str, "chunk.chunk_id"),
            )
        )
    return ExtractionResult(status=status, chunks=chunks, validation=report, error_message=error_message)


# --------------------------------------------------------------------------- child process


def apply_limits(limits: dict[str, int]) -> list[str]:
    """Set the child's rlimits (soft = hard, so they cannot be raised back); return failures."""
    import resource

    failures: list[str] = []
    cpu = int(limits.get("cpu_seconds", 0))
    wanted = [
        ("RLIMIT_CORE", 0, 0),
        ("RLIMIT_CPU", cpu, cpu + _CPU_GRACE_SECONDS) if cpu > 0 else None,
        ("RLIMIT_AS", int(limits.get("memory_bytes", 0)), int(limits.get("memory_bytes", 0)))
        if int(limits.get("memory_bytes", 0)) > 0
        else None,
        ("RLIMIT_FSIZE", int(limits.get("file_write_bytes", 0)), int(limits.get("file_write_bytes", 0)))
        if int(limits.get("file_write_bytes", 0)) > 0
        else None,
    ]
    for entry in wanted:
        if entry is None:
            continue
        name, soft, hard = entry
        try:
            limit = getattr(resource, name)
            _, current_hard = resource.getrlimit(limit)
            if current_hard != resource.RLIM_INFINITY:
                soft, hard = min(soft, current_hard), min(hard, current_hard)
            resource.setrlimit(limit, (soft, hard))
        except (AttributeError, ValueError, OSError) as exc:
            failures.append(f"{name}: {exc}")
    return failures


def _child_main() -> int:
    # The result goes to the original stdout; anything libraries print goes to stderr.
    result_stream = os.fdopen(os.dup(1), "w", encoding="utf-8")
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    job = json.loads(sys.stdin.read())
    for failure in apply_limits(job.get("limits", {})):
        print(f"sandbox: limit not applied: {failure}", file=sys.stderr)

    logging.basicConfig(level=str(job.get("settings", {}).get("LOG_LEVEL", "WARNING")).upper(), stream=sys.stderr)
    from backend.core.config import settings as child_settings

    for name, value in job.get("settings", {}).items():
        if name in FORWARDED_SETTINGS:
            setattr(child_settings, name, value)

    module_name, _, qualname = str(job["connector"]).partition(":")
    target: Any = importlib.import_module(module_name)
    for part in qualname.split("."):
        target = getattr(target, part)
    if not (isinstance(target, type) and issubclass(target, FileConnector)):
        print(f"sandbox: {job['connector']} is not a FileConnector", file=sys.stderr)
        return 2
    try:
        result = target(file_path=Path(job["file_path"])).run()
    except MemoryError:
        result = _error_result("Parser ran out of memory.")
    if result.status == ConnectorStatus.ERROR and not result.error_message:
        result.error_message = "Parsing failed (resource limit reached?)."  # MemoryError has no text
    json.dump(encode_result(result), result_stream, default=str)
    result_stream.flush()
    return 0


if __name__ == "__main__":
    sys.exit(_child_main())
