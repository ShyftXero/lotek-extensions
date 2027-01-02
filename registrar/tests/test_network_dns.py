"""Phase 3 (ext#418): A-record set/swap, public IP rotation, and the DNS repoint that follows it.

Hermetic. The null drivers carry the service tests. A fake libcloud driver with DigitalOcean's reserved-IP
rules (one per droplet, asynchronous, refuses while busy) carries the driver tests.
"""

from __future__ import annotations

import html
import json
import types
import uuid

import pytest
from sqlalchemy import select

from registrar import drivers, service
from registrar.drivers import (
    ComputeDriver,
    IncusCompute,
    LibcloudCompute,
    NodeInfo,
    NullCompute,
    get_compute,
    get_dns,
    tier_of,
)
from registrar.enums import ServerKind, ServerState, Tier
from registrar.models import AuditRecord, DnsRecord, Domain, Server, StagedAction
from tests.conftest import FakeUser

ENG, OTHER, THIRD = uuid.uuid7(), uuid.uuid7(), uuid.uuid7()
INITIATOR, CONFIRMER = uuid.uuid7(), uuid.uuid7()


def _server(db, *, engagement_id=ENG, ip="203.0.113.10", ref="null-a", state=ServerState.active,
            provider="null"):
    row = Server(kind=ServerKind.transient, state=state, name="redir", provider=provider, provider_ref=ref,
                 ip=ip, engagement_id=engagement_id)
    db.add(row)
    db.commit()
    return row


def _domain(db, name="example.com", *, engagement_id=ENG, provider="null"):
    row = Domain(name=name, provider=provider, checked_out_to=engagement_id)
    db.add(row)
    db.commit()
    return row


def _record(db, domain, value="203.0.113.10", name="www", ttl=60):
    row = DnsRecord(domain_id=domain.id, rtype="A", name=name, value=value, ttl=ttl)
    db.add(row)
    db.commit()
    return row


def _link(db, item, *engagement_ids):
    item.engagement_ids = []
    db.flush()  # the old links go first: one pair of item and engagement is unique
    item.engagement_ids = list(engagement_ids)
    db.commit()


def _approve(db, staged, *, is_admin=False, **kw):
    return service.approve(db, staged, confirmer_id=CONFIRMER, confirmer_name="second", is_interactive=True,
                           can_write=True, confirmer_denied=False, is_admin=is_admin, **kw)


def _run(db, verb, args, *, engagement_id=ENG, provider="null", is_admin=False, **kw):
    staged = service.stage(db, verb=verb, provider=provider, args=args, initiator_id=INITIATOR,
                           engagement_id=engagement_id)
    return _approve(db, staged, is_admin=is_admin, **kw)


def _a(**args):
    return {"domain": "example.com", "rtype": "A", "name": "www", **args}


def _records(db):
    return [(r.name, r.value, r.ttl) for r in db.scalars(select(DnsRecord).order_by(DnsRecord.name))]


def _details(db, verb, result="executed"):
    return [a.detail for a in db.scalars(
        select(AuditRecord).where(AuditRecord.verb == verb, AuditRecord.result == result))]


# ── A record: set to a VM or any host, and swap ──────────────────────────────────────────────────────


def test_set_an_a_record_to_a_vm_then_swap_it_to_another_host(session_factory):
    with session_factory() as db:
        server = _server(db)
        _domain(db)
        first = _run(db, "upsert_record", _a(server_id=str(server.id)))
        assert first.detail["record"]["value"] == "203.0.113.10"
        assert first.detail["tracked"] is True
        assert _records(db) == [("www", "203.0.113.10", 300)]

        _run(db, "upsert_record", _a(value="192.0.2.7", ttl=60))
        assert _records(db) == [("www", "192.0.2.7", 60)]  # swapped in place, not a second row
        assert _details(db, "upsert_record") == [
            "domain=example.com name=www A=203.0.113.10", "domain=example.com name=www A=192.0.2.7"]


def test_the_vm_address_is_read_when_the_action_executes(session_factory):
    with session_factory() as db:
        server = _server(db)
        _domain(db)
        staged = service.stage(db, verb="upsert_record", args=_a(server_id=str(server.id)),
                               initiator_id=INITIATOR, engagement_id=ENG)
        server.ip = "198.51.100.9"
        db.commit()
        assert _approve(db, staged).detail["record"]["value"] == "198.51.100.9"


@pytest.mark.parametrize("args", [
    {},                                                         # no target
    {"value": "192.0.2.7", "server_id": str(uuid.uuid7())},     # two targets
    {"value": "host.example.net"},                              # not an address
    {"value": "2001:db8::1"},                                   # not IPv4
    {"server_id": "nope"},
    {"server_id": str(uuid.uuid7())},                           # unknown server
    {"value": "192.0.2.7", "ttl": 0},
    {"value": "192.0.2.7", "ttl": 2**31},
    {"value": "192.0.2.7", "ttl": "soon"},
    {"value": "192.0.2.7", "name": "www.example.com"},          # would become www.example.com.example.com
    {"value": "192.0.2.7", "name": "bad name"},
])
def test_a_malformed_a_record_is_refused_before_it_runs(session_factory, args):
    with session_factory() as db:
        _domain(db)
        staged = service.stage(db, verb="upsert_record", args=_a(**args), initiator_id=INITIATOR,
                               engagement_id=ENG)
        with pytest.raises(service.ApprovalDenied):
            _approve(db, staged)
        assert staged.status == "pending"
        assert _records(db) == []


@pytest.mark.parametrize("name,ttl", [("@", 1), ("*", 2**31 - 1), ("*.dev", 300), ("_x.a-b", 300)])
def test_valid_names_and_ttl_limits_are_accepted(session_factory, name, ttl):
    with session_factory() as db:
        _domain(db)
        _run(db, "upsert_record", _a(value="192.0.2.7", name=name, ttl=ttl))
        assert _records(db) == [(name, "192.0.2.7", ttl)]


