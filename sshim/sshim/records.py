"""Saved builder commands: store, find, edit with history, delete. Flask-free, like ``sshim.service``.

A record is a note about something the operator does elsewhere. Nothing here may reach a container, a
session or the target. Visibility is ``service``'s owner-or-admin rule, not a second copy of it.
"""

from __future__ import annotations

import logging
import re
import uuid

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from sshim import models, plan
from sshim.service import LIST_LIMIT, Denied, Invalid, _can_see, _owner_clause, profile_to_dataclass

_log = logging.getLogger(__name__)

TRANSPORTS = ("reverse", "direct")

# Ceilings on a posted record. The builder emits at most 4 commands from 13 inputs.
MAX_COMMANDS = 10
MAX_COMMAND_TEXT = 4000
MAX_INPUTS = 30
MAX_INPUT_TEXT = 1000
_INPUT_NAME_RE = re.compile(r"^[a-z_]{1,40}$")


# ── validation ────────────────────────────────────────────────────────────────

def _text(value, *, field: str, limit: int, multiline: bool = False) -> str:
    if not isinstance(value, str):
        raise Invalid(f"{field} must be text")
    if len(value) > limit:
        raise Invalid(f"{field} is too long (max {limit})")
    # A newline inside a stored command would run a second command on paste, and a control or bidi
    # character would hide one from the reader.
    if not (re.sub(r"[\r\n\t]", "", value) if multiline else value).isprintable():
        raise Invalid(f"{field} contains a line break or a control character")
    return value


def _clean_commands(value) -> list[dict]:
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_COMMANDS:
        raise Invalid(f"commands must be a list of 1..{MAX_COMMANDS}")
    out = []
    for item in value:
        if not isinstance(item, dict) or not item.get("text"):
            raise Invalid("each command needs a label and a text")
        out.append({
            "label": _text(item.get("label"), field="label", limit=models.MAX_NAME),
            "text": _text(item["text"], field="command", limit=MAX_COMMAND_TEXT),
        })
    return out


def _clean_inputs(value) -> dict:
    if not isinstance(value, dict) or len(value) > MAX_INPUTS:
        raise Invalid(f"inputs must be an object of at most {MAX_INPUTS} fields")
    for name, item in value.items():
        if not _INPUT_NAME_RE.match(name):
            raise Invalid("an input has an invalid name")
        if not isinstance(item, (bool, int)):
            _text(item, field=name, limit=MAX_INPUT_TEXT)
    return dict(value)


def _clean(payload) -> dict:
    """The fields a save and an edit share, as column values."""
    if not isinstance(payload, dict):
        raise Invalid("expected a JSON object")
    inputs = _clean_inputs(payload.get("inputs"))
    return {
        "client": _text(payload.get("client") or "", field="client", limit=models.MAX_NAME).strip(),
        "engagement": _text(
            payload.get("engagement") or "", field="engagement", limit=models.MAX_NAME
        ).strip(),
        "note": _text(
            payload.get("note") or "", field="note", limit=models.MAX_NOTE, multiline=True
        ).strip(),
        "commands": _clean_commands(payload.get("commands")),
        "inputs": inputs,
        "target_host": _text(
            inputs.get("anchor_host") or "", field="anchor_host", limit=models.MAX_HOST
        ),
    }


# ── the record ────────────────────────────────────────────────────────────────

def create(db, payload, *, owner_id: uuid.UUID | None, standalone: bool) -> models.SavedCommand:
    if not standalone and owner_id is None:
        raise Denied("no resolvable identity to own this record")
    fields = _clean(payload)
    if payload.get("transport") not in TRANSPORTS:
        raise Invalid(f"transport must be one of {', '.join(TRANSPORTS)}")
    row = models.SavedCommand(
        owner_id=owner_id, updated_by=owner_id, transport=payload["transport"], **fields
    )
    db.add(row)
    db.commit()
    return row


def update(db, row: models.SavedCommand, payload, *, actor_id: uuid.UUID | None) -> None:
    """Rewrite the record in place and keep what it said before as a revision.

    Load ``row`` with ``lock=True``, or two edits at once both save the same old version and the one in
    between is lost. A save that changes neither text, inputs nor note adds no revision."""
    fields = _clean(payload)
    if any(getattr(row, name) != fields[name] for name in ("commands", "inputs", "note")):
        row.revisions.insert(0, models.CommandRevision(
            commands=row.commands, inputs=row.inputs, note=row.note, replaced_by=actor_id,
        ))
    for name, value in fields.items():
        setattr(row, name, value)
    row.updated_by = actor_id
    db.commit()


