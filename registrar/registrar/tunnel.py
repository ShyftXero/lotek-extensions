"""Remote sessions: the page, and the WebSocket that joins the browser to guacd.

One page and one bridge serve SSH, RDP and VNC. The bridge refuses a caller the host does not name, resolves
the server for that principal, refuses one they may not operate on, opens the connection on guacd and then
copies both ways. A session is not staged: it mutates nothing on a provider. It is audited as a ``connect``
event with no credential in the detail.

``flask-sock`` is imported lazily so the rest of Registrar (and its tests) run without it. The routes are
registered only when the package imports.
"""

from __future__ import annotations

import contextvars
import json
import logging
import threading
import time
import uuid
from urllib.parse import urlsplit

from flask import Blueprint, abort, current_app, render_template, request

from registrar.access import PORTS, AccessDenied, connect_params, may_open_session, resolve_server
from registrar.cloudinit import LINUX_PASSWORD_FILE, WINDOWS_PASSWORD_FILE
from registrar.deps import (
    current_actor_is_admin,
    current_actor_is_authenticated,
    current_actor_username,
    get_config,
    host_audit,
    host_can_operate_on,
    host_setting,
    host_visible_engagement_ids,
    provider_secrets,
    provision_defaults,
)
from registrar.enums import Tier
from registrar.guac import GuacdError, GuacdSocket, decode, encode
from registrar.models import Server
from registrar.service import fill_missing_ip, record_audit

tunnel_bp = Blueprint(
    "registrar_tunnel", __name__, template_folder="templates", static_folder="static",
)

# Guacamole status codes, as the browser client reads them.
_UPSTREAM_ERROR = 515
_UPSTREAM_NOT_FOUND = 519
_BAD_REQUEST = 768

# The browser sends its credentials as soon as the socket opens.
_OPENING_TIMEOUT = 15
_OPENING_MAX = 64 * 1024

# Seconds for which a running session relies on the last answer about its access: while it waits, for the
# picture, and for the messages below. Whatever drives the box is asked about each time (INV-AUTHN-02).
_ACCESS_INTERVAL = 2.0

# What the browser sends by itself to keep the connection going. Everything else drives the box.
_PASSIVE = frozenset({"sync", "nop"})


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


def _audit_connect(db, *, server_id, protocol: str, result: str) -> None:
    record_audit(
        db, verb="connect", provider="guacd", tier=Tier.direct,
        actor=current_actor_username(), result=result,
        args={"server_id": str(server_id), "protocol": protocol},
        host_audit=host_audit(),
    )


def _operable_server(db, server_id: uuid.UUID) -> Server:
    """The server, if the principal may open a session on it. Otherwise AccessDenied.

    Seeing a server is not enough: a session types into the box, so a read-only member of the engagement
    is refused. The user is checked here as well as in the host's session gate: the scope check trusts the
    host's visible set, and a ``None`` set means "see everything".
    """
    if not current_actor_is_authenticated():
        raise AccessDenied("the host names no user")
    server = resolve_server(
        db, server_id, visible_engagement_ids=host_visible_engagement_ids(),
        is_admin=current_actor_is_admin(),
    )
    if not may_open_session(server, can_operate_on=host_can_operate_on):
        raise AccessDenied("the server is destroyed, or the principal operates on none of its engagements")
    return server


@tunnel_bp.get("/server/<uuid:server_id>/<any(ssh, rdp, vnc):protocol>")
def session_page(server_id: uuid.UUID, protocol: str):
    """The embedded session canvas for one server. Pop Out is the same page with ``?popout=1``."""
    cfg = get_config()
    with cfg.session_factory() as db:
        try:
            server = _operable_server(db, server_id)
        except AccessDenied:
            abort(404)
        fill_missing_ip(db, server, secrets=provider_secrets())
        name = server.name
        ip = server.ip or ""
    return render_template(
        "registrar/session.html", server_id=str(server_id), server_name=name, server_ip=ip,
        protocol=protocol, protocols=list(PORTS), port=PORTS[protocol],
        popout=request.args.get("popout") == "1",
        username=provision_defaults()["username"],
        linux_password_file=LINUX_PASSWORD_FILE, windows_password_file=WINDOWS_PASSWORD_FILE,
        ws_path=f"{cfg.url_prefix.rstrip('/')}/ws/{protocol}/{server_id}",
    )


