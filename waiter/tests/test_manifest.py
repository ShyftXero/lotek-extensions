"""Guards on the files that decide whether Waiter mounts at all. The host skips a bad manifest in silence."""

from __future__ import annotations

import ast
import hashlib
import re
import tomllib
from pathlib import Path

from sqlalchemy import Uuid

import waiter
from waiter import collect, deps
from waiter.collector import collector
from waiter.models import Base

ROOT = Path(__file__).resolve().parent.parent
MANIFEST = tomllib.loads((ROOT / "lotek-extension.toml").read_text())


def test_the_mount_matches_the_package():
    assert MANIFEST["mount"] == {"name": "waiter", "entrypoint": "waiter", "url_prefix": "/waiter"}
    assert callable(waiter.register)
    assert "machine_prefix" not in MANIFEST["host"] and "public_prefix" not in MANIFEST["host"]


def test_every_file_the_wheel_must_carry_exists():
    wheel = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["hatch"]["build"]["targets"]["wheel"]
    assert {"lotek-extension.toml", MANIFEST["host"]["docs"]} == set(wheel["force-include"])
    for source in wheel["force-include"]:
        assert (ROOT / source).read_text().strip()


def test_the_container_declaration_matches_the_code_and_its_tag_matches_the_folder():
    [service] = MANIFEST["service_containers"]
    assert (service["name"], service["image"]) == (collect.SERVICE, collect.IMAGE)
    assert service["port"] == collect.PORT == collector.PORT
    folder = ROOT / "waiter" / service["build_context"]
    content = b"".join((folder / name).read_bytes() for name in ("Dockerfile", "collector.py"))
    tag = hashlib.sha256(content).hexdigest()[:12]
    assert service["image"] == f"lotek-waiter-collector:{tag}", "put the new tag in both places"


def test_the_limits_match_the_declared_settings():
    declared = {s["key"]: (s["default"], s["min"], s["max"]) for s in MANIFEST["settings"]}
    assert declared == deps.LIMITS
    assert collector.MAX_SESSIONS >= declared["max_active_sessions"][2]


def test_the_limits_are_clamped(cfg, host):
    for value, expected in ((0, 1), (51, 50), ("junk", 10), (None, 10), (7, 7)):
        host.settings["max_active_sessions"] = value
        assert deps.limit(cfg, "max_active_sessions") == expected


def test_the_audit_verbs_are_the_ones_the_code_emits():
    emitted = set()
    for path in (ROOT / "waiter").rglob("*.py"):
        emitted |= set(re.findall(r'"ext:waiter:([a-z_]+)"', path.read_text()))
    assert emitted == set(MANIFEST["audit"]["verbs"])


def test_the_tables_are_prefixed_and_a_core_reference_is_a_uuid():
    tables = Base.metadata.tables
    assert set(tables) == {"waiter_sessions", "waiter_interactions"}
    assert MANIFEST["db"] == {"base": "waiter.models:Base", "table_prefix": "waiter_"}
    assert isinstance(tables["waiter_sessions"].c.created_by.type, Uuid)


def test_nothing_imports_the_host_or_another_extension():
    siblings = {p.parent.name for p in ROOT.parent.glob("*/lotek-extension.toml")} - {"waiter"}
    assert "registrar" in siblings
    for path in (ROOT / "waiter").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else (
                [node.module or ""] if isinstance(node, ast.ImportFrom) else [])
            assert not {name.split(".")[0] for name in names} & (siblings | {"app"}), path
