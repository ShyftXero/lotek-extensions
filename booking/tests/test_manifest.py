"""Drift guard on ``lotek-extension.toml``. A mistake there does not raise in the host: the extension is
just absent."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

from sqlalchemy import Uuid

import booking
from booking.models import Base

ROOT = Path(__file__).resolve().parent.parent
DATA = tomllib.loads((ROOT / "lotek-extension.toml").read_text())


def test_the_mount_table_matches_the_package():
    assert DATA["mount"]["name"] == DATA["mount"]["entrypoint"] == booking.__name__
    assert DATA["mount"]["url_prefix"] == "/booking"


def test_every_file_the_wheel_carries_exists():
    wheel = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["hatch"]["build"]["targets"]["wheel"]
    assert set(wheel["force-include"]) == {"lotek-extension.toml", DATA["host"]["docs"]}
    assert all((ROOT / src).is_file() for src in wheel["force-include"])


def test_the_declared_audit_verbs_are_what_the_code_emits():
    source = "".join(p.read_text() for p in (ROOT / "booking").rglob("*.py"))
    assert set(re.findall(r'"ext:booking:([a-z_]+)"', source)) == set(DATA["audit"]["verbs"])


def test_tables_carry_the_prefix_and_ids_are_uuids():
    assert DATA["db"]["base"] == "booking.models:Base"
    for table in Base.metadata.sorted_tables:
        assert table.name.startswith(DATA["db"]["table_prefix"])
        for col in table.columns:
            if col.name == "id" or col.name.endswith(("_id", "_by")):
                assert isinstance(col.type, Uuid), f"{table.name}.{col.name}"


def test_nothing_imports_the_host():
    for path in (ROOT / "booking").rglob("*.py"):
        assert not re.search(r"^\s*(from|import) (app|lotek)\b", path.read_text(), re.M), path
