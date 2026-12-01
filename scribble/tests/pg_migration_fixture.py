"""PostgreSQL migration fixtures own a database, including its legacy tables and enum types."""
from __future__ import annotations

import os
import uuid

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url


@pytest.fixture
def incident_pg_engine():
    """Own one database per test. Never drop a shared fixture's tables."""
    pg_url = os.environ.get("SCRIBBLE_TEST_PG_URL")
    if not pg_url:
        pytest.skip("requires synthetic PostgreSQL: SCRIBBLE_TEST_PG_URL")
    url = make_url(pg_url)
    admin = create_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")
    assert admin.dialect.name == "postgresql"
    name = "scribble_incident_2014_" + uuid.uuid4().hex
    try:
        with admin.connect() as connection:
            connection.execute(text(f'CREATE DATABASE "{name}"'))
        engine = create_engine(url.set(database=name))
        try:
            yield engine
        finally:
            engine.dispose()
            with admin.connect() as connection:
                connection.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))
    finally:
        admin.dispose()
