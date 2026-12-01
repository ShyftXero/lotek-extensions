"""Join published section provenance and finding-text branches (lotek#2014).

Both revisions descend from c7d9f1b3e5a2. This empty merge preserves their
published IDs and lets Alembic apply either missing branch before joining them.

Revision ID: f4a7d2c9e601
Revises: b5e2c8a1f730, e9c4a2b7f310
"""
from __future__ import annotations

revision: str = "f4a7d2c9e601"
down_revision: tuple[str, str] = ("b5e2c8a1f730", "e9c4a2b7f310")
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    """Join the graph after both parents' schema changes have run."""


def downgrade() -> None:
    """Split the version marker without changing either parent's schema."""
