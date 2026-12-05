"""Consumer contract tests, not proof of a real relay producer (tracked in lotek#2035)."""
from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from flask import Flask
from sqlalchemy import create_engine

import sshim
from sshim import deps, service
from sshim.models import Session
from sshim.service import observed_sides

UNKNOWN = {"operator": "unknown", "target": "unknown"}


def fresh(**values):
    return {"observed_at": service.now_utc().isoformat(), **values}


@pytest.mark.parametrize(("operator", "target", "expected"), [
    (False, False, {"operator": "disconnected", "target": "disconnected"}),
    (True, False, {"operator": "connected", "target": "disconnected"}),
    (False, True, {"operator": "disconnected", "target": "connected"}),
    (True, True, {"operator": "connected", "target": "connected"}),
])
def test_named_side_matrix(operator, target, expected):
    assert observed_sides(fresh(operator=operator, target=target)) == expected


def test_disconnect_is_a_new_verdict():
    assert observed_sides(fresh(operator=True, target=True))["target"] == "connected"
    assert observed_sides(fresh(operator=True, target=False))["target"] == "disconnected"


@pytest.mark.parametrize("payload", [None, 42, "connected", [], (True, True), True, False])
def test_unavailable_and_legacy_payloads_are_unknown(payload):
    assert observed_sides(payload) == UNKNOWN


@pytest.mark.parametrize("count", [0, 1, 2, 500, True, False])
def test_count_is_never_role_evidence(count):
    assert observed_sides(fresh(connected_legs=count)) == UNKNOWN


@pytest.mark.parametrize("flag", [
    {"supported": False}, {"available": False}, {"failed": True},
    {"error": "collection failed"}, {"stale": True},
])
def test_failed_or_unsupported_payload_overrides_named_sides(flag):
    assert observed_sides(fresh(operator=True, target=True, **flag)) == UNKNOWN


@pytest.mark.parametrize("timestamp", [None, "", "not-a-date", 42, True, {}, []])
def test_missing_or_invalid_collection_time_is_unknown(timestamp):
    assert observed_sides({"operator": True, "target": True, "observed_at": timestamp}) == UNKNOWN


def test_stale_future_and_fresh_timestamp_boundaries():
    now = datetime(2030, 1, 1)
    for age, expected in [(-1, UNKNOWN), (0, {"operator": "connected", "target": "disconnected"}),
                          (30, {"operator": "connected", "target": "disconnected"}), (31, UNKNOWN)]:
        payload = {"operator": True, "target": False,
                   "observed_at": (now - timedelta(seconds=age)).isoformat()}
        assert observed_sides(payload, now=now) == expected


def test_aware_timestamp_uses_utc():
    now = datetime(2030, 1, 1, tzinfo=UTC)
    assert observed_sides({"operator": True, "observed_at": "2030-01-01T01:00:00+01:00"}, now=now) == {
        "operator": "connected", "target": "unknown"
    }


def test_partial_and_nested_payloads():
    assert observed_sides(fresh(operator=True)) == {"operator": "connected", "target": "unknown"}
    assert observed_sides(fresh(sides={"operator": True, "target": False})) == {
        "operator": "connected", "target": "disconnected"
    }
    assert observed_sides(fresh(operator_connected=True, target_connected=False)) == {
        "operator": "connected", "target": "disconnected"
    }


@pytest.mark.parametrize("value", ["maybe", "up", "down", "1", "0", 1, 0, None, {}, []])
def test_ambiguous_side_values_are_unknown(value):
    assert observed_sides(fresh(operator=value, target=value)) == UNKNOWN


@pytest.fixture
def env(tmp_path):
    app = Flask(__name__)
    app.secret_key = "test-only"  # noqa: S105 isolated fixture
    app.config["PROPAGATE_EXCEPTIONS"] = True
    cfg = sshim.register(app, create_engine("sqlite:///:memory:"), instance_path=tmp_path)
    owner = uuid.uuid7()
    actor = SimpleNamespace(id=owner, username="operator", role="operator")
    calls = []

    def probe(handle, *, topology, forward_port):
        calls.append((handle, topology, forward_port))
        return fresh(operator=True, target=False)

    cfg.extras.update({
        "current_actor": lambda: actor,
        "exclusive_container_state": probe,
        "exclusive_container_acquire": lambda name, **kw: {
            "handle_id": "core-relay-handle", "host": "relay.example", "port": 31032,
            "ssh_user": "fixture-user", "ssh_password": "fixture-password-not-real",
        },
    })
    with app.test_client() as client:
        yield SimpleNamespace(app=app, cfg=cfg, owner=owner, actor=actor, calls=calls, client=client)