def delete(db, row: models.SavedCommand) -> None:
    """Delete the record and its whole history. Nothing is kept."""
    db.delete(row)
    db.commit()


def load(db, command_id, *, owner_id, is_admin, lock: bool = False) -> models.SavedCommand | None:
    row = db.get(models.SavedCommand, command_id, with_for_update=lock or None)
    if row is None or not _can_see(row, owner_id=owner_id, is_admin=is_admin):
        return None
    return row


def visible(
    db, *, owner_id, is_admin, client: str = "", engagement: str = "", host: str = ""
) -> list[models.SavedCommand]:
    """The caller's records, newest edit first. Each filter is a case-insensitive part of the value."""
    cls = models.SavedCommand
    stmt = select(cls)
    clause = _owner_clause(cls, owner_id=owner_id, is_admin=is_admin)
    if clause is not None:
        stmt = stmt.where(clause)
    for column, wanted in ((cls.client, client), (cls.engagement, engagement), (cls.target_host, host)):
        if wanted:
            stmt = stmt.where(column.icontains(wanted, autoescape=True))
    return list(db.execute(stmt.order_by(cls.updated_at.desc()).limit(LIST_LIMIT)).scalars())


# ── rows from before Direct was a builder ─────────────────────────────────────

def _from_direct(row, params: dict, *, socks_port: int, ssh_user: str, note: str) -> models.SavedCommand:
    """The saved command for one stored ``direct_socks`` row. It keeps the row's id, so two processes
    that start together cannot both add it."""
    rendered = plan.render_plan(plan.rebuild_session(
        params, socks_port=socks_port, jump_port=0, ttl_minutes=0, ssh_user=ssh_user,
    ))
    inputs = {k: v for k, v in params.items() if v not in (None, "")}
    inputs |= {"socks_port": socks_port}
    if ssh_user:
        inputs.setdefault("anchor_user", ssh_user)
    return models.SavedCommand(
        id=row.id, owner_id=row.owner_id, updated_by=row.owner_id, transport="direct",
        target_host=params.get("anchor_host") or "", note=note,
        commands=[{"label": name, "text": text} for name, text in rendered.operator.items()],
        inputs=inputs, created_at=row.created_at, updated_at=row.updated_at,
    )


def reclassify_direct(session_factory) -> int:
    """Turn stored ``direct_socks`` rows into saved commands. Idempotent. Returns how many it added.

    A profile MOVES: all its fields are in the record's inputs. A session is COPIED and marked, because
    it still holds a sealed password and a lifetime its owner may be using. It ages off as before. The
    mark stops a record that the operator deleted from coming back on the next start."""
    try:
        with session_factory() as db:
            added = _reclassify(db)
            db.commit()
    except IntegrityError:
        return 0  # another process started at the same time and did it
    if added:
        _log.info("sshim: reclassified %d direct_socks rows as saved commands", added)
    return added


def _reclassify(db) -> int:
    added = 0
    for cls in (models.Profile, models.Session):
        for row in db.scalars(select(cls).where(cls.topology == plan.RETIRED_DIRECT)).all():
            try:
                if isinstance(row, models.Profile):
                    db.add(_from_direct(
                        row, plan.profile_params(profile_to_dataclass(row)),
                        socks_port=1080, ssh_user="", note=row.name,
                    ))
                    db.delete(row)
                elif "saved_command_id" not in (row.params or {}):
                    db.add(_from_direct(
                        row, row.params or {},
                        socks_port=row.socks_port, ssh_user=row.ssh_user or "", note=row.profile_name,
                    ))
                    row.params = {**(row.params or {}), "saved_command_id": str(row.id)}
                else:
                    continue
            except (TypeError, ValueError):
                # An unreadable row stays where it is. It must not stop sshim from mounting.
                _log.warning("sshim: could not reclassify direct_socks row %s", row.id, exc_info=True)
                continue
            added += 1
    return added
