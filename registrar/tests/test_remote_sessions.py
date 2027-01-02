"""Shared sessions, recordings and file transfer, through the REAL socket handlers.

Only the two sockets are faked: the browser's (a flask-sock socket is a hijacked raw socket, which the test
client cannot make) and guacd's. What guacd itself does with a join is shown by the run in the PR.
"""

from __future__ import annotations

import contextlib
import io
import json
import threading
import uuid

import pytest
from flask import abort, g, redirect

from registrar import sessions, tunnel
from registrar.access import AccessDenied
from registrar.drivers import NodeInfo
from registrar.enums import ServerKind, ServerState
from registrar.guac import Decoder, GuacdError, encode
from registrar.models import AuditRecord, RemoteSession, Server, SessionConnection
from registrar.sessions import add_connection, authorize_join, open_session
from tests.conftest import FakeUser, install_setting

pytest.importorskip("flask_sock")

ENG = uuid.uuid4()
DIR = "application/vnd.glyptodon.guacamole.stream-index+json"
CLIP = encode("clipboard", "0", "text/plain") + encode("blob", "0", "Y2xpcA==") + encode("end", "0")
KEY = encode("key", "97", "1")


class Guacd:
    """What ``GuacdSocket`` is to the bridge. ``screen`` is what guacd sends before it waits."""

    opened: list[Guacd] = []
    screen: list[tuple[str, ...]] = []
    refuse: Exception | None = None

    def __init__(self, _host, _port):
        self.sent: list[tuple[str, ...]] = []
        self._batches = [list(self.screen)]
        self._closed = threading.Event()
        Guacd.opened.append(self)

    def connect(self, target, *, args, **_size):
        if self.refuse:
            raise self.refuse
        self.target, self.args = target, dict(args)
        return "$live"

    def send(self, *instruction):
        self.sent.append(instruction)

    def read(self):
        if self._batches:
            return self._batches.pop(0)
        self._closed.wait(5)
        return None

    def close(self):
        self._closed.set()


class Browser:
    """One browser socket. It says ``frames``, runs ``then`` and leaves. An error makes it leave at once, as
    the page does."""

    mode = "werkzeug"

    def __init__(self, *frames, hello=None, then=lambda: None):
        self._frames = [json.dumps({"width": 800, "height": 600, **(hello or {})}), *frames]
        self._then = then
        self.heard: list[tuple[str, ...]] = []
        self.closed: tuple | None = None
        self.left = False  # whether it hung up before the server closed
        self._decoder = Decoder()
        self._screen = threading.Event()

    def receive(self, timeout=None):
        from simple_websocket import ConnectionClosed
        if any(i[0] == "error" for i in self.heard):
            self.left = self.closed is None
            raise ConnectionClosed(1000, "")
        if self._frames:
            return self._frames.pop(0)
        self._screen.wait(2)  # let the screen arrive first
        if self._then:
            then, self._then = self._then, None
            return then()
        raise ConnectionClosed(1000, "")

    def send(self, data):
        got = self._decoder.feed(data)
        self.heard += got
        if any(i[0] == "sync" for i in got):
            self._screen.set()

    def close(self, *reason):
        self.closed = self.closed or reason


@pytest.fixture
def server_id(session_factory):
    with session_factory() as db:
        server = Server(kind=ServerKind.transient, state=ServerState.active, name="edge", provider="null",
                        provider_ref="null-1", ip="203.0.113.10", engagement_id=ENG)
        db.add(server)
        db.commit()
        return server.id


@pytest.fixture
def visit(app, monkeypatch):
    """Drive one browser through the real route. Returns what it saw."""
    import flask_sock
    Guacd.opened, Guacd.refuse = [], None
    Guacd.screen = [("size", "0", "800", "600"), ("sync", "1")]
    monkeypatch.setattr(tunnel, "GuacdSocket", Guacd)

    def run(path, browser=None, origin="http://localhost", **view_args):
        browser = browser or Browser()
        monkeypatch.setattr(flask_sock, "Server", lambda _environ, **_kw: browser)
        rule = next(r for r in app.url_map.iter_rules() if r.websocket and path.split("/")[3] in r.rule)
        with app.test_request_context(path, headers={"Origin": origin} if origin else {}):
            assert app.preprocess_request() is None  # Flask does this once, when a request begins
            app.view_functions[rule.endpoint](**view_args)
        return browser

    return run