def test_a_bound_record_cannot_point_at_another_engagements_server(session_factory):
    with session_factory() as db:
        foreign = _server(db, engagement_id=OTHER)
        _domain(db)
        with pytest.raises(service.ApprovalDenied, match="not tracked for this engagement"):
            _run(db, "upsert_record", _a(server_id=str(foreign.id)))


@pytest.mark.parametrize("state", [ServerState.destroyed, ServerState.missing])
def test_a_record_cannot_point_at_a_gone_server(session_factory, state):
    with session_factory() as db:
        server = _server(db, state=state)
        _domain(db)
        with pytest.raises(service.ApprovalDenied, match=state.value):
            _run(db, "upsert_record", _a(server_id=str(server.id)))


def test_a_blank_address_is_read_from_the_provider_once(session_factory, monkeypatch):
    """DigitalOcean returns from create before the address exists, so the row starts blank."""
    live = types.SimpleNamespace(list_nodes=lambda: [NodeInfo("null-a", "redir", ip="192.0.2.44")])
    with session_factory() as db:
        server = _server(db, ip=None)
        _domain(db)
        with pytest.raises(service.ApprovalDenied, match="no public address yet"):
            _run(db, "upsert_record", _a(server_id=str(server.id)))
        monkeypatch.setattr(service, "get_compute", lambda *a, **k: live)
        _run(db, "upsert_record", _a(server_id=str(server.id)))
        assert server.ip == "192.0.2.44"
        assert _records(db) == [("www", "192.0.2.44", 300)]


