"""The collab websocket authorizes the finding it opens, not the caller's global role (#456).

A room writes to its finding when it closes, so opening one is a WRITE (INV-TENANCY-05). The upgrade is
an HTTP GET, so the blueprint gate checks only VIEW for it. View is client-coarse: an operator on
engagement A also sees sibling B, and an observer sees what it may not edit. The `collab_authorize` hook
cannot tell them apart either, because the host wires it to the global write flag. In every test here that
flag says yes, as it does for any signed-in operator.

The socket tests use a real server and a real client: the Flask test client cannot upgrade.
"""

from __future__ import annotations

import threading
import uuid
from contextlib import closing

import pytest
from simple_websocket import Client, ConnectionClosed, ConnectionError
from werkzeug.serving import make_server

import scribble.models as fm
from scribble.collab import crdt
from tests.conftest import StubUser, _StubRole

BLOCK = "description"
CLIENT_X = uuid.uuid7()
CLIENT_Y = uuid.uuid7()


@pytest.fixture(autouse=True)
def manager(monkeypatch):
    fresh = crdt.RoomManager()
    monkeypatch.setattr(crdt, "manager", fresh)
    return fresh


@pytest.fixture
def ws_base(app):
    server = make_server("127.0.0.1", 0, app, threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"ws://127.0.0.1:{server.server_port}/scribble/ws/findings"
    server.shutdown()
    thread.join(timeout=10)


class _Socket(Client):
    def close(self, *args, **kwargs):
        # Closing a socket the server already closed is a no-op here, not an error.
        if self.connected:
            super().close(*args, **kwargs)


def _connect(ws_base, finding_id):
    """Close it in every test: an open client keeps a non-daemon thread, and pytest would never exit."""
    return closing(_Socket(f"{ws_base}/{finding_id}/blocks/{BLOCK}"))


def _finding(session_factory, client_id):
    """A finding on a fresh engagement -> (finding_id, core_engagement_id)."""
    with session_factory() as db:
        board = fm.ReportBoard(name="E", client_id=client_id)
        db.add(board)
        db.flush()
        finding = fm.BoardFinding(engagement_id=board.id, title="F", order_index=0)
        db.add(finding)
        db.commit()
        return finding.id, board.core_engagement_id


def _operator(stub_host, *, views, operates) -> None:
    stub_host.current_user = StubUser(id=7, username="op", role=_StubRole("operator"))
    stub_host.viewable_client_ids = set(views)
    stub_host.operable_engagement_ids = set(operates)
    assert stub_host.can_write_value is True


# ── over a real socket ───────────────────────────────────────────────────────────────────────────────


def test_operator_opens_the_room_of_a_finding_it_operates(ws_base, stub_host, session_factory, manager):
    finding_id, core_id = _finding(session_factory, CLIENT_X)
    _operator(stub_host, views={CLIENT_X}, operates={core_id})

    with _connect(ws_base, finding_id) as ws:
        assert ws.receive(timeout=10)  # the server's opening sync message
        assert manager.get_room(finding_id, BLOCK) is not None


def test_operator_on_a_sibling_engagement_is_refused(ws_base, stub_host, session_factory, manager):
    _, core_a = _finding(session_factory, CLIENT_X)
    finding_b, _ = _finding(session_factory, CLIENT_X)
    _operator(stub_host, views={CLIENT_X}, operates={core_a})

    with _connect(ws_base, finding_b) as ws, pytest.raises(ConnectionClosed):
        ws.receive(timeout=10)
    assert manager.get_room(finding_b, BLOCK) is None


def test_operator_of_another_client_is_refused(ws_base, stub_host, session_factory, manager):
    _, core_a = _finding(session_factory, CLIENT_X)
    finding_b, _ = _finding(session_factory, CLIENT_Y)
    _operator(stub_host, views={CLIENT_X}, operates={core_a})

    # The blueprint gate answers 404 before the handshake: this operator may not even view engagement B.
    with pytest.raises(ConnectionError) as refused:
        _connect(ws_base, finding_b)
    assert refused.value.status_code == 404
    assert manager.get_room(finding_b, BLOCK) is None


# ── the handler's own check, with no blueprint gate in front of it ───────────────────────────────────


def test_own_check_refuses_engagement_b_and_allows_a(app, stub_host, session_factory):
    finding_a, core_a = _finding(session_factory, CLIENT_X)
    finding_b, _ = _finding(session_factory, CLIENT_Y)
    _operator(stub_host, views={CLIENT_X}, operates={core_a})

    with app.app_context():
        assert crdt.authorize_connection(finding_a, BLOCK) is True
        assert crdt.authorize_connection(finding_b, BLOCK) is False


def test_own_check_refuses_an_observer(app, stub_host, session_factory):
    finding_id, _ = _finding(session_factory, CLIENT_X)
    _operator(stub_host, views={CLIENT_X}, operates=())

    with app.app_context():
        assert crdt.authorize_connection(finding_id, BLOCK) is False


def test_own_check_refuses_an_unknown_finding(app, stub_host):
    with app.app_context():
        assert crdt.authorize_connection(uuid.uuid7(), BLOCK) is False


def test_own_check_fails_closed_without_the_operate_hook(app, stub_host, session_factory):
    finding_id, _ = _finding(session_factory, CLIENT_X)
    del app.extensions["scribble"].extras["can_operate_on"]

    with app.app_context():
        assert crdt.authorize_connection(finding_id, BLOCK) is False


def test_own_check_refuses_when_the_operate_hook_raises(app, stub_host, session_factory):
    finding_id, _ = _finding(session_factory, CLIENT_X)

    def boom(engagement_id):
        raise RuntimeError("host authz backend down")

    app.extensions["scribble"].extras["can_operate_on"] = boom
    with app.app_context():
        assert crdt.authorize_connection(finding_id, BLOCK) is False


def test_host_hook_can_still_refuse_an_operator(app, stub_host, session_factory):
    finding_id, core_id = _finding(session_factory, CLIENT_X)
    _operator(stub_host, views={CLIENT_X}, operates={core_id})
    stub_host.can_write_value = False  # `collab_authorize` reads this

    with app.app_context():
        assert crdt.authorize_connection(finding_id, BLOCK) is False
