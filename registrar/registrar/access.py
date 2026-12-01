"""SSH access resolution for the guac tunnel. Flask-free so the tenancy gate is unit-testable.

A connect is a read-path access action, not an outward mutation: it is tenancy-gated and audited,
never staged. Credentials are assembled in memory by the caller and never land in a row or an audit
detail.
"""

from __future__ import annotations

import uuid

from sqlalchemy.orm import Session

from registrar.models import Server
from registrar.service import _scope_included


class AccessDenied(PermissionError):
    """The principal may not open a session to this server."""


def resolve_server(db: Session, server_id: uuid.UUID, *, visible_engagement_ids,
                   is_admin: bool) -> Server:
    """Return the server iff the principal's read scope includes it. Otherwise raise AccessDenied.

    Uses the same scope rule as every registrar list (INV-TENANCY-06): transient servers are
    engagement-scoped, unbound/static rows are admin-only, standalone (visible is None) sees all.
    """
    server = db.get(Server, server_id)
    if server is None or not _scope_included(
        server.engagement_id, visible_engagement_ids=visible_engagement_ids, is_admin=is_admin,
    ):
        raise AccessDenied("server is not visible to this principal")
    return server


def ssh_connect_args(*, hostname: str, port: int, username: str,
                     private_key: str) -> dict[str, str]:
    """Ordered guacd SSH connection args. The private key stays in this dict, in memory only."""
    return {
        "hostname": hostname,
        "port": str(int(port)),
        "username": username,
        "private-key": private_key,
    }
