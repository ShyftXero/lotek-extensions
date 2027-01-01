"""Shared fixtures.

Registrar has no standalone entry point, so the ``app`` fixture mounts it the way a host does: a bare
Flask app, a SQLite engine, ``registrar.register``. Every host capability arrives through ``cfg.extras``
and is installed here as a *controllable* holder, because the interesting behaviour is not what Registrar
does with a hook present — it is what it does when a hook is absent, empty, or lying, and those are the
states a real host produces.

The PAT capabilities (``pat_authenticate`` / ``pat_actor`` / ``require_pat_scope``) are what the machine
blueprint (``registrar/api_pat.py``) runs on. The real host injects them AFTER ``register()`` returns, so
this fixture does too.
"""

from __future__ import annotations

import functools
import json
import uuid
from dataclasses import dataclass, field
from types import SimpleNamespace

import pytest
from flask import Flask, jsonify
from sqlalchemy import create_engine, event

import registrar


class FakeRole:
    def __init__(self, value: str):
        self.value = value

    @property
    def is_admin(self) -> bool:
        return self.value == "admin"


class FakeUser:
    """The BROWSER-session identity (``registrar.deps.current_actor()``)."""

    def __init__(self, username: str = "tester", role: str = "operator"):
        self.id = uuid.uuid7()
        self.username = username
        self.role = FakeRole(role)


@dataclass(frozen=True)
class StubActor:
    """``PatActor``-shaped fake (see lotek ``app/host_contract.py``) — the BEARER-token identity, kept
    deliberately distinct from ``FakeUser``. A PAT request carries no session at all, so a fixture that
    collapsed the two would hide this surface's characteristic bug: reading ``current_actor`` (None here)
    and staging an action with a NULL initiator, which is unattributable in the approval audit.

    ``role`` is the role *value* string ("viewer"|"operator"|"admin"), matching the real ``PatActor``.
    """

    id: uuid.UUID = field(default_factory=uuid.uuid7)
    username: str = "agent"
    role: str = "operator"
    scopes: frozenset[str] = field(default_factory=lambda: frozenset({"read", "write"}))


class AuditLog:
    """Recording fake for the host's audited-write seam. Registrar calls it INSIDE the same transaction as
    the change (INV-AUDIT-03), so a test can assert the core audit row was written, not just the local one.
    """

    def __init__(self) -> None:
        self.events: list[dict] = []

    def __call__(self, db, action, *, subject_type=None, subject_id=None, before=None, after=None):
        self.events.append({"action": action, "subject_type": subject_type,
                            "subject_id": subject_id, "before": before, "after": after})

    def actions(self) -> list[str]:
        return [e["action"] for e in self.events]


def install_setting(app, **values):
    """Install the host settings hook (``extras['extension_setting']``) returning the given keys (else the
    caller's default). Form tests use it to pin ``fw_relay_host`` to an IP literal so provisioning resolves
    the relay deterministically instead of depending on live DNS for lotek-pentest.com."""
    app.extensions["registrar"].extras["extension_setting"] = (
        lambda key, default=None: values.get(key, default)
    )


@pytest.fixture(autouse=True)
def _no_live_dns(monkeypatch):
    """Every name resolves, to one fixed address. The relay guard refuses a firewall change when the relay
    does not resolve, so a test must not depend on the network for it. A test can patch this again."""
    monkeypatch.setattr("socket.gethostbyname", lambda host: "203.0.113.1")


