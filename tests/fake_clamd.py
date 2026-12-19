"""A minimal clamd speaking the INSTREAM/PING protocol over TCP, for tests.

Runs in a background thread so both asyncio tests and the synchronous TestClient can use it.
A stream containing `MALWARE_MARKER` is reported as infected (a stand-in for EICAR, which would
make antivirus software on the developer's machine quarantine the test sources).
"""

from __future__ import annotations

import socket
import socketserver
import struct
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field

MALWARE_MARKER = b"BI-TEST-MALWARE-MARKER-7f3c"
SIGNATURE = "BI.Test.Marker-1"


@dataclass
class FakeClamdState:
    mode: str = "normal"  # normal | hang | garbage | close
    max_stream_bytes: int = 10 * 1024 * 1024
    scanned: list[bytes] = field(default_factory=list)
    commands: list[bytes] = field(default_factory=list)


def _read_exact(sock: socket.socket, size: int) -> bytes:
    data = b""
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise ConnectionError("client closed")
        data += chunk
    return data


class _Handler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        state: FakeClamdState = self.server.state  # type: ignore[attr-defined]
        sock: socket.socket = self.request
        command = b""
        while not command.endswith(b"\0"):
            byte = sock.recv(1)
            if not byte:
                return
            command += byte
        state.commands.append(command)
        if state.mode == "close":
            return
        if command == b"zPING\0":
            sock.sendall(b"PONG\0")
            return
        if command != b"zINSTREAM\0":
            sock.sendall(b"UNKNOWN COMMAND\0")
            return
        data = b""
        while True:
            (size,) = struct.unpack("!I", _read_exact(sock, 4))
            if size == 0:
                break
            data += _read_exact(sock, size)
            if len(data) > state.max_stream_bytes:
                sock.sendall(b"INSTREAM size limit exceeded. ERROR\0")
                return
        state.scanned.append(data)
        if state.mode == "hang":
            time.sleep(5)
            return
        if state.mode == "garbage":
            sock.sendall(b"something unexpected\0")
            return
        if MALWARE_MARKER in data:
            sock.sendall(f"stream: {SIGNATURE} FOUND\0".encode())
        else:
            sock.sendall(b"stream: OK\0")


class _Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


@contextmanager
def fake_clamd() -> Iterator[tuple[str, int, FakeClamdState]]:
    """Start a fake clamd on 127.0.0.1 (random port); yield (host, port, state)."""
    server = _Server(("127.0.0.1", 0), _Handler)
    server.state = FakeClamdState()  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield "127.0.0.1", server.server_address[1], server.state  # type: ignore[attr-defined]
    finally:
        server.shutdown()
        server.server_close()


def unused_port() -> int:
    """A local TCP port nothing listens on (for 'scanner down' tests)."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]
