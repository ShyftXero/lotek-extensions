"""Flask WebSocket tunnel from the browser to guacd. Tenancy-gated, audited, credentials in memory.

The socket refuses a caller the host does not name. It then resolves the server for that principal,
refuses one they cannot see, and bridges bytes to guacd. A connect is not staged: it mutates nothing
on a provider. It is audited as a ``connect`` event with no credential in the detail.

``flask-sock`` is imported lazily so the rest of Registrar (and its tests) run without it. The
route is registered only when the package imports.
"""

from __future__ import annotations

import uuid

from flask import Blueprint, abort, render_template, request

from registrar.access import AccessDenied, resolve_server, ssh_connect_args
from registrar.deps import (
    current_actor_is_admin,
    current_actor_is_authenticated,
    current_actor_username,
    get_config,
    host_audit,
    host_setting,
    host_visible_engagement_ids,
)
from registrar.enums import Tier
from registrar.guac import GuacdSocket, handshake
from registrar.service import record_audit

tunnel_bp = Blueprint(
    "registrar_tunnel", __name__, template_folder="templates",
)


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


@tunnel_bp.get("/server/<uuid:server_id>/ssh")
def ssh_page(server_id: uuid.UUID):
    """The embedded SSH canvas for one server. Pop Out is the same page with ``?popout=1``."""
    cfg = get_config()
    with cfg.session_factory() as db:
        try:
            server = resolve_server(
                db, server_id, visible_engagement_ids=host_visible_engagement_ids(),
                is_admin=current_actor_is_admin(),
            )
        except AccessDenied:
            abort(404)
        name = server.name
        ip = server.ip or ""
    popout = request.args.get("popout") == "1"
    return render_template(
        "registrar/ssh.html", server_id=str(server_id), server_name=name, server_ip=ip,
        popout=popout, ws_path=f"{cfg.url_prefix.rstrip('/')}/ws/ssh/{server_id}",
    )


def register_ws(app, url_prefix: str) -> None:
    """Bind the SSH WebSocket route. No-op when flask-sock is not installed."""
    try:
        from flask_sock import Sock
    except ImportError:  # pragma: no cover - the dependency is declared; tests may omit it
        return
    sock = getattr(app, "registrar_sock", None)
    if sock is None:
        sock = Sock()
        sock.init_app(app)
        app.registrar_sock = sock

    @sock.route(f"{url_prefix.rstrip('/')}/ws/ssh/<uuid:server_id>")
    def ssh_ws(ws, server_id: uuid.UUID):
        # Authenticate here as well as in the host session gate. The scope check below trusts the host's
        # visible set, and a ``None`` set means "see everything". Without a user, never consult it.
        if not current_actor_is_authenticated():
            ws.close()
            return
        cfg = get_config()
        with cfg.session_factory() as db:
            try:
                server = resolve_server(
                    db, server_id, visible_engagement_ids=host_visible_engagement_ids(),
                    is_admin=current_actor_is_admin(),
                )
            except AccessDenied:
                ws.close()
                return
            if not server.ip:
                ws.close()
                return
            username = request.args.get("user") or "operator"
            # The private key is NEVER read from the query string: a secret there leaks to access and
            # proxy logs and the Referer header. The mounted host (ssh.html) passes credentials through
            # the first client frame, forwarded raw to guacd in the loop below. The handshake carries no
            # key, so the connect is secret-free on every path.
            args = ssh_connect_args(
                hostname=server.ip, port=22, username=username, private_key="",
            )
            _audit_connect(db, server_id=server_id, protocol="ssh", result="open")
            db.commit()
        host, port = _guacd_endpoint()
        try:
            link = GuacdSocket(host, port)
        except OSError:
            ws.send("guacd unreachable")
            ws.close()
            return
        try:
            width = int(request.args.get("w") or 1280)
            height = int(request.args.get("h") or 800)
        except ValueError:
            width, height = 1280, 800
        try:
            for frame in handshake(protocol="ssh", width=width, height=height, args=args):
                link.send_instruction(frame)
            # flask-sock is a blocking per-connection greenlet under gevent. Read one client frame,
            # forward it, then drain what guacd has ready. A closed socket ends the loop.
            while True:
                incoming = ws.receive(timeout=0.05)
                if incoming is not None:
                    link.send_raw(incoming.encode("utf-8") if isinstance(incoming, str) else incoming)
                try:
                    for chunk in link.iter_ready():
                        ws.send(chunk.decode("utf-8", "replace"))
                except OSError:
                    break
        finally:
            link.close()
            with cfg.session_factory() as db:
                _audit_connect(db, server_id=server_id, protocol="ssh", result="close")
                db.commit()
