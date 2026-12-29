"""Regression: the browser MUTATION routes refuse a caller who lacks the host write capability (ext#460).

Before the fix, `/sshim/mint`, `/sessions/<id>/kill`, `/sessions/bulk-kill`, `/profiles` and
`/profiles/<id>/delete` consulted only tenancy (`current_actor_id` / `current_actor_is_admin`) — never a
`can_write`/role capability. So any authenticated dashboard user, INCLUDING a read-only/viewer role,
could mint disposable SSH pivot credentials and kill sessions through the UI, an action the PAT machine
surface restricts to write-scoped tokens (`require_scope("write")`).

This pins the gate end to end through a mounted-enough Flask app: with the host's `can_write` hook saying
NO (the viewer case) every mutation is a 403, and with it saying YES the same mint succeeds. The gate
fires BEFORE tenancy resolution, so a refused caller gets 403 without an existence oracle on the target
id. A stub app proves the LOGIC; the real mounted PAT/identity seam is pinned in lotek's own suite.
"""
from __future__ import annotations

import re
import uuid
from types import SimpleNamespace

import pytest
from flask import Flask
from sqlalchemy import create_engine

import sshim

# Every browser route that performs a WRITE. Read surfaces (GET list/detail/mint-form) stay out of the
# gate on purpose — they keep their existing owner/admin tenancy scoping.
_MINT = "/sshim/mint"
_BULK_KILL = "/sshim/sessions/bulk-kill"
_PROFILES = "/sshim/profiles"


@pytest.fixture
def env(tmp_path):
    """A mounted-enough app with a toggleable host `can_write` hook and an authenticated actor.

    `hooks["can_write"]` models the host's live role capability: flip it to `False` to become a
    read-only/viewer who is STILL logged in (a real `current_actor`), which is exactly the privilege
    the issue says slipped through.
    """
    app = Flask(__name__)
    app.secret_key = "test"  # noqa: S105 - throwaway test app
    engine = create_engine("sqlite:///:memory:")
    cfg = sshim.register(app, engine, instance_path=str(tmp_path / "inst"))

    hooks = {"can_write": True}
    actor = SimpleNamespace(id=uuid.uuid7(), username="viewer", role="operator")
    cfg.extras.update({
        "current_actor": lambda: actor,
        "can_write": lambda: hooks["can_write"],
    })

    with app.test_client() as client:
        yield SimpleNamespace(client=client, hooks=hooks, actor=actor)


def _mint(env):
    return env.client.post(_MINT, data={
        "profile_id": "", "name": "pivot", "topology": "relay_reverse_socks",
        "rendezvous_host": "vps.example", "rendezvous_port": "22022",
        "rendezvous_user": "", "ttl_minutes": "30",
    })


def _mint_id(env) -> str:
    resp = _mint(env)
    assert resp.status_code in (200, 201), resp.get_data(as_text=True)[:400]
    found = re.search(r"/sshim/sessions/([0-9a-f-]{36})", resp.get_data(as_text=True))
    assert found, resp.get_data(as_text=True)[:400]
    return found.group(1)


# ── the whole point: a viewer (no write capability) is refused on every mutation ──

def test_viewer_cannot_mint(env):
    env.hooks["can_write"] = False
    assert _mint(env).status_code == 403


def test_viewer_cannot_create_profile(env):
    env.hooks["can_write"] = False
    resp = env.client.post(_PROFILES, data={
        "name": "p", "topology": "relay_reverse_socks",
        "rendezvous_host": "vps.example", "rendezvous_port": "22",
    })
    assert resp.status_code == 403


def test_viewer_cannot_kill_or_bulk_kill_or_delete(env):
    """The gate fires before the target is resolved, so a refused caller gets 403 with no 404 oracle —
    a well-formed-but-unknown id is enough to prove the write gate runs first."""
    env.hooks["can_write"] = False
    unknown = str(uuid.uuid7())
    assert env.client.post(
        f"/sshim/sessions/{unknown}/kill", data={"confirm": "1"}
    ).status_code == 403
    assert env.client.post(_BULK_KILL, data={"ids": [unknown], "confirm": "1"}).status_code == 403
    assert env.client.post(f"{_PROFILES}/{unknown}/delete").status_code == 403


# ── the positive path still works, so the gate blocks a viewer and nothing else ──

def test_write_capable_actor_can_mint(env):
    env.hooks["can_write"] = True
    assert _mint(env).status_code in (200, 201)


def test_write_capable_actor_can_kill_their_own_session(env):
    env.hooks["can_write"] = True
    sid = _mint_id(env)
    resp = env.client.post(f"/sshim/sessions/{sid}/kill", data={"confirm": "1"})
    # a redirect back to the list (303/302) is the success shape; the point is it is NOT a 403
    assert resp.status_code != 403
