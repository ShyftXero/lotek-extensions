"""The collector container's own rules: who may use it, how it runs the client, and what it hands over."""

from __future__ import annotations

import json
import socket
import ssl
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from conftest import record, wait_for

from waiter.collector import collector

TOKEN = "t" * 43


@pytest.fixture
def call(box):
    def _call(method, path, body=None, token=TOKEN):
        request = urllib.request.Request(
            box.url + path, method=method, data=json.dumps(body).encode() if body is not None else None,
            headers={"Authorization": f"Bearer {token}"} if token else {},
        )
        try:
            with urllib.request.urlopen(request, timeout=5) as reply:
                return reply.status, json.load(reply)
        except urllib.error.HTTPError as exc:
            return exc.code, json.load(exc)

    return _call


@pytest.fixture
def path(call):
    path = f"/sessions/{uuid.uuid7()}"
    assert call("PUT", path, {"server": "oast.me"})[0] == 200
    return path


def read(call, path, check, after=0):
    def step():
        body = call("GET", f"{path}?after={after}")[1]
        return body if check(body) else None

    return wait_for(step)


def test_only_the_first_token_may_use_the_collector(call):
    path = f"/sessions/{uuid.uuid7()}"
    assert call("GET", "/health", token=None)[0] == 200
    assert call("GET", path, token=None)[0] == 401
    assert call("GET", path, token="short")[0] == 401  # and it does not claim the collector
    assert call("GET", path)[0] == 404
    assert call("GET", path, token="x" * 43)[0] == 401
    assert call("GET", path)[0] == 404


def test_the_client_is_pinned_and_its_one_way_out_is_the_relay(call, path, fake_client):
    started = fake_client.started()
    args, env = started["args"], started["env"]
    assert args[args.index("-server") + 1] == "http://oast.me"  # in clear to the relay, which does the TLS
    assert "-no-http-fallback" in args
    assert env["HTTP_PROXY"] == env["HTTPS_PROXY"] and env["HTTP_PROXY"].startswith("http://127.0.0.1:")
    assert "NO_PROXY" not in env and "no_proxy" not in env


@pytest.mark.parametrize("server", [
    "-o /etc/x", "oast.me,evil.example", "http://oast.me", "localhost", "", None,
])
def test_a_server_that_is_not_one_host_name_is_refused(call, server):
    assert call("PUT", f"/sessions/{uuid.uuid7()}", {"server": server})[0] == 400


LONGEST = ".".join(["a" * 63] * 3 + ["b" * 61])  # 253 characters


@pytest.mark.parametrize("name,good", [
    ("oast.me", True), ("a-1.b.example", True), (LONGEST, True), (LONGEST + "b", False),
    ("a" * 64 + ".me", False), ("oast." + "m" * 64, False), ("me", False), ("oast.m", False),
    ("oast.m3", False), ("-a.me", False), ("a-.me", False), (".me", False), ("a..me", False),
    ("oast.me.", False), ("OAST.me", False), ("oast.me\n", False), ("\u00e4.me", False), ("\u0663.me", False),
    ("0." * 2000, False),
])
def test_a_host_name_is_bounded_labels_with_a_letter_suffix(name, good):
    assert collector.is_host_name(name) is good


def test_starting_twice_keeps_the_one_capture(call, path, fake_client):
    first = read(call, path, lambda body: body["address"])["address"]
    fake_client.name("other")
    assert call("PUT", path, {"server": "oast.me"})[1]["address"] == first == "abc.oast.me"


def test_the_collector_lists_what_it_holds(call, path):
    assert call("GET", "/sessions", token=None)[0] == 401
    assert call("GET", "/sessions")[1] == {"sessions": [path.rsplit("/", 1)[1]]}
    call("DELETE", path)
    assert call("GET", "/sessions")[1] == {"sessions": []}


def test_a_read_acknowledges_only_what_the_cursor_covers(call, path, fake_client):
    for n in range(3):
        fake_client.feed(record(n=n))
    assert [r["seq"] for r in read(call, path, lambda b: len(b["records"]) == 3)["records"]] == [1, 2, 3]
    assert [r["seq"] for r in call("GET", f"{path}?after=2")[1]["records"]] == [3]
    assert [r["seq"] for r in call("GET", f"{path}?after=0")[1]["records"]] == [3]  # 1 and 2 are gone


