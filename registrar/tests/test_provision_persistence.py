"""The provision path must end in a visible server row, and the form must stage (never fire).

These cover the two gaps that made provisioning unusable even though the driver + gate existed:
1. ``service.approve`` of a compute verb now reflects the result into ``registrar_servers`` — without
   this an approved ``create_node`` booted a droplet that never appeared in lotek (invisible billable
   orphan, no SSH link).
2. The dashboard ``/provision`` form stages a confirm-tier ``create_node`` (202-equivalent redirect),
   it never provisions inline.
"""

from __future__ import annotations

import json
import uuid

from sqlalchemy import select

from registrar import service
from registrar.enums import ServerKind, ServerState
from registrar.models import Server, StagedAction


def _stage(db, verb, args, initiator, *, provider="null", engagement_id=None):
    row = StagedAction(verb=verb, provider=provider, args_json=json.dumps(args),
                       initiator_id=initiator, engagement_id=engagement_id, status="pending")
    db.add(row)
    db.flush()
    return row


def test_approve_create_node_persists_active_server(session_factory):
    initiator, confirmer = uuid.uuid7(), uuid.uuid7()
    with session_factory() as db:
        staged = _stage(db, "create_node", {"name": "box-1", "role": "redirector"}, initiator)
        db.commit()
        service.approve(db, staged, confirmer_id=confirmer, confirmer_name="appr",
                        is_interactive=True, can_write=True)
        rows = db.scalars(select(Server)).all()
    assert len(rows) == 1
    s = rows[0]
    assert s.name == "box-1"
    assert s.kind is ServerKind.transient
    assert s.state is ServerState.active
    assert s.provider == "null"
    assert s.provider_ref and s.provider_ref.startswith("null-")
    assert s.ip == "203.0.113.10"
    assert s.role == "redirector"


def test_approve_create_node_binds_engagement(session_factory):
    initiator, confirmer, eng = uuid.uuid7(), uuid.uuid7(), uuid.uuid7()
    with session_factory() as db:
        staged = _stage(db, "create_node", {"name": "box-eng"}, initiator, engagement_id=eng)
        db.commit()
        service.approve(db, staged, confirmer_id=confirmer, confirmer_name="appr",
                        is_interactive=True, can_write=True)
        s = db.scalar(select(Server).where(Server.name == "box-eng"))
    assert s.engagement_id == eng


def test_approve_destroy_node_marks_destroyed(session_factory):
    initiator, confirmer = uuid.uuid7(), uuid.uuid7()
    with session_factory() as db:
        db.add(Server(kind=ServerKind.transient, state=ServerState.active, name="box-2",
                      provider="null", provider_ref="null-deadbeef", ip="203.0.113.10"))
        db.commit()
        staged = _stage(db, "destroy_node", {"provider_ref": "null-deadbeef"}, initiator)
        db.commit()
        service.approve(db, staged, confirmer_id=confirmer, confirmer_name="appr",
                        is_interactive=True, can_write=True)
        s = db.scalar(select(Server).where(Server.provider_ref == "null-deadbeef"))
    assert s.state is ServerState.destroyed
    assert s.destroyed_at is not None


def test_provision_form_renders(client):
    r = client.get("/registrar/provision")
    assert r.status_code == 200
    assert b"Provision a server" in r.data
    assert b"ssh_public_key" in r.data


def test_provision_submit_stages_create_node(client, session_factory):
    r = client.post("/registrar/provision", data={
        "name": "eng-box", "provider": "digitalocean", "size": "s-1vcpu-1gb",
        "region": "nyc1", "username": "operator",
    })
    assert r.status_code in (302, 303)  # redirect to dashboard with a notice
    with session_factory() as db:
        staged = db.scalars(select(StagedAction)).all()
        servers = db.scalars(select(Server)).all()
    assert len(staged) == 1
    assert staged[0].verb == "create_node"
    assert staged[0].provider == "digitalocean"
    assert staged[0].status == "pending"
    assert servers == []  # staging must NOT provision inline


def test_provision_submit_requires_name(client, session_factory):
    r = client.post("/registrar/provision", data={"provider": "digitalocean"})
    assert r.status_code in (302, 303)  # redirected back with an error, nothing staged
    with session_factory() as db:
        assert db.scalars(select(StagedAction)).all() == []
