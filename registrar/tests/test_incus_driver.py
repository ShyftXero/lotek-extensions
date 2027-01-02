"""The Incus driver against a fake Incus that speaks HTTP over a real Unix socket.

The fake answers the way the Incus REST API does. A change returns an ``async`` response at once, and its
outcome shows only in the operation that ``/wait`` returns, with HTTP 200 also when the operation failed.
"""

from __future__ import annotations

import json
import socketserver
import tempfile
import threading
import uuid
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import select

from registrar import service
from registrar.drivers import IncusCompute, IncusError, NodeInfo
from registrar.enums import ServerState
from registrar.models import AuditRecord, Server


class FakeIncus:
    def __init__(self):
        self.instances: dict[str, str] = {}   # name -> status
        self.refuse: dict[str, str] = {}      # action -> error of the request itself
        self.fail: dict[str, str] = {}        # action -> error of the background operation
        self.ephemeral: set[str] = set()      # Incus removes these when they stop
        self.operations: dict[str, dict] = {}
        self.calls: list[str] = []
        self.projects: set[str] = set()

    def handle(self, method: str, url: str, body: dict) -> tuple[int, dict]:
        parts = urlsplit(url)
        path, query = parts.path, parse_qs(parts.query)
        self.calls.append(f"{method} {path}")
        self.projects.update(query["project"])
        if path.startswith("/1.0/operations/"):
            return 200, {"type": "sync", "status_code": 200, "metadata": self.operations[path.split("/")[3]]}
        if method == "GET":
            return 200, {"type": "sync", "status_code": 200, "metadata": [
                {"name": name, "state": {"status": status, "network": {
                    "lo": {"addresses": [{"family": "inet", "scope": "local", "address": "127.0.0.1"}]},
                    "eth0": {"addresses": [{"family": "inet", "scope": "global", "address": "10.0.0.5"}]},
                } if status == "Running" else None}}
                for name, status in self.instances.items()]}
        name = body["name"] if method == "POST" else path.split("/")[3]
        action = {"POST": "create", "DELETE": "delete"}.get(method) or body["action"]
        if action != "create" and name not in self.instances:
            return 404, {"type": "error", "status": "", "status_code": 0, "operation": "", "error_code": 404,
                         "error": "Instance not found", "metadata": None}
        if action in self.refuse:
            return 400, {"type": "error", "error_code": 400, "error": self.refuse[action]}
        error = self.fail.get(action) or self._apply(action, name)
        op_id = str(uuid.uuid4())
        self.operations[op_id] = ({"status": "Failure", "status_code": 400, "err": error} if error
                                  else {"status": "Success", "status_code": 200, "err": ""})
        return 202, {"type": "async", "status_code": 100, "operation": f"/1.0/operations/{op_id}"}

    def _apply(self, action: str, name: str) -> str | None:
        status = self.instances.get(name)
        if action == "create":
            if status:
                return "This instance already exists"
            self.instances[name] = "Stopped"
        elif action == "delete":
            if status == "Running":
                return "Instance is running"
            del self.instances[name]
        elif action == "stop" and status == "Stopped":
            return "The instance is already stopped"
        elif action == "stop" and name in self.ephemeral:
            del self.instances[name]
        else:
            self.instances[name] = "Stopped" if action == "stop" else "Running"
        return None