@pytest.fixture
def opened(session_factory, server_id, hooks):
    """A live session, opened by ``hooks['actor']``."""
    with session_factory() as db:
        actor = hooks["actor"]
        session = open_session(db, db.get(Server, server_id), guacd_ref="$live", protocol="ssh",
                               actor_id=actor.id, username=actor.username,
                               can_operate_on=lambda _eid: True)
        add_connection(db, session, connection_id=uuid.uuid7(), username=actor.username, mode="control",
                       recorded=False)
        db.commit()
        return session.id


def _open(visit, server_id, *frames, query="", **kw):
    return visit(f"/registrar/ws/ssh/{server_id}{query}", Browser(*frames, **kw), server_id=server_id)


def _join(visit, session_id, mode, *frames, **kw):
    return visit(f"/registrar/ws/session/{session_id}?mode={mode}", Browser(*frames, **kw),
                 session_id=session_id)


def _share(session_factory, session_id, share):
    with session_factory() as db:
        db.get(RemoteSession, session_id).share = share
        db.commit()


def _audit(session_factory):
    with session_factory() as db:
        return [(a.verb, a.result, a.detail) for a in db.query(AuditRecord).order_by(AuditRecord.at)]


# ── open ─────────────────────────────────────────────────────────────────────────────────────────────


def test_open_hands_the_key_to_guacd_and_to_nobody_else(visit, server_id, session_factory, caplog):
    browser = _open(visit, server_id, encode("key", "97", "1"), query="?private_key=FROM-URL",
                    hello={"username": "op", "private_key": "SECRET-KEY", "passphrase": "SECRET-PASS"})
    [guacd] = Guacd.opened
    assert guacd.target == "ssh"
    assert guacd.args["private-key"] == "SECRET-KEY" and guacd.args["passphrase"] == "SECRET-PASS"
    assert (guacd.args["hostname"], guacd.args["username"], guacd.args["enable-sftp"]) == (
        "203.0.113.10", "op", "true")
    assert guacd.sent == [("key", "97", "1")]
    with session_factory() as db:
        session = db.query(RemoteSession).one()
        assert (session.engagement_id, session.share) == (ENG, "off")
        assert session.connections[0].left_at is not None
        assert browser.heard[0] == ("", str(session.id))
    audit = _audit(session_factory)
    assert [(v, r) for v, r, _ in audit] == [("connect", "open"), ("connect", "close")]
    assert "SECRET" not in str(audit) + caplog.text


@pytest.mark.parametrize("origin", [None, "https://evil.example", "http://localhost.evil.example"])
def test_another_site_cannot_open_a_session(visit, server_id, origin):
    browser = visit(f"/registrar/ws/ssh/{server_id}", origin=origin, server_id=server_id)
    assert browser.closed[0] == 1008 and Guacd.opened == []


def test_a_reader_cannot_open_a_shell(visit, server_id, hooks, client):
    hooks["can_operate_on"] = lambda _eid: False
    assert _open(visit, server_id).closed[0] == 1008
    assert Guacd.opened == []
    page = client.get(f"/registrar/server/{server_id}/ssh").get_data(as_text=True)
    assert "cannot open a session" in page and 'id="rs-open"' not in page


def test_the_key_field_shows_no_key_header(server_id, client):
    """Secret scanners read a PEM header as a leaked key, also in a placeholder."""
    page = client.get(f"/registrar/server/{server_id}/ssh").get_data(as_text=True)
    assert 'name="private_key"' in page and "-" * 5 + "BEGIN" not in page


def test_a_destroyed_server_opens_no_session(visit, server_id, session_factory):
    with session_factory() as db:
        db.get(Server, server_id).state = ServerState.destroyed
        db.commit()
    assert _open(visit, server_id).closed[0] == 1008
    assert Guacd.opened == []


@pytest.mark.parametrize("first", ["not json", "[]", b"{}", "x" * 70000])
def test_a_first_frame_that_is_no_hello_ends_it(visit, server_id, first):
    browser = Browser()
    browser._frames = [first]
    visit(f"/registrar/ws/ssh/{server_id}", browser, server_id=server_id)
    assert browser.closed[0] == 1008 and Guacd.opened == []


