"""vuln-library Class A placeholder -> resolver var (ext#313)

The shipped vuln library mixed scribble ``{{RESOLVER}}`` tokens with legacy FACTION-style single-brace
``{placeholder}`` manual fill-ins. The scan-resolved ones render as literal junk in auto-generated
reports (``the {host} application ...``). The seed file is fixed for fresh installs; this backfills a
PRE-EXISTING deployment -- both library TEMPLATES and promoted FINDINGS, both ``content_json`` and the
cached ``content_html``.

Class A is the mechanical, scan-resolved subset only (``resolver.build_context`` fills every target):
  {url}                                 -> {{TARGET_URL}}
  {host} {hostname} {ip} {ip_address}   -> {{TARGET_HOST}}
  {port}                                -> {{TARGET_PORT}}
  {domain}                              -> {{DOMAIN}}
  {company_name} {company} {customer} {organization} -> {{COMPANY_NAME}}

Each key ends in ``}``, so a literal replace on the JSON-serialized column never matches a longer token
(``{ip}`` never hits ``{ip_address}``). Idempotent: a re-run finds no Class A key. Reversal is lossy
(two placeholders map to one token), so downgrade is a no-op by design.

A fresh database never runs this -- it seeds the already-fixed library and stamps at head. It chains
after ``f4a7d2c9e601`` (lotek#2014), the empty merge that already joined the two open heads
(``b5e2c8a1f730`` + ``e9c4a2b7f310``), so the graph stays single-headed.

Revision ID: a3f1c9d4e072
Revises: f4a7d2c9e601
"""
from __future__ import annotations

import json
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a3f1c9d4e072"
down_revision: str | tuple[str, ...] | None = "f4a7d2c9e601"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Class A: scan-resolved author fill-ins -> resolver builtin. Keep in lockstep with the seed file and
# scripts/build_vuln_library.py _CLASS_A_RESOLVER.
_CLASS_A = {
    "{url}": "{{TARGET_URL}}",
    "{host}": "{{TARGET_HOST}}",
    "{hostname}": "{{TARGET_HOST}}",
    "{ip}": "{{TARGET_HOST}}",
    "{ip_address}": "{{TARGET_HOST}}",
    "{port}": "{{TARGET_PORT}}",
    "{domain}": "{{DOMAIN}}",
    "{company_name}": "{{COMPANY_NAME}}",
    "{company}": "{{COMPANY_NAME}}",
    "{customer}": "{{COMPANY_NAME}}",
    "{organization}": "{{COMPANY_NAME}}",
}

_TABLES = ("scribble_vuln_templates", "scribble_findings")
_COLS = ("content_json", "content_html")


def _rewrite(value) -> tuple[object, bool]:
    """Replace Class A placeholders inside a JSON column value. Returns (new_value, changed)."""
    if value is None:
        return value, False
    as_str = value if isinstance(value, str) else json.dumps(value)
    if not any(k in as_str for k in _CLASS_A):
        return value, False
    for k, v in _CLASS_A.items():
        as_str = as_str.replace(k, v)
    new = as_str if isinstance(value, str) else json.loads(as_str)
    return new, True


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    existing = set(insp.get_table_names())
    for table in _TABLES:
        if table not in existing:
            continue
        tbl = sa.Table(
            table, sa.MetaData(),
            sa.Column("id", sa.String, primary_key=True),
            *(sa.Column(c, sa.JSON) for c in _COLS),
        )
        for row in bind.execute(sa.select(tbl.c.id, *[tbl.c[c] for c in _COLS])).mappings():
            updates = {}
            for c in _COLS:
                new, changed = _rewrite(row[c])
                if changed:
                    updates[c] = new
            if updates:
                bind.execute(sa.update(tbl).where(tbl.c.id == row["id"]).values(**updates))


def downgrade() -> None:
    # Reversal is lossy (four placeholders collapse to {{TARGET_HOST}}, four to {{COMPANY_NAME}}); the
    # token form is strictly correct, so there is nothing to undo.
    pass
