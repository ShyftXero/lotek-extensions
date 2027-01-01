"""The provision path must end in a visible server row.

These cover the two gaps that made provisioning unusable even though the driver + gate existed:
1. ``service.approve`` of a compute verb now reflects the result into ``registrar_servers`` — without
   this an approved ``create_node`` booted a droplet that never appeared in lotek (invisible billable
   orphan, no SSH link).
2. The dashboard ``/provision`` form reaches a server row. Since #451 an interactive, non-denied operator
   self-serves (direct create, no staged row); a denied/non-interactive caller still stages (see
   test_phase3_self_serve.py).
"""

from __future__ import annotations

import json
import uuid

import pytest
from sqlalchemy import select

from registrar import service
from registrar.deps import _LOTEK_ADHOC_ENGAGEMENT_ID
from registrar.enums import ServerKind, ServerState
from registrar.models import Domain, Server, StagedAction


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
        # unbound (org-level) create -> admin approver required
        service.approve(db, staged, confirmer_id=confirmer, confirmer_name="appr",
                        is_interactive=True, can_write=True, confirmer_denied=False, is_admin=True)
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
                        is_interactive=True, can_write=True, confirmer_denied=False)
        s = db.scalar(select(Server).where(Server.name == "box-eng"))
    assert s.engagement_ids == [eng]


def test_persist_destroy_only_when_driver_confirms(session_factory):
    eng = uuid.uuid7()
    with session_factory() as db:
        db.add(Server(kind=ServerKind.transient, state=ServerState.active, name="box-2",
                      provider="null", provider_ref="null-dead", ip="203.0.113.10", engagement_ids=[eng]))
        db.commit()
        # driver did NOT destroy -> inventory state unchanged (not a false "destroyed")
        service._persist_result(db, verb="destroy_node", provider="null",
                                args={"provider_ref": "null-dead"}, result={"destroyed": False},
                                engagement_id=eng)
        assert db.scalar(
            select(Server).where(Server.provider_ref == "null-dead")).state is ServerState.active
        # driver confirmed -> destroyed + timestamped
        service._persist_result(db, verb="destroy_node", provider="null",
                                args={"provider_ref": "null-dead"}, result={"destroyed": True},
                                engagement_id=eng)
        s = db.scalar(select(Server).where(Server.provider_ref == "null-dead"))
    assert s.state is ServerState.destroyed
    assert s.destroyed_at is not None


def test_persist_is_scoped_to_engagement(session_factory):
    eng_a, eng_b = uuid.uuid7(), uuid.uuid7()
    with session_factory() as db:
        db.add(Server(kind=ServerKind.transient, state=ServerState.active, name="other-eng",
                      provider="null", provider_ref="null-x", engagement_ids=[eng_b]))
        db.commit()
        # an action bound to eng_a must never mutate eng_b's server
        service._persist_result(db, verb="destroy_node", provider="null",
                                args={"provider_ref": "null-x"}, result={"destroyed": True},
                                engagement_id=eng_a)
        s = db.scalar(select(Server).where(Server.provider_ref == "null-x"))
    assert s.state is ServerState.active  # untouched across tenancy


def test_approve_refuses_cross_engagement_by_ref_action(session_factory):
    eng_a, eng_b = uuid.uuid7(), uuid.uuid7()
    initiator, confirmer = uuid.uuid7(), uuid.uuid7()
    with session_factory() as db:
        db.add(Server(kind=ServerKind.transient, state=ServerState.active, name="victim",
                      provider="null", provider_ref="null-victim", engagement_ids=[eng_b]))
        db.commit()
        # staged against eng_a but targeting eng_b's droplet ref — must be denied before dispatch
        staged = _stage(db, "destroy_node", {"provider_ref": "null-victim"}, initiator,
                        engagement_id=eng_a)
        db.commit()
        with pytest.raises(service.ApprovalDenied):
            service.approve(db, staged, confirmer_id=confirmer, confirmer_name="appr",
                            is_interactive=True, can_write=True, confirmer_denied=False)
        s = db.scalar(select(Server).where(Server.provider_ref == "null-victim"))
    assert s.state is ServerState.active  # victim never touched


def test_approve_unbound_action_requires_admin(session_factory):
    # An unbound (org-level) action is admin-only to approve; a non-admin confirmer is refused, so it can
    # never be the fail-open path around the engagement scope for a by-ref verb.
    initiator, confirmer = uuid.uuid7(), uuid.uuid7()
    with session_factory() as db:
        staged = _stage(db, "create_node", {"name": "orphan"}, initiator)  # no engagement -> unbound
        db.commit()
        with pytest.raises(service.ApprovalDenied):
            service.approve(db, staged, confirmer_id=confirmer, confirmer_name="appr",
                            is_interactive=True, can_write=True, confirmer_denied=False, is_admin=False)


