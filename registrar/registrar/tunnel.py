"""Remote sessions in the browser: the pages, and the WebSocket bridge to guacd.

Two sockets, one bridge:

- ``/ws/ssh/<server>`` OPENS a session. The credentials come in the first frame, go to guacd and are
  forgotten. They are never in the URL, a log, a row or an audit detail.
- ``/ws/session/<session>`` JOINS a live one. guacd itself mirrors the screen to every participant, so two
  operators may sit on two different workers.

Both refuse a caller the host does not name, before they look anything up.

Every connect, share change, file transfer and replay is audited. None is staged: they mutate nothing on
a provider. The rules for who may do what are in ``registrar.sessions``.

``flask-sock`` is imported lazily so the rest of Registrar (and its tests) run without it. The
routes are registered only when the package imports.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from collections import deque
from urllib.parse import urlsplit

from flask import Blueprint, Response, abort, current_app, jsonify, render_template, request, send_file
from werkzeug.exceptions import HTTPException

from registrar.access import AccessDenied, resolve_server, ssh_connect_args
from registrar.deps import (
    current_actor_id,
    current_actor_is_admin,
    current_actor_is_authenticated,
    current_actor_username,
    get_config,
    host_audit,
    host_blobs,
    host_can_operate_on,
    host_can_write,
    host_setting,
    host_visible_engagement_ids,
    provider_secrets,
)
from registrar.enums import Tier
from registrar.guac import (
    CONTROL_OPCODES,
    VIEW_OPCODES,
    Decoder,
    GuacdError,
    GuacdSocket,
    ProtocolError,
    encode,
    screen_only,
    upload_path,
    without_offered_files,
)
from registrar.models import RemoteSession, Server, SessionConnection
from registrar.service import record_audit, refresh_server_ip
from registrar.sessions import (
    SHARE_MODES,
    Recorder,
    RecordingFull,
    add_connection,
    authorize_join,
    is_opener,
    live_sessions,
    mark_gone,
    may_operate,
    open_session,
    participants,
    recording_path,
    resolve_recording,
    session_visible,
    upload_recording,
    utcnow_naive,
    visible_recordings,
)

tunnel_bp = Blueprint(
    "registrar_tunnel", __name__, template_folder="templates", static_folder="static",
)

_log = logging.getLogger("registrar")

# How often a running bridge asks again whether its participant may still be there. This is for the screen of
# somebody who sends nothing: whoever drives is asked about before their input goes on.
_RECHECK_SECONDS = 5
_HELLO_SECONDS = 20
_GOODBYE_SECONDS = 5
_MAX_HELLO = 64 * 1024  # a private key is a few KB
# WebSocket close codes (RFC 6455): policy violation, and "the server cannot go on".
_REFUSED, _FAILED = 1008, 1011
# The same as guacamole status codes: forbidden, and server error.
_STATUS = {_REFUSED: "771", _FAILED: "512"}
# guacd lists a directory with the same instruction it downloads a file with. Only the type differs.
_DIRECTORY = "application/vnd.glyptodon.guacamole.stream-index+json"
_UNSUPPORTED = "256"  # guacamole status code


@tunnel_bp.context_processor
def _inject_base():
    cfg = get_config()
    return {"registrar_base": cfg.base_template}


def _guacd_endpoint() -> tuple[str, int]:
    host = str(host_setting("guacd_host", "127.0.0.1") or "127.0.0.1")
    try:
        port = int(host_setting("guacd_port", 4822) or 4822)
    except (TypeError, ValueError):
        port = 4822
    return host, port


def _audit(db, verb: str, result: str, *, subject_id, **args) -> None:
    record_audit(
        db, verb=verb, provider="guacd", tier=Tier.direct, actor=current_actor_username(),
        result=result, args=args, host_audit=host_audit(), subject_id=subject_id,
    )


def _server(db, server_id: uuid.UUID) -> Server:
    return resolve_server(db, server_id, visible_engagement_ids=host_visible_engagement_ids(),
                          is_admin=current_actor_is_admin())


def _operates(server: Server, session: RemoteSession | None = None) -> bool:
    return may_operate(server, session, can_write=host_can_write(), can_operate_on=host_can_operate_on,
                       is_admin=current_actor_is_admin())


def _opened(session: RemoteSession) -> bool:
    return is_opener(session, actor_id=current_actor_id(), username=current_actor_username())


def _require_user() -> None:
    """Raises AccessDenied unless the host names a user. A socket checks this itself, as well as the host's
    session gate: the scope checks trust the host's visible set, and a ``None`` set means "see everything".
    Without a user, never consult it."""
    if not current_actor_is_authenticated():
        raise AccessDenied("the host names no user")


def _sign_in_again() -> None:
    """Have the host sign the person in anew. Raises AccessDenied when it no longer does.

    A socket is one request, and the host signs in once, when a request begins: its hooks go on answering
    with the rights from then. So call this before you ask them again later in a socket."""
    try:
        refused = current_app.preprocess_request() is not None
    except HTTPException:
        refused = True
    if refused:
        raise AccessDenied("the host no longer signs this person in")
    _require_user()


def _server_to_open(db, server_id: uuid.UUID) -> Server:
    """A server the principal may open a session to. Raises AccessDenied."""
    server = _server(db, server_id)
    if not _operates(server):
        raise AccessDenied("opening a session needs the operator capability")
    return server


def _session(db, session_id: uuid.UUID, mode: str = "view") -> RemoteSession:
    """A session the principal may be in, in this mode. Raises AccessDenied."""
    session = db.get(RemoteSession, session_id)
    if session is None:
        raise AccessDenied("no such session")
    server = _server(db, session.server_id)
    if not session_visible(session, visible_engagement_ids=host_visible_engagement_ids(),
                           is_admin=current_actor_is_admin()):
        raise AccessDenied("the session belongs to another engagement than the principal's or the server's")
    authorize_join(session, mode=mode, opener=_opened(session), operator=_operates(server, session))
    return session


def _people(session: RemoteSession) -> list[dict]:
    return [{"name": c.username or "operator", "mode": c.mode} for c in participants(session)]


# ── pages ────────────────────────────────────────────────────────────────────────────────────────────


def _page(server: Server, session: RemoteSession | None, mode: str, live: list[dict]) -> str:
    prefix = get_config().url_prefix.rstrip("/")
    return render_template(
        "registrar/ssh.html", server=server, live=live, can_open=_operates(server),
        popout=request.args.get("popout") == "1", mode=mode,
        recorded=_recording_target() is not None,
        config={
            "ws": f"{prefix}/ws/session/{session.id}?mode={mode}" if session
                  else f"{prefix}/ws/ssh/{server.id}",
            "sessions": f"{prefix}/session/",
            "join": session is not None,
            "mode": mode,
            "opener": session is None or _opened(session),
        },
    )


@tunnel_bp.get("/server/<uuid:server_id>/ssh")
def ssh_page(server_id: uuid.UUID):
    """Open a session to one server, or join one that is running."""
    with get_config().session_factory() as db:
        try:
            server = _server(db, server_id)
        except AccessDenied:
            abort(404)
        operator = _operates(server)
        if operator:
            refresh_server_ip(db, server, secrets=provider_secrets())
        live = []
        for session in live_sessions(db, [server.id], visible_engagement_ids=host_visible_engagement_ids(),
                                     is_admin=current_actor_is_admin()):
            rank = len(SHARE_MODES) if _opened(session) else SHARE_MODES.index(session.share)
            live.append({
                "id": str(session.id), "opened_by": session.opened_by or "operator",
                "at": session.opened_at.strftime("%Y-%m-%d %H:%M"), "people": _people(session),
                "can_view": rank >= 1, "can_control": rank >= 2 and _operates(server, session),
            })
        return _page(server, None, "control", live)


@tunnel_bp.get("/session/<uuid:session_id>")
def session_page(session_id: uuid.UUID):
    """Watch or drive a live session. Pop Out is the same page with ``?popout=1``."""
    mode = request.args.get("mode", "view")
    with get_config().session_factory() as db:
        try:
            session = _session(db, session_id, mode)
        except AccessDenied:
            abort(404)
        return _page(session.server, session, mode, [])


@tunnel_bp.get("/session/<uuid:session_id>/status")
def session_status(session_id: uuid.UUID):
    """Who is in the session now, and how it is shared. The toolbar polls this."""
    with get_config().session_factory() as db:
        try:
            session = _session(db, session_id)
        except AccessDenied:
            abort(404)
        return jsonify(share=session.share, people=_people(session))


@tunnel_bp.post("/session/<uuid:session_id>/share")
def share_session(session_id: uuid.UUID):
    """Let others in, or shut them out. Only the opener: a participant acts with the opener's login.
    A running bridge that the new setting no longer covers ends at its next check."""
    share = request.form.get("share", "")
    if share not in SHARE_MODES:
        abort(400)
    with get_config().session_factory() as db:
        try:
            session = _session(db, session_id, "control")
        except AccessDenied:
            abort(404)
        if not _opened(session):
            abort(403)
        session.share = share
        _audit(db, "share_session", "executed", subject_id=session.id, session_id=session.id, share=share)
        db.commit()
    return jsonify(share=share)


@tunnel_bp.get("/recordings")
def recordings_page():
    with get_config().session_factory() as db:
        rows = [
            {"id": str(c.id), "server": c.session.server_name, "opened_by": c.session.opened_by or "-",
             "username": c.username or "-", "mode": c.mode, "at": c.joined_at.strftime("%Y-%m-%d %H:%M"),
             "size": c.recording_bytes, "where": c.recording}
            for c in visible_recordings(db, visible_engagement_ids=host_visible_engagement_ids(),
                                        is_admin=current_actor_is_admin())
        ]
    return render_template("registrar/recordings.html", recordings=rows,
                           recording_on=_recording_target() is not None)


def _recording_or_404(db, connection_id: uuid.UUID) -> SessionConnection:
    try:
        return resolve_recording(db, connection_id, visible_engagement_ids=host_visible_engagement_ids(),
                                 is_admin=current_actor_is_admin())
    except AccessDenied:
        abort(404)


@tunnel_bp.get("/recording/<uuid:connection_id>")
def recording_page(connection_id: uuid.UUID):
    with get_config().session_factory() as db:
        row = _recording_or_404(db, connection_id)
        return render_template(
            "registrar/replay.html", server_name=row.session.server_name, username=row.username or "-",
            at=row.joined_at.strftime("%Y-%m-%d %H:%M"), connection_id=connection_id,
        )


@tunnel_bp.get("/recording/<uuid:connection_id>/data")
def recording_data(connection_id: uuid.UUID):
    with get_config().session_factory() as db:
        row = _recording_or_404(db, connection_id)
        _audit(db, "play_recording", "executed", subject_id=row.session_id, recording_id=connection_id)
        db.commit()
        where = row.recording
    if where == "disk":
        path = recording_path(get_config().instance_path, connection_id)
        if not path.is_file():
            abort(404)
        return send_file(path, mimetype="application/octet-stream")
    blobs = host_blobs()
    if blobs is None:
        abort(503)

    opened = blobs.open(connection_id)
    try:
        body = opened.__enter__()  # before the response starts, so a missing blob is a 404
    except KeyError:
        abort(404)
    response = Response(iter(lambda: body.read(65536), b""), mimetype="application/octet-stream")
    response.call_on_close(lambda: opened.__exit__(None, None, None))
    return response


# ── the bridge ───────────────────────────────────────────────────────────────────────────────────────


def _recording_target() -> str | None:
    """Where recordings go (``disk`` or ``s3``), or None when sessions are not recorded."""
    target = str(host_setting("session_recording", "off") or "off")
    return None if target == "off" else target


def _same_origin() -> bool:
    """A browser sends ``Origin`` with every WebSocket handshake and no CSRF token, so this check is what
    keeps another site from driving a session with the operator's cookie."""
    origin = urlsplit(request.headers.get("Origin", ""))
    own = urlsplit(request.host_url)
    return (origin.scheme, origin.netloc.lower()) == (own.scheme, own.netloc.lower())


