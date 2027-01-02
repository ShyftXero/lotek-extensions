"""Issue #435 — the SSH WebSocket gate FAILS CLOSED when the host resolves no actor.

A mounted host that cannot resolve a principal for the request (``current_actor`` hook present but
returning ``None``) and reports an EMPTY visible-engagement set (``frozenset()``) must not hand out a
shell. Two layers:

* UNIT — ``access.resolve_server`` denies EVERY server (engagement-bound AND unbound/static) under that
  fail-closed principal. No shell is reachable without a resolvable actor.
* MOUNTED-INTEGRATION — with flask-sock registered, an actorless WS upgrade to
  ``/registrar/ws/ssh/<id>`` is CLOSED and never reaches guacd (never yields a shell), for both a
  bound and an unbound server.

A true end-to-end socket upgrade cannot be driven in-process: flask-sock registers ``websocket=True``
rules and hijacks the raw socket, neither of which the Werkzeug test client provides. So the
integration test drives the REAL flask-sock route wrapper and the REAL ``ssh_ws`` handler directly,
faking only the socket object (recording close/send/receive) and tripwiring ``GuacdSocket`` so the
test fails if the handler ever tries to open a shell. This is the gate-level fallback the issue
allows, strengthened to exercise the actual handler up to the shell boundary.
"""

from __future__ import annotations

import uuid

import pytest

from registrar.access import AccessDenied, resolve_server
from registrar.deps import current_actor_is_admin, host_visible_engagement_ids
from registrar.enums import ServerKind
from registrar.models import Server

# ── (a) UNIT: the access gate denies every server for an actorless principal ──────────────────────────


def test_resolve_server_denies_every_server_when_the_host_resolves_no_actor(
    app, session_factory, hooks,
):
    """The host hook is PRESENT (mounted) but resolves no actor, and the visible set is empty. The deps
    then resolve to ``is_admin=False`` + ``visible=frozenset()``, and ``resolve_server`` raises
    ``AccessDenied`` for BOTH an engagement-bound transient server AND an unbound static server — no
    shell is reachable without a resolvable actor."""
    hooks["actor"] = None
    hooks["visible_engagement_ids"] = frozenset()

    with session_factory() as db:
        bound = Server(kind=ServerKind.transient, name="bound",
                       engagement_ids=[uuid.uuid4()], ip="203.0.113.10")
        unbound = Server(kind=ServerKind.static, name="floating",
                         engagement_ids=[], ip="203.0.113.11")
        db.add_all([bound, unbound])
        db.commit()
        bound_id, unbound_id = bound.id, unbound.id

    with app.test_request_context():
        # The fail-closed principal the actorless host hands Registrar.
        assert current_actor_is_admin() is False
        assert host_visible_engagement_ids() == frozenset()
        visible = host_visible_engagement_ids()
        is_admin = current_actor_is_admin()
        with session_factory() as db:
            with pytest.raises(AccessDenied):
                resolve_server(db, bound_id, visible_engagement_ids=visible, is_admin=is_admin)
            with pytest.raises(AccessDenied):
                resolve_server(db, unbound_id, visible_engagement_ids=visible, is_admin=is_admin)


# ── (b) MOUNTED-INTEGRATION: the actorless WS upgrade is closed and never opens a shell ───────────────


class _FakeWS:
    """Records what the handler does to the socket. A real flask-sock ``ws`` is a hijacked raw socket,
    which the Werkzeug test client cannot create; everything the deny path touches (close/send/receive)
    is captured here so the assertion is on the handler's behaviour, not a live socket."""

    mode = "werkzeug"

    def __init__(self):
        self.closed = False
        self.sent: list = []
        self.received = 0

    def close(self, *a, **k):
        self.closed = True

    def send(self, data):
        self.sent.append(data)

    def receive(self, timeout=None):  # the bridge loop would call this; the deny path must not
        self.received += 1
        return None


class _GuacdTripwire:
    def __init__(self, *a, **k):
        raise AssertionError("the gate opened a guacd shell for an actorless principal")


def _ws_rule(app):
    for rule in app.url_map.iter_rules():
        if "/ws/ssh/" in str(rule):
            return rule
    return None


def test_ws_ssh_route_registers_only_when_flask_sock_is_installed(app):
    """The WS route binds only when flask-sock imports (``tunnel.register_ws``). The suite runs with
    ``--with flask-sock`` so the gate under test actually exists to be driven."""
    pytest.importorskip("flask_sock")
    rule = _ws_rule(app)
    assert rule is not None, "flask-sock installed but the /ws/ssh route did not register"
    assert rule.websocket is True


@pytest.mark.parametrize("bound", [True, False])
def test_actorless_ws_upgrade_is_closed_and_never_reaches_a_shell(
    app, session_factory, hooks, monkeypatch, bound,
):
    """An actorless WS upgrade to ``/registrar/ws/ssh/<id>`` CLOSES and never opens a shell, for BOTH an
    engagement-bound and an unbound/static server. The real flask-sock wrapper + the real ``ssh_ws``
    handler run; only the hijacked socket is faked, and ``GuacdSocket`` is a tripwire that fails the
    test if the handler ever tries to reach guacd."""
    pytest.importorskip("flask_sock")
    import flask_sock

    rule = _ws_rule(app)
    assert rule is not None
    view = app.view_functions[rule.endpoint]

    # Host resolves NO actor (hook present, returns None) and an EMPTY visible set -> fail closed.
    hooks["actor"] = None
    hooks["visible_engagement_ids"] = frozenset()

    with session_factory() as db:
        if bound:
            server = Server(kind=ServerKind.transient, name="bound",
                            engagement_ids=[uuid.uuid4()], ip="203.0.113.10")
        else:
            server = Server(kind=ServerKind.static, name="floating",
                            engagement_ids=[], ip="203.0.113.11")
        db.add(server)
        db.commit()
        server_id = server.id

    fake_ws = _FakeWS()
    # The flask-sock wrapper constructs its ws via ``flask_sock.Server(request.environ, ...)``.
    monkeypatch.setattr(flask_sock, "Server", lambda environ, **kw: fake_ws)
    # If the gate let the connection through it would open a guacd shell here — make that fail loudly.
    monkeypatch.setattr("registrar.tunnel.GuacdSocket", _GuacdTripwire)

    ws_path = f"/registrar/ws/ssh/{server_id}"
    with app.test_request_context(ws_path):
        view(server_id=server_id)  # real flask-sock wrapper -> real ssh_ws handler

    # The deny path: the socket was closed, the handler never entered the bridge loop (no receive),
    # and no bytes (shell frames or a "guacd unreachable" notice) were ever sent.
    assert fake_ws.closed is True
    assert fake_ws.received == 0
    assert fake_ws.sent == []
