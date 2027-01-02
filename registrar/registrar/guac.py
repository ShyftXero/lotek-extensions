"""A small guacamole protocol client. No Flask, no database.

The wire format is a text instruction: ``<len>.<value>,<len>.<value>,...;``, where the length counts
Unicode CHARACTERS, not bytes. Opening a connection is a dialogue: ``select`` a protocol (or the id of a
live connection, to JOIN it), guacd names the arguments it wants, ``connect`` answers them in that order,
and ``ready`` carries the connection id. A maintained client is not importable in this environment (see
the design record in registrar/docs), so this stays in tree and tiny.
"""

from __future__ import annotations

import codecs
import socket
from collections.abc import Collection

Instruction = tuple[str, ...]

# One unfinished instruction may not grow past this. guacd itself refuses far smaller ones.
_MAX_PENDING = 1 << 20


class ProtocolError(ValueError):
    """The peer sent something that is not the guacamole protocol."""


class GuacdError(Exception):
    """guacd refused the connection."""


def encode(*elements: str) -> str:
    """Encode one instruction."""
    return ",".join(f"{len(element)}.{element}" for element in elements) + ";"


class Decoder:
    """Turns a stream of chunks into instructions. A chunk may end anywhere, also inside a character."""

    def __init__(self) -> None:
        self._utf8 = codecs.getincrementaldecoder("utf-8")("replace")
        self._buf = ""

    def feed(self, data: bytes | str) -> list[Instruction]:
        self._buf += data if isinstance(data, str) else self._utf8.decode(data)
        out = []
        start = 0
        while (parsed := _parse(self._buf, start)) is not None:
            instruction, start = parsed
            out.append(instruction)
        self._buf = self._buf[start:]
        if len(self._buf) > _MAX_PENDING:
            raise ProtocolError("instruction too long")
        return out


def _parse(buf: str, i: int) -> tuple[Instruction, int] | None:
    """The instruction at ``i`` and where the next one starts, or None when it is not complete yet."""
    elements = []
    while True:
        dot = buf.find(".", i, i + 8)
        length = buf[i:dot] if dot >= 0 else buf[i:i + 8]
        if length and not (length.isascii() and length.isdigit()) or dot == i or len(length) == 8:
            raise ProtocolError("malformed instruction length")
        if dot < 0:
            return None
        end = dot + 1 + int(length)
        if end >= len(buf):
            return None
        elements.append(buf[dot + 1:end])
        if buf[end] == ";":
            return tuple(elements), end + 1
        if buf[end] != ",":
            raise ProtocolError("malformed instruction separator")
        i = end + 1


# What a browser may send on to guacd. A watcher answers the keep-alive and nothing else.
VIEW_OPCODES = frozenset({"sync", "ack", "nop", "disconnect"})
CONTROL_OPCODES = VIEW_OPCODES | {
    "key", "mouse", "touch", "size", "clipboard", "put", "get", "blob", "end",
}  # not "file": guacd 1.6.0 crashes on it while SFTP is not up, and the file drawer uploads with "put"


def upload_path(put: Instruction) -> str | None:
    """The path an upload writes to, or None when guacd could read another one than we do: it takes the
    path by position, ignores what follows, and ends a string at a NUL."""
    path = put[-1]
    return path if len(put) == 5 and "\0" not in path else None


# Streams that carry a person's data, not the screen -> where the instruction holds the stream index.
_PRIVATE_STREAMS = {"clipboard": 1, "file": 1, "pipe": 1, "argv": 1, "body": 2}
_PRIVATE = frozenset({"filesystem", "undefine", "ack"})
# Every instruction that opens a stream, in the same form.
_STREAMS = {**_PRIVATE_STREAMS, "img": 1, "audio": 1, "video": 1}


class StreamFilter:
    """Decides, in order, whether each guacd instruction passes. ``streams`` names the instructions whose
    stream is held back with its data, ``others`` those held back by themselves.

    Call it once for EVERY instruction, because the data of a stream (``blob``) is told apart by its index
    alone.
    """

    def __init__(self, streams: Collection[str], others: Collection[str] = ()) -> None:
        self._streams, self._others = streams, others
        self._hidden: set[str] = set()

    def __call__(self, instruction: Instruction) -> bool:
        opcode = instruction[0]
        if opcode in self._others:
            return False
        if opcode in _STREAMS:
            index = instruction[_STREAMS[opcode]:][:1]
            if opcode in self._streams:
                self._hidden.update(index)
                return False
            self._hidden.difference_update(index)  # guacd reuses the index of a stream it gave up
        if opcode in ("blob", "end"):
            index = instruction[1] if len(instruction) > 1 else ""
            hidden = index in self._hidden
            if opcode == "end":
                self._hidden.discard(index)
            return not hidden
        return True


def screen_only() -> StreamFilter:
    """What a recording and a watcher get: never the clipboard, never a file."""
    return StreamFilter(_PRIVATE_STREAMS, _PRIVATE)


def without_offered_files() -> StreamFilter:
    """What an operator gets: everything but a file that guacd offers by itself. It comes without its path,
    so it could not be audited. The file drawer's downloads (``body``) carry theirs."""
    return StreamFilter({"file"})


class GuacdSocket:
    """One TCP connection to guacd: one participant of one remote session."""

    def __init__(self, host: str, port: int, *, timeout: float = 30.0, opener=socket.create_connection):
        # guacd sends a keep-alive every few seconds, so a silent socket is a dead one.
        self._sock = opener((host, port), timeout)
        self._decoder = Decoder()
        self._ready: list[Instruction] = []

    def connect(self, target: str, *, args: dict[str, str], width: int, height: int, dpi: int) -> str:
        """Open ``target`` (a protocol, or the id of a live connection) and return the connection id.

        ``args`` are answered BY NAME and live in memory only. They are never logged.
        """
        self.send("select", target)
        names = self._expect("args")[1:]
        self.send("size", str(width), str(height), str(dpi))
        self.send("audio")
        self.send("video")
        self.send("image", "image/png", "image/jpeg")
        self.send("connect", *(n if n.startswith("VERSION_") else args.get(n, "") for n in names))
        return self._expect("ready")[1]

    def _expect(self, opcode: str) -> Instruction:
        while True:
            if not self._ready:
                got = self.read()
                if got is None:
                    raise GuacdError("guacd closed the connection")
                self._ready = got
                continue
            instruction = self._ready.pop(0)
            if instruction[0] == opcode:
                return instruction
            if instruction[0] == "error":
                raise GuacdError(instruction[1] if len(instruction) > 1 else "refused")

    def send(self, *instruction: str) -> None:
        self._sock.sendall(encode(*instruction).encode("utf-8"))

    def read(self) -> list[Instruction] | None:
        """The next instructions (maybe none yet), or None when guacd has closed."""
        if self._ready:
            ready, self._ready = self._ready, []
            return ready
        chunk = self._sock.recv(65536)
        return self._decoder.feed(chunk) if chunk else None

    def close(self) -> None:
        try:
            self._sock.shutdown(socket.SHUT_RDWR)  # wakes a reader that waits in recv
        except OSError:
            pass
        self._sock.close()
