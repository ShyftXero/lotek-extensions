"""The Waiter collector: runs one ``interactsh-client`` per capture session, inside its own container.

Standard library only. The container holds the process and a short buffer. Waiter holds the evidence: it
reads records by cursor and stores them, and a read with ``after=N`` acknowledges every record up to N.

What this adds to the client, and why:

* **Verified TLS to a pinned server.** Every request of the client goes through :class:`Relay`, in clear on
  container loopback. The relay alone connects to the outside: to the selected server on port 443, after it
  verified the certificate. The client does no TLS, so no option or retry of it can weaken the check. Keep it.
* **A contact time.** The client does not report most failed polls. The relay sees the status of each one.
"""

from __future__ import annotations

import hmac
import json
import os
import re
import shutil
import signal
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from http.client import HTTPException, HTTPSConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

CLIENT = os.environ.get("WAITER_CLIENT", "interactsh-client")
PORT = 8080
POLL_SECONDS = 5
#: A stop lets the client poll for this long before it is told to end: two polls and a margin.
DRAIN_SECONDS = 2 * POLL_SECONDS + 2
#: How long the client may take to deregister and exit after SIGINT. Then it is killed.
EXIT_SECONDS = 15
#: How long the server may stay silent. The client gives up after 10 s: the relay must notice first.
SERVER_SECONDS = 8
MAX_SESSIONS = 50
MAX_RECORD_BYTES = 4 * 1024 * 1024
MAX_BUFFER_BYTES = 32 * 1024 * 1024
MAX_BATCH_BYTES = 4 * 1024 * 1024
MAX_REQUEST_BYTES = 4096
MIN_TOKEN_CHARS = 32

_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_SECRET = re.compile(r"(secret=)[^&\s\"]+")
_SESSION = re.compile(r"[0-9a-f-]{36}")
_LETTERS = frozenset("abcdefghijklmnopqrstuvwxyz")
_LABEL = _LETTERS | frozenset("0123456789-")


def is_host_name(text: str) -> bool:
    """One lower-case DNS name of two labels or more. Not a pattern: CodeQL reports one as slow."""
    labels = text.split(".")
    return (
        len(text) <= 253
        and len(labels) >= 2
        and all(0 < len(label) <= 63 and _LABEL.issuperset(label) for label in labels)
        and not any(label.startswith("-") or label.endswith("-") for label in labels)
        and len(labels[-1]) >= 2
        and _LETTERS.issuperset(labels[-1])
    )


def clean_log(line: str) -> str:
    """One client log line that is safe to show: no colour codes, no session secret, bounded."""
    return _SECRET.sub(r"\1[redacted]", _ANSI.sub("", line)).strip()[:500]


class Relay:
    """The HTTP proxy of ONE client, on container loopback, to ONE server over verified TLS."""

    def __init__(self, server: str) -> None:
        self.server = server
        self.tls = ssl.create_default_context()
        #: When the server last accepted the registration or a poll, and what has failed since.
        self.contact_at: float | None = None
        self.contact_error: str | None = None
        handler = type("BoundRelayHandler", (RelayHandler,), {"relay": self})
        self._http = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.url = f"http://127.0.0.1:{self._http.server_port}"
        threading.Thread(target=self._http.serve_forever, args=(0.1,), daemon=True).start()

    def close(self) -> None:
        self._http.shutdown()
        self._http.server_close()

    def note(self, path: str, problem: str | None) -> None:
        if problem:
            self.contact_error = clean_log(f"{self.server} {path}: {problem}")
        elif path != "/deregister":  # it proves no poll, so it must not hide that the last ones failed
            self.contact_at, self.contact_error = time.time(), None


class RelayHandler(BaseHTTPRequestHandler):
    relay: Relay
    timeout = 10

    def log_message(self, format: str, *args) -> None:  # noqa: A002 - the base class names it
        pass

    def _forward(self) -> None:
        url = urlsplit(self.path)
        if (url.scheme, url.netloc) != ("http", self.relay.server):
            return self.send_error(403)
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        target = f"{url.path}?{url.query}" if url.query else url.path
        upstream = HTTPSConnection(self.relay.server, timeout=SERVER_SECONDS, context=self.relay.tls)
        try:
            try:
                upstream.request(self.command, target, body or None)
                reply = upstream.getresponse()
            except (OSError, HTTPException) as exc:
                self.relay.note(url.path, str(exc) or type(exc).__name__)
                self.send_response(502)
                self.end_headers()
                self.wfile.write(str(exc).encode())
                return
            # No header is passed on: a redirect has no target for the client. A reply that breaks off reaches
            # the client cut, and the client reports that it cannot read it.
            self.send_response(reply.status)
            self.end_headers()
            shutil.copyfileobj(reply, self.wfile)
            self.relay.note(url.path, None if reply.status == 200 else f"HTTP status {reply.status}")
        except (OSError, HTTPException) as exc:
            self.relay.note(url.path, f"the reply broke off: {exc}")
        finally:
            upstream.close()

    do_GET = do_POST = _forward  # no CONNECT: the client gets no connection that the relay cannot see