def test_approve_refuses_cross_engagement_dns_record(session_factory):
    eng_a, eng_b = uuid.uuid7(), uuid.uuid7()
    initiator, confirmer = uuid.uuid7(), uuid.uuid7()
    with session_factory() as db:
        db.add(Domain(name="victim.example", provider="null", engagement_ids=[eng_b]))
        db.commit()
        staged = _stage(db, "delete_record", {"domain": "victim.example", "record_id": "1"},
                        initiator, engagement_id=eng_a)
        db.commit()
        with pytest.raises(service.ApprovalDenied):
            service.approve(db, staged, confirmer_id=confirmer, confirmer_name="appr",
                            is_interactive=True, can_write=True, confirmer_denied=False,
                            can_operate_on=lambda _e: True)
        d = db.scalar(select(Domain).where(Domain.name == "victim.example"))
    assert d.engagement_ids == [eng_b]  # untouched


def test_approve_allows_same_engagement_dns_record(session_factory):
    eng = uuid.uuid7()
    initiator, confirmer = uuid.uuid7(), uuid.uuid7()
    with session_factory() as db:
        db.add(Domain(name="Mine.Example.", provider="null", engagement_ids=[eng]))  # mixed case + dot
        db.commit()
        staged = _stage(db, "upsert_record",
                        {"domain": "mine.example", "rtype": "A", "name": "@", "value": "203.0.113.5"},
                        initiator, engagement_id=eng)
        db.commit()
        res = service.approve(db, staged, confirmer_id=confirmer, confirmer_name="appr",
                              is_interactive=True, can_write=True, confirmer_denied=False,
                            can_operate_on=lambda _e: True)
    assert res.status == "executed"  # normalized name matches the engagement's domain


def test_approve_register_domain_requires_admin(session_factory):
    eng = uuid.uuid7()
    initiator, confirmer = uuid.uuid7(), uuid.uuid7()
    with session_factory() as db:
        staged = _stage(db, "register_domain", {"name": "new.example"}, initiator, engagement_id=eng)
        db.commit()
        with pytest.raises(service.ApprovalDenied):  # bound + operator-ok, but still admin-only
            service.approve(db, staged, confirmer_id=confirmer, confirmer_name="appr",
                            is_interactive=True, can_write=True, confirmer_denied=False,
                            can_operate_on=lambda _e: True,
                            is_admin=False)


def test_approve_refuses_firewall_for_foreign_tag(session_factory):
    eng_a = uuid.uuid7()
    initiator, confirmer = uuid.uuid7(), uuid.uuid7()
    with session_factory() as db:
        staged = _stage(db, "set_firewall_rules",
                        {"provider_ref": f"eng-{uuid.uuid7()}", "source": "10.0.0.1/32"},
                        initiator, engagement_id=eng_a)
        db.commit()
        with pytest.raises(service.ApprovalDenied):
            service.approve(db, staged, confirmer_id=confirmer, confirmer_name="appr",
                            is_interactive=True, can_write=True, confirmer_denied=False,
                            can_operate_on=lambda _e: True)


def test_approve_refuses_create_node_with_foreign_engagement_tag(session_factory):
    eng_a, eng_b = uuid.uuid7(), uuid.uuid7()
    initiator, confirmer = uuid.uuid7(), uuid.uuid7()
    with session_factory() as db:
        staged = _stage(db, "create_node", {"name": "x", "tags": [f"eng-{eng_b}"]},
                        initiator, engagement_id=eng_a)
        db.commit()
        with pytest.raises(service.ApprovalDenied):
            service.approve(db, staged, confirmer_id=confirmer, confirmer_name="appr",
                            is_interactive=True, can_write=True, confirmer_denied=False,
                            can_operate_on=lambda _e: True)


def test_approve_refuses_create_node_with_mismatched_engagement_arg(session_factory):
    eng_a, eng_b = uuid.uuid7(), uuid.uuid7()
    initiator, confirmer = uuid.uuid7(), uuid.uuid7()
    with session_factory() as db:
        staged = _stage(db, "create_node", {"name": "x", "engagement_id": str(eng_b)},
                        initiator, engagement_id=eng_a)
        db.commit()
        with pytest.raises(service.ApprovalDenied):
            service.approve(db, staged, confirmer_id=confirmer, confirmer_name="appr",
                            is_interactive=True, can_write=True, confirmer_denied=False,
                            can_operate_on=lambda _e: True)


def test_approve_refuses_create_node_with_invalid_name(session_factory):
    initiator, confirmer = uuid.uuid7(), uuid.uuid7()
    with session_factory() as db:
        staged = _stage(db, "create_node", {"name": "bad name; rm -rf /"}, initiator)
        db.commit()
        with pytest.raises(service.ApprovalDenied):
            service.approve(db, staged, confirmer_id=confirmer, confirmer_name="appr",
                            is_interactive=True, can_write=True, confirmer_denied=False, is_admin=True)