def test_guacd_down_is_said_and_audited(visit, server_id, session_factory):
    Guacd.refuse = ConnectionRefusedError()
    browser = _open(visit, server_id)
    assert browser.heard == [("error", "guacd could not open the session", "512")]
    assert browser.closed == (1011, "guacd could not open the session")
    assert [(v, r) for v, r, _ in _audit(session_factory)] == [("connect", "failed")]


def test_a_refusal_reaches_the_page_as_an_instruction(visit, server_id, opened, hooks):
    """lotek's default server writes an HTTP response after the close frame. Chromium then drops that frame
    and all that came in the same read, so the server must not close before the page has hung up."""
    hooks["actor"] = FakeUser("bob")
    browser = _join(visit, opened, "view")
    assert browser.heard == [("error", "this session is not shared with you", "771")] and browser.left
    hooks["can_operate_on"] = lambda _eid: False
    browser = _open(visit, server_id)
    assert browser.heard == [("error", "you may not open a session to this server", "771")] and browser.left


def test_a_page_that_does_not_hang_up_is_closed(monkeypatch):
    monkeypatch.setattr(tunnel, "_GOODBYE_SECONDS", 0.05)
    browser = Browser()
    monkeypatch.setattr(browser, "receive", lambda timeout: None)
    tunnel._goodbye(browser, 1011, "no")
    assert browser.closed == (1011, "no")


def test_a_session_that_ends_well_reports_no_error(visit, server_id):
    assert [i[0] for i in _open(visit, server_id).heard] == ["", "size", "sync"]


# ── clipboard ────────────────────────────────────────────────────────────────────────────────────────


def test_no_clipboard_reaches_guacd_before_its_terminal_is_there(visit, server_id):
    """guacd 1.6.0 uses its terminal there without asking whether it exists yet."""
    Guacd.screen = [("size", "0", "800", "600")]  # no sync yet
    browser = Browser(CLIP + KEY)
    browser._screen.set()
    visit(f"/registrar/ws/ssh/{server_id}", browser, server_id=server_id)
    sent = [i[0] for i in Guacd.opened[0].sent]
    assert "clipboard" not in sent and "key" in sent


def test_the_clipboard_reaches_guacd_once_the_terminal_is_there(visit, server_id):
    _open(visit, server_id, then=lambda: CLIP)
    assert [i[0] for i in Guacd.opened[0].sent] == ["clipboard", "blob", "end"]


# ── share ────────────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("share, mode, opener, operator, allowed", [
    ("off", "view", False, True, False), ("off", "control", False, True, False),
    ("view", "view", False, False, True), ("view", "control", False, True, False),
    ("control", "view", False, False, True), ("control", "control", False, True, True),
    ("control", "control", False, False, False),
    ("off", "control", True, True, True), ("off", "control", True, False, False),
    ("control", "admin", True, True, False),
])
def test_who_may_join(share, mode, opener, operator, allowed):
    session = RemoteSession(share=share)
    with contextlib.nullcontext() if allowed else pytest.raises(AccessDenied):
        authorize_join(session, mode=mode, opener=opener, operator=operator)


def test_a_watcher_sees_the_screen_and_touches_nothing(visit, opened, session_factory, hooks):
    _share(session_factory, opened, "view")
    hooks["actor"] = FakeUser("bob")
    Guacd.screen = [("clipboard", "1", "text/plain"), ("blob", "1", "c2VjcmV0"), ("end", "1"), ("sync", "1")]
    browser = _join(visit, opened, "view", encode("key", "97", "1") + encode("sync", "1")
                    + encode("clipboard", "0", "text/plain") + encode("put", "0", "0", "a", "/x"))
    [guacd] = Guacd.opened
    assert guacd.target == "$live" and guacd.args == {"read-only": "true"}
    assert guacd.sent == [("sync", "1")]
    assert [i[0] for i in browser.heard] == ["", "sync"]


def test_a_second_operator_drives_but_does_not_resize(visit, opened, session_factory, hooks):
    _share(session_factory, opened, "control")
    hooks["actor"] = FakeUser("bob")
    _join(visit, opened, "control", encode("size", "1", "1") + encode("key", "97", "1")
          + encode("argv", "0", "text/plain", "font-size"))
    assert Guacd.opened[0].sent == [("key", "97", "1")]
    with session_factory() as db:
        assert [(c.username, c.mode) for c in db.get(RemoteSession, opened).connections][-1] == (
            "bob", "control")