def test_a_failed_address_lookup_is_refused_without_the_provider_error(session_factory, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("token dop_v1_secret")

    monkeypatch.setattr(service, "get_compute", boom)
    with session_factory() as db:
        server = _server(db, ip=None)
        _domain(db)
        with pytest.raises(service.ApprovalDenied) as e:
            _run(db, "upsert_record", _a(server_id=str(server.id)))
        assert "secret" not in str(e.value)


def test_an_admin_write_adds_an_unknown_domain_as_org_inventory(session_factory):
    with session_factory() as db:
        _run(db, "upsert_record", _a(domain="New.Example.", value="192.0.2.7"), engagement_id=None,
             is_admin=True)
        domain = db.scalars(select(Domain)).one()
        assert (domain.name, domain.provider, domain.engagement_ids) == ("new.example", "null", [])
        assert _records(db) == [("www", "192.0.2.7", 300)]


def test_a_dry_run_does_not_overwrite_the_record_of_a_live_domain(session_factory):
    with session_factory() as db:
        _record(db, _domain(db, provider="digitalocean"))
        res = _run(db, "upsert_record", _a(value="192.0.2.7"))  # provider "null"
        assert res.detail["tracked"] is False
        assert _records(db) == [("www", "203.0.113.10", 60)]


@pytest.fixture
def live_dns(monkeypatch):
    """DigitalOcean answers from one fake zone. Every other provider name resolves as it really does."""
    live, real = drivers.NullDns(name="digitalocean"), service.get_dns
    monkeypatch.setattr(service, "get_dns",
                        lambda provider, secrets=None: live if provider == "digitalocean" else real(provider))
    return live


@pytest.mark.parametrize("dry_run", ["null", "digitalocaen"])  # an unknown name falls back to the dry run
def test_a_rotation_repoints_live_dns_after_a_dry_run_came_first(session_factory, live_dns, dry_run):
    with session_factory() as db:
        _server(db)
        org = {"engagement_id": None, "is_admin": True}
        _run(db, "upsert_record", _a(value="203.0.113.10"), provider=dry_run, **org)
        _run(db, "upsert_record", _a(value="203.0.113.10", name="only-dry"), provider=dry_run, **org)
        assert db.scalars(select(Domain)).one().provider == "null"
        assert live_dns.list_records("example.com") == []

        res = _run(db, "upsert_record", _a(value="203.0.113.10"), provider="digitalocean", **org)
        assert res.detail["tracked"] is True
        assert db.scalars(select(Domain)).one().provider == "digitalocean"
        assert [r[0] for r in _records(db)] == ["www"]  # "only-dry" never existed at the provider

        res = _run(db, "rotate_ip", {"provider_ref": "null-a"})
        staged = [db.get(StagedAction, uuid.UUID(i)) for i in res.detail["repoint_staged"]]
        assert [s.provider for s in staged] == ["digitalocean"]
        _approve(db, staged[0], is_admin=True)
        assert [(r["name"], r["value"]) for r in live_dns.list_records("example.com")] == [
            ("www", res.detail["rotation"]["ip"])]


def test_a_live_write_takes_over_a_checked_out_dry_run_domain(session_factory, live_dns):
    with session_factory() as db:
        domain = _domain(db)
        _run(db, "upsert_record", _a(value="192.0.2.7"), provider="digitalocean")
        assert (domain.provider, domain.engagement_ids) == ("digitalocean", [ENG])
        _run(db, "upsert_record", _a(value="192.0.2.8"))  # a later dry run does not take it back
        assert domain.provider == "digitalocean"
        assert _records(db) == [("www", "192.0.2.7", 300)]


def test_a_live_write_does_not_take_over_another_live_provider(session_factory, live_dns):
    with session_factory() as db:
        domain = _domain(db, provider="namecom")
        _record(db, domain)
        res = _run(db, "upsert_record", _a(value="192.0.2.7"), provider="digitalocean")
        assert (res.detail["tracked"], domain.provider) == (False, "namecom")
        assert _records(db) == [("www", "203.0.113.10", 60)]


def test_other_record_types_still_pass_and_keep_their_value_out_of_the_audit(session_factory):
    with session_factory() as db:
        _domain(db)
        _run(db, "upsert_record", {"domain": "example.com", "rtype": "TXT", "name": "_acme", "value": "tok"})
        assert _details(db, "upsert_record") == ["domain=example.com"]
        assert _records(db) == []
        with pytest.raises(service.ApprovalDenied, match="only supported for an A record"):
            _run(db, "upsert_record", {"domain": "example.com", "rtype": "TXT", "server_id": "x"})


@pytest.mark.parametrize("target,shown", [
    ({"value": "not-an-address"}, "<invalid>"),
    ({"value": "not-an-address", "rtype": None}, "<invalid>"),  # no type counts as A
    ({"server_id": "not-a-uuid"}, "<invalid>"),
    ({}, "<invalid>"),
    ({"value": "192.0.2.7"}, "192.0.2.7"),
    ({"server_id": str(ENG)}, f"server:{ENG}"),
])
def test_the_audit_shows_an_a_target_only_when_it_is_one(session_factory, target, shown):
    """The staged and the rejected row are written before anything has checked the target."""
    with session_factory() as db:
        staged = service.stage(db, verb="upsert_record", args=_a(**target), initiator_id=INITIATOR,
                               engagement_id=ENG)
        service.reject(db, staged, rejector_id=INITIATOR, rejector_name="first", is_interactive=True,
                       can_write=True)
        for result in ("staged", "rejected"):
            assert _details(db, "upsert_record", result) == [f"domain=example.com name=www A={shown}"]


def test_a_deleted_record_is_no_longer_tracked(session_factory, monkeypatch):
    dns = drivers.NullDns()
    monkeypatch.setattr(service, "get_dns", lambda *a, **k: dns)
    with session_factory() as db:
        _domain(db)
        _run(db, "upsert_record", _a(value="192.0.2.7"))
        keep = _run(db, "upsert_record", _a(value="192.0.2.8", name="keep"))
        gone = next(r for r in dns.list_records("example.com") if r["name"] == "www")
        _run(db, "delete_record", {"domain": "example.com", "record_id": gone["id"]})
        assert _records(db) == [("keep", "192.0.2.8", 300)]
        assert keep.detail["record"]["id"] != gone["id"]


# ── rotate_ip through the gate, then the repoint ─────────────────────────────────────────────────────


def test_rotate_is_confirm_tier():
    assert "rotate_ip" in ComputeDriver.VERBS
    assert tier_of("rotate_ip") is Tier.confirm


def test_rotate_updates_the_server_and_stages_a_repoint_that_a_human_approves(session_factory):
    with session_factory() as db:
        server = _server(db)
        domain = _domain(db)
        _record(db, domain)
        _record(db, domain, name="other", value="192.0.2.1")  # points elsewhere: not repointed
        res = _run(db, "rotate_ip", {"provider_ref": "null-a"})
        new_ip = res.detail["rotation"]["ip"]
        assert new_ip != "203.0.113.10"
        assert server.ip == new_ip
        assert _details(db, "rotate_ip") == [f"ref=null-a old=None new={new_ip} released=True"]

        staged = db.scalars(select(StagedAction).where(StagedAction.status == "pending")).one()
        assert res.detail["repoint_staged"] == [str(staged.id)]
        assert (staged.verb, staged.engagement_id, staged.initiator_id) == ("upsert_record", ENG, INITIATOR)
        # DNS has not moved yet: the repoint is its own outward action.
        assert ("www", "203.0.113.10", 60) in _records(db)

        _approve(db, staged)
        assert _records(db) == [("other", "192.0.2.1", 60), ("www", new_ip, 60)]


def test_a_repoint_is_scoped_to_the_domains_own_checkout(session_factory):
    with session_factory() as db:
        _server(db)
        _record(db, _domain(db, "org.example", engagement_id=None))
        _record(db, _domain(db, "foreign.example", engagement_id=OTHER))
        res = _run(db, "rotate_ip", {"provider_ref": "null-a"})
        staged = [db.get(StagedAction, uuid.UUID(i)) for i in res.detail["repoint_staged"]]
        assert [json.loads(s.args_json)["domain"] for s in staged] == ["org.example"]
        assert staged[0].engagement_id is None
        with pytest.raises(service.ApprovalDenied, match="admin"):
            _approve(db, staged[0])


@pytest.mark.parametrize("server_in,domain_in,bound_to", [
    ([OTHER, ENG], [OTHER, ENG], ENG),      # both share two: the rotation's own engagement wins
    ([ENG, OTHER], [THIRD, OTHER], OTHER),  # shared only through an engagement the rotation did not name
    ([ENG, OTHER], [THIRD], None),          # nothing shared: left alone
])
def test_a_repoint_is_bound_to_an_engagement_that_server_and_domain_share(
        session_factory, server_in, domain_in, bound_to):
    with session_factory() as db:
        server, domain = _server(db), _domain(db)
        _link(db, server, *server_in)
        _link(db, domain, *domain_in)
        _record(db, domain)
        res = _run(db, "rotate_ip", {"provider_ref": "null-a"})
        staged = [db.get(StagedAction, uuid.UUID(i)) for i in res.detail["repoint_staged"]]
        assert [s.engagement_id for s in staged] == ([bound_to] if bound_to else [])
        assert res.detail["repoint_skipped"] == (0 if bound_to else 1)
        for s in staged:
            _approve(db, s)
            assert _records(db) == [("www", server.ip, 60)]


def test_an_admins_unbound_rotation_repoints_a_shared_domain(session_factory):
    with session_factory() as db:
        server, domain = _server(db), _domain(db)
        _link(db, server, ENG, OTHER)
        _link(db, domain, THIRD, OTHER)
        _record(db, domain)
        _run(db, "rotate_ip", {"provider_ref": "null-a"}, engagement_id=None, is_admin=True)
        assert db.scalars(select(StagedAction).where(
            StagedAction.status == "pending")).one().engagement_id == OTHER


def test_rotating_a_shared_server_needs_an_operator_on_all_its_engagements(session_factory):
    with session_factory() as db:
        server = _server(db)
        _link(db, server, ENG, OTHER)
        with pytest.raises(service.ApprovalDenied, match="not an operator"):
            _run(db, "rotate_ip", {"provider_ref": "null-a"}, can_operate_on=lambda eid: eid == ENG)
        assert server.ip == "203.0.113.10"


def test_a_record_may_point_at_a_server_through_any_of_its_engagements(session_factory):
    with session_factory() as db:
        server = _server(db)
        _link(db, server, OTHER, ENG)
        _domain(db)
        _run(db, "upsert_record", _a(server_id=str(server.id)))
        assert [(name, value) for name, value, _ in _records(db)] == [("www", "203.0.113.10")]


def test_rotate_refuses_another_engagements_server(session_factory):
    with session_factory() as db:
        server = _server(db, engagement_id=OTHER)
        with pytest.raises(service.ApprovalDenied, match="cross-engagement"):
            _run(db, "rotate_ip", {"provider_ref": "null-a"})
        assert server.ip == "203.0.113.10"


def test_rotate_refuses_a_traversing_ref(session_factory):
    with session_factory() as db:
        with pytest.raises(service.ApprovalDenied, match="provider_ref"):
            _run(db, "rotate_ip", {"provider_ref": "../x"}, engagement_id=None, is_admin=True)


def test_a_failed_rotation_keeps_the_address_and_stages_nothing(session_factory, monkeypatch):
    def boom(self, ref):
        raise RuntimeError("provider down")

    monkeypatch.setattr(NullCompute, "rotate_ip", boom)
    with session_factory() as db:
        server = _server(db)
        _record(db, _domain(db))
        with pytest.raises(RuntimeError):
            _run(db, "rotate_ip", {"provider_ref": "null-a"})
        assert server.ip == "203.0.113.10"
        assert [s.status for s in db.scalars(select(StagedAction))] == ["failed"]


def test_self_serve_rotation_attributes_the_repoint_to_the_actor(session_factory):
    with session_factory() as db:
        _server(db)
        _record(db, _domain(db))
        service.execute_self_serve(db, verb="rotate_ip", args={"provider_ref": "null-a"}, actor="op",
                                   actor_id=INITIATOR, engagement_id=ENG, is_interactive=True, can_write=True)
        assert db.scalars(select(StagedAction)).one().initiator_id == INITIATOR


def test_a_pat_stages_a_rotation_and_never_runs_it(pat_client, session_factory):
    with session_factory() as db:
        _server(db)
    res = pat_client.post("/registrar/machine/action", json={
        "verb": "rotate_ip", "engagement_id": str(ENG), "args": {"provider_ref": "null-a"}})
    assert res.status_code == 202
    with session_factory() as db:
        assert db.scalars(select(Server)).one().ip == "203.0.113.10"


def test_the_dashboard_announces_the_repoint_and_names_its_target(client, session_factory):
    with session_factory() as db:
        _server(db)
        _record(db, _domain(db))
        sid = service.stage(db, verb="rotate_ip", args={"provider_ref": "null-a"}, initiator_id=INITIATOR,
                            engagement_id=ENG).id
    page = client.post(f"/registrar/staged/{sid}/approve", follow_redirects=True).get_data(as_text=True)
    assert "1 DNS repoint to the new address awaits approval below." in page
    with session_factory() as db:
        ip = db.scalars(select(Server)).one().ip
    assert f'"server_id": "redir ({ip})"' in page


@pytest.mark.parametrize("own,org,expected", [
    (0, 1, ["1 DNS repoint needs an admin&#39;s approval and is not listed below."]),
    (1, 2, ["1 DNS repoint to the new address awaits approval below.",
            "2 DNS repoints need an admin&#39;s approval and are not listed below."]),
])
def test_a_non_admin_is_told_which_repoints_need_an_admin(client, hooks, session_factory, own, org, expected):
    hooks["actor"] = FakeUser(role="operator")
    hooks["visible_engagement_ids"] = {ENG}
    with session_factory() as db:
        _server(db)
        for i in range(own):
            _record(db, _domain(db, f"own{i}.example"))
        for i in range(org):
            _record(db, _domain(db, f"org{i}.example", engagement_id=None))
        sid = service.stage(db, verb="rotate_ip", args={"provider_ref": "null-a"}, initiator_id=INITIATOR,
                            engagement_id=ENG).id
    page = client.post(f"/registrar/staged/{sid}/approve", follow_redirects=True).get_data(as_text=True)
    for sentence in expected:
        assert sentence in page
    assert ("awaits approval below" in page) is bool(own)
    assert "org0.example" not in page
    assert len(client.get("/registrar/api/staged").get_json()["staged"]) == own


def test_an_admin_sees_every_repoint_below(client, hooks, session_factory):
    hooks["visible_engagement_ids"] = {ENG}
    with session_factory() as db:
        _server(db)
        _record(db, _domain(db))
        _record(db, _domain(db, "org.example", engagement_id=None))
        sid = service.stage(db, verb="rotate_ip", args={"provider_ref": "null-a"}, initiator_id=INITIATOR,
                            engagement_id=ENG).id
    page = client.post(f"/registrar/staged/{sid}/approve", follow_redirects=True).get_data(as_text=True)
    assert "2 DNS repoints to the new address await approval below." in page
    assert "not listed below" not in page


def test_the_json_approval_names_the_repoints_that_need_an_admin(client, hooks, session_factory):
    hooks["actor"] = FakeUser(role="operator")
    hooks["visible_engagement_ids"] = {ENG}
    with session_factory() as db:
        _server(db)
        _record(db, _domain(db))
        _record(db, _domain(db, "org.example", engagement_id=None))
        sid = service.stage(db, verb="rotate_ip", args={"provider_ref": "null-a"}, initiator_id=INITIATOR,
                            engagement_id=ENG).id
    detail = client.post(f"/registrar/api/staged/{sid}/approve").get_json()["detail"]
    assert len(detail["repoint_staged"]) == 2
    listed = {s["id"] for s in client.get("/registrar/api/staged").get_json()["staged"]}
    assert set(detail["repoint_needs_admin"]) == set(detail["repoint_staged"]) - listed
    assert len(detail["repoint_needs_admin"]) == 1


# ── the DigitalOcean driver ──────────────────────────────────────────────────────────────────────────


class FakeDigitalOcean:
    """libcloud's DigitalOcean surface, with the provider's rules: one reserved IP per droplet, and a
    change that shows up one listing after it was accepted."""

    def __init__(self, held=()):
        self.node = types.SimpleNamespace(id="42", name="redir", public_ips=["192.0.2.1"], state="running",
                                          extra={"region": "New York 1"})
        self.ips = {a: types.SimpleNamespace(ip_address=a, node_id=42) for a in held}
        self.pending, self.calls, self.refuse = None, [], set()

    def list_nodes(self):
        return [self.node]

    def list_locations(self, ex_available=True):
        return [types.SimpleNamespace(id="ams3", name="Amsterdam 3"),
                types.SimpleNamespace(id="nyc1", name="New York 1")]

    def reboot_node(self, node):
        self.calls.append("reboot")

    def ex_list_floating_ips(self):
        shown = [types.SimpleNamespace(**vars(i)) for i in self.ips.values()]
        if self.pending:
            address, node_id = self.pending
            self.ips[address].node_id, self.pending = node_id, None
        return shown

    def ex_create_floating_ip(self, location):
        self.calls.append(f"create {location.id}")
        self.ips["198.51.100.2"] = types.SimpleNamespace(ip_address="198.51.100.2", node_id=None)
        return self.ips["198.51.100.2"]

    def _change(self, verb, ip, node_id):
        if self.pending or f"{verb} {ip.ip_address}" in self.refuse:
            raise RuntimeError("422 busy")
        if node_id and any(i.node_id == node_id for i in self.ips.values()):
            raise RuntimeError("422 droplet already has a reserved IP")
        self.calls.append(f"{verb} {ip.ip_address}")
        self.pending = (ip.ip_address, node_id)
        return True

    def ex_detach_floating_ip_from_node(self, node, ip):
        return self._change("detach", ip, None)

    def ex_attach_floating_ip_to_node(self, node, ip):
        return self._change("attach", ip, 42)

    def ex_delete_floating_ip(self, ip):
        if f"delete {ip.ip_address}" in self.refuse:
            raise RuntimeError("500")
        self.calls.append(f"delete {ip.ip_address}")
        del self.ips[ip.ip_address]
        return True


@pytest.fixture
def digitalocean(monkeypatch):
    monkeypatch.setattr(drivers.time, "sleep", lambda s: None)

    def make(provider="digitalocean", **kw):
        fake = FakeDigitalOcean(**kw)
        compute = LibcloudCompute.__new__(LibcloudCompute)
        compute._driver, compute._provider, compute.name = fake, provider, provider
        return compute, fake

    return make


def test_the_first_rotation_adds_a_reserved_ip_and_says_the_old_one_stays(digitalocean):
    compute, fake = digitalocean()
    assert compute.rotate_ip("42") == {"provider_ref": "42", "ip": "198.51.100.2", "old_ip": "192.0.2.1",
                                       "released": False}
    assert fake.calls == ["create nyc1", "attach 198.51.100.2"]


def test_a_later_rotation_swaps_the_reserved_ip_and_releases_the_old_one(digitalocean):
    compute, fake = digitalocean(held=["198.51.100.1"])
    assert compute.rotate_ip("42") == {"provider_ref": "42", "ip": "198.51.100.2", "old_ip": "198.51.100.1",
                                       "released": True}
    assert fake.calls == ["create nyc1", "detach 198.51.100.1", "attach 198.51.100.2", "delete 198.51.100.1"]


def test_a_failed_attach_puts_the_old_address_back(digitalocean):
    compute, fake = digitalocean(held=["198.51.100.1"])
    fake.refuse = {"attach 198.51.100.2"}
    with pytest.raises(RuntimeError, match="198.51.100.2 did not reach"):
        compute.rotate_ip("42")
    assert {a: i.node_id for a, i in fake.ips.items()} == {"198.51.100.1": 42}  # and the new one is gone


def test_a_failed_release_is_reported_not_raised(digitalocean):
    compute, fake = digitalocean(held=["198.51.100.1"])
    fake.refuse = {"delete 198.51.100.1"}
    result = compute.rotate_ip("42")
    assert (result["ip"], result["released"]) == ("198.51.100.2", False)


def test_an_unknown_region_stops_before_anything_is_bought(digitalocean):
    compute, fake = digitalocean()
    fake.node.extra["region"] = "Atlantis"
    with pytest.raises(ValueError, match="Atlantis"):
        compute.rotate_ip("42")
    assert fake.calls == []


def test_a_restart_after_a_rotation_reports_the_reserved_ip(digitalocean):
    """Else the inventory would fall back to the address the operator rotated away from."""
    compute, _ = digitalocean(held=["198.51.100.1"])
    assert compute.restart_node("42").ip == "198.51.100.1"


def test_backends_without_an_ip_api_refuse(digitalocean):
    compute, fake = digitalocean(provider="vultr")
    for backend in (compute, IncusCompute()):
        with pytest.raises(NotImplementedError, match=backend.name):
            backend.rotate_ip("42")
    assert fake.calls == []


# ── a rotation never leaves a tracked record behind in silence ───────────────────────────────────────


@pytest.fixture
def droplet(digitalocean, monkeypatch):
    """Droplet 42 with a reserved IP, answering through the service."""
    compute, fake = digitalocean(held=["198.51.100.1"])
    monkeypatch.setattr(service, "get_compute", lambda *a, **k: compute)
    return fake


_ROTATE_42 = {"verb": "rotate_ip", "args": {"provider_ref": "42"}, "provider": "digitalocean",
              "engagement_id": None}


def test_rotating_an_untracked_node_repoints_its_records(session_factory, droplet):
    """A droplet made outside Registrar has no server row. Its released address must not stay in DNS."""
    with session_factory() as db:
        _record(db, _domain(db, engagement_id=None), value="198.51.100.1")
        res = _run(db, is_admin=True, **_ROTATE_42)
        assert res.detail["rotation"]["released"] is True
        [sid] = res.detail["repoint_staged"]
        assert res.detail["repoint_needs_admin"] == [sid]
        server = db.scalars(select(Server)).one()  # now org-level inventory, so the repoint can follow it
        assert (server.kind, server.provider_ref, server.ip, server.engagement_ids) == (
            ServerKind.static, "42", "198.51.100.2", [])

        # Rotated again before anyone approved: the one repoint resolves to the newest address.
        droplet.ips["198.51.100.3"] = types.SimpleNamespace(ip_address="198.51.100.3", node_id=None)
        droplet.ex_create_floating_ip = lambda location: droplet.ips["198.51.100.3"]
        assert _run(db, is_admin=True, **_ROTATE_42).detail["repoint_staged"] == []
        _approve(db, db.get(StagedAction, uuid.UUID(sid)), is_admin=True)
        assert _records(db) == [("www", "198.51.100.3", 60)]


def test_rotating_an_untracked_node_without_records_adds_no_server(session_factory, droplet):
    with session_factory() as db:
        _record(db, _domain(db, engagement_id=None))  # points elsewhere
        res = _run(db, is_admin=True, **_ROTATE_42)
        assert (res.detail["repoint_staged"], res.detail["repoint_skipped"]) == ([], 0)
        assert db.scalars(select(Server)).all() == []


def _left_behind(ref, record, address):
    return (f"rotation of {ref} left the A record {record} on its old address {address}: the domain is "
            "checked out to another engagement")


@pytest.mark.parametrize("tracked", [True, False])
def test_an_org_level_node_reports_the_engagement_record_it_leaves(session_factory, droplet, caplog, tracked):
    with session_factory() as db:
        if tracked:
            _server(db, engagement_id=None, ref="42", provider="digitalocean", ip="198.51.100.1")
        _record(db, _domain(db), value="198.51.100.1")
        res = _run(db, is_admin=True, **_ROTATE_42)
        assert (res.detail["repoint_staged"], res.detail["repoint_skipped"]) == ([], 1)
        assert caplog.messages == [_left_behind("42", "www.example.com", "198.51.100.1")]


def test_the_page_says_a_record_was_left_without_naming_it(client, hooks, session_factory, caplog):
    hooks["actor"] = FakeUser(role="operator")
    hooks["visible_engagement_ids"] = {ENG}
    with session_factory() as db:
        _server(db)
        _record(db, _domain(db, "foreign.example", engagement_id=OTHER))
        sid = service.stage(db, verb="rotate_ip", args={"provider_ref": "null-a"}, initiator_id=INITIATOR,
                            engagement_id=ENG).id
    page = client.post(f"/registrar/staged/{sid}/approve", follow_redirects=True).get_data(as_text=True)
    assert ("1 DNS record still holds the old address and got no repoint. Ask an admin to repoint it: "
            "the server log names it.") in page
    assert "foreign.example" not in page
    assert caplog.messages == [_left_behind("null-a", "www.foreign.example", "203.0.113.10")]


# ── the DNS driver reads the host's token ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("secrets,expected", [({"digitalocean_key": "host"}, "host"), ({}, "env"),
                                              (None, "env")])