def test_approve_refuses_delete_record_with_traversal_record_id(session_factory):
    eng = uuid.uuid7()
    initiator, confirmer = uuid.uuid7(), uuid.uuid7()
    with session_factory() as db:
        db.add(Domain(name="mine.example", provider="null", engagement_ids=[eng]))
        db.commit()
        staged = _stage(db, "delete_record", {"domain": "mine.example", "record_id": "../../evil"},
                        initiator, engagement_id=eng)
        db.commit()
        with pytest.raises(service.ApprovalDenied):
            service.approve(db, staged, confirmer_id=confirmer, confirmer_name="appr",
                            is_interactive=True, can_write=True, confirmer_denied=False,
                            can_operate_on=lambda _e: True)


def test_approve_refuses_unbound_delete_record_with_traversal_record_id(session_factory):
    # Unbound (admin) DNS verbs must still pass input hygiene — the check is hoisted ahead of the
    # unbound early-return, so an admin cannot smuggle a path-traversal record_id past it.
    initiator, confirmer = uuid.uuid7(), uuid.uuid7()
    with session_factory() as db:
        staged = _stage(db, "delete_record", {"domain": "example.com", "record_id": "../.."}, initiator)
        db.commit()
        with pytest.raises(service.ApprovalDenied):
            service.approve(db, staged, confirmer_id=confirmer, confirmer_name="appr",
                            is_interactive=True, can_write=True, confirmer_denied=False, is_admin=True)


def test_approve_refuses_unbound_delete_record_with_traversal_domain(session_factory):
    initiator, confirmer = uuid.uuid7(), uuid.uuid7()
    with session_factory() as db:
        staged = _stage(db, "delete_record", {"domain": "evil/../x", "record_id": "abc"}, initiator)
        db.commit()
        with pytest.raises(service.ApprovalDenied):
            service.approve(db, staged, confirmer_id=confirmer, confirmer_name="appr",
                            is_interactive=True, can_write=True, confirmer_denied=False, is_admin=True)


def test_visible_servers_surfaces_unbound_transient_to_admin_only(session_factory):
    # An unbound (org-level) transient droplet must be visible to an admin and hidden from a plain
    # operator — never invisible to everyone. Mounted lotek always passes a concrete frozenset, never None.
    eng = uuid.uuid7()
    with session_factory() as db:
        db.add(Server(provider="digitalocean", provider_ref="do-unbound", name="orphan",
                      state=ServerState.active, engagement_ids=[]))  # kind defaults to transient
        db.commit()
        admin_view = service.visible_servers(db, visible_engagement_ids=frozenset({eng}), is_admin=True)
        op_view = service.visible_servers(db, visible_engagement_ids=frozenset({eng}), is_admin=False)
    assert any(s.provider_ref == "do-unbound" for s in admin_view)
    assert not any(s.provider_ref == "do-unbound" for s in op_view)


def test_approve_dispatch_failure_marks_failed_and_blocks_reapprove(session_factory, monkeypatch):
    # The row is claimed (pending->executing) and committed BEFORE the provider side-effect, so a failed
    # dispatch leaves a non-re-approvable 'failed' row — never a pending row that re-provisions on retry.
    initiator, confirmer = uuid.uuid7(), uuid.uuid7()

    def boom(*a, **k):
        raise RuntimeError("provider exploded")

    monkeypatch.setattr(service, "_dispatch", boom)
    with session_factory() as db:
        staged = _stage(db, "create_node", {"name": "box"}, initiator)
        db.commit()
        with pytest.raises(RuntimeError):
            service.approve(db, staged, confirmer_id=confirmer, confirmer_name="appr",
                            is_interactive=True, can_write=True, confirmer_denied=False, is_admin=True)
        db.refresh(staged)
        assert staged.status == "failed"
        assert db.scalars(select(Server)).all() == []  # nothing persisted on failure
        with pytest.raises(service.ConfirmationRequired):
            service.approve(db, staged, confirmer_id=confirmer, confirmer_name="appr",
                            is_interactive=True, can_write=True, confirmer_denied=False, is_admin=True)


def test_approve_upload_ssh_key_requires_admin(session_factory):
    # upload_ssh_key mutates the shared cloud account (org-level) -> admin approver only, even when bound.
    eng = uuid.uuid7()
    initiator, confirmer = uuid.uuid7(), uuid.uuid7()
    with session_factory() as db:
        staged = _stage(db, "upload_ssh_key", {"name": "k", "public_key": "ssh-ed25519 AAAA"},
                        initiator, engagement_id=eng)
        db.commit()
        with pytest.raises(service.ApprovalDenied):
            service.approve(db, staged, confirmer_id=confirmer, confirmer_name="appr",
                            is_interactive=True, can_write=True, confirmer_denied=False,
                            can_operate_on=lambda _e: True)


