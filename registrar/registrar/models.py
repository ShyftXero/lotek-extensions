"""Registrar data model — offensive infrastructure inventory, v2-native.

Every surrogate PK is a UUIDv7 (``UuidPk``). ``engagement_id`` is a **UUID soft reference** to a core
``Engagement`` (no cross-schema FK; Registrar may run standalone). No authorization data lives here:
tenancy is core's. A server or a domain belongs to any number of engagements, one link row for each
(``ServerEngagement`` / ``DomainEngagement``). No link means org-level inventory.

**Attribution is denormalised on purpose** (provider/ref/ip/timestamps live on the row) so a record
outlives the provider it came from — mirrors the object-store attribution rule.

Tables are ``registrar_``-prefixed.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import DateTime, Enum, ForeignKey, String, Text, UniqueConstraint, Uuid
from sqlalchemy.ext.associationproxy import AssociationProxy, association_proxy
from sqlalchemy.orm import Mapped, mapped_column, relationship

from registrar.db import Base, TimestampMixin, UuidPk, utcnow
from registrar.enums import ServerKind, ServerState


class Server(Base, UuidPk, TimestampMixin):
    """A tracked host — static (owned) or transient (ephemeral cloud). Provisioned/destroyed through a
    ComputeDriver; the row survives the provider (denormalised attribution)."""

    __tablename__ = "registrar_servers"

    kind: Mapped[ServerKind] = mapped_column(Enum(ServerKind), default=ServerKind.transient, index=True)
    state: Mapped[ServerState] = mapped_column(Enum(ServerState), default=ServerState.planned, index=True)
    name: Mapped[str] = mapped_column(String(255), index=True)
    provider: Mapped[str] = mapped_column(String(64), default="null")  # driver backend that owns it
    provider_ref: Mapped[str | None] = mapped_column(String(255), nullable=True)  # e.g. DO droplet id
    ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    role: Mapped[str | None] = mapped_column(String(120), nullable=True)  # e.g. "redirector", "c2"
    # The engagement tag (``eng-<id>``) the node was CREATED with. A provider firewall attaches by tag, so
    # a node without one is never covered, whatever its engagement_id says.
    firewall_tag: Mapped[str | None] = mapped_column(String(255), nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    destroyed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    # Oldest link first. Transient servers are engagement-bound; static ones have no link.
    engagement_links: Mapped[list[ServerEngagement]] = relationship(
        cascade="all, delete-orphan", lazy="selectin", order_by="ServerEngagement.id"
    )
    engagement_ids: AssociationProxy[list[uuid.UUID]] = association_proxy(
        "engagement_links", "engagement_id", creator=lambda eid: ServerEngagement(engagement_id=eid)
    )

    def _bind_to(self, engagement_id: uuid.UUID | None) -> None:
        self.engagement_ids = [] if engagement_id is None else [engagement_id]

    # Write-only: a host may still construct ``Server(engagement_id=...)``. There is no getter on
    # purpose, because one id cannot answer "who uses this server". Read ``engagement_ids``.
    engagement_id = property(fset=_bind_to)


class ServerEngagement(Base, UuidPk):
    """One engagement a server is used for. ``engagement_id`` is a soft ref to core (no FK)."""

    __tablename__ = "registrar_server_engagements"
    __table_args__ = (
        UniqueConstraint("server_id", "engagement_id", name="uq_registrar_server_engagement"),
    )

    server_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("registrar_servers.id", ondelete="CASCADE"))
    engagement_id: Mapped[uuid.UUID] = mapped_column(Uuid, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Domain(Base, UuidPk, TimestampMixin):
    """A domain in inventory, checked out to any number of engagements (none = available)."""

    __tablename__ = "registrar_domains"

    name: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    provider: Mapped[str] = mapped_column(String(64), default="null")  # registrar backend
    registered: Mapped[bool] = mapped_column(default=False)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)

    records: Mapped[list[DnsRecord]] = relationship(
        back_populates="domain", cascade="all, delete-orphan"
    )
    engagement_links: Mapped[list[DomainEngagement]] = relationship(
        cascade="all, delete-orphan", lazy="selectin", order_by="DomainEngagement.id"
    )
    engagement_ids: AssociationProxy[list[uuid.UUID]] = association_proxy(
        "engagement_links", "engagement_id", creator=lambda eid: DomainEngagement(engagement_id=eid)
    )

    def _check_out_to(self, engagement_id: uuid.UUID | None) -> None:
        self.engagement_ids = [] if engagement_id is None else [engagement_id]

    # Write-only: a host may still construct ``Domain(checked_out_to=...)``. There is no getter on
    # purpose, because one id cannot answer "who holds this domain". Read ``engagement_ids``.
    checked_out_to = property(fset=_check_out_to)


class DomainEngagement(Base, UuidPk):
    """One engagement a domain is checked out to. ``engagement_id`` is a soft ref to core (no FK)."""

    __tablename__ = "registrar_domain_engagements"
    __table_args__ = (
        UniqueConstraint("domain_id", "engagement_id", name="uq_registrar_domain_engagement"),
    )

    domain_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("registrar_domains.id", ondelete="CASCADE"))
    engagement_id: Mapped[uuid.UUID] = mapped_column(Uuid, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class DnsRecord(Base, UuidPk, TimestampMixin):
    """A DNS record under a domain. Upserted through a DnsDriver (direct-tier)."""

    __tablename__ = "registrar_dns_records"

    domain_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("registrar_domains.id", ondelete="CASCADE"), index=True
    )
    rtype: Mapped[str] = mapped_column(String(16))  # A, AAAA, CNAME, TXT, ...
    name: Mapped[str] = mapped_column(String(255))   # subdomain / @
    value: Mapped[str] = mapped_column(String(512))
    ttl: Mapped[int] = mapped_column(default=300)

    domain: Mapped[Domain] = relationship(back_populates="records")


class StagedAction(Base, UuidPk):
    """A confirm-tier action awaiting a human approval (INV-EXT-02). Created by the API; it can ONLY be
    executed from the approve endpoint, by a DIFFERENT interactive user. ``args_json`` holds the real
    args (needed to execute) — it is this table's, never the audit's (the audit projection is redacted)."""

    __tablename__ = "registrar_staged_actions"

    verb: Mapped[str] = mapped_column(String(64), index=True)
    provider: Mapped[str] = mapped_column(String(64), default="null")
    args_json: Mapped[str] = mapped_column(Text, default="{}")
    engagement_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True, index=True)
    initiator_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True, index=True)
    # pending | executed | rejected
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(UTC))
    confirmed_by: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class AuditRecord(Base, UuidPk):
    """Append-only local audit of every privileged action (who, verb, provider, args, result).

    This is the LOCAL (UI) trail. It is NOT the only one: when mounted, ``service.record_audit`` also
    appends to core's ``audit_events`` through the host ``audit`` seam, in the SAME transaction as this
    row and the change (INV-AUDIT-03) — so there is one defensible core trail plus this human-facing local
    view. No UPDATE, no DELETE — rows are only ever inserted."""

    __tablename__ = "registrar_audit"

    at: Mapped[datetime] = mapped_column(DateTime, index=True)
    actor: Mapped[str | None] = mapped_column(String(120), nullable=True)
    verb: Mapped[str] = mapped_column(String(64), index=True)
    provider: Mapped[str | None] = mapped_column(String(64), nullable=True)
    tier: Mapped[str] = mapped_column(String(16))
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)  # args + result summary (no secrets)
    result: Mapped[str] = mapped_column(String(32))  # executed | staged | error


class RemoteSession(Base, UuidPk):
    """One live (or past) Guacamole session to a server. guacd holds the session itself; this row holds
    what guacd does not know: which engagement it belongs to, who opened it, and whom they let in."""

    __tablename__ = "registrar_sessions"

    server_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("registrar_servers.id", ondelete="CASCADE"), index=True
    )
    # Copied when the session opens: the server row may later stand for a new node of another engagement.
    server_name: Mapped[str] = mapped_column(String(255))
    # The ONE engagement the opener worked for, also on a shared server: a recording stays with it.
    engagement_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True, index=True)
    protocol: Mapped[str] = mapped_column(String(8))
    guacd_ref: Mapped[str] = mapped_column(String(64))  # the id a second participant joins by
    share: Mapped[str] = mapped_column(String(8), default="off")  # off | view | control
    opened_by_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    opened_by: Mapped[str | None] = mapped_column(String(120), nullable=True)
    opened_at: Mapped[datetime] = mapped_column(DateTime)

    server: Mapped[Server] = relationship()
    connections: Mapped[list[SessionConnection]] = relationship(
        back_populates="session", cascade="all, delete-orphan", order_by="SessionConnection.id"
    )


class SessionConnection(Base, UuidPk):
    """One participant's connection to a session, and the screen recording of it if there is one."""

    __tablename__ = "registrar_session_connections"

    session_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("registrar_sessions.id", ondelete="CASCADE"), index=True
    )
    username: Mapped[str | None] = mapped_column(String(120), nullable=True)
    mode: Mapped[str] = mapped_column(String(8))  # view | control
    joined_at: Mapped[datetime] = mapped_column(DateTime)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime)  # a crashed worker never sets left_at
    left_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    recording: Mapped[str | None] = mapped_column(String(8), nullable=True)  # where: disk | s3
    recording_bytes: Mapped[int | None] = mapped_column(nullable=True)

    session: Mapped[RemoteSession] = relationship(back_populates="connections")