def test_an_unshared_session_stays_private(visit, opened, hooks, client):
    hooks["actor"] = FakeUser("bob")
    assert _join(visit, opened, "view").closed[0] == 1008
    assert Guacd.opened == []
    assert client.get(f"/registrar/session/{opened}").status_code == 404
    assert client.get(f"/registrar/session/{opened}/status").status_code == 404


def test_sharing_does_not_reach_past_the_engagement(visit, opened, session_factory, hooks):
    _share(session_factory, opened, "control")
    hooks["actor"] = FakeUser("mallory")
    hooks["visible_engagement_ids"] = frozenset({uuid.uuid4()})
    assert _join(visit, opened, "view").closed[0] == 1008
    assert Guacd.opened == []


def test_a_session_does_not_follow_its_server_row_to_another_engagement(
        visit, opened, session_factory, hooks, client, server_id):
    """A new node under a reused ref takes over the row of the old one, with its own engagement."""
    _share(session_factory, opened, "control")
    with session_factory() as db:
        db.get(Server, server_id).engagement_id = other = uuid.uuid4()
        db.commit()
    hooks["actor"] = FakeUser("bob")
    hooks["visible_engagement_ids"] = frozenset({other})
    assert _join(visit, opened, "view").closed[0] == 1008
    assert Guacd.opened == []
    assert client.get(f"/registrar/session/{opened}/status").status_code == 404
    assert "Live sessions" not in client.get(f"/registrar/server/{server_id}/ssh").get_data(as_text=True)
    assert "SSH (live)" not in client.get("/registrar/").get_data(as_text=True)


@pytest.fixture
def shared_server(session_factory, server_id, hooks):
    """The server is linked to ENG, then to a second engagement. ``as_member`` signs somebody in who is an
    operator on exactly the named ones. Returns (second engagement, as_member)."""
    with session_factory() as db:
        db.get(Server, server_id).engagement_ids.append(other := uuid.uuid4())
        db.commit()

    def as_member(name, *engagements):
        hooks["actor"] = FakeUser(name)
        hooks["visible_engagement_ids"] = frozenset(engagements)
        hooks["can_operate_on"] = lambda eid: eid in engagements

    return other, as_member


def test_a_session_on_a_shared_server_belongs_to_the_engagement_of_its_opener(
        visit, app, server_id, shared_server, session_factory, client):
    install_setting(app, session_recording="disk")
    other, as_member = shared_server
    as_member("bob", other)  # not the engagement that was linked first
    _open(visit, server_id, KEY)
    assert Guacd.opened[0].sent == [("key", "97", "1")]
    with session_factory() as db:
        assert db.query(RemoteSession).one().engagement_id == other
    rid = _recorded(session_factory)[0]
    for engagement, status in ((ENG, 404), (other, 200)):
        as_member("carol", engagement)
        assert client.get(f"/registrar/recording/{rid}/data").status_code == status


def test_the_other_engagement_of_a_shared_server_does_not_learn_of_a_session(
        visit, opened, server_id, shared_server, session_factory, client):
    other, as_member = shared_server
    _share(session_factory, opened, "control")
    for engagement, sees in ((ENG, True), (other, False)):
        as_member("bob", engagement)
        Guacd.opened = []
        assert ("SSH (live)" in client.get("/registrar/").get_data(as_text=True)) is sees
        page = client.get(f"/registrar/server/{server_id}/ssh").get_data(as_text=True)
        assert ("Live sessions" in page, "Take control" in page) == (sees, sees)
        assert client.get(f"/registrar/session/{opened}/status").status_code == (200 if sees else 404)
        _join(visit, opened, "control")
        assert bool(Guacd.opened) is sees


def test_driving_needs_the_operator_capability_on_the_engagement_of_the_session(
        visit, opened, shared_server, session_factory, client, hooks, server_id):
    """An operator on one engagement of the server who only reads the other may watch there, not drive."""
    other, as_member = shared_server
    _share(session_factory, opened, "control")
    as_member("bob", other)
    hooks["visible_engagement_ids"] = frozenset({ENG, other})
    page = client.get(f"/registrar/server/{server_id}/ssh").get_data(as_text=True)
    assert "Watch" in page and "Take control" not in page
    assert _join(visit, opened, "control").closed[0] == 1008
    assert Guacd.opened == []