def test_libcloud_dns_takes_the_host_secret_before_the_environment(monkeypatch, secrets, expected):
    seen = []
    monkeypatch.setenv("REGISTRAR_DIGITALOCEAN_KEY", "env")
    monkeypatch.setattr(drivers, "_lc_dns_driver", lambda name: lambda key, secret: seen.append(key))
    get_dns("digitalocean", secrets=secrets)
    assert seen == [expected]


def test_the_null_dns_driver_is_still_the_default_and_the_fallback():
    assert get_dns().name == get_dns("unknown").name == "null"


def test_an_approved_dns_write_hands_the_host_secret_to_the_driver(session_factory, monkeypatch):
    seen = {}

    def fake_get_dns(provider, secrets=None):
        seen.update(secrets)
        return drivers.NullDns()

    monkeypatch.setattr(service, "get_dns", fake_get_dns)
    with session_factory() as db:
        _domain(db)
        staged = service.stage(db, verb="upsert_record", args=_a(value="192.0.2.7"), initiator_id=INITIATOR,
                               engagement_id=ENG)
        _approve(db, staged, secrets={"digitalocean_key": "host"})
    assert seen == {"digitalocean_key": "host"}


# ── name.com, with only the HTTP connection replaced ─────────────────────────────────────────────────


@pytest.fixture
def namecom(monkeypatch):
    """name.com holding ``api.records``. A method in ``api.refuse`` gets that status and changes nothing."""
    api = types.SimpleNamespace(records=[], refuse={}, writes=[])

    class Connection:
        def __init__(self, host):
            assert host == "api.name.com"

        def request(self, method, path, body=None, headers=None):
            if method in api.refuse:
                self.answer = api.refuse[method], {"message": "Unauthorized", "details": "token nc_secret"}
                return
            record_id = path.partition("/records/")[2]
            if method == "GET":
                self.answer = 200, {"records": api.records}
                return
            api.writes.append((method, path))
            api.records = [r for r in api.records if str(r["id"]) != record_id]
            self.answer = 200, {}
            if method != "DELETE":
                record = {"id": int(record_id or 8), **json.loads(body)}
                api.records.append(record)
                self.answer = 200, record

        def getresponse(self):
            status, body = self.answer
            return types.SimpleNamespace(status=status, read=lambda: json.dumps(body).encode())

    monkeypatch.setattr(drivers.http.client, "HTTPSConnection", Connection)
    return api


