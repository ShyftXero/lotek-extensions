"""A small guacamole protocol client: framing, the opening handshake, and a TCP link to guacd. No Flask.

The wire format is a text instruction: ``<len>.<value>,<len>.<value>,...;``, where a length counts
Unicode characters, not bytes. No maintained Python client is importable here (see the design record),
and only the handshake needs one: after it, the browser and guacd talk to each other and this side copies.
"""

from __future__ import annotations

import codecs
import socket

# The protocol version this handshake speaks: 1.1.0 introduced free handshake order and ``timezone``.
_VERSION = "VERSION_1_1_0"

# guacd reads no longer length than this.
_MAX_LENGTH_DIGITS = 5


class GuacdError(Exception):
    """guacd did not answer the handshake the way the protocol says."""


def encode(*elements: str) -> str:
    """Encode one instruction."""
    return ",".join(f"{len(element)}.{element}" for element in elements) + ";"


def decode(text: str) -> tuple[list[tuple[str, ...]], str]:
    """Pull every complete instruction out of ``text``. Returns (instructions, remainder)."""
    out: list[tuple[str, ...]] = []
    elements: list[str] = []
    done = i = 0
    while True:
        dot = text.find(".", i)
        if dot < 0:
            return out, text[done:]
        if dot - i > _MAX_LENGTH_DIGITS or not text[i:dot].isdecimal():
            raise GuacdError("malformed instruction")
        end = dot + 1 + int(text[i:dot])
        if end >= len(text):
            return out, text[done:]
        elements.append(text[dot + 1:end])
        i = end + 1
        if text[end] == ";":
            out.append(tuple(elements))
            elements = []
            done = i
        elif text[end] != ",":
            raise GuacdError("malformed instruction")


class GuacdSocket:
    """One TCP connection to guacd. Text in, text out; a character split over two reads is put together."""

    # guacd sends a keep-alive every 5 seconds, so silence for this long means it is gone.
    TIMEOUT = 30.0

    def __init__(self, host: str, port: int, *, opener=socket.create_connection):
        self._sock = opener((host, port), self.TIMEOUT)
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")

    def send(self, text: str) -> None:
        self._sock.sendall(text.encode("utf-8"))

    def recv(self) -> str:
        """The next piece of the stream, or "" when guacd has closed it."""
        while chunk := self._sock.recv(65536):
            if text := self._decoder.decode(chunk):
                return text
        return ""

    def open(self, protocol: str, params: dict[str, str], *, width: int, height: int, dpi: int) -> None:
        """Run the handshake. ``params`` are connection parameters by guacd's own names.

        guacd answers ``select`` with the names it wants, in its order, and ``connect`` has to carry one
        value for each: a parameter it did not ask for is not sent, one we do not have goes out empty.
        """
        self.send(encode("select", protocol))
        buffer = ""
        instructions: list[tuple[str, ...]] = []
        while not instructions:
            piece = self.recv()
            if not piece:
                raise GuacdError("guacd closed the connection during the handshake")
            instructions, buffer = decode(buffer + piece)
        opcode, *names = instructions[0]
        if opcode != "args":
            raise GuacdError(f"guacd answered select with {opcode!r}")
        values = [_VERSION if name.startswith("VERSION_") else params.get(name, "") for name in names]
        self.send(
            encode("size", str(width), str(height), str(dpi))
            + encode("audio") + encode("video") + encode("image", "image/png", "image/jpeg")
            + encode("connect", *values)
        )

    def close(self) -> None:
        """Close both directions, which also wakes a reader blocked in :meth:`recv`."""
        try:
            self._sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self._sock.close()