class FakeDigitalOcean:
    """DigitalOcean's HTTP API, just enough of it, behind the REAL libcloud driver. A hand-written driver
    class once accepted arguments that libcloud refuses, so every DigitalOcean create was broken while the
    tests passed. Faking only the connection keeps libcloud's own signatures in the test."""

    def __init__(self):
        self.calls: list[tuple[str, str, dict | None]] = []
        self.firewalls: list[dict] = []
        self.droplets: list[dict] = []
        self.own_images: list[dict] = []  # snapshots and apps: first in the full list, never a distribution
        self.withdrawn: set[str] = set()  # slugs of stock images that are not offered any more
        self.fail_on: str | None = None  # a path whose request the API refuses

    def request(self, path, params=None, data=None, method="GET", **_kw):
        body = json.loads(data) if data else None
        self.calls.append((method, path, body))
        if self.fail_on == path and method != "GET":
            raise RuntimeError("refused by the API")
        status = 200
        out: dict = {"links": {}}
        if path == "/v2/images":
            images = [
                {"id": 11, "name": "12 x64", "distribution": "Debian", "slug": "debian-12-x64"},
                {"id": 12, "name": "22.04 (LTS) x64", "distribution": "Ubuntu", "slug": "ubuntu-22-04-x64"},
                {"id": 13, "name": "24.04 (LTS) x64", "distribution": "Ubuntu", "slug": "ubuntu-24-04-x64"},
            ]
            images = [i for i in images if i["slug"] not in self.withdrawn]
            if (params or {}).get("type") != "distribution":
                images = [*self.own_images, *images,
                          {"id": 14, "name": "my snapshot", "distribution": "Ubuntu", "slug": None}]
            out["images"] = [{"public": True, "regions": [], "min_disk_size": 1, "created_at": "", **i}
                             for i in images]
        elif path == "/v2/sizes":
            out["sizes"] = [{"slug": "s-1vcpu-1gb", "memory": 1024, "disk": 25, "transfer": 1, "vcpus": 1,
                             "price_hourly": 0.00893, "price_monthly": 6.0, "regions": ["nyc1"]}]
        elif path == "/v2/regions":
            out["regions"] = [{"slug": "nyc1", "name": "New York 1", "available": True, "features": []}]
        elif path == "/v2/firewalls" and method == "POST":
            self.firewalls.append({"id": f"fw-{len(self.firewalls) + 1}", **body})
        elif path == "/v2/firewalls":
            out["firewalls"] = list(self.firewalls)
        elif path.startswith("/v2/firewalls/"):
            fw_id = path.rsplit("/", 1)[1]
            self.firewalls = [f for f in self.firewalls if f["id"] != fw_id]
            if method == "PUT":
                self.firewalls.append({"id": fw_id, **body})
        elif path == "/v2/droplets" and method == "POST":
            droplet = {"id": 77, "status": "new", "created_at": "2026-01-01T00:00:00Z",
                       "networks": {"v4": []}, "name": body["name"], "tags": body.get("tags", [])}
            self.droplets.append(droplet)
            out["droplet"] = droplet
        elif path == "/v2/droplets":
            out["droplets"] = list(self.droplets)
        elif path.startswith("/v2/droplets/") and method == "DELETE":
            self.droplets, status = [], 204
        return SimpleNamespace(object=out, status=status)

    def sent(self, method: str, path: str) -> list[dict | None]:
        return [body for m, p, body in self.calls if (m, p) == (method, path)]


@pytest.fixture
def do_api(monkeypatch):
    """Every DigitalOcean driver built in the test talks to this fake API instead of the network."""
    from libcloud.common.digitalocean import DigitalOcean_v2_Connection
    api = FakeDigitalOcean()
    monkeypatch.setattr(DigitalOcean_v2_Connection, "request", lambda self, *a, **kw: api.request(*a, **kw))
    return api


def _maybe_call(value):
    """Accept either a plain value or a zero-arg callable for the value-shaped hooks, so a test that
    writes ``hooks["visible_engagement_ids"] = lambda: {...}`` scopes what it meant to scope instead of
    silently handing Registrar a function object."""
    return value() if callable(value) else value


@pytest.fixture
def audit_log():
    return AuditLog()


