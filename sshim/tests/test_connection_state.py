"""Observed connection state: which pivot SIDE the relay sees dialled in (issue #426).

The whole point of this feature is that "active" (the session is alive) is NOT "connected" (a leg is
attached), and that a side is reported connected/disconnected ONLY from a relay observation that NAMES
it. These tests pin both: every acceptance case the issue lists, plus the three ways a surface would lie
if the parsing were sloppy (role-from-count, stale-as-live, unsupported-as-down).

`observed_sides` is PURE (no Flask, no host) so the matrix lives here cheaply. The blueprint-level scope
test proves the /state.json refresh surface carries no credential and honours tenancy.
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from sshim import service
from sshim.service import SIDE_CONNECTED, SIDE_DISCONNECTED, SIDE_UNKNOWN, observed_sides


def sides(payload, **kw):
    return observed_sides(payload, **kw)


# ── the six acceptance cases ────────────────────────────────────────────────

def test_neither_side_connected():
    assert sides({"operator": False, "target": False}) == {
        "operator": SIDE_DISCONNECTED, "target": SIDE_DISCONNECTED
    }


def test_operator_only():
    assert sides({"operator": True, "target": False}) == {
        "operator": SIDE_CONNECTED, "target": SIDE_DISCONNECTED
    }


def test_target_only():
    assert sides({"operator": False, "target": True}) == {
        "operator": SIDE_DISCONNECTED, "target": SIDE_CONNECTED
    }


def test_both_sides():
    assert sides({"operator": True, "target": True}) == {
        "operator": SIDE_CONNECTED, "target": SIDE_CONNECTED
    }


def test_disconnect_reads_as_disconnected_not_unknown():
    """A side the relay saw go DOWN is a verdict (disconnected), distinct from never-observed (unknown).

    The two must not collapse: 'the leg dropped' and 'I cannot see the relay' are different operator
    stories, and only the first means 'nothing is attached right now'."""
    out = sides({"operator": "up", "target": "down"})
    assert out == {"operator": SIDE_CONNECTED, "target": SIDE_DISCONNECTED}
    assert out["target"] != SIDE_UNKNOWN


def test_unknown_when_no_telemetry():
    assert sides(None) == {"operator": SIDE_UNKNOWN, "target": SIDE_UNKNOWN}


# ── the ways a sloppy parse would lie ───────────────────────────────────────

def test_count_alone_is_never_a_role():
    """connected_legs cannot say WHICH leg is up — operator -L and target -R both look like one ssh
    session on the relay. A count-only answer must leave BOTH sides unknown, never guess 'both'."""
    assert sides({"connected_legs": 2}) == {"operator": SIDE_UNKNOWN, "target": SIDE_UNKNOWN}
    assert sides({"connected_legs": 1}) == {"operator": SIDE_UNKNOWN, "target": SIDE_UNKNOWN}
    assert sides({"connected_legs": 0}) == {"operator": SIDE_UNKNOWN, "target": SIDE_UNKNOWN}


def test_unsupported_is_unknown_not_down():
    """A relay that explicitly has no per-side view says so; that must read unknown, not disconnected."""
    assert sides({"supported": False, "operator": True}) == {
        "operator": SIDE_UNKNOWN, "target": SIDE_UNKNOWN
    }


def test_stale_observation_is_unknown():
    now = service.now_utc()
    fresh = {"operator": True, "target": True, "observed_at": now.isoformat()}
    assert sides(fresh, now=now) == {"operator": SIDE_CONNECTED, "target": SIDE_CONNECTED}

    old = {"operator": True, "target": True,
           "observed_at": (now - timedelta(seconds=service.STATE_MAX_AGE_SECONDS + 5)).isoformat()}
    assert sides(old, now=now) == {"operator": SIDE_UNKNOWN, "target": SIDE_UNKNOWN}

    assert sides({"operator": True, "target": True, "stale": True}) == {
        "operator": SIDE_UNKNOWN, "target": SIDE_UNKNOWN
    }


def test_unparseable_timestamp_is_treated_as_stale():
    assert sides({"operator": True, "observed_at": "not-a-date"}) == {
        "operator": SIDE_UNKNOWN, "target": SIDE_UNKNOWN
    }


# ── shape tolerance (like service.relay_dial) ───────────────────────────────

@pytest.mark.parametrize("payload", [
    42, "connected", [], (True, True), object(),
])
def test_non_dict_payloads_are_unknown(payload):
    assert sides(payload) == {"operator": SIDE_UNKNOWN, "target": SIDE_UNKNOWN}


def test_nested_sides_dict_is_read():
    assert sides({"sides": {"operator": True, "target": False}}) == {
        "operator": SIDE_CONNECTED, "target": SIDE_DISCONNECTED
    }


def test_connected_suffix_spelling_is_read():
    assert sides({"operator_connected": True, "target_connected": False}) == {
        "operator": SIDE_CONNECTED, "target": SIDE_DISCONNECTED
    }


def test_one_named_side_leaves_the_other_unknown():
    """A partial observation is honest: a named side is a verdict, an unnamed one stays unknown."""
    assert sides({"operator": True}) == {"operator": SIDE_CONNECTED, "target": SIDE_UNKNOWN}


def test_unknown_string_value_is_unknown_not_down():
    assert sides({"operator": "maybe"}) == {"operator": SIDE_UNKNOWN, "target": SIDE_UNKNOWN}


# ── /state.json refresh surface: tenancy + no credential ────────────────────

@pytest.fixture
def mounted_client(tmp_path):
    """A mounted sshim app whose host actor is a fixed owner, with a per-side telemetry probe injected
    through the same `extras` seam core uses (``cfg.extras.update`` after register, the house pattern).
    One mint, then we read /state.json."""
    import uuid
    from types import SimpleNamespace

    from flask import Flask
    from sqlalchemy import create_engine

    import sshim

    owner = uuid.uuid7()
    app = Flask(__name__)
    app.secret_key = "t"  # noqa: S105 — throwaway test app
    app.config["PROPAGATE_EXCEPTIONS"] = True
    engine = create_engine("sqlite:///:memory:")
    cfg = sshim.register(app, engine, instance_path=str(tmp_path / "inst"))
    cfg.extras.update({
        "current_actor": lambda: SimpleNamespace(id=owner, username="op", role="operator"),
        # Per-side telemetry: operator attached, target not. Named sides, NOT a count. Read live
        # through deps._extras(), so updating cfg.extras is enough (no module-level patch needed).
        "exclusive_container_state": lambda sid: {"operator": True, "target": False},
    })
    with app.test_client() as c:
        yield c, owner


def _mint(client):
    import re
    resp = client.post("/sshim/mint", data={
        "profile_id": "", "topology": "relay_reverse_socks",
        "rendezvous_host": "vps.example", "rendezvous_port": "22",
        "rendezvous_user": "sshim", "ttl_minutes": "30",
    })
    assert resp.status_code in (200, 201), resp.get_data(as_text=True)[:400]
    m = re.search(r"/sshim/sessions/([0-9a-f-]{36})", resp.get_data(as_text=True))
    assert m is not None, "mint response did not link to a session detail page"
    return m.group(1)


def test_state_json_reports_named_sides_and_no_credential(mounted_client):
    client, _owner = mounted_client
    sid = _mint(client)
    body = client.get("/sshim/state.json")
    assert body.status_code == 200
    data = body.get_json()
    assert sid in data
    assert data[sid]["operator"] == SIDE_CONNECTED
    assert data[sid]["target"] == SIDE_DISCONNECTED
    assert data[sid]["status"] == "active"
    # The refresh surface is credential-free, exactly like the list serialiser.
    assert "ssh_password" not in data[sid]
    assert "password" not in body.get_data(as_text=True).lower()


def test_list_renders_both_side_columns(mounted_client):
    client, _owner = mounted_client
    _mint(client)
    html = client.get("/sshim/").get_data(as_text=True)
    assert "Operator" in html and "Target" in html
    assert "data-side-role=\"operator\"" in html
    assert "data-side-role=\"target\"" in html
    # connected/disconnected rendered from the injected per-side probe, not a count.
    assert "side-connected" in html and "side-disconnected" in html
