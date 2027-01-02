"""ReportBoard.goals_text + strengths_text, FindingGroup.no_findings_text: no-findings prose (#470)

``no_findings_text`` is one section's own no-findings statement (NULL = only the standard sentence). The
other two are additive, nullable Text columns backing the ``no-findings`` report Layout's two new prose blocks.
``goals_text`` NULL = the generated standing Goals default; ``strengths_text`` NULL = no Identified
Strengths section (the block omits when empty). An existing row reads byte-identical to before: both
blocks are OFF by default in every other Layout. A fresh create_all database is built from the models
and stamped at head, so this only backfills a PRE-EXISTING deployment. Idempotent (guards on the
reflected columns).

Revision ID: a9f2b3c1d4e5
Revises: b9d3e7f1a5c2
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a9f2b3c1d4e5"
down_revision: str | tuple[str, ...] | None = "b9d3e7f1a5c2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_COLUMNS = (
    ("scribble_report_boards", "goals_text"),
    ("scribble_report_boards", "strengths_text"),
    ("scribble_finding_groups", "no_findings_text"),
)


def _present(table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    for table, col in _COLUMNS:
        if col not in _present(table):
            op.add_column(table, sa.Column(col, sa.Text(), nullable=True))


def downgrade() -> None:
    for table, col in reversed(_COLUMNS):
        if col in _present(table):
            op.drop_column(table, col)
