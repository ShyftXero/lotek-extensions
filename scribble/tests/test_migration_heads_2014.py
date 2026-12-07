"""Join published Scribble branches without changing records or host history."""
from __future__ import annotations

import uuid

import pytest
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import Column, Enum, Integer, Table, Text, inspect, text

from scribble.db import BASELINE_REVISION, Base, _additive_column_sync, _alembic_config, run_migrations

pytest_plugins = ["tests.pg_migration_fixture"]

SHARED_PARENT = "c7d9f1b3e5a2"
PROVENANCE_PARENT = "b5e2c8a1f730"
TEXT_PARENT = "e9c4a2b7f310"
MERGE_REVISION = "f4a7d2c9e601"
VERSION_TABLE = "scribble_alembic_version"


def test_merge_keeps_published_parent_ancestry():
    cfg = _alembic_config(None)
    scripts = ScriptDirectory.from_config(cfg)
    assert len(scripts.get_heads()) == 1
    merge = scripts.get_revision(MERGE_REVISION)
    assert merge is not None
    assert isinstance(merge.down_revision, tuple)
    assert set(merge.down_revision) == {PROVENANCE_PARENT, TEXT_PARENT}
    assert merge.dependencies is None
    ancestors = {rev.revision for rev in scripts.walk_revisions()}
    assert {MERGE_REVISION, SHARED_PARENT, PROVENANCE_PARENT, TEXT_PARENT} <= ancestors
    for revision in (PROVENANCE_PARENT, TEXT_PARENT):
        parent = scripts.get_revision(revision)
        assert parent is not None
        assert parent.down_revision == SHARED_PARENT
        assert parent.dependencies is None
    assert cfg.get_main_option("version_locations") is None


def _upgrade(engine, revision: str) -> None:
    with engine.begin() as connection:
        command.upgrade(_alembic_config(connection), revision)


def _host_sentinels(engine) -> None:
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE alembic_version (version_num varchar(32) PRIMARY KEY)"))
        connection.execute(text("INSERT INTO alembic_version VALUES ('synthetic-core-revision')"))
        connection.execute(text("CREATE TABLE host_records (id integer PRIMARY KEY, note text)"))
        connection.execute(text("INSERT INTO host_records VALUES (1, 'retained host record')"))


def _assert_head_and_host(engine) -> None:
    expected_head = ScriptDirectory.from_config(_alembic_config(None)).get_current_head()
    with engine.connect() as connection:
        assert connection.execute(text(f"SELECT version_num FROM {VERSION_TABLE}")).scalars().all() == [
            expected_head
        ]
        assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == (
            "synthetic-core-revision"
        )
        assert connection.execute(text("SELECT note FROM host_records WHERE id = 1")).scalar_one() == (
            "retained host record"
        )


def test_additive_sync_prepares_only_an_enum_for_a_column_it_adds(incident_pg_engine):
    engine = incident_pg_engine
    table = Table(
        "scribble_incident_enum", Base.metadata,
        Column("id", Integer, primary_key=True),
        Column("state", Enum("ready", "done", name="incident_enum"), nullable=True),
    )
    try:
        with engine.begin() as connection:
            connection.execute(text("CREATE TABLE scribble_incident_enum (id integer PRIMARY KEY)"))
            connection.execute(text("INSERT INTO scribble_incident_enum VALUES (1)"))
        _additive_column_sync(engine)
        with engine.begin() as connection:
            assert connection.execute(text(
                "SELECT count(*) FROM pg_type WHERE typname = 'retestoutcome'"
            )).scalar_one() == 0
            connection.execute(text("UPDATE scribble_incident_enum SET state = 'ready' WHERE id = 1"))
        _additive_column_sync(engine)
        with engine.connect() as connection:
            assert connection.execute(text(
                "SELECT state FROM scribble_incident_enum WHERE id = 1"
            )).scalar_one() == "ready"
    finally:
        Base.metadata.remove(table)


def test_adoption_prepass_does_not_create_post_baseline_enum_types(incident_pg_engine):
    engine = incident_pg_engine
    _upgrade(engine, BASELINE_REVISION)
    tables_before = set(inspect(engine).get_table_names())
    query = text("SELECT count(*) FROM pg_type WHERE typname = 'retestoutcome'")
    with engine.connect() as connection:
        assert connection.execute(query).scalar_one() == 0
    _additive_column_sync(engine)
    with engine.connect() as connection:
        assert connection.execute(query).scalar_one() == 0
    assert set(inspect(engine).get_table_names()) == tables_before
    _upgrade(engine, "head")
    assert inspect(engine).has_table("scribble_retests")


