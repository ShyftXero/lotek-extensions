"""Shared remote sessions: who may open, watch or drive one, who is in it, and its recordings.

Flask-free, like ``service.py``, so every rule here is unit-testable. The rules:

- **Open** needs write access and the operator capability on an engagement of the server. A session is a
  shell. It belongs to that one engagement: a shared server does not show it to the others.
- **Join** needs the read scope of the server and of the session's engagement AND the opener's consent
  (``share``), because a participant acts with the OPENER's login. To drive, it needs the operator
  capability on that engagement as well. Sharing starts off.
- Only the opener changes ``share``.
- A recording holds the screen only and is readable in the scope of the engagement it was made in.
"""

from __future__ import annotations

import logging
import os
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from registrar.access import AccessDenied
from registrar.enums import ServerState
from registrar.guac import Instruction, encode
from registrar.models import RemoteSession, Server, SessionConnection
from registrar.service import _scope_included, operable_links

SHARE_MODES = ("off", "view", "control")
# A bridge reports in every few seconds. One that has not for this long died without saying goodbye.
_LIVE_WINDOW = timedelta(seconds=45)
# One recording may not fill the disk. At the limit the connection ends: it never goes on unrecorded.
MAX_RECORDING_BYTES = 1 << 30

_log = logging.getLogger("registrar")


def utcnow_naive() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)  # what the DateTime columns hold


def may_operate(server: Server, session: RemoteSession | None = None, *, can_write: bool, can_operate_on,
                is_admin: bool) -> bool:
    """Operator capability on the server through any of its engagements, or in ``session`` through the one
    it belongs to. Admin for org-level infrastructure. Nobody has it on a destroyed server: its address may
    be somebody else's by now."""
    if not can_write or server.state is ServerState.destroyed:
        return False
    if session is not None and session.engagement_id is not None:
        return bool(can_operate_on(session.engagement_id))
    return bool(operable_links(server, can_operate_on)) if server.engagement_ids else is_admin


def session_visible(session: RemoteSession, *, visible_engagement_ids, is_admin: bool) -> bool:
    """Whether the caller may know of a session on a server they can see. Its engagement must be in their
    read scope, and still be one of the server's: the server may have been unlinked from it, or the row may
    stand for a new node now."""
    return session.engagement_id in (session.server.engagement_ids or [None]) and _scope_included(
        session.engagement_id, visible_engagement_ids=visible_engagement_ids, is_admin=is_admin)


def is_opener(session: RemoteSession, *, actor_id, username: str | None) -> bool:
    return session.opened_by_id == actor_id and session.opened_by == username


def authorize_join(session: RemoteSession, *, mode: str, opener: bool, operator: bool) -> None:
    """Raise AccessDenied unless this principal may be in ``session`` in ``mode``. The caller has already
    resolved the server and the session in the principal's read scope."""
    if mode not in ("view", "control"):
        raise AccessDenied("unknown mode")
    if mode == "control" and not operator:
        raise AccessDenied("driving a session needs the operator capability")
    if not opener and SHARE_MODES.index(session.share) < SHARE_MODES.index(mode):
        raise AccessDenied("the opener does not share this session that way")


def open_session(db: Session, server: Server, *, guacd_ref: str, protocol: str, actor_id,
                 username: str | None, can_operate_on) -> RemoteSession:
    """The caller has already checked ``may_operate``. Of several engagements the opener operates on, the
    session belongs to the one that was linked first."""
    row = RemoteSession(server_id=server.id, server_name=server.name,
                        engagement_id=next(iter(operable_links(server, can_operate_on)), None),
                        protocol=protocol, guacd_ref=guacd_ref, share="off", opened_by_id=actor_id,
                        opened_by=username, opened_at=utcnow_naive())
    db.add(row)
    db.flush()
    return row


def add_connection(db: Session, session: RemoteSession, *, connection_id: uuid.UUID,
                   username: str | None, mode: str, recorded: bool) -> SessionConnection:
    now = utcnow_naive()
    row = SessionConnection(id=connection_id, session_id=session.id, username=username, mode=mode,
                            joined_at=now, last_seen_at=now, recording="disk" if recorded else None)
    db.add(row)
    return row