def _hello(ws) -> dict | None:
    """The first frame: the viewport and, to open a session, the credentials."""
    raw = ws.receive(timeout=_HELLO_SECONDS)
    if not isinstance(raw, str) or len(raw) > _MAX_HELLO:
        return None
    try:
        hello = json.loads(raw)
    except ValueError:
        return None
    return hello if isinstance(hello, dict) else None


def _goodbye(ws, code: int, reason: str) -> None:
    """Say why in an instruction, let the page hang up, then close.

    Werkzeug's server writes an HTTP response after the close frame. The browser takes that for a broken
    frame and drops everything that came in the same read, so the page must have the last word first."""
    try:
        if code in _STATUS:
            ws.send(encode("error", reason, _STATUS[code]))
        deadline = time.monotonic() + _GOODBYE_SECONDS
        while (left := deadline - time.monotonic()) > 0:
            ws.receive(timeout=left)  # raises when the page has hung up
    finally:
        ws.close(code, reason)


def _pixels(hello: dict, key: str, default: int, low: int, high: int) -> int:
    try:
        return min(max(int(hello.get(key) or default), low), high)
    except (TypeError, ValueError):
        return default


def _serve(ws, *, server_id: uuid.UUID, session_id: uuid.UUID | None, mode: str) -> None:
    """One participant, from the first frame to the goodbye. ``session_id`` None opens a session."""
    cfg = get_config()
    hello = _hello(ws)
    if hello is None:
        _goodbye(ws, _REFUSED, "the first message was not understood")
        return
    args: dict[str, str] = {"read-only": "true" if mode == "view" else ""}
    connection_id = uuid.uuid7()
    path = recording_path(cfg.instance_path, connection_id)
    record_to = _recording_target()
    recorder = link = None
    joined = False
    close = (1000, "the session ended")
    try:
        _sign_in_again()  # the first message can take seconds
        with cfg.session_factory() as db:
            if session_id is None:
                target = "ssh"
                args |= ssh_connect_args(
                    hostname=_server_to_open(db, server_id).ip or "", port=22,
                    username=str(hello.get("username") or "operator")[:120],
                    private_key=str(hello.get("private_key") or ""),
                    passphrase=str(hello.get("passphrase") or ""),
                )
            else:
                target = _session(db, session_id, mode).guacd_ref
        if record_to:
            try:
                recorder = Recorder(path)
            except OSError:
                _log.exception("cannot record a remote session")
                close = (_FAILED, "sessions are recorded here, and the recording cannot be written")
                return
        try:
            link = GuacdSocket(*_guacd_endpoint())
            ref = link.connect(target, args=args, width=_pixels(hello, "width", 1280, 64, 8192),
                               height=_pixels(hello, "height", 800, 64, 8192),
                               dpi=_pixels(hello, "dpi", 96, 48, 480))
        except (OSError, GuacdError, ProtocolError) as error:
            _log.warning("guacd refused a session: %s", error)
            with cfg.session_factory() as db:
                if session_id is not None and isinstance(error, GuacdError):
                    mark_gone(db.get_one(RemoteSession, session_id))
                _audit(db, "connect", "failed", subject_id=session_id or server_id, server_id=server_id,
                       protocol="ssh", session_id=session_id or "", mode=mode)
                db.commit()
            close = (_FAILED, "the session has ended" if session_id else "guacd could not open the session")
            return
        finally:
            args.clear()
            hello.clear()
        _sign_in_again()  # the handshake can take seconds too, and the row below lets them in
        with cfg.session_factory() as db:
            if session_id is None:
                session = open_session(db, _server_to_open(db, server_id), guacd_ref=ref, protocol="ssh",
                                       actor_id=current_actor_id(), username=current_actor_username(),
                                       can_operate_on=host_can_operate_on)
            else:
                session = _session(db, session_id, mode)
            add_connection(db, session, connection_id=connection_id, username=current_actor_username(),
                           mode=mode, recorded=recorder is not None)
            _audit(db, "connect", "open", subject_id=session.id, server_id=server_id, protocol="ssh",
                   session_id=session.id, mode=mode)
            db.commit()
            live_id = session.id
        joined = True
        ws.send(encode("", str(live_id)))  # the page needs the id to share the session
        close = _bridge(ws, link, session_id=live_id, connection_id=connection_id, mode=mode,
                        opened=session_id is None, recorder=recorder) or close
    except AccessDenied:
        close = (_REFUSED, "your access to this session ended")
    finally:
        if link is not None:
            link.close()
        if recorder is not None:
            recorder.close()
            if not joined:
                path.unlink(missing_ok=True)
        if joined:
            _leave(connection_id, server_id=server_id, mode=mode, path=path, record_to=record_to,
                   size=recorder.size if recorder is not None else None)
        _goodbye(ws, *close)


