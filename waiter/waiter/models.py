"""Waiter's two tables: a capture session, and each interaction it received.

Neither table carries an engagement id. INV-TENANCY-06 allows that only under a declared platform rule, and
this is the rule: **every operator may see and control every session, and nobody else may reach any of it.**
``waiter.blueprint.gate`` is the one place that enforces it.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from waiter.db import Base, UuidPk, utcnow

MAX_LABEL = 120

STARTING = "starting"  # waits for the collector, or for the server to accept the registration
COLLECTING = "collecting"
STOPPING = "stopping"  # an operator asked for a stop; the final drain runs
STOPPED = "stopped"
FAILED = "failed"  # never received an address
INTERRUPTED = "interrupted"  # had an address, and the capture ended without a stop
#: The one definition of a session that still captures, or may.
ACTIVE = (STARTING, COLLECTING, STOPPING)


class CaptureSession(Base, UuidPk):
    __tablename__ = "waiter_sessions"

    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    # Soft reference to a core user, for attribution only. The name outlives the account.
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    created_by_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    label: Mapped[str] = mapped_column(String(MAX_LABEL), default="")
    mode: Mapped[str] = mapped_column(String(16))
    # Pinned for the life of the session. An address on any other server is refused.
    server: Mapped[str] = mapped_column(String(253))
    address: Mapped[str | None] = mapped_column(String(300), nullable=True)
    state: Mapped[str] = mapped_column(String(16), default=STARTING, index=True)
    stop_requested_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    outcome: Mapped[str | None] = mapped_column(Text, nullable=True)  # how the capture ended
    error: Mapped[str | None] = mapped_column(Text, nullable=True)  # what is wrong NOW; cleared on recovery
    contact_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # Possible capture gaps. They stay on the session after recovery.
    gap_count: Mapped[int] = mapped_column(Integer, default=0)
    gap_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    gap_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    out_of_contact: Mapped[bool] = mapped_column(Boolean, default=False)  # inside a contact gap now
    # Counters of the collector that are already turned into gaps.
    client_errors: Mapped[int] = mapped_column(Integer, default=0)
    client_dropped: Mapped[int] = mapped_column(Integer, default=0)
    cursor: Mapped[int] = mapped_column(Integer, default=0)  # the last collector record handled
    stored_count: Mapped[int] = mapped_column(Integer, default=0)
    stored_bytes: Mapped[int] = mapped_column(Integer, default=0)
    rejected_count: Mapped[int] = mapped_column(Integer, default=0)
    rejected_reason: Mapped[str | None] = mapped_column(Text, nullable=True)


class Interaction(Base, UuidPk):
    """``raw`` is the evidence: the client's JSON line, unchanged. The other fields are copies for the
    table, bounded and made safe to store."""

    __tablename__ = "waiter_interactions"
    __table_args__ = (UniqueConstraint("session_id", "seq"),)

    session_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("waiter_sessions.id", ondelete="CASCADE"))
    seq: Mapped[int] = mapped_column(Integer)
    stored_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    occurred_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    protocol: Mapped[str] = mapped_column(String(32), default="")
    q_type: Mapped[str] = mapped_column(String(32), default="")
    remote_address: Mapped[str] = mapped_column(String(255), default="")
    full_id: Mapped[str] = mapped_column(String(500), default="")
    unique_id: Mapped[str] = mapped_column(String(255), default="")
    smtp_from: Mapped[str] = mapped_column(String(500), default="")
    size: Mapped[int] = mapped_column(Integer)
    truncated: Mapped[bool] = mapped_column(Boolean, default=False)
    raw: Mapped[str] = mapped_column(Text)
