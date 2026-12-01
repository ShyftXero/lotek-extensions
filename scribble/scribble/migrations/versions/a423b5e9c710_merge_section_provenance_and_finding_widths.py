"""Join the published section-provenance and finding-width heads (#423).

Both revisions have parent c7d9f1b3e5a2. Preserve those parents and revision IDs.
Each branch changes separate columns. Alembic applies any missing branch before this merge.
This revision changes only Scribble's version pointer, not report or artifact data.
Core has a separate graph and version table.

Revision ID: a423b5e9c710
Revises: b5e2c8a1f730, e9c4a2b7f310
"""

from __future__ import annotations

from collections.abc import Sequence

revision: str = "a423b5e9c710"
down_revision: str | tuple[str, ...] | None = ("b5e2c8a1f730", "e9c4a2b7f310")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """No schema change. Both parents already supply their changes."""


def downgrade() -> None:
    """No schema change. Alembic restores the two branch pointers."""
