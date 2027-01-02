"""The declarative base, the UUIDv7 key, and the one clock."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import Uuid
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker


def utcnow() -> datetime:
    """Now, as naive UTC. Every stored time is naive UTC: a ``DateTime`` column on Postgres has no zone, and
    the driver would shift an aware value to the zone of the database session."""
    return datetime.now(UTC).replace(tzinfo=None)


class Base(DeclarativeBase):
    pass


class UuidPk:
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid7)


def make_session_factory(engine) -> sessionmaker:
    return sessionmaker(bind=engine, expire_on_commit=False)


def create_all(engine) -> None:
    from waiter import models  # noqa: F401  (the import registers the tables)

    Base.metadata.create_all(engine)