def test_execute_direct_rejects_traversal_domain_on_list_records(session_factory):
    # Direct-tier reads go through the same path-segment hygiene as the confirm gate.
    with session_factory() as db:
        with pytest.raises(ValueError):
            service.execute_direct(db, verb="list_records", provider="null",
                                   args={"domain": "evil/../x"})


def test_execute_direct_rejects_traversal_provider_ref_on_get_node(session_factory):
    # Assert the SPECIFIC hygiene error (not the unknown-verb ValueError get_node would raise anyway), so
    # the test genuinely proves the provider_ref guard fired before dispatch.
    with session_factory() as db:
        with pytest.raises(ValueError, match="provider_ref"):
            service.execute_direct(db, verb="get_node", provider="null",
                                   args={"provider_ref": "../../x"})


def test_approve_rejects_unbound_node_verb_with_bad_provider_ref(session_factory):
    # An unbound (admin) by-ref node verb must still pass provider_ref hygiene — the check is hoisted
    # ahead of the unbound early-return, mirroring the DNS case.
    initiator, confirmer = uuid.uuid7(), uuid.uuid7()
    with session_factory() as db:
        staged = _stage(db, "destroy_node", {"provider_ref": "../evil"}, initiator)
        db.commit()
        with pytest.raises(service.ApprovalDenied):
            service.approve(db, staged, confirmer_id=confirmer, confirmer_name="appr",
                            is_interactive=True, can_write=True, confirmer_denied=False, is_admin=True)


def test_provision_form_renders(app, client):
    from tests.conftest import install_setting
    install_setting(app, fw_relay_host="203.0.113.1")  # pin: no live DNS in a unit test
    r = client.get("/registrar/provision?provider=null")  # null catalog -> no network probe
    assert r.status_code == 200
    assert b"Provision a server" in r.data
    assert b"ssh_public_key" in r.data


_VALID_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIexampleblob op@laptop"


def test_provision_submit_self_serve_creates_directly(app, client, session_factory):
    # The default actor is interactive + admin + not on the deny-list -> self-serve (#451): the form
    # provisions DIRECTLY, with no staged row. The null dry-run provider executes with no egress.
    from tests.conftest import install_setting
    install_setting(app, fw_relay_host="203.0.113.1")  # pin relay -> deterministic firewall, no live DNS
    r = client.post("/registrar/provision", data={
        "name": "eng-box", "provider": "null", "size": "s-1vcpu-1gb",
        "region": "nyc1", "username": "operator", "ssh_public_key": _VALID_KEY,
    })
    assert r.status_code in (302, 303)  # redirect to dashboard with a notice
    with session_factory() as db:
        staged = db.scalars(select(StagedAction)).all()
        servers = db.scalars(select(Server)).all()
    assert staged == []        # self-serve does NOT stage
    assert len(servers) == 1   # it provisioned inline
    # No engagement was chosen -> the server defaults to the lotek-adhoc engagement (always associated).
    assert servers[0].engagement_ids == [_LOTEK_ADHOC_ENGAGEMENT_ID]


def test_provision_submit_requires_name(app, client, session_factory):
    # Sticky form: a validation failure RE-RENDERS the form (HTTP 400) with the values preserved and an
    # inline error, instead of redirecting and wiping everything (the P0 form-wipe fix).
    from tests.conftest import install_setting
    install_setting(app, fw_relay_host="203.0.113.1")
    r = client.post("/registrar/provision",
                    data={"provider": "null", "ssh_public_key": _VALID_KEY})
    assert r.status_code == 400
    assert b"server name is required" in r.data          # inline error shown
    assert _VALID_KEY.encode() in r.data                 # the pasted key is preserved, not wiped
    with session_factory() as db:
        assert db.scalars(select(StagedAction)).all() == []
        assert db.scalars(select(Server)).all() == []


def test_provision_submit_requires_valid_ssh_key(app, client, session_factory):
    # missing key -> rejected (fail-open guard: no key means no cloud-init/ufw baseline)
    from tests.conftest import install_setting
    install_setting(app, fw_relay_host="203.0.113.1")
    r = client.post("/registrar/provision", data={"name": "no-key", "provider": "null"})
    assert r.status_code == 400
    assert b"no-key" in r.data  # the name is preserved on re-render
    # malformed key -> rejected
    r = client.post("/registrar/provision", data={
        "name": "bad-key", "provider": "null", "ssh_public_key": "not a key\nruncmd: evil"})
    assert r.status_code == 400
    with session_factory() as db:
        assert db.scalars(select(StagedAction)).all() == []
        assert db.scalars(select(Server)).all() == []
