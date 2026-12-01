"""Join the published #423 fork without changing history or report evidence."""

from __future__ import annotations

import hashlib
import os
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import MetaData, Table, create_engine, inspect, select, text

import scribble
from scribble.db import _alembic_config, run_migrations

PARENT = "c7d9f1b3e5a2"
BRANCHES = ("b5e2c8a1f730", "e9c4a2b7f310")
MERGE = "a423b5e9c710"
PG_URL = os.environ.get("SCRIBBLE_TEST_PG_URL")


def test_merge_preserves_both_published_parents():
    script = ScriptDirectory(str(Path(scribble.__file__).resolve().parent / "migrations"))
    assert script.get_heads() == [MERGE]
    merge = script.get_revision(MERGE)
    assert merge is not None
    assert merge.down_revision == BRANCHES
    for branch in BRANCHES:
        revision = script.get_revision(branch)
        assert revision is not None
        assert revision.down_revision == PARENT
    assert {r.revision for r in script.walk_revisions()} >= {*BRANCHES, PARENT, MERGE}


@pytest.fixture
def isolated_pg():
    """Use an isolated schema, never a shared test's tables or a production database."""
    if not PG_URL:
        pytest.skip("needs a real Postgres (SCRIBBLE_TEST_PG_URL)")
    admin = create_engine(PG_URL)
    schema = f"scribble_423_{uuid.uuid4().hex}"
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(PG_URL, connect_args={"options": f"-csearch_path={schema}"})
    try:
        yield engine
    finally:
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


def _seed_evidence(engine):
    """Insert into reflected prior schemas, including ones without either fork change."""
    now = datetime.now(UTC)
    board, group, finding, artifact, host, source = (uuid.uuid7() for _ in range(6))
    payload = b"synthetic evidence\x00\xff\n"
    metadata = MetaData()
    tables = {
        name: Table(name, metadata, autoload_with=engine)
        for name in (
            "scribble_report_boards", "scribble_finding_groups", "scribble_findings", "scribble_artifacts",
        )
    }
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE host_evidence (id UUID PRIMARY KEY, body BYTEA NOT NULL)"))
        conn.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32) PRIMARY KEY)"))
        conn.execute(text("INSERT INTO alembic_version VALUES ('synthetic_host_revision')"))
        conn.execute(text("INSERT INTO host_evidence VALUES (:id, :body)"), {"id": host, "body": payload})
        conn.execute(tables["scribble_report_boards"].insert().values(
            id=board, name="Synthetic report", client_id=str(host), core_engagement_id=str(source),
            scope_type="external", status="active", threat_intel_egress_consent=False,
            created_at=now, updated_at=now,
        ))
        group_values = dict(
            id=group, engagement_id=board, name="Authored section", order_index=2,
            order_mode="manual", include_in_report=True, created_at=now, updated_at=now,
        )
        if "machine_authored" in tables["scribble_finding_groups"].c:
            group_values["machine_authored"] = False
        conn.execute(tables["scribble_finding_groups"].insert().values(**group_values))
        conn.execute(tables["scribble_findings"].insert().values(
            id=finding, engagement_id=board, group_id=group, title="Synthetic finding",
            target_url="https://synthetic.invalid/evidence", source_finding_id=str(source),
            severity="high", confidence="medium", status="new", order_index=3,
            include_in_report=True, content_json={"description": {"text": "preserve"}},
            content_html={"description": "<p>preserve</p>"}, created_at=now, updated_at=now,
        ))
        conn.execute(tables["scribble_artifacts"].insert().values(
            id=artifact, engagement_id=board, finding_id=finding, kind="file", placement="attached",
            filename="synthetic.bin", storage_path=f"obj:{host}", byte_size=len(payload),
            sha256=hashlib.sha256(payload).hexdigest(), caption="Evidence caption", order_index=4,
            include_in_report=True, idempotency_key="synthetic-423", created_at=now, updated_at=now,
        ))
    return tables


def _snapshot(engine, tables):
    with engine.connect() as conn:
        rows = {
            name: [dict(r) for r in conn.execute(select(table)).mappings()]
            for name, table in tables.items()
        }
        rows["host_evidence"] = [tuple(r) for r in conn.execute(text("SELECT * FROM host_evidence"))]
        rows["host_version"] = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
    return rows


@pytest.mark.parametrize(
    "prior", [PARENT, *BRANCHES, BRANCHES], ids=["parent", "provenance", "widths", "both"],
)
def test_prior_heads_upgrade_preserves_evidence(isolated_pg, prior):
    engine = isolated_pg
    with engine.begin() as conn:
        config = _alembic_config(conn)
        for revision in prior if isinstance(prior, tuple) else (prior,):
            command.upgrade(config, revision)
    with engine.connect() as conn:
        applied = set(conn.execute(text("SELECT version_num FROM scribble_alembic_version")).scalars())
    assert applied == set(prior if isinstance(prior, tuple) else (prior,))
    tables = _seed_evidence(engine)
    before = _snapshot(engine, tables)
    run_migrations(engine)
    assert _snapshot(engine, tables) == before
    with engine.connect() as conn:
        assert conn.execute(text("SELECT version_num FROM scribble_alembic_version")).scalar_one() == MERGE
        authored = conn.execute(text("SELECT machine_authored FROM scribble_finding_groups")).scalar_one()
        assert authored is False
    columns = {c["name"]: c for c in inspect(engine).get_columns("scribble_findings")}
    assert str(columns["title"]["type"]) == "TEXT"
    assert str(columns["target_url"]["type"]) == "TEXT"
    assert not next(c for c in inspect(engine).get_columns("scribble_finding_groups")
                    if c["name"] == "machine_authored")["nullable"]
    run_migrations(engine)
    assert _snapshot(engine, tables) == before


@pytest.mark.parametrize("replay", [False, True], ids=["fresh-mount", "baseline-replay"])
def test_fresh_postgres_reaches_merge_head(isolated_pg, replay):
    engine = isolated_pg
    if replay:
        with engine.begin() as conn:
            command.upgrade(_alembic_config(conn), "head")
    else:
        run_migrations(engine)
    with engine.connect() as conn:
        assert conn.execute(text("SELECT version_num FROM scribble_alembic_version")).scalar_one() == MERGE
    assert "alembic_version" not in inspect(engine).get_table_names()
    tables = _seed_evidence(engine)
    before = _snapshot(engine, tables)
    run_migrations(engine)
    assert _snapshot(engine, tables) == before