@pytest.mark.parametrize("fresh_path", ["runtime", "historical"])
def test_fresh_postgres_reaches_one_head_and_keeps_host_history(incident_pg_engine, fresh_path):
    engine = incident_pg_engine
    _host_sentinels(engine)
    if fresh_path == "runtime":
        run_migrations(engine)
    else:
        _upgrade(engine, "head")
    _assert_head_and_host(engine)
    names = set(inspect(engine).get_table_names())
    assert set(Base.metadata.tables) <= names
    run_migrations(engine)
    _assert_head_and_host(engine)
    assert set(inspect(engine).get_table_names()) == names


def _seed_records(engine) -> None:
    ids = {name: uuid.uuid7() for name in ("board", "group", "manual", "finding", "core", "source")}
    with engine.begin() as connection:
        connection.execute(text(
            "INSERT INTO scribble_report_boards"
            " (id, name, scope_type, status, core_engagement_id, created_at, updated_at)"
            " VALUES (:board, 'retained board', 'external', 'active', :core, now(), now())"
        ), ids)
        connection.execute(text(
            "INSERT INTO scribble_finding_groups"
            " (id, engagement_id, name, order_index, order_mode, include_in_report, created_at, updated_at)"
            " VALUES (:group, :board, 'retained section', 0, 'auto_severity', true, now(), now())"
        ), ids)
        connection.execute(text(
            "INSERT INTO scribble_finding_groups"
            " (id, engagement_id, name, order_index, order_mode, include_in_report, created_at, updated_at)"
            " VALUES (:manual, :board, 'manual section', 1, 'auto_severity', true, now(), now())"
        ), ids)
        connection.execute(text(
            "INSERT INTO scribble_findings"
            " (id, engagement_id, group_id, source_finding_id, title, target_url, severity, confidence,"
            " status, content_json, content_html, order_index, include_in_report, created_at, updated_at)"
            " VALUES (:finding, :board, :group, :source, 'retained title', 'https://example.invalid/path',"
            " 'medium', 'medium', 'new', '{}', '{}', 0, true, now(), now())"
        ), ids)
        if "machine_authored" in {c["name"] for c in inspect(connection).get_columns(
            "scribble_finding_groups"
        )}:
            connection.execute(text(
                "UPDATE scribble_finding_groups SET machine_authored = true WHERE id = :group"
            ), ids)
        columns = {c["name"]: c["type"] for c in inspect(connection).get_columns("scribble_findings")}
        if isinstance(columns["target_url"], Text):
            connection.execute(text(
                "UPDATE scribble_findings SET target_url = :url, title = :title WHERE id = :finding"
            ), {**ids, "url": "https://example.invalid/" + "x" * 2048, "title": "T" * 1024})


def _records(engine) -> dict[str, list[dict]]:
    tables = ("scribble_report_boards", "scribble_finding_groups", "scribble_findings")
    with engine.connect() as connection:
        return {table: [dict(row) for row in connection.execute(
            text(f"SELECT * FROM {table} ORDER BY id")
        ).mappings()] for table in tables}


@pytest.mark.parametrize("starting_revision", [SHARED_PARENT, PROVENANCE_PARENT, TEXT_PARENT, "both"])
def test_upgrade_preserves_rows_and_table_count(incident_pg_engine, starting_revision):
    engine = incident_pg_engine
    _host_sentinels(engine)
    if starting_revision == "both":
        _upgrade(engine, PROVENANCE_PARENT)
        _upgrade(engine, TEXT_PARENT)
        expected_versions = {PROVENANCE_PARENT, TEXT_PARENT}
    else:
        _upgrade(engine, starting_revision)
        expected_versions = {starting_revision}
    with engine.connect() as connection:
        assert set(connection.execute(text(f"SELECT version_num FROM {VERSION_TABLE}")).scalars()) == (
            expected_versions
        )
    _seed_records(engine)
    before = _records(engine)
    tables_before = set(inspect(engine).get_table_names())

    run_migrations(engine)
    after = _records(engine)
    for table, rows in before.items():
        assert [{key: row[key] for key in rows[0]} for row in after[table]] == rows
    assert set(inspect(engine).get_table_names()) == tables_before
    _assert_head_and_host(engine)
    group_column = next(c for c in inspect(engine).get_columns("scribble_finding_groups")
                        if c["name"] == "machine_authored")
    assert group_column["nullable"] is False
    groups = {row["name"]: row for row in after["scribble_finding_groups"]}
    assert groups["retained section"]["machine_authored"] is (
        starting_revision in (PROVENANCE_PARENT, "both")
    )
    assert groups["manual section"]["machine_authored"] is False
    run_migrations(engine)
    assert _records(engine) == after
    _assert_head_and_host(engine)
