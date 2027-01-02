"""Issue #435 — the SSH WebSocket gate FAILS CLOSED when the host resolves no actor.

A mounted host that cannot resolve a principal for the request (``current_actor`` hook present but
returning ``None``) and reports an EMPTY visible-engagement set (``frozenset()``) must not hand out a
shell. Two layers:

* UNIT — ``access.resolve_server`` denies EVERY server (engagement-bound AND unbound/static) under that
  fail-closed principal. No shell is reachable without a resolvable actor.
* MOUNTED-INTEGRATION — with flask-sock registered, an actorless WS upgrade to
  ``/registrar/ws/ssh/<id>`` is CLOSED and never reaches guacd (never yields a shell), for both a
  bound and an unbound server. The same harness covers the handler's own user check and the
  cross-tenant refusal (issue #461).

A true end-to-end socket upgrade cannot be driven in-process: flask-sock registers ``websocket=True``
rules and hijacks the raw socket, neither of which the Werkzeug test client provides. So the
integration test drives the REAL flask-sock route wrapper and the REAL ``ssh_ws`` handler directly,
faking only the socket object (recording close/send/receive) and tripwiring ``GuacdSocket`` so the
test fails if the handler ever tries to open a shell. This is the gate-level fallback the issue
allows, strengthened to exercise the actual handler up to the shell boundary.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from registrar.access import AccessDenied, resolve_server
from registrar.deps import current_actor_is_admin, host_visible_engagement_ids
from registrar.enums import ServerKind
from registrar.guac import encode
from registrar.models import AuditRecord, Server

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

    def receive(self, timeout=None):  # the page says hello, and hangs up when it reads a refusal
        from simple_websocket import ConnectionClosed
        self.received += 1
        if self.sent:
            raise ConnectionClosed(1000, "")
        return "{}"


class _GuacdTripwire:
    def __init__(self, *a, **k):
        raise AssertionError("the gate opened a guacd shell for a refused caller")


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


@pytest.fixture
def open_ws(app, monkeypatch):
    """Drive one upgrade to ``/registrar/ws/ssh/<id>`` and return the fake socket. The real flask-sock
    wrapper and the real ``ssh_ws`` handler run. ``guacd`` replaces ``GuacdSocket``: by default a
    tripwire that fails the test when the handler tries to open a shell."""
    flask_sock = pytest.importorskip("flask_sock")
    rule = _ws_rule(app)
    assert rule is not None

    def _open(server_id, *, guacd=_GuacdTripwire):
        fake_ws = _FakeWS()
        # The flask-sock wrapper constructs its ws via ``flask_sock.Server(request.environ, ...)``.
        monkeypatch.setattr(flask_sock, "Server", lambda environ, **kw: fake_ws)
        monkeypatch.setattr("registrar.tunnel.GuacdSocket", guacd)
        with app.test_request_context(f"/registrar/ws/ssh/{server_id}",
                                      headers={"Origin": "http://localhost"}):
            app.view_functions[rule.endpoint](server_id=server_id)
        return fake_ws

    return _open


def _add_server(session_factory, *, engagement_id):
    kind = ServerKind.static if engagement_id is None else ServerKind.transient
    with session_factory() as db:
        server = Server(kind=kind, name="box", ip="203.0.113.10",
                        engagement_ids=[] if engagement_id is None else [engagement_id])
        db.add(server)
        db.commit()
        return server.id


def _connect_audits(session_factory):
    with session_factory() as db:
        return db.scalars(select(AuditRecord).where(AuditRecord.verb == "connect")).all()


def _assert_refused(fake_ws, session_factory):
    """Closed after one wait for the page to hang up. The refusal is all that was sent, and no
    ``connect`` is recorded."""
    assert fake_ws.closed is True
    assert fake_ws.received == 1
    assert fake_ws.sent == [encode("error", "you may not open a session to this server", "771")]
    assert _connect_audits(session_factory) == []


def _guacd_down(*a, **k):
    """Stands in for ``GuacdSocket`` on the allow path: the handler passed the gate and dialled guacd."""
    raise OSError("guacd is down")


def _assert_reached_guacd(fake_ws, session_factory):
    assert fake_ws.sent == [encode("error", "guacd could not open the session", "512")]
    assert len(_connect_audits(session_factory)) == 1


@pytest.mark.parametrize("bound", [True, False])
def test_actorless_ws_upgrade_is_closed_and_never_reaches_a_shell(
    open_ws, session_factory, hooks, bound,
):
    """An anonymous upgrade is closed for an engagement-bound and for an unbound/static server."""
    hooks["actor"] = None
    hooks["visible_engagement_ids"] = frozenset()
    server_id = _add_server(session_factory, engagement_id=uuid.uuid4() if bound else None)

    _assert_refused(open_ws(server_id), session_factory)


def _raise():
    raise RuntimeError("host hook failed")


@pytest.mark.parametrize("current_actor", [
    pytest.param(lambda: None, id="anonymous"),
    pytest.param(_raise, id="raising-hook"),
    pytest.param(lambda: SimpleNamespace(id=None, username="ghost"), id="actor-without-id"),
    pytest.param(None, id="mounted-without-the-hook"),
])
@pytest.mark.parametrize("scope", ["everything", "this-engagement"])
def test_ws_refuses_an_unauthenticated_caller_whatever_the_host_scope_says(
    app, open_ws, session_factory, hooks, current_actor, scope,
):
    """#461: the socket checks for a user itself. Here the host's scope hook is WRONG and would let the
    caller in (``None`` is the see-everything sentinel), so only the explicit check can refuse."""
    engagement_id = uuid.uuid4()
    app.extensions["registrar"].extras["current_actor"] = current_actor
    hooks["visible_engagement_ids"] = None if scope == "everything" else frozenset({engagement_id})
    server_id = _add_server(session_factory, engagement_id=engagement_id)

    _assert_refused(open_ws(server_id), session_factory)


def test_ws_operator_reaches_only_servers_of_their_own_engagement(open_ws, session_factory, hooks):
    """#461: an operator of engagement A cannot open the socket for a server in engagement B. The same
    operator does reach guacd for a server in A, so the refusal is about tenancy."""
    engagement_a, engagement_b = uuid.uuid4(), uuid.uuid4()
    hooks["actor"].role.value = "operator"
    hooks["visible_engagement_ids"] = frozenset({engagement_a})
    server_a = _add_server(session_factory, engagement_id=engagement_a)
    server_b = _add_server(session_factory, engagement_id=engagement_b)

    _assert_refused(open_ws(server_b), session_factory)
    _assert_reached_guacd(open_ws(server_a, guacd=_guacd_down), session_factory)


def test_ws_still_opens_standalone(app, open_ws, session_factory):
    """Standalone has no host hooks and one local user, so the explicit check must not lock it out."""
    app.extensions["registrar"].extras.clear()
    server_id = _add_server(session_factory, engagement_id=uuid.uuid4())

    _assert_reached_guacd(open_ws(server_id, guacd=_guacd_down), session_factory)