def _bridge(ws, link: GuacdSocket, *, session_id: uuid.UUID, connection_id: uuid.UUID, mode: str,
            opened: bool, recorder: Recorder | None) -> tuple[int, str] | None:
    """Carry instructions both ways until one side ends. Returns why it ended, if that needs saying."""
    cfg = get_config()
    done = threading.Event()
    # guacd 1.6.0 crashes on a clipboard that comes before its terminal. Its first sync comes after.
    terminal = threading.Event()
    failure: list[str] = []
    downloads: deque[str] = deque()
    offered: deque[str] = deque()  # streams of files nobody asked for, to be refused

    def to_browser() -> None:
        # Its own thread: the screen must not wait for the keyboard. It has no request context, so it
        # leaves every audit to the loop below.
        on_screen, for_operator = screen_only(), without_offered_files()
        try:
            while (instructions := link.read()) is not None:
                if any(i[0] == "sync" for i in instructions):
                    terminal.set()
                screen = [i for i in instructions if on_screen(i)]
                if screen and recorder is not None:
                    recorder.write(screen)
                # body, object, stream, type, path
                downloads.extend(i[4] for i in instructions if i[0] == "body" and i[3] != _DIRECTORY)
                offered.extend(i[1] for i in instructions if i[0] == "file")
                if out := [i for i in instructions if for_operator(i)] if mode == "control" else screen:
                    ws.send("".join(encode(*i) for i in out))
        except Exception as error:  # noqa: BLE001 - whatever it was, the session must not go on half-dead
            if not done.is_set():
                _log.info("remote session %s: the screen stopped: %r", session_id, error)
                failure.append(str(error) if isinstance(error, RecordingFull)
                               else "the connection to the session was lost")
        finally:
            done.set()

    def audit_file(verb: str, path: str) -> None:
        with cfg.session_factory() as db:
            _audit(db, verb, "executed", subject_id=session_id, session_id=session_id, path=path)
            db.commit()

    def may_stay(db) -> SessionConnection:
        _sign_in_again()
        _session(db, session_id, mode)  # raises AccessDenied
        return db.get_one(SessionConnection, connection_id)

    allowed = CONTROL_OPCODES if mode == "control" else VIEW_OPCODES
    if not opened:
        allowed = allowed - {"size"}  # the opener's window sets the size for everyone
    decoder = Decoder()
    reader = threading.Thread(target=to_browser, daemon=True)
    reader.start()
    next_check = time.monotonic() + _RECHECK_SECONDS
    buttons = ("0",)
    try:
        while not done.is_set():
            data = ws.receive(timeout=1)
            asked = False  # once for each message, before the first of it that drives
            for instruction in decoder.feed(data) if data is not None else ():
                if instruction[0] not in allowed:
                    continue
                if instruction[0] == "clipboard" and not terminal.is_set():
                    continue
                # A mouse that only moves comes many times a second and does nothing: the interval covers it.
                moved = instruction[0] == "mouse" and instruction[3:] == buttons
                if instruction[0] not in VIEW_OPCODES and not moved and not asked:
                    with cfg.session_factory() as db:
                        may_stay(db)
                    asked = True
                if instruction[0] == "mouse":
                    buttons = instruction[3:]
                if instruction[0] == "put":
                    path = upload_path(instruction)
                    if path is None:
                        continue
                    audit_file("file_upload", path)
                link.send(*instruction)
            while offered:
                link.send("ack", offered.popleft(), "use the file drawer", _UNSUPPORTED)
            while downloads:
                audit_file("file_download", downloads.popleft())
            if time.monotonic() >= next_check:
                with cfg.session_factory() as db:
                    may_stay(db).last_seen_at = utcnow_naive()
                    db.commit()
                next_check = time.monotonic() + _RECHECK_SECONDS
    except ProtocolError:
        return _REFUSED, "the browser sent something that is not the guacamole protocol"
    except AccessDenied:  # a PermissionError, so an OSError: it must not be reported as a lost connection
        raise
    except OSError:
        return _FAILED, "the connection to the session was lost"
    finally:
        done.set()
        link.close()
        reader.join(timeout=5)
        while downloads:
            audit_file("file_download", downloads.popleft())
    return (_FAILED, failure[0]) if failure else None


