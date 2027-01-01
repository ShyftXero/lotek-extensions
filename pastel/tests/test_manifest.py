"""The mount manifest is structurally sound and its declared audit vocabulary matches the code.

INV-AUDIT-03's reader half: a verb a call site emits but the manifest does not declare is written to the
trail but not selectable by the host's audit filter. So the set of `[audit] verbs` must equal the set of
bare actions passed to `host_audit(...)` anywhere in the package.
"""

from __future__ import annotations

import pathlib
import re
import tomllib

import pytest
from sqlalchemy import Uuid

from pastel.models import Base

ROOT = pathlib.Path(__file__).resolve().parents[1]
PKG = ROOT / "pastel"                       # the package dir (for the call-site scan)
MANIFEST = ROOT / "lotek-extension.toml"    # ships at the project root, not inside the package


def _manifest() -> dict:
    return tomllib.loads(MANIFEST.read_text())


def test_manifest_parses_and_has_required_tables():
    m = _manifest()
    assert m["mount"]["name"] == "pastel"
    assert m["mount"]["entrypoint"] == "pastel"
    assert m["mount"]["url_prefix"] == "/pastel"
    # machine + public surfaces must be strict sub-paths of the mount.
    assert m["host"]["machine_prefix"] == "/machine"
    assert m["host"]["public_prefix"] == "/p"
    assert m["db"]["table_prefix"] == "pastel_"
    assert m["db"]["base"] == "pastel.models:Base"


@pytest.mark.parametrize("key", ["machine_prefix", "public_prefix"])
def test_exempt_prefixes_stay_inside_the_mount(key):
    """The host skips its session gate under these prefixes. One that escapes ``url_prefix``, or equals
    it, would drop the gate on paths that need it."""
    m = _manifest()
    base, raw = m["mount"]["url_prefix"], m["host"][key]
    assert ".." not in raw and not any(c.isspace() for c in raw)
    assert raw.startswith("/") and raw.strip("/")
    assert not base.endswith("/")


def test_every_table_carries_the_declared_prefix():
    prefix = _manifest()["db"]["table_prefix"]
    tables = set(Base.metadata.tables)
    assert tables, "no tables registered"
    assert all(t.startswith(prefix) for t in tables), tables


def test_files_shipped_in_the_wheel_exist():
    """A missing manifest or doc makes the host skip the extension without an error."""
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())
    included = project["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]
    docs = _manifest()["host"]["docs"]
    assert {"lotek-extension.toml", docs} <= set(included)
    assert all((ROOT / src).is_file() for src in included), included


def test_id_columns_are_uuid_typed():
    """INV-INTEGRITY-03: a core id is a UUID. Postgres refuses the cast from Integer or String."""
    ids = [
        c for t in Base.metadata.tables.values() for c in t.columns
        if c.name == "id" or c.name.endswith(("_id", "_by"))
    ]
    assert {"author_id", "paste_id"} <= {c.name for c in ids}
    assert all(isinstance(c.type, Uuid) for c in ids), [(c.name, c.type) for c in ids]


def test_audit_verbs_match_call_sites():
    declared = set(_manifest()["audit"]["verbs"])
    # Every `host_audit(db, "ext:<name>:<verb>", ...)` call site; extract the bare suffix.
    # The host requires the namespaced form; the manifest stores bare verbs (host adds the prefix).
    emitted = set()
    for py in PKG.rglob("*.py"):
        for mo in re.finditer(r'host_audit\(\s*db\s*,\s*"ext:[a-z]+:([a-z_]+)"', py.read_text()):
            emitted.add(mo.group(1))
    assert emitted, "expected at least one host_audit call site"
    assert emitted == declared, f"manifest {declared} != call sites {emitted}"


def test_boolean_add_column_uses_dialect_literal(tmp_path):
    """ADD COLUMN for BOOLEAN uses DEFAULT false/true, not DEFAULT 0/1 (Postgres rejects 0/1)."""
    from sqlalchemy import create_engine, event, text

    from pastel.db import create_all

    engine = create_engine(f"sqlite:///{tmp_path}/bool_test.db")
    # Pre-create pastel_pastes without the boolean columns to trigger the ADD COLUMN path.
    with engine.begin() as conn:
        conn.execute(text(
            'CREATE TABLE "pastel_pastes" ('
            '"id" TEXT NOT NULL PRIMARY KEY,'
            '"guid" TEXT NOT NULL UNIQUE,'
            '"title" TEXT NOT NULL,'
            '"body" TEXT NOT NULL,'
            '"created_at" DATETIME NOT NULL,'
            '"updated_at" DATETIME NOT NULL'
            ')'
        ))

    captured: list[str] = []

    @event.listens_for(engine, "before_cursor_execute")
    def capture(conn, cursor, stmt, params, ctx, executemany):
        if "ADD COLUMN" in stmt.upper():
            captured.append(stmt)

    create_all(engine)

    bool_adds = [s for s in captured if "allow_uploads" in s or "upload_only" in s]
    assert bool_adds, "expected ADD COLUMN statements for boolean columns"
    for stmt in bool_adds:
        lower = stmt.lower()
        assert "false" in lower or "true" in lower, f"boolean ADD COLUMN must use false/true: {stmt}"
        assert " default 0" not in lower and " default 1" not in lower, (
            f"boolean ADD COLUMN must not use 0/1: {stmt}"
        )


def test_register_is_importable():
    import pastel

    assert callable(pastel.register)