@pytest.mark.parametrize("extra,truncated", [(0, False), (1, True)])
def test_a_record_is_cut_only_above_the_exact_limit(call, fake_client, monkeypatch, extra, truncated):
    monkeypatch.setattr(collector, "MAX_RECORD_BYTES", 200)  # before the start: the reader takes it at once
    path = f"/sessions/{uuid.uuid7()}"
    call("PUT", path, {"server": "oast.me"})
    fake_client.feed("a" * (200 + extra))
    fake_client.feed("next")
    records = read(call, path, lambda b: len(b["records"]) == 2)["records"]
    assert records[0] == {"seq": 1, "raw": "a" * 200, "truncated": truncated}
    assert records[1]["raw"] == "next"


def test_a_full_buffer_counts_what_it_drops(call, path, fake_client, monkeypatch):
    monkeypatch.setattr(collector, "MAX_BUFFER_BYTES", 10)
    fake_client.feed("a" * 10)
    fake_client.feed("b")
    body = read(call, path, lambda b: b["dropped"])
    assert body["dropped"] == 1 and [r["raw"] for r in body["records"]] == ["a" * 10]


def test_a_batch_is_bounded_and_says_that_more_waits(call, path, fake_client, monkeypatch):
    monkeypatch.setattr(collector, "MAX_BATCH_BYTES", 10)
    fake_client.feed("a" * 20)
    fake_client.feed("b")
    read(call, path, lambda b: b["more"])
    body = call("GET", f"{path}?after=1")[1]
    assert [r["raw"] for r in body["records"]] == ["b"] and body["more"] is False


def test_a_stop_polls_on_then_hands_over_the_last_records(call, path, fake_client):
    read(call, path, lambda b: b["address"])
    fake_client.flag("late", "last words\n")
    call("POST", f"{path}/stop")
    fake_client.feed("during the drain")
    body = read(call, path, lambda b: b["state"] == "exited")
    assert [r["raw"] for r in body["records"]] == ["during the drain", "last words"]
    assert body["outcome"] == "drained"


def test_a_client_that_ignores_the_stop_is_killed_and_it_says_so(call, fake_client):
    path = f"/sessions/{uuid.uuid7()}"
    fake_client.flag("stubborn")
    call("PUT", path, {"server": "oast.me"})
    read(call, path, lambda b: b["address"])
    call("POST", f"{path}/stop")
    assert read(call, path, lambda b: b["state"] == "exited")["outcome"] == "killed"


def test_a_log_line_shows_no_session_secret():
    line = '\x1b[91m[ERR]\x1b[0m Get "https://oast.me/poll?id=abc&secret=1234-5678": EOF'
    assert collector.clean_log(line) == '[ERR] Get "https://oast.me/poll?id=abc&secret=[redacted]": EOF'


class Server:
    """``oast.me`` on this machine, over TLS. Its certificate can stop being trusted."""

    def __init__(self, folder) -> None:
        self.requests: list[tuple[str, bytes]] = []
        self.status, self.trusted, self.pause = 200, True, 0.0
        self._tls = {True: self._certificate(folder / "trusted"), False: self._certificate(folder / "other")}
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def _reply(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                outer.requests.append((f"{self.command} {self.path}", body))
                time.sleep(outer.pause)
                self.send_response(outer.status)
                self.send_header("Location", "https://evil.example/")
                self.end_headers()
                self.wfile.write(b"from the server")

            do_GET = do_POST = _reply

        class Http(ThreadingHTTPServer):
            def finish_request(self, request, client_address):
                with outer._tls[outer.trusted].wrap_socket(request, server_side=True) as tls:
                    Handler(tls, client_address, self)

            def handle_error(self, request, client_address):
                pass  # a refused handshake is what some tests want

        self.http = Http(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.http.serve_forever, args=(0.02,), daemon=True).start()

    @staticmethod
    def _certificate(path) -> ssl.SSLContext:
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=oast.me",
             "-addext", "subjectAltName=DNS:oast.me", "-keyout", f"{path}.key", "-out", f"{path}.pem"],
            check=True, capture_output=True, timeout=30,
        )
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(f"{path}.pem", f"{path}.key")
        return context