class Capture:
    """One supervised ``interactsh-client`` and its buffer of records that Waiter has not stored yet."""

    def __init__(self, server: str) -> None:
        self.server = server
        self.state = "running"  # running | stopping | exited
        self.address: str | None = None
        self.outcome: str | None = None
        self.error: str | None = None
        self.errors = 0
        self.dropped = 0
        self._records: deque[tuple[int, str, bool]] = deque()
        self._seq = 0
        self._buffered = 0
        self._lock = threading.Lock()
        self._workdir = Path(tempfile.mkdtemp(prefix="waiter-"))
        self._relay = Relay(server)
        env = {k: v for k, v in os.environ.items() if k.lower() not in ("no_proxy", "all_proxy")}
        env |= {
            "HOME": str(self._workdir),
            "HTTPS_PROXY": self._relay.url,
            "HTTP_PROXY": self._relay.url,
        }
        try:
            self._process = subprocess.Popen(
                [
                    CLIENT, "-server", f"http://{server}", "-no-http-fallback", "-disable-update-check",
                    "-json", "-poll-interval", str(POLL_SECONDS),
                    "-payload-store", "-payload-store-file", str(self._workdir / "address"),
                ],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env=env, cwd=self._workdir,
            )
        except OSError:
            self._relay.close()
            shutil.rmtree(self._workdir, ignore_errors=True)
            raise
        self._log_reader = threading.Thread(target=self._read_log, daemon=True)
        self._log_reader.start()
        threading.Thread(target=self._read_records, daemon=True).start()

    def _read_log(self) -> None:
        assert self._process.stderr is not None
        while line := self._process.stderr.readline(65536):
            text = clean_log(line.decode("utf-8", "replace"))
            if text.startswith(("[ERR]", "[FTL]")):
                with self._lock:
                    self.error, self.errors = text, self.errors + 1

    def _read_records(self) -> None:
        out = self._process.stdout
        assert out is not None
        while line := out.readline(MAX_RECORD_BYTES + 1):
            truncated = not line.endswith(b"\n")
            if truncated:
                rest = line
                while rest and not rest.endswith(b"\n"):
                    rest = out.readline(65536)
                line = line[:MAX_RECORD_BYTES]
            if line.strip():
                self._store(line.rstrip(b"\n").decode("utf-8", "replace"), truncated)
        self._process.wait()
        self._log_reader.join(5)
        self._read_address()
        self._relay.close()
        shutil.rmtree(self._workdir, ignore_errors=True)
        with self._lock:
            self.state = "exited"

    def _store(self, raw: str, truncated: bool) -> None:
        with self._lock:
            if self._buffered + len(raw) > MAX_BUFFER_BYTES:
                self.dropped += 1
                return
            self._seq += 1
            self._buffered += len(raw)
            self._records.append((self._seq, raw, truncated))

    def _read_address(self) -> None:
        if self.address is None:
            try:
                text = (self._workdir / "address").read_text()
            except OSError:
                return
            if text.endswith("\n"):  # the client writes the newline last
                self.address = text.split("\n", 1)[0].strip()

    def stop(self) -> None:
        with self._lock:
            if self.state != "running":
                return
            self.state = "stopping"
        threading.Thread(target=self._drain, daemon=True).start()

    def _drain(self) -> None:
        for patience, act, outcome in (
            (DRAIN_SECONDS, lambda: self._process.send_signal(signal.SIGINT), "drained"),
            (EXIT_SECONDS, self._process.kill, "killed"),
        ):
            try:
                self._process.wait(patience)
                return
            except subprocess.TimeoutExpired:
                self.outcome = outcome
                act()

    def discard(self) -> None:
        self._process.kill()

    def snapshot(self, after: int) -> dict:
        self._read_address()
        with self._lock:
            while self._records and self._records[0][0] <= after:
                self._buffered -= len(self._records.popleft()[1])
            batch: list[dict] = []
            size = 0
            for seq, raw, truncated in self._records:
                if batch and size + len(raw) > MAX_BATCH_BYTES:
                    break
                size += len(raw)
                batch.append({"seq": seq, "raw": raw, "truncated": truncated})
            return {
                "state": self.state,
                "address": self.address,
                "outcome": self.outcome,
                "error": self.error,
                "errors": self.errors,
                "dropped": self.dropped,
                "contact_at": self._relay.contact_at,
                "contact_error": self._relay.contact_error,
                "records": batch,
                "more": len(batch) < len(self._records),
            }


