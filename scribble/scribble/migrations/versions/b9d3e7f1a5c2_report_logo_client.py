"""ext#462: ``scribble_report_logos.client_id``: a cover logo belongs to a client

Only people who may see a logo's client may see the logo, so each logo has to name one. A new upload takes
it from the report it is uploaded for. An existing logo takes the client of the reports that use it, when
that is exactly ONE client. Otherwise (no report uses it, or reports of several clients do) it stays NULL:
nothing says whose it is, and a guess could show one client's logo to another's people. A NULL logo is
hidden from the picker, never deleted, and the reports that use it still render it.

Continues the SINGLE head. The backfill does not hang on adding the column: on the adoption path
(``db._additive_column_sync``) the column is there already, with every row NULL. It touches NULL rows only,
so it may run again.

Revision ID: b9d3e7f1a5c2
Revises: a3f1c9d4e072
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b9d3e7f1a5c2"
down_revision: str | tuple[str, ...] | None = "a3f1c9d4e072"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_LOGOS = "scribble_report_logos"
_COLUMN = "client_id"


def _columns() -> set[str]:
    insp = sa.inspect(op.get_bind())
    return {c["name"] for c in insp.get_columns(_LOGOS)} if insp.has_table(_LOGOS) else set()


def upgrade() -> None:
    columns = _columns()
    if not columns:
        return  # no such table; `create_all` + a stamp builds it correctly
    if _COLUMN not in columns:
        op.add_column(_LOGOS, sa.Column(_COLUMN, sa.String(length=64), nullable=True))
    op.execute(
        "UPDATE scribble_report_logos SET client_id = ("
        " SELECT CAST(MIN(b.client_id) AS VARCHAR(64)) FROM scribble_report_boards b"
        " WHERE b.cover_logo_id = scribble_report_logos.id) "
        "WHERE client_id IS NULL AND 1 = ("
        " SELECT COUNT(DISTINCT b.client_id) FROM scribble_report_boards b"
        " WHERE b.cover_logo_id = scribble_report_logos.id)"
    )


def downgrade() -> None:
    if _COLUMN in _columns():
        op.drop_column(_LOGOS, _COLUMN)