def _same_origin() -> bool:
    """Whether the upgrade comes from this site's own page.

    A WebSocket upgrade is a plain GET that carries the session cookie from any site, and no CSRF token.
    A browser always names its origin, so a missing one is refused too.
    """
    origin, own = urlsplit(request.headers.get("Origin") or ""), urlsplit(request.host_url)
    return (origin.scheme, origin.netloc.lower()) == (own.scheme, own.netloc.lower())


def _pixels(value, *, low: int, high: int, default: int) -> int:
    try:
        return max(low, min(high, int(value)))
    except (TypeError, ValueError, OverflowError):
        return default


def _read_opening(ws) -> dict | None:
    """The browser's first message: credentials and window size. None when it is not one.

    Credentials come this way and never in the URL, which access logs, proxy logs and the Referer header
    all keep.
    """
    raw = ws.receive(timeout=_OPENING_TIMEOUT)
    if not isinstance(raw, str) or len(raw) > _OPENING_MAX:
        return None
    try:
        opening = json.loads(raw)
    except ValueError:
        return None
    return opening if isinstance(opening, dict) else None


class _WholeSends:
    """The WebSocket's TCP socket, with every send complete and alone.

    simple-websocket calls ``send`` once and ignores how much went out, and it answers pings from a thread
    of its own. Under gevent a full buffer makes ``send`` stop half way, which would break the stream in
    the middle of a picture.
    """

    def __init__(self, sock):
        self._sock = sock
        self._lock = threading.Lock()

    def send(self, data) -> int:
        with self._lock:
            self._sock.sendall(data)
        return len(data)

    def __getattr__(self, name):
        return getattr(self._sock, name)


class _LiveAccess:
    """Whether the principal may go on with a session, asked again for each input and every few seconds.

    The host resolves the principal once per request, and a session is one long request. So the upgrade
    request passes the host's own gates once more, in a context of its own, and then the same check that
    opened the session. Anything but a clear yes is a no, and a no is final.
    """

    def __init__(self, server_id: uuid.UUID):
        self._app = current_app._get_current_object()  # type: ignore[attr-defined]
        self._environ = dict(request.environ)
        self._server_id = server_id
        self._lock = threading.Lock()
        self._allowed = True
        self._asked: float | None = None

    def holds(self, *, now: bool = False) -> bool:
        """The last answer while it is recent enough, else a new one. ``now`` always asks."""
        with self._lock:  # both directions ask; while one waits for the answer, neither copies
            due = now or self._asked is None or time.monotonic() - self._asked >= _ACCESS_INTERVAL
            if self._allowed and due:
                # A copy, so that what the gates set and clear stays out of the session's own context.
                self._allowed = contextvars.copy_context().run(self._ask)
                self._asked = time.monotonic()
            return self._allowed

    def _ask(self) -> bool:
        try:
            # The application context comes first: without one of its own the request would share ``g``.
            with self._app.app_context(), self._app.request_context(dict(self._environ)):
                if self._app.preprocess_request() is not None:
                    return False
                with get_config().session_factory() as db:
                    _operable_server(db, self._server_id)
            return True
        except AccessDenied:
            return False
        except Exception as e:  # noqa: BLE001 - a check that fails is no permission
            logging.getLogger("registrar").warning("session access check failed: %s", type(e).__name__)
            return False


def _drives(message: str) -> bool:
    """Whether a browser message does anything on the box.

    Each message has to be whole instructions, as the page sends them. Otherwise a key could be left open
    and completed by a message that looks passive.
    """
    instructions, rest = decode(message)
    if rest:
        raise GuacdError("incomplete instruction")
    return any(opcode not in _PASSIVE for opcode, *_ in instructions)