def _live_record(host="www"):
    return {"id": 7, "host": host, "type": "A", "answer": "203.0.113.10", "ttl": 300}


@pytest.mark.parametrize("method,status", [("GET", 401), ("PUT", 400), ("PUT", 500), ("PUT", 302)])
def test_a_repoint_that_namecom_refuses_is_failed_and_keeps_the_record(session_factory, namecom, method,
                                                                       status):
    namecom.records = [_live_record()]
    with session_factory() as db:
        _server(db)
        _record(db, _domain(db, provider="namecom"))
        res = _run(db, "rotate_ip", {"provider_ref": "null-a"})
        staged = db.get(StagedAction, uuid.UUID(res.detail["repoint_staged"][0]))
        namecom.refuse = {method: status}
        with pytest.raises(service.ActionFailed) as e:
            _approve(db, staged)
        assert str(status) in str(e.value.__cause__)
        assert "secret" not in str(e.value) + str(e.value.__cause__)
        assert staged.status == "failed"
        assert _records(db) == [("www", "203.0.113.10", 60)]  # still what live DNS says


def test_a_first_record_that_namecom_refuses_is_not_tracked(session_factory, namecom):
    namecom.refuse = {"POST": 401}
    with session_factory() as db:
        _domain(db, provider="namecom")
        with pytest.raises(service.ActionFailed):
            _run(db, "upsert_record", _a(value="192.0.2.7"), provider="namecom")
        assert _records(db) == []


