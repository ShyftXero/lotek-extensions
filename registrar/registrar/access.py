"""Who may open a session to which server, and what guacd is told. Flask-free, so it is unit-testable.

A connect is a read-path access action, not an outward mutation: it is tenancy-gated and audited,
never staged. Credentials are assembled in memory by the caller and never land in a row or an audit
detail.
"""

from __future__ import annotations

import uuid

from sqlalchemy.orm import Session

from registrar.cloudinit import RDP_PORT, RELAY_SSH_PORT, VNC_PORT
from registrar.enums import ServerState
from registrar.models import Server
from registrar.service import infra_visible


class AccessDenied(PermissionError):
    """The principal may not open a session to this server."""


def resolve_server(db: Session, server_id: uuid.UUID, *, visible_engagement_ids,
                   is_admin: bool) -> Server:
    """Return the server iff the principal's read scope includes it. Otherwise raise AccessDenied.

    Uses the same scope rule as every registrar list (INV-TENANCY-06), see ``infra_visible``.
    """
    server = db.get(Server, server_id)
    if server is None or not infra_visible(
        server, visible_engagement_ids=visible_engagement_ids, is_admin=is_admin,
    ):
        raise AccessDenied("server is not visible to this principal")
    return server


def may_open_session(server: Server, *, can_operate_on) -> bool:
    """Whether a principal who sees ``server`` may also open a session on it.

    An operator on ANY of its engagements may use a shared server. One without an engagement is admin-only
    to see already. A destroyed server's address may be somebody else's by now.
    """
    if server.state is ServerState.destroyed:
        return False
    return not server.engagement_ids or any(can_operate_on(eid) for eid in server.engagement_ids)


# The port each protocol answers on, on a box Registrar provisioned.
PORTS: dict[str, int] = {"ssh": RELAY_SSH_PORT, "rdp": RDP_PORT, "vnc": VNC_PORT}


def connect_params(protocol: str, *, hostname: str, username: str, password: str,
                   private_key: str) -> dict[str, str]:
    """guacd's parameters for one session, by guacd's names. In memory only, credentials included.

    The caller's input fills the credentials and nothing else. guacd also has parameters that run a
    command, write a recording or mount a drive, so none is ever taken from the browser by name.
    """
    params = {"hostname": hostname, "port": str(PORTS[protocol]), "username": username}
    if protocol == "ssh":
        # One secret field: with a key it is the key's passphrase, without one it is the password.
        params["passphrase" if private_key else "password"] = password
        params["private-key"] = private_key
        params["color-scheme"] = "foreground: rgb:df/e9/f0; background: rgb:0a/0f/14"
        return params
    params["password"] = password
    if protocol == "rdp":
        params["security"] = "any"
        # A fresh box has a certificate it signed itself, which nothing here could check.
        params["ignore-cert"] = "true"
        params["resize-method"] = "display-update"
    return params
