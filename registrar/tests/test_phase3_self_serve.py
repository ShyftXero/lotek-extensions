"""Phase-3 slice 2 — the self-serve gate (amends INV-EXT-02).

An interactive, non-denied operator provisions directly; a PAT/agent (not interactive) or a deny-listed
operator falls back to the two-person staged path, and a deny-listed operator also cannot be the approver.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from registrar import service
from registrar.models import AuditRecord, Server, StagedAction
from registrar.service import ApprovalDenied, execute_self_serve

_VALID_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIexampleblob op@laptop"


def _deny(app, names: str, relay: str = "203.0.113.1"):
    # Also pin fw_relay_host to an IP so the firewall resolves deterministically (no live DNS in a unit test).
    settings = {"provision_deny_operators": names, "fw_relay_host": relay}
    app.extensions["registrar"].extras["extension_setting"] = (
        lambda key, default=None: settings.get(key, default)
    )


# --- execute_self_serve guards (fail fast, before any dispatch) -----------------

def test_execute_self_serve_refuses_non_interactive(session_factory):
    """A PAT/agent (is_interactive False) can never fire — the hard line of the loosening."""
    with session_factory() as db, pytest.raises(ApprovalDenied):
        execute_self_serve(db, verb="create_node", provider="null",
                           args={"name": "x"}, is_interactive=False, can_write=True)


def test_execute_self_serve_requires_write(session_factory):
    with session_factory() as db, pytest.raises(ApprovalDenied):
        execute_self_serve(db, verb="create_node", provider="null",
                           args={"name": "x"}, is_interactive=True, can_write=False)


def test_execute_self_serve_refuses_direct_tier_verb(session_factory):
    """Direct-tier verbs go through execute_direct, not here."""
    with session_factory() as db, pytest.raises(ValueError):
        execute_self_serve(db, verb="get_node", provider="null",
                           args={}, is_interactive=True, can_write=True)


def test_execute_self_serve_refuses_denied_operator(session_factory):
    """Defense in depth: even if a caller forgets the deny-list routing, passing denied=True is refused, so
    a deny-listed operator can never self-fire through a caller bug."""
    with session_factory() as db, pytest.raises(ApprovalDenied):
        execute_self_serve(db, verb="create_node", provider="null", args={"name": "x"},
                           is_interactive=True, can_write=True, denied=True)


def test_execute_self_serve_records_failed_audit_on_dispatch_failure(session_factory, monkeypatch):
    """A provider failure during self-serve is audited ('executing' committed before the call, then
    'failed') and re-raised, and NO server is persisted — a self-serve create can never become a silent,
    invisible, billable orphan (parity with approve's pre-dispatch claim)."""
    def boom(*a, **k):
        raise RuntimeError("provider exploded")

    monkeypatch.setattr(service, "_dispatch", boom)
    with session_factory() as db:
        with pytest.raises(RuntimeError):
            execute_self_serve(db, verb="create_node", provider="null", args={"name": "box"},
                               actor="op", is_interactive=True, can_write=True, is_admin=True)
        results = db.scalars(select(AuditRecord.result)).all()
        assert "executing" in results and "failed" in results  # durable attempt + failure both recorded
        assert db.scalars(select(Server)).all() == []          # nothing persisted on failure


# --- form routing: self-serve vs staged ----------------------------------------

def test_denied_operator_stages_instead_of_firing(app, client, session_factory):
    _deny(app, "tester")  # the conftest default actor username
    r = client.post("/registrar/provision", data={
        "name": "eng-box", "provider": "null", "size": "s-1vcpu-1gb", "region": "nyc1",
        "username": "operator", "ssh_public_key": _VALID_KEY})
    assert r.status_code in (302, 303)
    with session_factory() as db:
        staged = db.scalars(select(StagedAction)).all()
        servers = db.scalars(select(Server)).all()
    assert len(staged) == 1 and staged[0].status == "pending"  # denied -> staged for approval
    assert servers == []                                       # NOT provisioned directly


def test_non_interactive_session_stages(app, client, session_factory, hooks):
    from tests.conftest import install_setting
    install_setting(app, fw_relay_host="203.0.113.1")  # pin relay -> no live DNS
    hooks["is_interactive"] = False  # a non-interactive principal never self-serves
    r = client.post("/registrar/provision", data={
        "name": "eng-box", "provider": "null", "size": "s-1vcpu-1gb", "region": "nyc1",
        "username": "operator", "ssh_public_key": _VALID_KEY})
    assert r.status_code in (302, 303)
    with session_factory() as db:
        staged = db.scalars(select(StagedAction)).all()
        servers = db.scalars(select(Server)).all()
    assert len(staged) == 1  # staged, never fired
    assert servers == []


# --- deny-list also bars approving ---------------------------------------------

def test_denied_confirmer_cannot_approve(session_factory):
    with session_factory() as db:
        initiator = uuid.uuid7()
        staged = service.stage(db, verb="create_node", provider="null",
                               args={"name": "b"}, initiator_id=initiator, engagement_id=None)
        with pytest.raises(ApprovalDenied):
            service.approve(db, staged, confirmer_id=uuid.uuid7(), confirmer_name="intern",
                            is_interactive=True, can_write=True, is_admin=False,
                            confirmer_denied=True)
        db.refresh(staged)
        assert staged.status == "pending"  # the denied approve did not execute or consume the row