@pytest.fixture
def server(tmp_path, monkeypatch):
    server = Server(tmp_path)
    real = socket.create_connection

    def dial(address, *args, **kwargs):
        if address[0] != "127.0.0.1":
            assert address == ("oast.me", 443)
            address = server.http.server_address
        return real(address, *args, **kwargs)

    monkeypatch.setattr(socket, "create_connection", dial)
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "trusted.pem"))
    yield server
    server.http.shutdown()
    server.http.server_close()


@pytest.fixture
def relay(server):
    relay = collector.Relay("oast.me")
    yield relay
    relay.close()


def ask(relay, method, target, body=None):
    """One request as the client sends it: to its proxy, with the whole URL."""
    connection = HTTPConnection(relay.url.removeprefix("http://"), timeout=5)
    try:
        connection.request(method, target, body)
        reply = connection.getresponse()
        return reply.status, reply.read(), reply.headers
    finally:
        connection.close()


def test_the_relay_hands_a_request_to_the_server_and_its_answer_back(relay, server):
    assert ask(relay, "POST", "http://oast.me/register", b"key")[:2] == (200, b"from the server")
    assert ask(relay, "GET", "http://oast.me/poll?id=a&secret=b")[:2] == (200, b"from the server")
    assert server.requests == [("POST /register", b"key"), ("GET /poll?id=a&secret=b", b"")]


@pytest.mark.parametrize("method,target", [
    ("CONNECT", "evil.example:443"), ("CONNECT", "oast.me:443"), ("GET", "http://evil.example/poll"),
    ("GET", "http://oast.me:80/poll"), ("GET", "https://oast.me/poll"), ("GET", "/poll"),
])
def test_the_relay_reaches_nothing_but_the_pinned_server(relay, server, method, target):
    assert ask(relay, method, target)[0] in (403, 501)
    assert server.requests == [] and relay.contact_at is None


def test_a_redirect_gives_the_client_no_target(relay, server):
    server.status = 302
    status, _, headers = ask(relay, "GET", "http://oast.me/poll")
    assert status == 302 and "Location" not in headers


@pytest.mark.parametrize("method,path", [("POST", "/register"), ("GET", "/poll"), ("POST", "/deregister")])
def test_an_untrusted_server_receives_nothing_of_a_request(relay, server, method, path):
    server.trusted = False
    status, body, _ = ask(relay, method, f"http://oast.me{path}", b"secret")
    assert status == 502 and b"certificate verify failed" in body
    assert server.requests == []
    assert relay.contact_at is None and "certificate verify failed" in relay.contact_error


@pytest.mark.parametrize("failure,reason", [
    ({"status": 502}, "HTTP status 502"),
    ({"trusted": False}, "certificate verify failed"),
    ({"pause": 1.0}, "timed out"),
], ids=["error page", "certificate no longer trusted", "silence"])
def test_only_an_accepted_poll_counts_as_contact(relay, server, monkeypatch, failure, reason):
    monkeypatch.setattr(collector, "SERVER_SECONDS", 0.3)
    ask(relay, "POST", "http://oast.me/register", b"key")
    registered = relay.contact_at
    assert registered and relay.contact_error is None
    healthy = {name: getattr(server, name) for name in failure}
    vars(server).update(failure)
    ask(relay, "GET", "http://oast.me/poll?id=a&secret=hidden")
    assert relay.contact_at == registered
    assert relay.contact_error and reason in relay.contact_error and "hidden" not in relay.contact_error
    vars(server).update(healthy)
    ask(relay, "POST", "http://oast.me/deregister", b"key")  # proves no poll
    assert relay.contact_at == registered and relay.contact_error and reason in relay.contact_error
    ask(relay, "GET", "http://oast.me/poll")
    assert relay.contact_at > registered and relay.contact_error is None