def _leave(connection_id: uuid.UUID, *, server_id, mode: str, path, record_to: str | None,
           size: int | None) -> None:
    with get_config().session_factory() as db:
        row = db.get_one(SessionConnection, connection_id)
        row.left_at = utcnow_naive()
        uploaded = False
        if row.recording:
            row.recording_bytes = size
            uploaded = record_to == "s3" and upload_recording(row, path, host_blobs())
            if uploaded:
                row.recording = "s3"
        _audit(db, "connect", "close", subject_id=row.session_id, server_id=server_id, protocol="ssh",
               session_id=row.session_id, mode=mode)
        db.commit()
    if uploaded:
        path.unlink()  # only now: the row says where the recording is


def register_ws(app, url_prefix: str) -> None:
    """Bind the WebSocket routes. No-op when flask-sock is not installed."""
    try:
        from flask_sock import Sock
    except ImportError:  # pragma: no cover - the dependency is declared; tests may omit it
        return
    sock = getattr(app, "registrar_sock", None)
    if sock is None:
        sock = Sock()
        sock.init_app(app)
        app.registrar_sock = sock
    prefix = url_prefix.rstrip("/")

    @sock.route(f"{prefix}/ws/ssh/<uuid:server_id>")
    def ssh_ws(ws, server_id: uuid.UUID):
        with get_config().session_factory() as db:
            try:
                _require_user()
                server = _server(db, server_id)
                allowed = _same_origin() and _operates(server)
                if allowed:  # asked here as well: the page may have been open for hours
                    refresh_server_ip(db, server, secrets=provider_secrets())
                    allowed = bool(server.ip)
            except AccessDenied:
                allowed = False
        if not allowed:
            _goodbye(ws, _REFUSED, "you may not open a session to this server")
            return
        _serve(ws, server_id=server_id, session_id=None, mode="control")

    @sock.route(f"{prefix}/ws/session/<uuid:session_id>")
    def session_ws(ws, session_id: uuid.UUID):
        mode = request.args.get("mode", "view")
        with get_config().session_factory() as db:
            try:
                _require_user()
                server_id = _session(db, session_id, mode).server_id if _same_origin() else None
            except AccessDenied:
                server_id = None
        if server_id is None:
            _goodbye(ws, _REFUSED, "this session is not shared with you")
            return
        _serve(ws, server_id=server_id, session_id=session_id, mode=mode)