@pytest.fixture
def incus(monkeypatch):
    fake = FakeIncus()

    class Handler(BaseHTTPRequestHandler):
        def _answer(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            status, payload = fake.handle(self.command, self.path, json.loads(raw or "{}"))
            data = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = do_PUT = do_DELETE = _answer

        def log_message(self, *args):
            pass

    # Not tmp_path: the path of a Unix socket may have only about 100 characters.
    with tempfile.TemporaryDirectory() as folder:
        sock = f"{folder}/s"
        with socketserver.ThreadingUnixStreamServer(sock, Handler) as server:
            server.daemon_threads = True
            threading.Thread(target=server.serve_forever, daemon=True).start()
            monkeypatch.setenv("REGISTRAR_INCUS_SOCKET", sock)
            yield fake
            server.shutdown()


@pytest.mark.parametrize("name", ["a", "web-1", "1web", "A" * 63])
def test_valid_name_is_created_started_and_destroyed(incus, name):
    driver = IncusCompute()
    assert driver.create_node(name=name) == NodeInfo(provider_ref=name, name=name, state="active")
    assert incus.instances == {name: "Running"}
    assert driver.destroy_node(name) is True
    assert incus.instances == {}


@pytest.mark.parametrize("name", [
    "", "-web", "web-", "a" * 64, "web.1", "web_1", "web%31", "web/state", "../web", "web?project=x",
    "web#x", "web 1", "web\n", "wéb",
])
def test_invalid_name_never_reaches_incus(incus, name):
    driver = IncusCompute()
    with pytest.raises(ValueError, match="instance name"):
        driver.create_node(name=name)
    for act in (driver.destroy_node, driver.start_node, driver.stop_node, driver.restart_node):
        with pytest.raises(ValueError, match="instance name"):
            act(name)
    assert incus.calls == []


def test_project_is_encoded_as_one_query_value(incus, monkeypatch):
    monkeypatch.setenv("REGISTRAR_INCUS_PROJECT", "red&project=blue")
    IncusCompute().create_node(name="web")
    assert incus.projects == {"red&project=blue"}


@pytest.mark.parametrize("how", ["refuse", "fail"])
def test_failed_create_raises(incus, how):
    getattr(incus, how)["create"] = "no such image"
    with pytest.raises(IncusError, match="no such image"):
        IncusCompute().create_node(name="web")
    assert not any("/state" in call or "DELETE" in call for call in incus.calls)


def test_create_with_a_taken_name_raises_and_leaves_the_instance(incus):
    incus.instances["web"] = "Running"
    with pytest.raises(IncusError, match="already exists"):
        IncusCompute().create_node(name="web")
    assert incus.instances == {"web": "Running"}


@pytest.mark.parametrize("how", ["refuse", "fail"])
def test_create_that_cannot_start_removes_the_new_instance(incus, how):
    getattr(incus, how)["start"] = "no memory"
    with pytest.raises(IncusError, match="no memory"):
        IncusCompute().create_node(name="web")
    assert incus.instances == {}


def test_create_names_the_instance_that_it_could_not_remove(incus):
    incus.fail = {"start": "no memory", "delete": "storage is busy"}
    with pytest.raises(IncusError, match="no memory.*web is left on the host.*storage is busy"):
        IncusCompute().create_node(name="web")


@pytest.mark.parametrize("operation", [
    {"status": "Running", "status_code": 103, "err": ""},
    {"status": "Cancelled", "status_code": 401, "err": ""},
    {},
    None,
])
def test_operation_without_success_raises(incus, operation):
    incus.operations["op"] = operation
    with pytest.raises(IncusError):
        IncusCompute()._wait_op("/1.0/operations/op")


@pytest.mark.parametrize("status, payload", [
    (200, {"type": "error", "error": "boom", "error_code": 500}),  # /wait sends 200 before it can fail
    (500, {"type": "sync"}),
    (200, {}),
])
def test_response_without_success_raises(incus, monkeypatch, status, payload):
    monkeypatch.setattr(incus, "handle", lambda *a: (status, payload))
    with pytest.raises(IncusError):
        IncusCompute()._req("GET", "/1.0/instances")


def test_destroy_of_a_stopped_instance(incus):
    incus.instances["web"] = "Stopped"
    assert IncusCompute().destroy_node("web") is True
    assert incus.instances == {}


def test_destroy_of_a_missing_instance_is_done(incus):
    assert IncusCompute().destroy_node("web") is True


def test_destroy_of_an_instance_that_goes_away_when_it_stops(incus):
    incus.instances["web"] = "Running"
    incus.ephemeral.add("web")
    assert IncusCompute().destroy_node("web") is True
    assert incus.instances == {}


def test_destroy_raises_when_only_its_operation_is_not_found(incus, monkeypatch):
    """A 404 for the operation does not say that the instance is gone."""
    incus.instances["web"] = "Stopped"
    handle = incus.handle

    def without_operations(method, url, body):
        if "/operations/" in url:
            return 404, {"type": "error", "error_code": 404, "error": "Operation not found"}
        return handle(method, url, body)

    monkeypatch.setattr(incus, "handle", without_operations)
    with pytest.raises(IncusError, match="Operation not found"):
        IncusCompute().destroy_node("web")


@pytest.mark.parametrize("act", ["start_node", "stop_node", "restart_node"])
def test_other_actions_on_a_missing_instance_raise(incus, act):
    with pytest.raises(IncusError, match="Instance not found"):
        getattr(IncusCompute(), act)("web")


def test_rollback_of_an_instance_that_is_gone_gives_the_start_error(incus, monkeypatch):
    handle = incus.handle

    def vanish_on_start(method, url, body):
        if body.get("action") == "start":
            incus.instances.clear()
            return 400, {"type": "error", "error_code": 400, "error": "no memory"}
        return handle(method, url, body)

    monkeypatch.setattr(incus, "handle", vanish_on_start)
    with pytest.raises(IncusError, match="no memory") as caught:
        IncusCompute().create_node(name="web")
    assert "left on the host" not in str(caught.value)


@pytest.mark.parametrize("how", ["refuse", "fail"])
def test_failed_destroy_raises(incus, how):
    incus.instances["web"] = "Running"
    getattr(incus, how)["delete"] = "storage is busy"
    with pytest.raises(IncusError, match="storage is busy"):
        IncusCompute().destroy_node("web")


@pytest.mark.parametrize("how", ["refuse", "fail"])
def test_failed_start_raises(incus, how):
    incus.instances["web"] = "Stopped"
    getattr(incus, how)["start"] = "no memory"
    with pytest.raises(IncusError, match="no memory"):
        IncusCompute().start_node("web")


@pytest.mark.parametrize("action", ["stop", "restart"])
def test_refused_stop_or_restart_raises(incus, action):
    incus.instances["web"] = "Running"
    incus.refuse[action] = "busy"
    with pytest.raises(IncusError, match="busy"):
        getattr(IncusCompute(), f"{action}_node")("web")


def test_list_nodes(incus):
    assert IncusCompute().list_nodes() == []
    incus.instances = {"web": "Running", "db": "Stopped"}
    assert IncusCompute().list_nodes() == [
        NodeInfo(provider_ref="web", name="web", ip="10.0.0.5", state="running"),
        NodeInfo(provider_ref="db", name="db", ip=None, state="stopped"),
    ]


def _self_serve(db, verb, args, engagement_id):
    return service.execute_self_serve(db, verb=verb, provider="incus", args=args, is_interactive=True,
                                      can_write=True, engagement_id=engagement_id)


def test_failed_create_gives_no_row_and_so_no_ownership(incus, session_factory):
    engagement = uuid.uuid7()
    incus.instances["web"] = "Running"  # somebody else's instance, not in the inventory
    with session_factory() as db:
        with pytest.raises(IncusError):
            _self_serve(db, "create_node", {"name": "web"}, engagement)
        assert db.scalars(select(Server)).all() == []
        assert set(db.scalars(select(AuditRecord.result))) == {"executing", "failed"}
        with pytest.raises(service.ApprovalDenied):
            _self_serve(db, "destroy_node", {"provider_ref": "web"}, engagement)
    assert incus.instances == {"web": "Running"}


def test_successful_create_gives_a_row_that_its_engagement_may_destroy(incus, session_factory):
    engagement = uuid.uuid7()
    with session_factory() as db:
        _self_serve(db, "create_node", {"name": "web"}, engagement)
        row = db.scalars(select(Server)).one()
        assert (row.provider, row.provider_ref, row.engagement_ids) == ("incus", "web", [engagement])
        _self_serve(db, "destroy_node", {"provider_ref": "web"}, engagement)
    assert incus.instances == {}


def test_destroy_of_a_missing_instance_clears_its_row(incus, session_factory):
    engagement = uuid.uuid7()
    with session_factory() as db:
        _self_serve(db, "create_node", {"name": "web"}, engagement)
        incus.instances.clear()  # deleted on the host, or by a destroy whose answer was lost
        _self_serve(db, "destroy_node", {"provider_ref": "web"}, engagement)
        row = db.scalars(select(Server)).one()
        assert row.state == ServerState.destroyed
        assert row.destroyed_at is not None


def test_failed_destroy_keeps_the_row_active(incus, session_factory):
    engagement = uuid.uuid7()
    with session_factory() as db:
        _self_serve(db, "create_node", {"name": "web"}, engagement)
        incus.fail["delete"] = "storage is busy"
        with pytest.raises(IncusError, match="storage is busy"):
            _self_serve(db, "destroy_node", {"provider_ref": "web"}, engagement)
        assert db.scalars(select(Server)).one().state == ServerState.active