def is_live(connection: SessionConnection) -> bool:
    return connection.left_at is None and connection.last_seen_at > utcnow_naive() - _LIVE_WINDOW


def participants(session: RemoteSession) -> list[SessionConnection]:
    return [c for c in session.connections if is_live(c)]


def live_sessions(db: Session, server_ids, *, visible_engagement_ids, is_admin: bool) -> list[RemoteSession]:
    """Sessions on these servers that still have somebody in them, newest first. Only those the caller may
    know of, by :func:`session_visible`."""
    return [s for s in db.scalars(
        select(RemoteSession).where(
            RemoteSession.server_id.in_(server_ids),
            RemoteSession.connections.any(
                SessionConnection.left_at.is_(None)
                & (SessionConnection.last_seen_at > utcnow_naive() - _LIVE_WINDOW)),
        ).order_by(RemoteSession.id.desc())
    ).all() if session_visible(s, visible_engagement_ids=visible_engagement_ids, is_admin=is_admin)]


def mark_gone(session: RemoteSession) -> None:
    """guacd no longer knows this session: nobody is in it, whatever the rows say."""
    for connection in session.connections:
        connection.left_at = connection.left_at or utcnow_naive()


# ── recordings ───────────────────────────────────────────────────────────────────────────────────────


class RecordingFull(Exception):
    """The recording reached its limit."""


class Recorder:
    """Writes one participant's screen as guacamole instructions: what guacamole-common-js replays."""

    def __init__(self, path: Path):
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Owner-only from the first byte, and never an existing file or a link somebody planted.
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        self._file = os.fdopen(fd, "wb")
        self.size = 0

    def write(self, instructions: list[Instruction]) -> None:
        self.size += self._file.write("".join(encode(*i) for i in instructions).encode("utf-8"))
        self._file.flush()  # a crash loses nothing that was on the screen
        if self.size > MAX_RECORDING_BYTES:
            raise RecordingFull("the recording reached its size limit")

    def close(self) -> None:
        self._file.close()


def recording_path(instance_path: Path, connection_id: uuid.UUID) -> Path:
    return instance_path / "registrar-recordings" / f"{connection_id}.guac"


def upload_recording(connection: SessionConnection, path: Path, blobs) -> bool:
    """Copy a finished recording to the host's object store. True when it is there. On any failure the
    file on disk stays the recording, so none is ever lost to a storage fault."""
    try:
        with path.open("rb") as stream:
            blobs.put(connection.id, stream, content_type="application/octet-stream")
    except Exception:  # noqa: BLE001 - too large, store down, no store (blobs is None)
        _log.exception("recording %s stays on disk: the object store did not take it", connection.id)
        return False
    return True


def visible_recordings(db: Session, *, visible_engagement_ids, is_admin: bool,
                       limit: int = 200) -> list[SessionConnection]:
    """Finished recordings in the principal's read scope, newest first."""
    rows = select(SessionConnection).join(SessionConnection.session).where(
        SessionConnection.recording.is_not(None))
    if visible_engagement_ids is not None:
        in_scope = RemoteSession.engagement_id.in_(visible_engagement_ids)
        rows = rows.where(in_scope | RemoteSession.engagement_id.is_(None) if is_admin else in_scope)
    return [c for c in db.scalars(rows.order_by(SessionConnection.id.desc()).limit(limit)).all()
            if not is_live(c)]


def resolve_recording(db: Session, connection_id: uuid.UUID, *, visible_engagement_ids,
                      is_admin: bool) -> SessionConnection:
    row = db.get(SessionConnection, connection_id)
    if row is None or row.recording is None or is_live(row) or not _scope_included(
        row.session.engagement_id, visible_engagement_ids=visible_engagement_ids, is_admin=is_admin,
    ):
        raise AccessDenied("recording is not visible to this principal")
    return row
