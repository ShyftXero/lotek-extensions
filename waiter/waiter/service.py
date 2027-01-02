"""What an operator can do with a session, and what the browser may see of it. Flask-free."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta

from sqlalchemy import delete, func, select
from sqlalchemy.orm import defer

from waiter import deps
from waiter.config import WaiterConfig
from waiter.db import utcnow
from waiter.models import (
    ACTIVE,
    COLLECTING,
    MAX_LABEL,
    STARTING,
    STOPPING,
    CaptureSession,
    Interaction,
)

#: The public servers of ProjectDiscovery, as interactsh-client 1.4.1 lists them. A session names exactly
#: one. The client would pick one at random from a list, and the operator could not tell which.
PUBLIC_SERVERS = ("oast.me", "oast.pro", "oast.live", "oast.site", "oast.online", "oast.fun")


class Refused(Exception):
    """A request Waiter will not carry out. The message is Waiter's own text and safe to show."""


def start_session(db, cfg: WaiterConfig, *, actor, mode: str, server: str, label: str) -> CaptureSession:
    if mode == "private":
        raise Refused(deps.private_mode_block_reason())  # never a fallback to a public server
    if mode != "public":
        raise Refused("Choose a capture mode.")
    if server not in PUBLIC_SERVERS:
        raise Refused("Choose one of the listed interaction servers.")
    active = db.scalar(
        select(func.count()).select_from(CaptureSession).where(CaptureSession.state.in_(ACTIVE))
    )
    allowed = deps.limit(cfg, "max_active_sessions")
    if active >= allowed:
        raise Refused(f"{active} sessions are active and the limit is {allowed}. Stop one first.")
    row = CaptureSession(
        created_by=deps.actor_id(actor),
        created_by_name=(getattr(actor, "username", None) or "")[:120] or None,
        label=label.replace("\x00", "").strip()[:MAX_LABEL],
        mode=mode,
        server=server,
    )
    db.add(row)
    db.flush()
    _audit(db, cfg, "ext:waiter:start_session", row, after={"mode": mode, "server": server})
    db.commit()
    return row


def stop_session(db, cfg: WaiterConfig, session_id: uuid.UUID) -> bool:
    """Ask for a stop. The drainer runs the final drain and records how it ended. False: no such session."""
    row = db.get(CaptureSession, session_id, with_for_update=True)
    if row is None:
        return False
    if row.state in (STARTING, COLLECTING):
        before = {"state": row.state}
        row.state, row.stop_requested_at = STOPPING, utcnow()
        _audit(db, cfg, "ext:waiter:stop_session", row, before=before, after={"state": row.state})
    db.commit()
    return True


def delete_session(db, cfg: WaiterConfig, session_id: uuid.UUID) -> bool:
    """Delete a session and its evidence. This is the ONLY code that removes evidence."""
    row = db.get(CaptureSession, session_id, with_for_update=True)
    if row is None:
        return False
    if row.state in ACTIVE:
        raise Refused("Stop this session before you delete it.")
    _audit(
        db, cfg, "ext:waiter:delete_session", row,
        before={"server": row.server, "state": row.state, "interactions": row.stored_count},
    )
    db.execute(delete(Interaction).where(Interaction.session_id == row.id))
    db.delete(row)
    db.commit()
    return True


def _audit(db, cfg: WaiterConfig, action: str, row: CaptureSession, *, before=None, after=None) -> None:
    """Record the action in the SAME transaction. An audit failure aborts the action (INV-AUDIT-03)."""
    hook = cfg.extras.get("audit")
    if hook is not None:
        hook(db, action, subject_type="waiter_session", subject_id=row.id, before=before, after=after)


def all_sessions(db) -> list[CaptureSession]:
    return list(db.scalars(select(CaptureSession).order_by(CaptureSession.id.desc())))


def interactions_after(
    db, session_id: uuid.UUID, cursor: int, count: int, *, with_raw: bool
) -> list[Interaction]:
    """``with_raw=False`` leaves the record in the database: each may hold 4 MiB, and a list shows none."""
    return list(db.scalars(
        select(Interaction)
        .options(*([] if with_raw else [defer(Interaction.raw, raiseload=True)]))
        .where(Interaction.session_id == session_id, Interaction.seq > cursor)
        .order_by(Interaction.seq)
        .limit(count)
    ))


def parse_raw(raw: str) -> dict | None:
    """The interaction as an object, or ``None`` when the stored line is not one (a truncated record)."""
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def clean(value: object, length: int | None = None) -> str:
    """Captured text made safe to store and to send. Postgres refuses NUL, and UTF-8 refuses a lone
    surrogate, and JSON can carry both. ``raw`` keeps the original escapes."""
    text = value if isinstance(value, str) else ""
    return text.replace("\x00", "\ufffd").encode("utf-8", "replace").decode("utf-8")[:length]


def _iso(moment: datetime | None) -> str | None:
    return moment.isoformat(timespec="seconds") + "Z" if moment is not None else None


def session_json(row: CaptureSession) -> dict:
    return {
        "id": str(row.id),
        "label": row.label,
        "mode": row.mode,
        "server": row.server,
        "address": row.address,
        "state": row.state,
        "active": row.state in ACTIVE,
        "created_at": _iso(row.created_at),
        "created_by": row.created_by_name,
        "ended_at": _iso(row.ended_at),
        "outcome": row.outcome,
        "error": row.error,
        "contact_at": _iso(row.contact_at),
        "gap_count": row.gap_count,
        "gap_at": _iso(row.gap_at),
        "gap_reason": row.gap_reason,
        "stored_count": row.stored_count,
        "stored_bytes": row.stored_bytes,
        "rejected_count": row.rejected_count,
        "rejected_reason": row.rejected_reason,
    }


def interaction_json(row: Interaction) -> dict:
    return {
        "id": str(row.id),
        "seq": row.seq,
        "occurred_at": _iso(row.occurred_at),
        "stored_at": _iso(row.stored_at),
        "protocol": row.protocol,
        "q_type": row.q_type,
        "remote_address": row.remote_address,
        "full_id": row.full_id,
        "unique_id": row.unique_id,
        "smtp_from": row.smtp_from,
        "size": row.size,
        "truncated": row.truncated,
    }


def export_line(row: Interaction) -> str:
    """One JSONL line. A truncated record is not JSON, so it goes out as text and the file stays valid."""
    parsed = parse_raw(row.raw)
    body = {"interaction": parsed} if parsed is not None else {"raw": row.raw}
    head = {"seq": row.seq, "stored_at": _iso(row.stored_at), "truncated": row.truncated}
    return json.dumps(head | body) + "\n"


def elapsed(since: datetime | None, period: timedelta) -> bool:
    return since is not None and utcnow() - since > period