@pytest.fixture
def hooks(audit_log):
    """Mutable host-capability holder. A test flips one entry and the extension sees it immediately."""
    return {
        "actor": FakeUser(role="admin"),
        "can_write": True,
        "can_operate_on": None,          # None -> allow everything
        "visible_engagement_ids": None,  # None -> standalone, no read scoping
        # None -> no name hook (free id entry); else a list of {id, name, client_id, client_name} dicts,
        # mirroring core's engagement_summaries, so the provision form can offer engagements by name.
        "engagement_summaries": None,
        # A browser session is interactive; a PAT never is. `pat_client` flips this to False, which is
        # what makes the INV-EXT-02 approval guard meaningful rather than decorative.
        "is_interactive": True,
        "audit": audit_log,
        # --- PAT / machine-API hooks (registrar/api_pat.py) ---
        "pat_actor": StubActor(),
        # None -> authenticated. A (body, status) tuple simulates the host rejecting the token.
        "pat_authenticate": None,
    }


@pytest.fixture
def app(tmp_path, hooks):
    application = Flask(__name__)
    application.config["SECRET_KEY"] = "test"
    engine = create_engine(f"sqlite:///{tmp_path / 'registrar.db'}", future=True)

    # Enforce foreign keys in tests too (SQLite defaults them OFF) so the cascade guards are real.
    @event.listens_for(engine, "connect")
    def _fk_on(dbapi_conn, _record):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    cfg = registrar.register(application, engine, instance_path=str(tmp_path),
                             base_template="registrar/base.html")
    cfg.extras["current_actor"] = lambda: hooks["actor"]
    cfg.extras["can_write"] = lambda: hooks["can_write"]
    cfg.extras["can_operate_on"] = lambda eid: (
        True if hooks["can_operate_on"] is None else hooks["can_operate_on"](eid)
    )
    cfg.extras["visible_engagement_ids"] = lambda: _maybe_call(hooks["visible_engagement_ids"])
    cfg.extras["engagement_summaries"] = lambda: _maybe_call(hooks["engagement_summaries"])
    cfg.extras["is_interactive"] = lambda: _maybe_call(hooks["is_interactive"])
    cfg.extras["audit"] = hooks["audit"]
    _wire_pat_hooks(cfg, hooks)
    return application


def _wire_pat_hooks(cfg, hooks) -> None:
    """Install the three PAT capabilities the machine blueprint needs, the way lotek's
    ``app/extensions.py::_inject_host`` installs the real ones.

    ``require_pat_scope`` here REALLY ENFORCES the scope rather than passing through. Whether a token
    *holds* a scope is the host's concern; which scope each route *declares* is Registrar's, and that is
    only provable if a read-only token is actually refused by a write route — against a no-op stub every
    route looks correctly gated even with its decorator missing.
    """

    def require_pat_scope(scope: str):
        def decorator(fn):
            @functools.wraps(fn)
            def wrapper(*args, **kwargs):
                actor = hooks["pat_actor"]
                if actor is None:
                    return jsonify({"error": "unauthorized"}), 401
                if scope not in actor.scopes:
                    return jsonify({"error": "forbidden", "detail": f"token lacks {scope} scope"}), 403
                return fn(*args, **kwargs)

            return wrapper

        return decorator

    def pat_authenticate():
        return hooks["pat_authenticate"]  # None -> continue (Flask before_request success)

    cfg.extras["require_pat_scope"] = require_pat_scope
    cfg.extras["pat_authenticate"] = pat_authenticate
    cfg.extras["pat_actor"] = lambda: hooks["pat_actor"]


@pytest.fixture
def client(app):
    return app.test_client()


@pytest.fixture
def session_factory(app):
    return app.extensions["registrar"].session_factory


@pytest.fixture
def pat_client(client, hooks):
    """A test client for the MACHINE surface, with the request shaped the way a real PAT request is: a
    Bearer principal, NO logged-in user, and NOT interactive. Blanking the session is what turns an
    accidental ``current_actor`` read into a visible failure (a NULL initiator) instead of a quiet pass."""
    hooks["actor"] = None
    hooks["can_write"] = False    # the session write gate must be irrelevant on this surface
    hooks["is_interactive"] = False  # a token is never an interactive dashboard session
    return client