def test_a_delete_that_namecom_refuses_keeps_the_record_tracked(session_factory, namecom):
    with session_factory() as db:
        _domain(db, provider="namecom")
        _run(db, "upsert_record", _a(value="192.0.2.7"), provider="namecom")
        delete = {"domain": "example.com", "record_id": "8"}
        namecom.refuse = {"DELETE": 401}
        with pytest.raises(service.ActionFailed):
            _run(db, "delete_record", delete, provider="namecom")
        assert _records(db) == [("www", "192.0.2.7", 300)]
        namecom.refuse = {}
        assert _run(db, "delete_record", delete, provider="namecom").detail == {"deleted": True}
        assert _records(db) == []


def test_a_namecom_listing_that_is_refused_is_not_an_empty_zone(namecom):
    namecom.refuse = {"GET": 401}
    with pytest.raises(RuntimeError, match="401"):
        get_dns("namecom").list_records("example.com")


@pytest.mark.parametrize("apex", [{"host": ""}, {"host": "@"}, {}])
def test_a_namecom_apex_record_is_swapped_and_not_doubled(namecom, apex):
    """name.com takes an empty host and ``@`` both as the apex."""
    record = _live_record()
    del record["host"]
    namecom.records = [{**record, **apex}]
    get_dns("namecom").upsert_record("example.com", rtype="A", name="@", value="192.0.2.7")
    assert namecom.writes == [("PUT", "/v4/domains/example.com/records/7")]
    assert [r["answer"] for r in namecom.records] == ["192.0.2.7"]