def _bridge(ws, link: GuacdSocket, access: _LiveAccess) -> None:
    """Copy both ways until either side closes or the access ends."""
    from simple_websocket import ConnectionClosed

    def from_guacd() -> None:
        try:
            while (text := link.recv()) and access.holds():
                ws.send(text)
        except (OSError, ConnectionClosed):
            pass
        try:
            ws.close()
        except (OSError, ConnectionClosed):
            pass

    reader = threading.Thread(target=from_guacd, daemon=True)
    reader.start()
    try:
        while True:
            # The timeout lets the loop notice that the other thread closed the socket, or the access ended.
            incoming = ws.receive(timeout=1)
            text = incoming if isinstance(incoming, str) else ""
            if not access.holds(now=_drives(text)):
                break
            if text:
                link.send(text)
    except (OSError, ConnectionClosed):
        pass
    except GuacdError as e:
        logging.getLogger("registrar").warning("session ended, the browser sent a broken message: %s", e)
    finally:
        link.close()
        reader.join(timeout=5)


def _serve(ws, protocol: str, server_id: uuid.UUID) -> None:
    cfg = get_config()
    if not _same_origin():
        ws.close()
        return
    with cfg.session_factory() as db:
        try:
            hostname = _operable_server(db, server_id).ip
        except AccessDenied:
            ws.close()
            return

    def refuse(message: str, code: int) -> None:
        ws.send(encode("error", message, str(code)))
        ws.close()

    if not hostname:
        refuse("the server has no address yet", _UPSTREAM_NOT_FOUND)
        return
    opening = _read_opening(ws)
    if opening is None:
        refuse("the first message must carry the credentials", _BAD_REQUEST)
        return
    access = _LiveAccess(server_id)
    if not access.holds():  # the browser may have taken its time over the credentials
        ws.close()
        return
    params = connect_params(
        protocol, hostname=hostname,
        **{key: str(opening.get(key) or "") for key in ("username", "password", "private_key")},
    )
    with cfg.session_factory() as db:
        _audit_connect(db, server_id=server_id, protocol=protocol, result="open")
        db.commit()
    link = None
    try:
        link = GuacdSocket(*_guacd_endpoint())
        link.open(
            protocol, params,
            width=_pixels(opening.get("width"), low=200, high=8192, default=1280),
            height=_pixels(opening.get("height"), low=200, high=8192, default=800),
            dpi=_pixels(opening.get("dpi"), low=48, high=480, default=96),
        )
        ws.sock = _WholeSends(ws.sock)
        _bridge(ws, link, access)
    except (OSError, GuacdError) as e:
        # Neither carries a credential: an OSError names the endpoint, a GuacdError the opcode.
        logging.getLogger("registrar").warning("guacd connection failed: %s", e)
        refuse("guacd is not reachable", _UPSTREAM_ERROR)
    finally:
        if link is not None:
            link.close()
        with cfg.session_factory() as db:
            _audit_connect(db, server_id=server_id, protocol=protocol, result="close")
            db.commit()


def register_ws(app, url_prefix: str) -> None:
    """Bind one WebSocket route per protocol. No-op when flask-sock is not installed."""
    try:
        from flask_sock import Sock
    except ImportError:  # pragma: no cover - the dependency is declared; tests may omit it
        return
    sock = getattr(app, "registrar_sock", None)
    if sock is None:
        sock = Sock()
        sock.init_app(app)
        app.registrar_sock = sock

    def bind(protocol: str) -> None:
        @sock.route(f"{url_prefix.rstrip('/')}/ws/{protocol}/<uuid:server_id>",
                    endpoint=f"registrar_{protocol}_ws")
        def session_ws(ws, server_id: uuid.UUID):
            _serve(ws, protocol, server_id)

    for protocol in PORTS:
        bind(protocol)