def test_unlinking_the_engagement_ends_its_session(visit, server_id, shared_server, session_factory):
    other, as_member = shared_server
    as_member("bob", ENG, other)

    def unlinked():
        with session_factory() as db:
            db.get(Server, server_id).engagement_ids.remove(ENG)
            db.commit()
        return KEY

    assert _open(visit, server_id, then=unlinked).closed == (1008, "your access to this session ended")
    assert Guacd.opened[0].sent == []


def test_only_the_opener_shares_and_it_is_audited(opened, client, session_factory, hooks):
    url = f"/registrar/session/{opened}/share"
    assert client.post(url, data={"share": "everyone"}).status_code == 400
    assert client.post(url, data={"share": "control"}).json == {"share": "control"}
    assert _audit(session_factory)[-1] == (
        "share_session", "executed", f"session={opened} share=control")
    hooks["actor"] = FakeUser("bob")
    assert client.post(url, data={"share": "off"}).status_code == 403
    assert client.get(f"/registrar/session/{opened}/status").json == {
        "share": "control", "people": [{"name": "tester", "mode": "control"}]}


def test_taking_the_share_back_ends_a_running_bridge(visit, opened, session_factory, hooks, monkeypatch):
    monkeypatch.setattr(tunnel, "_RECHECK_SECONDS", 0)
    _share(session_factory, opened, "control")
    hooks["actor"] = FakeUser("bob")
    browser = _join(visit, opened, "control", then=lambda: _share(session_factory, opened, "off"))
    assert browser.closed == (1008, "your access to this session ended")
    assert browser.heard[-1] == ("error", "your access to this session ended", "771")
    with session_factory() as db:
        assert db.get(RemoteSession, opened).connections[-1].left_at is not None


@pytest.fixture
def host(app, hooks):
    """A host like lotek: it signs the person in when a request begins, and its hooks answer from that for
    as long as the request lasts. A socket is ONE request. ``account`` is what its database says now."""
    account = {"active": True, "role": "operator", "engagements": {ENG}}

    @app.before_request
    def sign_in():
        if not account["active"]:
            return redirect("/login")
        g.signed_in = {**account, "user": hooks["actor"]}

    extras = app.extensions["registrar"].extras
    extras["current_actor"] = lambda: g.signed_in["user"]
    extras["can_write"] = lambda: g.signed_in["role"] == "operator"
    extras["can_operate_on"] = lambda eid: extras["can_write"]() and eid in g.signed_in["engagements"]
    extras["visible_engagement_ids"] = lambda: frozenset(g.signed_in["engagements"])
    return account


REVOKED = {"demoted": {"role": "viewer"}, "deactivated": {"active": False}, "removed": {"engagements": set()}}
ENDED = (1008, "your access to this session ended")


@pytest.mark.parametrize("change", REVOKED.values(), ids=REVOKED)
@pytest.mark.parametrize("joins", [False, True], ids=["open", "control"])
def test_no_input_passes_after_a_revocation(visit, server_id, opened, session_factory, hooks, host, joins,
                                            change):
    """Not within seconds: the very next key is refused. The interval is the real one."""
    _share(session_factory, opened, "control")
    hooks["actor"] = FakeUser("bob")

    def revoked():
        host.update(change)
        return KEY

    browser = (_join(visit, opened, "control", KEY, then=revoked) if joins
               else _open(visit, server_id, KEY, then=revoked))
    assert browser.closed == ENDED
    assert Guacd.opened[0].sent == [("key", "97", "1")]


def test_a_caller_the_host_does_not_name_joins_nothing(visit, opened, session_factory, hooks):
    """Here the host's scope hook is wrong and lets everybody see everything."""
    _share(session_factory, opened, "control")
    hooks["actor"], hooks["visible_engagement_ids"] = None, None
    for mode in ("view", "control"):
        assert _join(visit, opened, mode).closed == (1008, "this session is not shared with you")
    assert Guacd.opened == []


def test_no_input_passes_once_the_host_names_nobody(visit, opened, session_factory, hooks):
    """The same wrong scope hook, and a host that forgets the person while the session runs."""
    _share(session_factory, opened, "control")
    hooks["actor"], hooks["visible_engagement_ids"] = FakeUser("bob"), None

    def signed_out():
        hooks["actor"] = None
        return KEY

    assert _join(visit, opened, "control", KEY, then=signed_out).closed == ENDED
    assert Guacd.opened[0].sent == [("key", "97", "1")]