# One record under another spelling: the apex as "" or "@" or left out, and any letter case.
_SPELLINGS = [
    (rtype, asked, listed)
    for rtype in ("TXT", "MX", "A")
    for asked, listed in [({"name": ""}, ""), ({"name": ""}, "@"), ({"name": None}, "@"), ({}, ""),
                          ({"name": "@"}, ""), ({"name": "@"}, "@"), ({"name": "WWW"}, "www")]
] + [("txt", {"name": ""}, "@"), ("mx", {"name": "www"}, "www")]


def _spelled(rtype, asked):
    """The arguments of one replacing write, and the value it should leave."""
    value = "192.0.2.7" if rtype == "A" else "new.example.net"
    return {"domain": "example.com", "rtype": rtype, "value": value, **asked}, value


@pytest.mark.parametrize("rtype,asked,listed", _SPELLINGS)
def test_namecom_replaces_a_record_under_any_spelling_of_its_name(session_factory, namecom, rtype, asked,
                                                                  listed):
    namecom.records = [{**_live_record(listed), "type": rtype.upper()}]
    args, value = _spelled(rtype, asked)
    with session_factory() as db:
        _domain(db, provider="namecom")
        _run(db, "upsert_record", args, provider="namecom")
    assert namecom.writes == [("PUT", "/v4/domains/example.com/records/7")]
    assert [(r["type"], r["answer"]) for r in namecom.records] == [(rtype.upper(), value)]


def test_namecom_called_directly_takes_an_empty_name_as_the_apex(namecom):
    namecom.records = [_live_record("")]
    get_dns("namecom").upsert_record("example.com", rtype="A", name="", value="192.0.2.7")
    assert [r["answer"] for r in namecom.records] == ["192.0.2.7"]


def test_another_type_or_name_is_still_a_record_of_its_own(namecom):
    namecom.records = [{**_live_record(""), "type": "MX"}]
    dns = get_dns("namecom")
    dns.upsert_record("example.com", rtype="TXT", name="", value="x")
    assert [(r["type"], r["host"]) for r in namecom.records] == [("MX", ""), ("TXT", "@")]


def test_the_dry_run_keeps_one_record_for_every_spelling_of_its_name():
    dns = drivers.NullDns()
    for rtype, name in [("TXT", ""), ("TXT", "@"), ("txt", "@")]:
        dns.upsert_record("example.com", rtype=rtype, name=name, value="x")
    assert [(r["rtype"], r["name"]) for r in dns.list_records("example.com")] == [("TXT", "@")]


# ── what the approver is told when it does not work ──────────────────────────────────────────────────


def _staged_rotation(session_factory, provider):
    with session_factory() as db:
        _server(db, provider=provider)
        return service.stage(db, verb="rotate_ip", provider=provider, args={"provider_ref": "null-a"},
                             initiator_id=INITIATOR, engagement_id=ENG).id


def _status(session_factory, sid):
    with session_factory() as db:
        return db.get(StagedAction, sid).status


@pytest.mark.parametrize("provider", ["vultr", "aws", "azure", "incus"])
def test_an_unsupported_rotation_is_refused_with_its_reason(client, session_factory, provider):
    sid = _staged_rotation(session_factory, provider)
    reason = f"public IP rotation is not supported for provider '{provider}'"
    page = client.post(f"/registrar/staged/{sid}/approve", follow_redirects=True)
    assert page.status_code == 200
    assert reason.replace("'", "&#39;") in page.get_data(as_text=True)
    res = client.post(f"/registrar/api/staged/{sid}/approve")
    assert res.status_code == 403
    assert reason in html.unescape(res.get_data(as_text=True))
    assert _status(session_factory, sid) == "pending"  # refused before the claim, like the other checks


def test_self_serve_refuses_an_unsupported_rotation_before_it_runs(session_factory):
    with session_factory() as db:
        _server(db, provider="vultr")
        with pytest.raises(service.ApprovalDenied, match="not supported for provider 'vultr'"):
            service.execute_self_serve(db, verb="rotate_ip", provider="vultr", is_interactive=True,
                                       args={"provider_ref": "null-a"}, engagement_id=ENG, can_write=True)
        assert db.scalars(select(AuditRecord)).all() == []


