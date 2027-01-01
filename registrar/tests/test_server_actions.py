"""Reboot and destroy from the dashboard: the same gates as provisioning."""

from __future__ import annotations

import uuid

import pytest

from registrar.enums import ServerKind, ServerState
from registrar.models import AuditRecord, Server, StagedAction
from tests.conftest import install_setting

ENG = uuid.uuid4()


@pytest.fixture
def server_id(session_factory):
    with session_factory() as db:
        server = Server(kind=ServerKind.transient, state=ServerState.active, name="edge", provider="null",
                        provider_ref="null-1", ip="203.0.113.10", engagement_id=ENG)
        db.add(server)
        db.commit()
        return server.id


def _state(session_factory, server_id):
    with session_factory() as db:
        return db.get(Server, server_id).state


def test_destroy_runs_and_is_audited(client, session_factory, server_id):
    assert "notice=" in client.post(f"/registrar/server/{server_id}/destroy").location
    assert _state(session_factory, server_id) is ServerState.destroyed
    with session_factory() as db:
        assert [(a.verb, a.result) for a in db.query(AuditRecord).order_by(AuditRecord.at)] == [
            ("destroy_node", "executing"), ("destroy_node", "executed")]
    assert f"{server_id}/destroy" not in client.get("/registrar/").get_data(as_text=True)


def test_a_server_out_of_scope_is_not_there(client, hooks, session_factory, server_id):
    hooks["visible_engagement_ids"] = frozenset({uuid.uuid4()})
    assert client.post(f"/registrar/server/{server_id}/destroy").status_code == 404
    assert _state(session_factory, server_id) is ServerState.active


@pytest.mark.parametrize("denied", [{"can_write": False}, {"can_operate_on": lambda _eid: False}])
def test_a_reader_may_not_act_or_stage(client, hooks, session_factory, server_id, denied):
    hooks.update(denied)
    assert client.post(f"/registrar/server/{server_id}/reboot").status_code == 403
    with session_factory() as db:
        assert db.query(StagedAction).count() == 0


def test_a_denied_operator_stages_it_for_a_second_person(app, client, session_factory, server_id):
    install_setting(app, provision_deny_operators="tester")
    client.post(f"/registrar/server/{server_id}/destroy")
    assert _state(session_factory, server_id) is ServerState.active
    with session_factory() as db:
        staged = db.query(StagedAction).one()
        assert (staged.verb, staged.engagement_id) == ("destroy_node", ENG)


@pytest.mark.parametrize("operates_on_both", [False, True])
@pytest.mark.parametrize("stages", [False, True])
def test_a_shared_server_needs_an_operator_on_every_engagement(app, client, hooks, session_factory, server_id,
                                                               operates_on_both, stages):
    """An operator on the second engagement alone may ask for it, and may not do it."""
    with session_factory() as db:
        db.get(Server, server_id).engagement_ids.append(other := uuid.uuid4())
        db.commit()
    hooks["can_operate_on"] = lambda eid: operates_on_both or eid == other
    if stages:
        install_setting(app, provision_deny_operators="tester")
    location = client.post(f"/registrar/server/{server_id}/destroy").location
    done = operates_on_both and not stages
    assert ("notice=" in location) is (done or stages)
    assert _state(session_factory, server_id) is (ServerState.destroyed if done else ServerState.active)
    with session_factory() as db:
        assert [s.engagement_id for s in db.query(StagedAction)] == (
            [ENG if operates_on_both else other] if stages else [])


def test_an_unconfirmed_destroy_is_not_reported_as_done(client, monkeypatch, session_factory, server_id):
    monkeypatch.setattr("registrar.drivers.NullCompute.destroy_node", lambda _self, _ref: False)
    assert "error=" in client.post(f"/registrar/server/{server_id}/destroy").location
    assert _state(session_factory, server_id) is ServerState.active


def test_a_provider_failure_shows_a_reference_not_the_exception(client, monkeypatch, server_id):
    def boom(_self, _ref):
        raise RuntimeError("token=SECRET")
    monkeypatch.setattr("registrar.drivers.NullCompute.restart_node", boom)
    location = client.post(f"/registrar/server/{server_id}/reboot").location
    assert "error=" in location and "SECRET" not in location


def test_a_token_learns_the_reference_it_needs_to_stage_a_destroy(pat_client, server_id):
    assert pat_client.get("/registrar/machine/servers").json["servers"][0]["provider_ref"] == "null-1"


@pytest.mark.parametrize("state", [ServerState.active, ServerState.planned])
def test_a_late_address_is_filled_in(session_factory, server_id, monkeypatch, state):
    from registrar.drivers import NodeInfo
    from registrar.service import refresh_server_ip
    monkeypatch.setattr("registrar.drivers.NullCompute.list_nodes",
                        lambda _self: [NodeInfo("other", "x", ip="1.1.1.1"),
                                       NodeInfo("null-1", "x", ip="2.2.2.2")])
    with session_factory() as db:
        server = db.get(Server, server_id)
        server.ip, server.state = None, state
        refresh_server_ip(db, server)
        assert server.ip == ("2.2.2.2" if state is ServerState.active else None)