@pytest.mark.parametrize("frame", [
    encode("mouse", "5", "5", "1"), encode("put", "0", "0", "application/octet-stream", "/x"),
    encode("get", "0", "/x"), encode("blob", "0", "eA=="), CLIP, encode("size", "9", "9"),
])
def test_every_way_to_drive_asks_first(visit, server_id, host, session_factory, frame):
    def revoked():
        host["active"] = False
        return frame

    assert _open(visit, server_id, then=revoked).closed == ENDED
    assert Guacd.opened[0].sent == []
    assert "file_upload" not in [verb for verb, _, _ in _audit(session_factory)]


@pytest.mark.parametrize("change", [REVOKED[how] for how in ("deactivated", "removed")])
def test_a_revoked_watcher_is_cut_off_at_the_next_check(visit, opened, session_factory, hooks, host,
                                                        monkeypatch, change):
    monkeypatch.setattr(tunnel, "_RECHECK_SECONDS", 0)
    _share(session_factory, opened, "view")
    hooks["actor"] = FakeUser("bob")
    assert _join(visit, opened, "view", then=lambda: host.update(change)).closed == ENDED


@pytest.mark.parametrize("change", REVOKED.values(), ids=REVOKED)
@pytest.mark.parametrize("when", ["hello", "handshake"])
def test_a_revocation_while_the_session_opens_stops_it(visit, server_id, host, session_factory, monkeypatch,
                                                       when, change):
    """The first message may take 20 seconds, and guacd's handshake some more."""
    owner, name = (tunnel, "_hello") if when == "hello" else (Guacd, "connect")
    real = getattr(owner, name)

    def slow(*args, **kwargs):
        host.update(change)
        return real(*args, **kwargs)

    monkeypatch.setattr(owner, name, slow)
    assert _open(visit, server_id, KEY).closed == ENDED
    assert [guacd.sent for guacd in Guacd.opened] == ([] if when == "hello" else [[]])
    with session_factory() as db:
        assert db.query(RemoteSession).count() == 0


def test_a_host_that_aborts_the_sign_in_ends_the_session(visit, server_id, app, host):
    @app.before_request
    def refuse():
        if not host["engagements"]:
            abort(403)

    def revoked():
        host["engagements"] = set()
        return KEY

    assert _open(visit, server_id, then=revoked).closed == ENDED
    assert Guacd.opened[0].sent == []


def test_moving_the_pointer_does_not_ask_each_time(visit, server_id, app, host):
    """A move comes many times a second and changes nothing. A button does: guacd pastes on one."""
    asked = []
    app.before_request(lambda: asked.append(1))

    def asks(*masks):
        asked.clear()
        _open(visit, server_id, *(encode("mouse", str(x), "5", mask) for x, mask in enumerate(masks)))
        return len(asked)

    still = asks()
    assert asks("0", "0", "0", "0") == still
    assert asks("0", "4", "4", "0", "0") == still + 2


def test_joining_a_session_guacd_has_lost_clears_it_from_the_list(visit, opened, session_factory, client,
                                                                  server_id):
    assert "Take control" in client.get(f"/registrar/server/{server_id}/ssh").get_data(as_text=True)
    Guacd.refuse = GuacdError("No such connection.")
    assert _join(visit, opened, "control").closed == (1011, "the session has ended")
    assert "Live sessions" not in client.get(f"/registrar/server/{server_id}/ssh").get_data(as_text=True)


def test_a_bridge_that_died_silently_does_not_stay_live(opened, session_factory):
    with session_factory() as db:
        session = db.get(RemoteSession, opened)
        everything = {"visible_engagement_ids": None, "is_admin": True}
        assert sessions.live_sessions(db, [session.server_id], **everything) == [session]
        session.connections[0].last_seen_at -= sessions._LIVE_WINDOW
        db.commit()
        assert sessions.live_sessions(db, [session.server_id], **everything) == []


# ── files ────────────────────────────────────────────────────────────────────────────────────────────