@pytest.mark.parametrize("provider,can", [("null", True), ("unknown", True), ("digitalocean", True),
                                          ("vultr", False), ("incus", False)])
def test_which_providers_can_rotate(provider, can):
    assert drivers.can_rotate_ip(provider) is can


@pytest.mark.parametrize("route", ["/registrar/staged/{}/approve", "/registrar/api/staged/{}/approve"])
def test_a_provider_failure_is_told_without_the_providers_text(client, session_factory, monkeypatch, caplog,
                                                               route):
    def boom(self, ref):
        raise RuntimeError("422 token dop_v1_secret")

    monkeypatch.setattr(NullCompute, "rotate_ip", boom)
    sid = _staged_rotation(session_factory, "null")
    res = client.post(route.format(sid), follow_redirects=True)
    text = res.get_data(as_text=True)
    assert res.status_code == (502 if "/api/" in route else 200)
    assert f"The action failed (ref {sid})" in text
    assert "check the provider and the server log" in text
    assert "secret" not in text
    assert str(sid) in caplog.text and "dop_v1_secret" in caplog.text
    assert _status(session_factory, sid) == "failed"


# ── against the real libcloud classes, with only the HTTP call replaced ──────────────────────────────


def _fake_api(monkeypatch, driver, routes):
    """Answer libcloud's requests from ``routes`` and record every write as (method, url, body)."""
    writes = []

    def request(url, params=None, data=None, method="GET", **kw):
        if method != "GET":
            writes.append((method, url, json.loads(data) if data else None))
        status, body = routes(method, url, writes)
        return types.SimpleNamespace(status=status, object=body)

    monkeypatch.setattr(driver.connection, "request", request)
    return writes


def test_the_real_digitalocean_dns_driver_sets_and_swaps_an_a_record(monkeypatch):
    dns = get_dns("digitalocean", secrets={"digitalocean_key": "tok"})
    zone = {"name": "example.com", "ttl": 1800, "zone_file": ""}
    records = []

    def routes(method, url, writes):
        if url == "/v2/domains":
            return 200, {"domains": [zone], "links": {}}
        if method == "GET":
            return 200, {"domain_records": records, "links": {}}
        body = writes[-1][2]
        records[:] = [{"id": 7, "priority": None, "port": None, "weight": None, **body}]
        return 200, {"domain_record": records[0]}

    writes = _fake_api(monkeypatch, dns._driver, routes)
    for value in ("192.0.2.7", "192.0.2.8"):
        out = dns.upsert_record("example.com", rtype="A", name="www", value=value, ttl=60)
        assert (out["id"], out["value"]) == ("7", value)
    assert [(m, u, b["data"], b["ttl"]) for m, u, b in writes] == [
        ("POST", "/v2/domains/example.com/records", "192.0.2.7", 60),
        ("PUT", "/v2/domains/example.com/records/7", "192.0.2.8", 60)]


@pytest.mark.parametrize("rtype,asked,listed", [s for s in _SPELLINGS if s[2]])  # it lists the apex as "@"
def test_the_real_digitalocean_dns_driver_replaces_under_any_spelling(session_factory, monkeypatch, rtype,
                                                                      asked, listed):
    dns = get_dns("digitalocean", secrets={"digitalocean_key": "tok"})
    record = {"id": 7, "type": rtype.upper(), "name": listed, "data": "old", "ttl": 300, "priority": None,
              "port": None, "weight": None}

    def routes(method, url, writes):
        if url == "/v2/domains":
            return 200, {"domains": [{"name": "example.com", "ttl": 1800, "zone_file": ""}], "links": {}}
        if method == "GET":
            return 200, {"domain_records": [record], "links": {}}
        return 200, {"domain_record": {**record, **writes[-1][2]}}

    writes = _fake_api(monkeypatch, dns._driver, routes)
    monkeypatch.setattr(service, "get_dns", lambda provider, secrets=None: dns)
    args, value = _spelled(rtype, asked)
    with session_factory() as db:
        _domain(db, provider="digitalocean")
        _run(db, "upsert_record", args, provider="digitalocean")
    assert [(m, u, b["data"]) for m, u, b in writes] == [
        ("PUT", "/v2/domains/example.com/records/7", value)]


def test_the_real_digitalocean_compute_driver_rotates(monkeypatch):
    monkeypatch.setattr(drivers.time, "sleep", lambda s: None)
    compute = get_compute("digitalocean", secrets={"digitalocean_key": "tok"})
    region = {"slug": "nyc1", "name": "New York 1", "available": True, "features": []}
    droplet = {"id": 42, "name": "redir", "status": "active", "created_at": "2026-01-01T00:00:00Z",
               "region": region, "networks": {"v4": [{"type": "public", "ip_address": "192.0.2.1"}]}}
    ips = {"198.51.100.1": 42}

    def shown(address):
        return {"ip": address, "region": region, "droplet": {"id": 42} if ips[address] else None}

    def routes(method, url, writes):
        if method == "GET":
            return 200, {"droplets": [droplet], "regions": [region], "links": {},
                         "floating_ips": [shown(a) for a in ips]}
        if method == "DELETE":
            del ips[url.rsplit("/", 1)[1]]
            return 204, None
        if url == "/v2/floating_ips":
            ips["198.51.100.2"] = None
            return 202, {"floating_ip": shown("198.51.100.2")}
        ips[url.split("/")[3]] = 42 if writes[-1][2]["type"] == "assign" else None
        return 201, {}

    writes = _fake_api(monkeypatch, compute._driver, routes)
    assert compute.rotate_ip("42") == {"provider_ref": "42", "ip": "198.51.100.2", "old_ip": "198.51.100.1",
                                       "released": True}
    assert ips == {"198.51.100.2": 42}
    assert writes[0] == ("POST", "/v2/floating_ips", {"region": "nyc1"})