class Collector:
    """Every capture in this container, and the one token that may reach them."""

    def __init__(self) -> None:
        self._token: str | None = None
        self._captures: dict[str, Capture] = {}
        self._lock = threading.Lock()

    def authorized(self, header: str | None) -> bool:
        """The FIRST token presented owns this container until it restarts.

        The host starts a service container without a secret, and a scanner container on the host network
        can reach this port. Should such a process claim first, Waiter is refused and says so: it gets no
        evidence, and nothing is captured in silence.
        """
        token = (header or "").removeprefix("Bearer ")
        if len(token) < MIN_TOKEN_CHARS:
            return False
        with self._lock:
            if self._token is None:
                self._token = token
            return hmac.compare_digest(self._token.encode(), token.encode())

    def start(self, session: str, server: str) -> Capture | None:
        """The capture for ``session``, started once. ``None`` when the container is full."""
        with self._lock:
            capture = self._captures.get(session)
            if capture is None and len(self._captures) < MAX_SESSIONS:
                capture = self._captures[session] = Capture(server)
            return capture

    def get(self, session: str) -> Capture | None:
        with self._lock:
            return self._captures.get(session)

    def held(self) -> list[str]:
        with self._lock:
            return list(self._captures)

    def forget(self, session: str) -> None:
        with self._lock:
            capture = self._captures.pop(session, None)
        if capture is not None:
            capture.discard()


class Handler(BaseHTTPRequestHandler):
    collector: Collector
    timeout = 30

    def log_message(self, format: str, *args) -> None:  # noqa: A002 - the base class names it
        pass

    def _reply(self, status: int, body: dict) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _route(self) -> None:
        url = urlsplit(self.path)
        if self.command == "GET" and url.path == "/health":
            return self._reply(200, {"ok": True})
        if not self.collector.authorized(self.headers.get("Authorization")):
            return self._reply(401, {"error": "this collector belongs to another token"})
        if self.command == "GET" and url.path == "/sessions":
            return self._reply(200, {"sessions": self.collector.held()})
        parts = url.path.strip("/").split("/")
        if len(parts) not in (2, 3) or parts[0] != "sessions" or not _SESSION.fullmatch(parts[1]):
            return self._reply(404, {"error": "no such route"})
        session, action = parts[1], (self.command, *parts[2:])
        if action == ("PUT",):
            return self._start(session)
        if action == ("DELETE",):
            self.collector.forget(session)
            return self._reply(200, {"ok": True})
        capture = self.collector.get(session)
        if capture is None:
            return self._reply(404, {"error": "no such session"})
        if action == ("POST", "stop"):
            capture.stop()
            return self._reply(200, {"ok": True})
        if action == ("GET",):
            after = parse_qs(url.query).get("after", ["0"])[0]
            if not after.isdecimal():
                return self._reply(400, {"error": "after must be a number"})
            return self._reply(200, capture.snapshot(int(after)))
        return self._reply(404, {"error": "no such route"})

    def _start(self, session: str) -> None:
        length = self.headers.get("Content-Length") or ""
        if not length.isdecimal() or int(length) > MAX_REQUEST_BYTES:
            return self._reply(400, {"error": "a small JSON body is required"})
        try:
            server = json.loads(self.rfile.read(int(length)))["server"]
        except (ValueError, KeyError, TypeError):
            return self._reply(400, {"error": "a server is required"})
        if not isinstance(server, str) or not is_host_name(server):
            return self._reply(400, {"error": "the server must be a host name"})
        try:
            capture = self.collector.start(session, server)
        except OSError as exc:
            return self._reply(500, {"error": f"interactsh-client did not start: {exc}"[:500]})
        if capture is None:
            return self._reply(409, {"error": f"the collector already holds {MAX_SESSIONS} sessions"})
        return self._reply(200, capture.snapshot(0))

    do_GET = do_PUT = do_POST = do_DELETE = _route


def make_server(address: tuple[str, int]) -> ThreadingHTTPServer:
    handler = type("BoundHandler", (Handler,), {"collector": Collector()})
    return ThreadingHTTPServer(address, handler)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # PID 1 ignores SIGTERM without a handler
    make_server(("0.0.0.0", PORT)).serve_forever()