def test_transfers_are_audited_by_path_and_listings_are_not(visit, server_id, session_factory):
    Guacd.screen = [("body", "0", "1", DIR, "/"), ("body", "0", "2", "text/plain", "/etc/passwd"),
                    ("blob", "2", "c2VjcmV0"), ("sync", "1")]
    browser = _open(visit, server_id, encode("put", "0", "0", "text/plain", "/tmp/tool")
                    + encode("blob", "0", "c2VjcmV0"))
    assert ("blob", "0", "c2VjcmV0") in Guacd.opened[0].sent
    assert ("blob", "2", "c2VjcmV0") in browser.heard
    files = [(v, d.split(" path=")[1]) for v, _r, d in _audit(session_factory) if v.startswith("file_")]
    assert sorted(files) == [("file_download", "/etc/passwd"), ("file_upload", "/tmp/tool")]


@pytest.mark.parametrize("frame", [
    ("put", "0", "0", "text/plain", "/tmp/one", "/tmp/two"), ("put", "0", "0", "text/plain"),
    ("file", "0", "text/plain", "one", "two"), ("file", "0", "text/plain"),
    ("put", "0", "0", "text/plain", "/tmp/one\0/tmp/two"),
])
def test_an_upload_whose_path_is_not_certain_is_dropped(visit, server_id, session_factory, frame):
    _open(visit, server_id, encode(*frame) + KEY)
    assert Guacd.opened[0].sent == [("key", "97", "1")]
    assert [v for v, _r, _d in _audit(session_factory)] == ["connect", "connect"]


def test_an_upload_outside_the_drawer_is_dropped(visit, server_id, session_factory):
    """guacd 1.6.0 uses its SFTP session there without asking whether it has one."""
    _open(visit, server_id, then=lambda: encode("file", "0", "text/plain", "tool") + KEY)
    assert Guacd.opened[0].sent == [("key", "97", "1")]
    assert [v for v, _r, _d in _audit(session_factory)] == ["connect", "connect"]


def test_a_file_guacd_offers_by_itself_is_refused(visit, server_id, session_factory):
    """The drawer's downloads are audited by path. This one names no path, so nobody gets it."""
    Guacd.screen = [("file", "3", "text/plain", "passwd"), ("blob", "3", "c2VjcmV0"), ("end", "3"),
                    ("clipboard", "3", "text/plain"), ("blob", "3", "Y2xpcA=="), ("sync", "1")]
    browser = _open(visit, server_id)
    assert browser.heard[1:] == [("clipboard", "3", "text/plain"), ("blob", "3", "Y2xpcA=="), ("sync", "1")]
    assert [i[:2] + i[3:] for i in Guacd.opened[0].sent] == [("ack", "3", "256")]


def test_a_file_named_like_the_folder_type_is_still_audited(visit, server_id, session_factory):
    Guacd.screen = [("body", "0", "2", "text/plain", DIR), ("sync", "1")]
    _open(visit, server_id)
    assert [d.split(" path=")[1] for v, _r, d in _audit(session_factory) if v == "file_download"] == [DIR]


def test_a_path_that_was_cut_says_so(visit, server_id, session_factory):
    _open(visit, server_id, encode("put", "0", "0", "text/plain", "/" + "a" * 299)
          + encode("put", "0", "1", "text/plain", "/" + "b" * 199))
    paths = [d.split(" path=")[1] for v, _r, d in _audit(session_factory) if v == "file_upload"]
    assert paths == ["/" + "a" * 199 + " [cut, 300 characters]", "/" + "b" * 199]


def test_the_address_is_asked_for_again_when_a_session_opens(visit, server_id, session_factory, monkeypatch):
    """The page may have been open for hours. The address may have moved on since."""
    monkeypatch.setattr("registrar.drivers.NullCompute.address_survives_stop", False, raising=False)
    nodes = [NodeInfo("null-1", "edge", ip="203.0.113.77")]
    monkeypatch.setattr("registrar.drivers.NullCompute.list_nodes", lambda _self: nodes)
    _open(visit, server_id)
    assert Guacd.opened[0].args["hostname"] == "203.0.113.77"
    nodes[0].state = "stopped"
    assert _open(visit, server_id).closed[0] == 1008
    assert len(Guacd.opened) == 1


# ── recordings ───────────────────────────────────────────────────────────────────────────────────────


class Blobs:
    def __init__(self, broken=False):
        self.broken, self.data = broken, {}

    def put(self, blob_id, stream, *, content_type, max_bytes=None):
        if self.broken:
            raise OSError("store down")
        self.data[blob_id] = stream.read()

    @contextlib.contextmanager
    def open(self, blob_id):
        yield io.BytesIO(self.data[blob_id])


