"""SQLAlchemy base + session helpers.

Pastel owns its own declarative ``Base``. Mounted in a host (lotek), ``register()`` is handed the host
engine/session factory and creates Pastel's one table in the shared database; it is ``pastel_``-prefixed
so it never collides with a host table.

``create_all`` additionally runs a minimal, additive, idempotent migration (ADD COLUMN + CREATE INDEX IF
NOT EXISTS) so a model that gains a nullable/defaulted column keeps working on a database that already had
the table. No Alembic tree: one table whose first schema version IS its creation has nothing to migrate.
The day ``pastel_pastes`` needs a NON-ADDITIVE change (rename/drop/retype a column) it owes an Alembic
tree — copy scribble's setup then; do not extend this function to rewrite columns.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import DateTime, Uuid
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker


def utcnow() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    pass


class UuidPk:
    """v2 surrogate-PK convention: a UUIDv7, generated application-side (monotonic; ORDER BY id sorts by
    creation). ``uuid.uuid7`` is 3.14 stdlib; lotek v2 pins ``requires-python >= 3.14``."""

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid7)


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


def make_session_factory(engine) -> sessionmaker:
    return sessionmaker(bind=engine, expire_on_commit=False)


def create_all(engine) -> None:
    """Create Pastel's tables, then additively add any new columns (and their indexes) to a pre-existing
    table. Additive-only, never drops/renames, safe on every mount. Only NULLABLE/DEFAULTED columns are
    added (a NOT-NULL-no-default column can't be added to populated rows, so it's skipped)."""
    from sqlalchemy import inspect, text

    from pastel import models  # noqa: F401  (import for side effect: register the mapped tables)

    pre_existing = set(inspect(engine).get_table_names())
    Base.metadata.create_all(engine)

    insp = inspect(engine)
    with engine.begin() as conn:
        for table in Base.metadata.sorted_tables:
            if table.name not in pre_existing:
                continue
            have = {c["name"] for c in insp.get_columns(table.name)}
            added = False
            for col in table.columns:
                if col.name in have:
                    continue
                if not col.nullable and col.default is None and col.server_default is None:
                    continue
                coltype = col.type.compile(dialect=engine.dialect)
                # Include a DEFAULT clause so non-nullable columns can be added to populated tables.
                default_clause = ""
                not_null = " NOT NULL" if not col.nullable else ""
                if col.server_default is not None:
                    default_clause = f" DEFAULT {col.server_default.arg}"
                elif col.default is not None and hasattr(col.default, "arg"):
                    val = col.default.arg
                    if not callable(val):
                        if isinstance(val, bool):
                            # Postgres rejects DEFAULT 0/1 for BOOLEAN; use dialect literals.
                            default_clause = f" DEFAULT {'true' if val else 'false'}"
                        elif isinstance(val, (int, float)):
                            default_clause = f" DEFAULT {val}"
                        elif isinstance(val, str):
                            safe = val.replace("'", "''")
                            default_clause = f" DEFAULT '{safe}'"
                conn.execute(text(f'ALTER TABLE "{table.name}" ADD COLUMN "{col.name}" {coltype}{not_null}{default_clause}'))
                have.add(col.name)
                added = True
            if added:
                for index in table.indexes:
                    if all(c.name in have for c in index.columns):
                        index.create(bind=conn, checkfirst=True)