def mint(env):
    response = env.client.post("/sshim/mint", data={
        "topology": "relay_reverse_socks", "rendezvous_host": "relay.example",
        "rendezvous_port": "31032", "ttl_minutes": "30",
    })
    assert response.status_code == 201
    match = re.search(r"/sshim/sessions/([0-9a-f-]{36})", response.get_data(as_text=True))
    assert match is not None
    return match.group(1)


def test_refresh_is_credential_free_and_non_cacheable(env):
    sid = mint(env)
    for url in ["/sshim/state.json", f"/sshim/sessions/{sid}/state.json"]:
        response = env.client.get(url)
        assert response.status_code == 200
        assert response.json == {sid: {"status": "active", "operator": "connected", "target": "disconnected"}}
        assert "no-store" in response.headers["Cache-Control"]
        assert "Cookie" in response.headers["Vary"]
        assert "fixture-password" not in response.get_data(as_text=True)
        assert "ssh_user" not in response.get_data(as_text=True)


def test_host_probe_uses_core_handle_and_forward_coordinates(env):
    sid = mint(env)
    env.calls.clear()
    env.client.get(f"/sshim/sessions/{sid}/state.json")
    with env.cfg.session_factory() as db:
        row = db.get(Session, uuid.UUID(sid))
        assert row is not None
        assert env.calls == [("core-relay-handle", "relay_reverse_socks", row.socks_port)]
        assert env.calls[0][0] != sid


@pytest.mark.parametrize("topology", ["relay_reverse_socks", "relay_sshuttle"])
def test_forward_port_depends_on_topology(env, topology):
    row = SimpleNamespace(params={"relay_mode": "container", "relay_handle": "handle"},
                          topology=topology, socks_port=28395, jump_port=28396)
    with env.app.app_context():
        deps.relay_sides(row)
    assert env.calls[-1] == ("handle", topology, 28395 if topology == "relay_reverse_socks" else 28396)


@pytest.mark.parametrize("params,topology", [
    ({"relay_mode": "external", "relay_handle": "handle"}, "relay_reverse_socks"),
    ({"relay_mode": "container"}, "relay_reverse_socks"),
    ({"relay_mode": "container", "relay_handle": "handle"}, "direct_socks"),
])
def test_external_missing_handle_and_direct_sessions_never_probe(env, params, topology):
    with env.app.app_context():
        assert deps.relay_sides(SimpleNamespace(params=params, topology=topology)) == UNKNOWN
    assert env.calls == []


def test_missing_and_raising_hook_return_unknown(env):
    sid = mint(env)
    env.cfg.extras.pop("exclusive_container_state")
    assert env.client.get(f"/sshim/sessions/{sid}/state.json").json[sid]["operator"] == "unknown"

    def fail(*args, **kwargs):
        raise RuntimeError("collector failed with sensitive internal data")

    env.cfg.extras["exclusive_container_state"] = fail
    response = env.client.get(f"/sshim/sessions/{sid}/state.json")
    assert response.status_code == 200
    assert response.json[sid]["target"] == "unknown"
    assert "sensitive" not in response.get_data(as_text=True)


@pytest.mark.parametrize("role", ["operator", "viewer", None])
def test_other_owner_and_anonymous_do_not_probe_or_discover_session(env, role):
    sid = mint(env)
    env.calls.clear()
    env.actor.id = uuid.uuid7()
    env.actor.role = role
    if role is None:
        env.cfg.extras["current_actor"] = lambda: None
    assert env.client.get("/sshim/state.json").json == {}
    assert env.client.get(f"/sshim/sessions/{sid}/state.json").status_code == 404
    assert env.client.get(f"/sshim/sessions/{uuid.uuid7()}/state.json").status_code == 404
    assert env.calls == []


def test_admin_sees_other_owners_session(env):
    sid = mint(env)
    env.actor.id = uuid.uuid7()
    env.actor.role = "admin"
    assert sid in env.client.get("/sshim/state.json").json
    assert env.client.get(f"/sshim/sessions/{sid}/state.json").status_code == 200


def test_detail_refresh_works_after_list_grace(env):
    sid = mint(env)
    with env.cfg.session_factory() as db:
        row = db.get(Session, uuid.UUID(sid))
        assert row is not None
        row.expires_at = service.now_utc() - timedelta(hours=2)
        db.commit()
    assert env.client.get("/sshim/state.json").json == {}
    response = env.client.get(f"/sshim/sessions/{sid}/state.json")
    assert response.status_code == 200
    assert response.json[sid]["status"] == "expired"


def test_list_and_detail_label_each_independent_fact(env):
    sid = mint(env)
    for url in ["/sshim/", f"/sshim/sessions/{sid}"]:
        html = env.client.get(url).get_data(as_text=True)
        for label in ["Session lifetime", "Relay mode", "Operator side", "Target side"]:
            assert label in html
        assert 'data-side-role="operator"' in html
        assert 'data-side-role="target"' in html
        assert 'class="side side-connected"' in html
        assert 'class="side side-disconnected"' in html