def _recorded(session_factory):
    with session_factory() as db:
        row = db.query(SessionConnection).one()
        return row.id, row.recording, row.recording_bytes


def test_no_recording_unless_it_is_switched_on(visit, server_id, session_factory, tmp_path):
    _open(visit, server_id)
    assert _recorded(session_factory)[1] is None
    assert not (tmp_path / "registrar-recordings").exists()


def test_a_disk_recording_holds_the_screen_only_and_plays(visit, app, server_id, session_factory, client,
                                                         tmp_path):
    install_setting(app, session_recording="disk")
    Guacd.screen = [("size", "0", "800", "600"), ("clipboard", "1", "text/plain"), ("blob", "1", "c2VjcmV0"),
                    ("end", "1"), ("sync", "1")]
    _open(visit, server_id)
    rid, where, size = _recorded(session_factory)
    path = tmp_path / "registrar-recordings" / f"{rid}.guac"
    expected = encode("size", "0", "800", "600") + encode("sync", "1")
    assert (path.read_text(), where, size) == (expected, "disk", len(expected))
    assert path.stat().st_mode & 0o777 == 0o600 and path.parent.stat().st_mode & 0o777 == 0o700
    assert str(rid) in client.get("/registrar/recordings").get_data(as_text=True)
    assert client.get(f"/registrar/recording/{rid}").status_code == 200
    assert client.get(f"/registrar/recording/{rid}/data").text == expected
    assert _audit(session_factory)[-1][0] == "play_recording"


def test_an_s3_recording_moves_to_the_store(visit, app, server_id, session_factory, client, tmp_path):
    install_setting(app, session_recording="s3")
    blobs = app.extensions["registrar"].extras["blobs"] = Blobs()
    _open(visit, server_id)
    rid, where, _size = _recorded(session_factory)
    assert where == "s3" and list((tmp_path / "registrar-recordings").iterdir()) == []
    assert client.get(f"/registrar/recording/{rid}/data").data == blobs.data[rid]
    del blobs.data[rid]
    assert client.get(f"/registrar/recording/{rid}/data").status_code == 404


@pytest.mark.parametrize("blobs", [None, Blobs(broken=True)])
def test_a_store_that_fails_loses_nothing(visit, app, server_id, session_factory, client, blobs):
    install_setting(app, session_recording="s3")
    app.extensions["registrar"].extras["blobs"] = blobs
    _open(visit, server_id)
    rid, where, size = _recorded(session_factory)
    assert where == "disk" and size
    assert client.get(f"/registrar/recording/{rid}/data").status_code == 200


def test_no_session_runs_unrecorded_when_recording_is_on(visit, app, server_id, tmp_path):
    install_setting(app, session_recording="disk")
    (tmp_path / "registrar-recordings").write_text("a file where the folder belongs")
    assert _open(visit, server_id).closed[0] == 1011
    assert Guacd.opened == []


def test_a_full_recording_ends_the_session(visit, app, server_id, monkeypatch):
    install_setting(app, session_recording="disk")
    monkeypatch.setattr(sessions, "MAX_RECORDING_BYTES", 5)
    browser = _open(visit, server_id)
    assert browser.closed == (1011, "the recording reached its size limit")
    assert browser.heard[-1] == ("error", "the recording reached its size limit", "512")


def test_recordings_stay_in_their_engagement(visit, app, server_id, session_factory, client, hooks):
    install_setting(app, session_recording="disk")
    _open(visit, server_id)
    rid = _recorded(session_factory)[0]
    with session_factory() as db:  # the server moves on. What was recorded does not.
        server = db.get(Server, server_id)
        server.engagement_id, server.name = (other := uuid.uuid4()), "their-new-box"
        db.commit()
    for page in ("recordings", f"recording/{rid}"):
        text = client.get(f"/registrar/{page}").get_data(as_text=True)
        assert "edge" in text and "their-new-box" not in text
    hooks["actor"] = FakeUser("bob")
    for visible, status in ((frozenset({other}), 404), (frozenset({ENG}), 200), (frozenset(), 404)):
        hooks["visible_engagement_ids"] = visible
        assert client.get(f"/registrar/recording/{rid}/data").status_code == status
        assert (str(rid) in client.get("/registrar/recordings").get_data(as_text=True)) is (status == 200)
