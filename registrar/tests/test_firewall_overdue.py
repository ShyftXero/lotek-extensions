"""A created node whose firewall action never lands is flagged, and the flag clears when one does."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine, inspect, select, text

from registrar import service
from registrar.db import create_all
from registrar.enums import ServerKind, ServerState
from registrar.models import Server, StagedAction

ENG = uuid.uuid7()
NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
LONG_AGO = datetime(2020, 1, 1)


def _server(db, **kw):
    fields = {"kind": ServerKind.transient, "state": ServerState.active, "name": "box", "provider": "null",
              "provider_ref": "null-1", "engagement_ids": [ENG], "firewall_tag": f"eng-{ENG}",
              "created_at": LONG_AGO}
    row = Server(**(fields | kw))
    db.add(row)
    db.commit()
    return row


def _run(db, verb, args, *, engagement_id=ENG):
    """Stage and approve through the real gate."""
    staged = service.stage(db, verb=verb, args=args, initiator_id=uuid.uuid7(), engagement_id=engagement_id)
    return service.approve(db, staged, confirmer_id=uuid.uuid7(), confirmer_name="appr", is_interactive=True,
                           can_write=True, confirmer_denied=False, is_admin=True)


def _overdue(db, **kw):
    return service.firewall_overdue_ids(db, list(db.scalars(select(Server)).all()), **kw)


def _age_all(db):
    for s in db.scalars(select(Server)).all():
        s.created_at = LONG_AGO
    db.commit()


def test_no_servers_is_an_empty_set(session_factory):
    with session_factory() as db:
        assert _overdue(db) == set()


@pytest.mark.parametrize("age, flagged", [
    (service.FIREWALL_GRACE - timedelta(seconds=1), False),
    (service.FIREWALL_GRACE, True),
])
def test_flag_starts_exactly_at_the_grace_limit(session_factory, age, flagged):
    with session_factory() as db:
        row = _server(db, created_at=(NOW - age).replace(tzinfo=None))
        assert _overdue(db, now=NOW) == ({row.id} if flagged else set())


def test_approved_firewall_clears_the_flag(session_factory):
    with session_factory() as db:
        _run(db, "create_node", {"name": "box", "engagement_id": str(ENG)})
        assert _overdue(db) == set()  # fresh: inside the grace period
        _age_all(db)
        assert len(_overdue(db)) == 1
        _run(db, "set_firewall_rules", {"provider_ref": f"eng-{ENG}", "source": "10.0.0.1/32"})
        assert _overdue(db) == set()


def test_a_node_with_its_own_firewall_is_never_flagged(session_factory, do_api, monkeypatch):
    monkeypatch.setenv("REGISTRAR_DIGITALOCEAN_KEY", "tok")
    args = {"name": "box", "engagement_id": str(ENG),
            "firewall_rules": [{"protocol": "tcp", "port": 22, "source": "10.0.0.1"}]}
    with session_factory() as db:
        for provider in ("null", "digitalocean"):
            service.execute_self_serve(db, verb="create_node", provider=provider, args=args,
                                       engagement_id=ENG, is_interactive=True, can_write=True)
        _age_all(db)
        rows = db.scalars(select(Server)).all()
        assert len(rows) == 2 and all(r.own_firewall_tag.startswith("box-") for r in rows)
        assert _overdue(db) == set()


def test_firewall_applied_before_the_node_counts(session_factory):
    # A provider firewall attaches by tag, so a later node with that tag is covered from its first boot.
    with session_factory() as db:
        _run(db, "set_firewall_rules", {"provider_ref": f"eng-{ENG}", "source": "10.0.0.1/32"})
        _run(db, "create_node", {"name": "box", "engagement_id": str(ENG)})
        _age_all(db)
        assert _overdue(db) == set()


def test_self_served_firewall_clears_the_flag(session_factory):
    # This path writes no staged row, so evidence read from staged actions would miss it.
    with session_factory() as db:
        _server(db)
        service.execute_self_serve(
            db, verb="set_firewall_rules", args={"provider_ref": f"eng-{ENG}", "source": "10.0.0.1/32"},
            engagement_id=ENG, is_interactive=True, can_write=True)
        assert _overdue(db) == set()


def test_untagged_node_stays_flagged_after_the_engagement_firewall(session_factory):
    # Bound to the engagement, but created without its tag: the firewall never reaches this node.
    with session_factory() as db:
        _run(db, "create_node", {"name": "box"})
        _age_all(db)
        _run(db, "set_firewall_rules", {"provider_ref": f"eng-{ENG}", "source": "10.0.0.1/32"})
        assert len(_overdue(db)) == 1


@pytest.mark.parametrize("outcome", ["pending", "rejected", "failed"])
def test_firewall_that_did_not_execute_does_not_clear_the_flag(session_factory, monkeypatch, outcome):
    with session_factory() as db:
        row = _server(db)
        args = {"provider_ref": f"eng-{ENG}", "source": "10.0.0.1/32"}
        if outcome == "failed":
            def boom(*_a, **_k):
                raise NotImplementedError("no firewall API")
            monkeypatch.setattr(service, "_dispatch", boom)
            with pytest.raises(NotImplementedError):
                _run(db, "set_firewall_rules", args)
        else:
            staged = service.stage(db, verb="set_firewall_rules", args=args, initiator_id=uuid.uuid7(),
                                   engagement_id=ENG)
            if outcome == "rejected":
                service.reject(db, staged, rejector_id=uuid.uuid7(), rejector_name="r", is_interactive=True,
                               can_write=True)
        assert _overdue(db) == {row.id}


@pytest.mark.parametrize("other", [
    {"provider": "digitalocean"},
    {"firewall_tag": f"eng-{uuid.uuid7()}"},
])
def test_firewall_of_another_provider_or_engagement_does_not_count(session_factory, other):
    with session_factory() as db:
        row = _server(db, **other)
        _run(db, "set_firewall_rules", {"provider_ref": f"eng-{ENG}", "source": "10.0.0.1/32"})
        assert _overdue(db) == {row.id}


@pytest.mark.parametrize("fields", [
    {"kind": ServerKind.static},
    {"state": ServerState.destroyed},
    {"state": ServerState.missing},
    {"provider_ref": None},
])
def test_rows_that_are_no_live_cloud_node_are_not_flagged(session_factory, fields):
    with session_factory() as db:
        _server(db, **fields)
        assert _overdue(db) == set()


def test_flag_alone_stages_and_destroys_nothing(session_factory):
    # INV-EXT-02: teardown stays a human decision.
    with session_factory() as db:
        row = _server(db)
        assert _overdue(db) == {row.id}
        assert db.scalars(select(StagedAction)).all() == []
        db.refresh(row)
        assert row.state is ServerState.active


def test_both_server_lists_carry_the_flag_and_the_teardown_ref(client, session_factory):
    with session_factory() as db:
        _server(db)
    for path in ("/registrar/api/servers", "/registrar/machine/servers"):
        (row,) = client.get(path).get_json()["servers"]
        assert row["firewall_overdue"] is True
        assert row["provider_ref"] == "null-1"


def test_dashboard_shows_the_warning_only_when_a_server_is_overdue(client, session_factory):
    with session_factory() as db:
        row = _server(db, created_at=datetime.now(UTC))
        assert b"no provider firewall" not in client.get("/registrar/").data
        row.created_at = LONG_AGO
        db.commit()
    page = client.get("/registrar/").data
    assert b"1 server with no provider firewall" in page
    assert b"ref null-1" in page


def test_dashboard_does_not_count_servers_the_caller_cannot_see(client, hooks, session_factory):
    from tests.conftest import FakeUser
    with session_factory() as db:
        _server(db)
    hooks["actor"] = FakeUser(role="operator")
    hooks["visible_engagement_ids"] = {uuid.uuid7()}
    page = client.get("/registrar/").data
    assert b"no provider firewall" not in page
    assert b"null-1" not in page


@pytest.mark.parametrize("column", ["firewall_tag", "own_firewall_tag"])
def test_existing_table_gains_the_tag_column(tmp_path, column):
    engine = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    create_all(engine)
    with engine.begin() as conn:
        conn.execute(text(f"ALTER TABLE registrar_servers DROP COLUMN {column}"))
    create_all(engine)
    assert column in {c["name"] for c in inspect(engine).get_columns("registrar_servers")}


def test_firewall_with_a_null_ref_does_not_clear_untagged_nodes(session_factory):
    # An org-level action may carry ``provider_ref: null``. Its audit reads "ref=None", like a missing tag.
    with session_factory() as db:
        row = _server(db, firewall_tag=None)
        _run(db, "set_firewall_rules", {"provider_ref": None, "source": "10.0.0.1/32"}, engagement_id=None)
        assert _overdue(db) == {row.id}


@pytest.fixture
def named_refs(monkeypatch):
    """A provider whose ref is the node name (like Incus), so a recreated node reuses the old row."""
    def dispatch(verb, provider, args, secrets=None):
        if verb == "create_node":
            return {"node": {"provider_ref": args["name"], "name": args["name"]}}
        return {"destroyed": True}
    monkeypatch.setattr(service, "_dispatch", dispatch)


def _self_serve(db, verb, args, *, engagement_id=ENG):
    return service.execute_self_serve(db, verb=verb, args=args, engagement_id=engagement_id,
                                      is_interactive=True, can_write=True)


@pytest.mark.parametrize("run", [_run, _self_serve])
@pytest.mark.parametrize("gone", [ServerState.destroyed, ServerState.missing])
def test_recreated_node_gets_a_fresh_grace_period(session_factory, named_refs, run, gone):
    with session_factory() as db:
        create = {"name": "box", "engagement_id": str(ENG)}
        run(db, "create_node", create)
        _age_all(db)
        run(db, "destroy_node", {"provider_ref": "box"})
        row = db.scalars(select(Server)).one()
        assert row.destroyed_at is not None
        row.state = gone  # reconcile turns a destroyed row into a missing one
        db.commit()

        run(db, "create_node", create)
        row = db.scalars(select(Server)).one()
        assert _overdue(db) == set()
        assert row.state is ServerState.active
        assert row.destroyed_at is None
        later = datetime.now(UTC) + service.FIREWALL_GRACE
        assert _overdue(db, now=later) == {row.id}


@pytest.mark.parametrize("run", [_run, _self_serve])
@pytest.mark.parametrize("gone", [ServerState.destroyed, ServerState.missing])
def test_reused_ref_belongs_to_the_engagement_that_creates_the_node(
        client, hooks, session_factory, named_refs, run, gone):
    from tests.conftest import FakeUser
    other = uuid.uuid7()
    with session_factory() as db:
        _server(db, provider_ref="box", state=gone, ip="203.0.113.7", role="c2", notes="old notes")
        run(db, "create_node", {"name": "box", "role": "redirector", "engagement_id": str(other)},
            engagement_id=other)
        _age_all(db)
        row = db.scalars(select(Server)).one()
        assert (row.engagement_ids, row.firewall_tag) == ([other], f"eng-{other}")
        assert (row.role, row.ip, row.notes) == ("redirector", None, None)

    hooks["actor"] = FakeUser(role="operator")
    for engagement, names in ((ENG, []), (other, ["box"])):
        hooks["visible_engagement_ids"] = {engagement}
        servers = client.get("/registrar/api/servers").get_json()["servers"]
        assert [s["name"] for s in servers if s["firewall_overdue"]] == names
        assert len(servers) == len(names)

    with session_factory() as db:
        with pytest.raises(service.ApprovalDenied):
            run(db, "destroy_node", {"provider_ref": "box"}, engagement_id=ENG)
        run(db, "destroy_node", {"provider_ref": "box"}, engagement_id=other)
        assert db.scalars(select(Server)).one().state is ServerState.destroyed


@pytest.mark.parametrize("position", [0, 1, None])
def test_reused_ref_drops_every_link_of_a_shared_node(session_factory, named_refs, position):
    # The creating engagement may be one of the old links (it stays, once) or a new one.
    shared = [ENG, uuid.uuid7()]
    creator = uuid.uuid7() if position is None else shared[position]
    with session_factory() as db:
        _server(db, provider_ref="box", state=ServerState.destroyed, engagement_ids=shared)
        _run(db, "create_node", {"name": "box", "engagement_id": str(creator)}, engagement_id=creator)
    with session_factory() as db:
        assert db.scalars(select(Server)).one().engagement_ids == [creator]


def test_unbound_create_under_a_reused_ref_leaves_no_engagement(session_factory, named_refs):
    with session_factory() as db:
        _server(db, provider_ref="box", state=ServerState.destroyed, own_firewall_tag="box-old")
        _run(db, "create_node", {"name": "box"}, engagement_id=None)
        row = db.scalars(select(Server)).one()
        assert (row.engagement_ids, row.firewall_tag, row.own_firewall_tag) == ([], None, None)


def test_create_over_a_live_node_of_another_engagement_does_not_move_it(session_factory, named_refs):
    # The old node is still the one that exists, so it stays with the engagement that owns it.
    other = uuid.uuid7()
    with session_factory() as db:
        _server(db, provider_ref="box", role="c2")
        _run(db, "create_node", {"name": "box", "engagement_id": str(other)}, engagement_id=other)
        row = db.scalars(select(Server)).one()
        assert (row.engagement_ids, row.firewall_tag, row.role) == ([ENG], f"eng-{ENG}", "c2")


def test_create_over_a_live_node_does_not_reset_its_flag(session_factory, named_refs):
    # A create that runs twice reports the same ref again. The node is the one that was there.
    with session_factory() as db:
        row = _server(db, provider_ref="box", firewall_tag=None)
        _run(db, "set_firewall_rules", {"provider_ref": f"eng-{ENG}", "source": "10.0.0.1/32"})
        _run(db, "create_node", {"name": "box", "engagement_id": str(ENG)})
        assert _overdue(db) == {row.id}
