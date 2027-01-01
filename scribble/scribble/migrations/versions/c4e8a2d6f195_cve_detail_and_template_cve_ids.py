"""CVE detail on a finding, CVE ids on a library template (#430)

  * ``scribble_findings.cve_detail``       JSON, nullable: the dated CVE-detail snapshot
  * ``scribble_findings.observed_as``      JSON, nullable: the scan findings a row stands for
  * ``scribble_vuln_templates.cve_ids``    JSON, nullable: the CVEs a template is matched by

Additive. A row from before this revision reads NULL, and every read handles that. A fresh database is
built from the models and stamped at head, so this only reaches an existing one. Idempotent.

Revision ID: c4e8a2d6f195
Revises: a3f1c9d4e072
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c4e8a2d6f195"
down_revision: str | tuple[str, ...] | None = "a3f1c9d4e072"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_COLUMNS = (
    ("scribble_findings", "cve_detail"),
    ("scribble_findings", "observed_as"),
    ("scribble_vuln_templates", "cve_ids"),
)


def _present(table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    for table, column in _COLUMNS:
        if column not in _present(table):
            op.add_column(table, sa.Column(column, sa.JSON(), nullable=True))


def downgrade() -> None:
    for table, column in _COLUMNS:
        if column in _present(table):
            op.drop_column(table, column)
