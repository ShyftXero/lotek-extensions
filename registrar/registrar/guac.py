"""A small guacamole protocol client. Framing only: no network, no Flask.

The wire format is a text instruction: ``<len>.<value>,<len>.<value>,...;``. Phase 1 needs the
handshake (``select``, ``size``, ``audio``, ``video``, ``image``, ``connect``) and a byte bridge.
A maintained client is not importable in this environment (see registrar/docs design record), so
this stays in tree and tiny.
"""

from __future__ import annotations

import socket
from collections.abc import Iterator


def encode(*elements: str) -> bytes:
    """Encode one instruction. Values are sent as UTF-8; length is the byte length."""
    parts = []
    for element in elements:
        raw = element.encode("utf-8")
        parts.append(f"{len(raw)}.".encode("ascii") + raw)
    return b",".join(parts) + b";"


def decode(buf: bytes) -> tuple[list[tuple[str, ...]], bytes]:
    """Pull every complete instruction out of ``buf``. Returns (instructions, remainder)."""
    out: list[tuple[str, ...]] = []
    i = 0
    n = len(buf)
    while i < n:
        elements: list[str] = []
        while True:
            dot = buf.find(b".", i)
            if dot < 0 or dot == i:
                return out, buf[i:]
            length_text = buf[i:dot]
            if not length_text.isdigit():
                return out, buf[i:]
            length = int(length_text)
            start = dot + 1
            end = start + length
            if end >= n:
                return out, buf[i:]
            sep = buf[end:end + 1]
            if sep not in (b",", b";"):
                return out, buf[i:]
            elements.append(buf[start:end].decode("utf-8", "replace"))
            i = end + 1
            if sep == b";":
                out.append(tuple(elements))
                break
    return out, b""


def handshake(*, protocol: str, width: int, height: int, dpi: int = 96,
              args: dict[str, str] | None = None) -> list[bytes]:
    """The instructions a client sends to open one connection.

    ``args`` are the connection parameters guacd asks for after ``select`` (hostname, port,
    username, and for SSH the private key). The caller fills them from memory. This function does
    not log them and does not persist them.
    """
    frames = [
        encode("select", protocol),
        encode("size", str(int(width)), str(int(height)), str(int(dpi))),
        encode("audio"),
        encode("video"),
        encode("image", "image/png", "image/jpeg"),
    ]
    if args:
        # ``connect`` carries the arg values in the order guacd named them. The caller passes an
        # ordered mapping (hostname, port, then credentials).
        frames.append(encode("connect", *args.values()))
    else:
        frames.append(encode("connect"))
    return frames


class GuacdSocket:
    """A thin TCP client to a guacd daemon. Tests substitute a fake ``send``/``recv``."""

    def __init__(self, host: str, port: int, *, timeout: float = 10.0,
                 opener=socket.create_connection):
        self._sock = opener((host, port), timeout)
        self._buf = b""

    def send_instruction(self, frame: bytes) -> None:
        self._sock.sendall(frame)

    def recv_instructions(self) -> list[tuple[str, ...]]:
        chunk = self._sock.recv(65536)
        if not chunk:
            return []
        self._buf += chunk
        got, self._buf = decode(self._buf)
        return got

    def iter_raw(self) -> Iterator[bytes]:
        while True:
            chunk = self._sock.recv(65536)
            if not chunk:
                return
            yield chunk

    def iter_ready(self) -> Iterator[bytes]:
        """Yield what is already buffered, without blocking when the socket is idle."""
        sock = self._sock
        timeout = sock.gettimeout()
        sock.settimeout(0.0)
        try:
            while True:
                try:
                    chunk = sock.recv(65536)
                except (BlockingIOError, TimeoutError):
                    return
                if not chunk:
                    return
                yield chunk
        finally:
            sock.settimeout(timeout)

    def send_raw(self, data: bytes) -> None:
        self._sock.sendall(data)

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass
