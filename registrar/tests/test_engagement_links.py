"""A server or a domain belongs to any number of engagements (registrar_server_engagements /
registrar_domain_engagements).

Two things must never happen. An operator on one engagement must not change, share or destroy infra that
another engagement also uses. And nobody may learn from shared infra which other engagement uses it.
"""

from __future__ import annotations

import json
import uuid

import pytest
from sqlalchemy import create_engine, inspect, select, text

from registrar import service
from registrar.db import create_all, make_session_factory
from registrar.enums import ServerKind, ServerState
from registrar.models import AuditRecord, Domain, Server, StagedAction
from registrar.service import ApprovalDenied
from tests.conftest import FakeUser, StubActor

A, B, C = uuid.uuid7(), uuid.uuid7(), uuid.uuid7()
API = "/registrar/api"
MACHINE = "/registrar/machine"


@pytest.fixture
def add(session_factory):
    def _add(model, name, *engagements, **kw):
        with session_factory() as db:
            row = model(name=name, provider="null", engagement_ids=list(engagements), **kw)
            db.add(row)
            db.commit()
            return row.id

    return _add


@pytest.fixture
def links(session_factory):
    def _links(model, item_id):
        with session_factory() as db:
            return db.get(model, item_id).engagement_ids

    return _links


def _operator(hooks, *engagements, sees=None):
    hooks["actor"] = FakeUser(role="operator")
    hooks["can_operate_on"] = lambda eid: eid in engagements
    hooks["visible_engagement_ids"] = set(sees if sees is not None else engagements)


def _change(client, kind, item_id, change, engagement_id):
    return client.post(f"/registrar/{kind}/{item_id}/engagements/{change}",
                       data={"engagement_id": str(engagement_id)})


# ── reading ──────────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("seen", [{A}, {B}, {A, B}])
def test_shared_infra_is_visible_through_any_of_its_engagements(add, session_factory, seen):
    add(Server, "redirector", A, B)
    add(Domain, "shared.example", A, B)
    with session_factory() as db:
        for listing in (service.visible_servers, service.visible_domains):
            assert len(listing(db, visible_engagement_ids=seen, is_admin=False)) == 1
            assert listing(db, visible_engagement_ids={C}, is_admin=False) == []


def test_json_lists_name_only_the_engagements_the_caller_may_see(add, client, hooks):
    add(Server, "redirector", A, B)
    add(Domain, "shared.example", A, B)
    _operator(hooks, B)
    hooks["pat_actor"] = StubActor()
    for base in (API, MACHINE):
        for kind, single in (("servers", "engagement_id"), ("domains", "checked_out_to")):
            body = client.get(f"{base}/{kind}")
            row = body.get_json()[kind][0]
            assert row["engagement_ids"] == [str(B)] and row[single] == str(B)
            assert str(A) not in body.get_data(as_text=True)


def test_json_lists_give_every_link_and_keep_the_oldest_as_the_single_one(add, client):
    add(Server, "redirector", A, B)
    add(Server, "unbound")
    rows = {r["name"]: r for r in client.get(f"{API}/servers").get_json()["servers"]}
    assert rows["redirector"]["engagement_ids"] == [str(A), str(B)]
    assert rows["redirector"]["engagement_id"] == str(A)
    assert rows["unbound"]["engagement_ids"] == [] and rows["unbound"]["engagement_id"] is None


def test_pages_hide_an_engagement_the_caller_cannot_see(add, client, hooks):
    sid = add(Server, "redirector", A, B)
    _operator(hooks, B)
    hooks["engagement_summaries"] = [{"id": B, "name": "External", "client_name": "Beta LLC"}]
    for page in ("/registrar/", f"/registrar/servers/{sid}/engagements"):
        body = client.get(page).get_data(as_text=True)
        assert "Beta LLC" in body
        assert str(A) not in body


def test_static_server_stays_admin_only_on_the_ssh_page(add, client, hooks):
    sid = add(Server, "teamserver", A, kind=ServerKind.static)
    _operator(hooks, A)
    assert client.get(f"/registrar/server/{sid}/ssh").status_code == 404
    hooks["actor"] = FakeUser(role="admin")
    assert client.get(f"/registrar/server/{sid}/ssh").status_code == 200


# ── linking ──────────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("kind", "model"), [("servers", Server), ("domains", Domain)])
def test_link_and_unlink_are_saved_and_audited(add, links, client, hooks, audit_log, session_factory,
                                               kind, model):
    item = add(model, "shared.example", A)
    _operator(hooks, A, B)
    assert "notice=" in _change(client, kind, item, "link", B).location
    assert links(model, item) == [A, B]
    assert "notice=" in _change(client, kind, item, "unlink", B).location
    assert links(model, item) == [A]
    with session_factory() as db:
        rows = db.scalars(select(AuditRecord).order_by(AuditRecord.id)).all()
    assert [r.verb for r in rows] == ["link_engagement", "unlink_engagement"]
    assert str(item) in rows[0].detail and str(B) in rows[0].detail
    assert [(e["subject_id"], e["after"]["engagement_id"]) for e in audit_log.events] == [
        (item, str(B)), (item, str(B))]


def test_linking_twice_changes_nothing(add, links, client, hooks, audit_log):
    sid = add(Server, "redirector", A)
    _operator(hooks, A)
    _change(client, "servers", sid, "link", A)
    assert links(Server, sid) == [A]
    assert audit_log.events == []


def test_unlinking_an_engagement_that_is_not_linked_changes_nothing(add, links, client, hooks, audit_log):
    sid = add(Server, "redirector", A)
    _operator(hooks, A, B)
    _change(client, "servers", sid, "unlink", B)
    assert links(Server, sid) == [A]
    assert audit_log.events == []


@pytest.mark.parametrize(("operates_on", "why"), [
    ((A, B), "the target engagement"),
    ((B, C), "an engagement that holds it already"),
])
def test_link_needs_an_operator_on_both_sides(add, links, client, hooks, operates_on, why):
    sid = add(Server, "redirector", A, B)
    _operator(hooks, *operates_on)
    assert "error=" in _change(client, "servers", sid, "link", C).location, why
    assert links(Server, sid) == [A, B]


def test_unlink_needs_an_operator_on_that_engagement(add, links, client, hooks):
    sid = add(Server, "redirector", A, B)
    _operator(hooks, A, sees={A, B})
    assert "error=" in _change(client, "servers", sid, "unlink", B).location
    assert links(Server, sid) == [A, B]


def test_only_an_admin_links_org_level_infra(add, links, session_factory):
    did = add(Domain, "pool.example")
    with session_factory() as db:
        domain = db.get(Domain, did)
        with pytest.raises(ApprovalDenied):
            service.link_engagement(db, domain, A, can_operate_on=lambda _e: True, is_admin=False, actor="x")
        service.link_engagement(db, domain, A, can_operate_on=lambda _e: True, is_admin=True, actor="x")
    assert links(Domain, did) == [A]


def test_a_static_server_cannot_be_linked(add, links, client):
    sid = add(Server, "teamserver", kind=ServerKind.static)
    assert "error=" in _change(client, "servers", sid, "link", A).location
    assert links(Server, sid) == []


def test_the_last_link_of_a_server_stays_and_a_domain_becomes_available(add, links, client):
    sid, did = add(Server, "redirector", A), add(Domain, "shared.example", A)
    assert "error=" in _change(client, "servers", sid, "unlink", A).location
    assert links(Server, sid) == [A]
    assert "notice=" in _change(client, "domains", did, "unlink", A).location
    assert links(Domain, did) == []


# A provider firewall attaches by the tag a node was created with. A row from before the tag was recorded has
# none, though the node may well carry one: that of its first engagement.
TAGS = pytest.mark.parametrize("tag", [f"eng-{A}", None], ids=["recorded", "unknown"])


@TAGS
@pytest.mark.parametrize("state", [ServerState.active, ServerState.missing])
def test_the_engagement_whose_firewall_covers_it_stays(add, links, client, hooks, audit_log, tag, state):
    sid = add(Server, "redirector", A, B, firewall_tag=tag, state=state)
    _operator(hooks, A, B)
    page = client.get(f"/registrar/servers/{sid}/engagements").get_data(as_text=True)
    assert f'aria-label="Remove {A}"' not in page and f'aria-label="Remove {B}"' in page
    assert page.count("its firewall belongs to this engagement") == 1
    assert "firewall" in _change(client, "servers", sid, "unlink", A).location
    assert links(Server, sid) == [A, B]
    assert audit_log.events == []
    assert "notice=" in _change(client, "servers", sid, "unlink", B).location


@TAGS
def test_a_destroyed_server_lets_the_engagement_of_its_firewall_go(add, links, client, tag):
    sid = add(Server, "redirector", A, B, firewall_tag=tag, state=ServerState.destroyed)
    assert "notice=" in _change(client, "servers", sid, "unlink", A).location
    assert links(Server, sid) == [B]


@pytest.mark.parametrize("bad", ["", "not-a-uuid"])
def test_a_missing_or_malformed_engagement_is_refused(add, links, client, bad):
    sid = add(Server, "redirector", A)
    assert "error=" in _change(client, "servers", sid, "link", bad).location
    assert links(Server, sid) == [A]


def test_infra_out_of_scope_is_a_404_and_a_viewer_gets_a_403(add, client, hooks):
    sid = add(Server, "redirector", A)
    _operator(hooks, B)
    assert client.get(f"/registrar/servers/{sid}/engagements").status_code == 404
    assert _change(client, "servers", sid, "link", B).status_code == 404
    _operator(hooks, A)
    hooks["can_write"] = False
    assert client.get(f"/registrar/servers/{sid}/engagements").status_code == 403
    assert _change(client, "servers", sid, "link", A).status_code == 403


def test_page_offers_only_engagements_that_can_be_added_or_removed(add, client, hooks):
    sid = add(Server, "redirector", B, A)
    _operator(hooks, A, C, sees={A, B, C})
    hooks["engagement_summaries"] = [{"id": e, "name": n, "client_name": "Acme"}
                                     for e, n in ((A, "Alpha"), (B, "Bravo"), (C, "Charlie"))]
    body = client.get(f"/registrar/servers/{sid}/engagements").get_data(as_text=True)
    assert 'aria-label="Remove Acme — Alpha"' in body
    assert 'aria-label="Remove Acme — Bravo"' not in body  # seen, but not an operator on it
    assert f'<option value="{C}">' in body
    assert f'<option value="{A}">' not in body             # linked already


@pytest.mark.parametrize("verb", ["link_engagement", "unlink_engagement"])
def test_a_link_change_sent_as_an_action_is_only_staged(add, links, client, verb):
    """Not driver verbs, so ``/action`` treats them like any unknown verb. It must not change a link."""
    sid = add(Server, "redirector", A, B)
    resp = client.post(f"{API}/action", json={"verb": verb})
    assert resp.status_code == 202
    assert links(Server, sid) == [A, B]


# ── acting on shared infra ───────────────────────────────────────────────────────────────────────────


def _run(session_factory, path, *, operates_on, verb, args, provider="null"):
    """Run a confirm-tier verb for engagement A, by approval or by self-serve."""
    def can(eid):
        return eid in operates_on

    with session_factory() as db:
        if path == "self_serve":
            return service.execute_self_serve(db, verb=verb, provider=provider, args=args, engagement_id=A,
                                              is_interactive=True, can_write=True, can_operate_on=can)
        staged = StagedAction(verb=verb, provider=provider, args_json=json.dumps(args),
                              engagement_id=A, initiator_id=uuid.uuid7(), status="pending")
        db.add(staged)
        db.commit()
        return service.approve(db, staged, confirmer_id=uuid.uuid7(), confirmer_name="x", is_interactive=True,
                               can_write=True, confirmer_denied=False, can_operate_on=can)


@pytest.mark.parametrize("path", ["approve", "self_serve"])
@pytest.mark.parametrize(("verb", "args"), [
    ("restart_node", {"provider_ref": "null-shared"}),
    ("upsert_record", {"domain": "shared.example", "name": "www", "value": "203.0.113.9"}),
])
def test_changing_shared_infra_needs_an_operator_on_every_engagement(add, session_factory, path, verb, args):
    add(Server, "redirector", A, B, provider_ref="null-shared", state=ServerState.planned)
    add(Domain, "shared.example", A, B)
    with pytest.raises(ApprovalDenied, match="linked to an engagement you are not an operator on"):
        _run(session_factory, path, operates_on={A}, verb=verb, args=args)
    assert _run(session_factory, path, operates_on={A, B}, verb=verb, args=args).status == "executed"
    if verb == "restart_node":
        with session_factory() as db:
            assert db.scalar(select(Server)).state is ServerState.active


FIREWALL = {"provider_ref": f"eng-{A}", "rules": [
    {"direction": "inbound", "protocol": "tcp", "port": 22, "source": "203.0.113.9/32"}]}


@TAGS
@pytest.mark.parametrize("path", ["approve", "self_serve"])
def test_a_firewall_over_a_shared_server_needs_every_operator(add, session_factory, path, tag):
    add(Server, "own", A, provider_ref="null-own", firewall_tag=f"eng-{A}")
    add(Server, "redirector", A, B, provider_ref="null-shared", firewall_tag=tag)
    with pytest.raises(ApprovalDenied, match="linked to an engagement you are not an operator on"):
        _run(session_factory, path, operates_on={A}, verb="set_firewall_rules", args=FIREWALL)
    done = _run(session_factory, path, operates_on={A, B}, verb="set_firewall_rules", args=FIREWALL)
    assert done.status == "executed"


@pytest.mark.parametrize("path", ["approve", "self_serve"])
@pytest.mark.parametrize("provider", ["null", "digitalocean"])
def test_a_server_with_its_own_firewall_is_still_under_that_of_its_engagement(
        session_factory, client, hooks, links, do_api, monkeypatch, provider, path):
    """The provider adds up both firewalls, so A's still opens ports on the server that B uses too."""
    monkeypatch.setenv("REGISTRAR_DIGITALOCEAN_KEY", "tok")
    _run(session_factory, path, operates_on={A}, verb="create_node", provider=provider,
         args={"name": "redirector", "engagement_id": str(A), "firewall_rules": FIREWALL["rules"]})
    with session_factory() as db:
        server = db.scalars(select(Server)).one()
        sid = server.id
        service.link_engagement(db, server, B, can_operate_on=lambda _e: True, is_admin=False, actor="x")

    with pytest.raises(ApprovalDenied, match="linked to an engagement you are not an operator on"):
        _run(session_factory, path, operates_on={A}, verb="set_firewall_rules", args=FIREWALL,
             provider=provider)
    _operator(hooks, A, B)
    page = client.get(f"/registrar/servers/{sid}/engagements").get_data(as_text=True)
    assert page.count("its firewall belongs to this engagement") == 1
    assert "firewall" in _change(client, "servers", sid, "unlink", A).location
    assert links(Server, sid) == [A, B]
    done = _run(session_factory, path, operates_on={A, B}, verb="set_firewall_rules", args=FIREWALL,
                provider=provider)
    assert done.status == "executed"


def test_the_tag_decides_who_controls_the_firewall_not_the_link(add, session_factory):
    """An admin may tag an org-level node for A and later link it to B alone. A's firewall still covers it."""
    add(Server, "redirector", B, provider_ref="null-shared", firewall_tag=f"eng-{A}")
    with pytest.raises(ApprovalDenied):
        _run(session_factory, "approve", operates_on={A}, verb="set_firewall_rules", args=FIREWALL)


@pytest.mark.parametrize("other", [
    {"firewall_tag": f"eng-{B}"},
    {"firewall_tag": f"eng-{A}", "state": ServerState.destroyed},
])
def test_a_firewall_that_covers_no_shared_server_needs_only_its_own_operator(add, session_factory, other):
    add(Server, "redirector", B, A, provider_ref="null-shared", **other)
    done = _run(session_factory, "approve", operates_on={A}, verb="set_firewall_rules", args=FIREWALL)
    assert done.status == "executed"


# ── upgrading a database from before the link tables ─────────────────────────────────────────────────


def _old_database(engine, server_id, domain_id):
    """The schema as it was: one engagement column on each table, no link tables."""
    create_all(engine)
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE registrar_server_engagements"))
        conn.execute(text("DROP TABLE registrar_domain_engagements"))
        uuid_type = "UUID" if engine.dialect.name == "postgresql" else "CHAR(32)"
        conn.execute(text(f"ALTER TABLE registrar_servers ADD COLUMN engagement_id {uuid_type}"))
        conn.execute(text(f"ALTER TABLE registrar_domains ADD COLUMN checked_out_to {uuid_type}"))
        for row_id, name, eng in ((server_id, "bound", A), (uuid.uuid7(), "unbound", None)):
            conn.execute(text(
                "INSERT INTO registrar_servers (id, kind, state, name, provider, engagement_id, created_at,"
                " updated_at) VALUES (:i, 'transient', 'active', :n, 'null', :e, '2026-01-01', '2026-01-01')"
            ), {"i": row_id.hex, "n": name, "e": eng and eng.hex})
        conn.execute(text(
            "INSERT INTO registrar_domains (id, name, provider, registered, checked_out_to, created_at,"
            " updated_at) VALUES (:i, 'old.example', 'null', true, :e, '2026-01-01', '2026-01-01')"
        ), {"i": domain_id.hex, "e": B.hex})


def check_upgrade(engine):
    server_id, domain_id = uuid.uuid7(), uuid.uuid7()
    _old_database(engine, server_id, domain_id)
    create_all(engine)
    sf = make_session_factory(engine)
    with sf() as db:
        assert {s.name: s.engagement_ids for s in db.scalars(select(Server))} == {"bound": [A], "unbound": []}
        assert db.get(Domain, domain_id).engagement_ids == [B]
        db.get(Domain, domain_id).engagement_ids.remove(B)
        db.commit()
    create_all(engine)  # the next boot must not bring back a link that an operator removed
    with sf() as db:
        assert db.get(Domain, domain_id).engagement_ids == []
        assert db.get(Server, server_id).engagement_ids == [A]
    assert "checked_out_to" in {c["name"] for c in inspect(engine).get_columns("registrar_domains")}


def test_upgrade_moves_the_old_bindings_once(tmp_path):
    check_upgrade(create_engine(f"sqlite:///{tmp_path / 'old.db'}"))


@pytest.mark.parametrize(("model", "alias"), [(Server, "engagement_id"), (Domain, "checked_out_to")])
def test_host_can_still_construct_infra_with_one_engagement(session_factory, model, alias):
    with session_factory() as db:
        db.add_all([model(name="old.example", **{alias: A}), model(name="unbound.example", **{alias: None})])
        db.commit()
    with session_factory() as db:
        assert {r.name: r.engagement_ids for r in db.scalars(select(model))} == {
            "old.example": [A], "unbound.example": []}
