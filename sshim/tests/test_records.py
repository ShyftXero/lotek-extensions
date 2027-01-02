"""Saved commands: the literal text, who may see it, its history, and that saving runs nothing."""
from __future__ import annotations

import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
from flask import Flask
from jinja2 import ChoiceLoader, DictLoader
from sqlalchemy import create_engine, func, select

import sshim
from sshim import models, plan, records, secretbox, service
from sshim.db import create_all, make_session_factory

# Quotes, a backslash, markup and a trailing space: a record must give back exactly this.
TEXT = "ssh -J a@b:22 -i C:\\k -e 'x \"y\"' <b>&amp; -- ops@dmz.example "


def _payload(**kw):
    return {
        "transport": "direct", "client": "ABC Corp", "engagement": "Q3 external", "note": "DMZ\nbastion",
        "inputs": {"anchor_host": "dmz.example", "anchor_port": "22", "autossh": False},
        "commands": [{"label": "You: OpenSSH", "text": TEXT}], **kw,
    }


@pytest.fixture
def env(tmp_path):
    """A mounted app with a relay seam that counts, and an actor the test can change."""
    app = Flask(__name__)
    cfg = sshim.register(app, create_engine("sqlite:///:memory:"), instance_path=tmp_path)
    acquired = []

    def acquire(name, **kw):
        acquired.append(name)
        return {"host": "relay.example", "port": 30022, "ssh_user": "u", "ssh_private_key": "KEY",
                "handle_id": "h"}

    actor = SimpleNamespace(id=uuid.uuid7(), role="operator", can_write=True)
    cfg.extras.update(
        current_actor=lambda: actor, can_write=lambda: actor.can_write, exclusive_container_acquire=acquire
    )

    def count(model):
        with cfg.session_factory() as db:
            return db.scalar(select(func.count()).select_from(model))

    return SimpleNamespace(app=app, client=app.test_client(), actor=actor, acquired=acquired, count=count,
                           session_factory=cfg.session_factory)


def _save(env, **kw) -> str:
    resp = env.client.post("/sshim/commands", json=_payload(**kw))
    assert resp.status_code == 201, resp.text
    return resp.json["url"]


# ── the state boundary ────────────────────────────────────────────────────────

def test_only_relay_creates_a_container_and_a_session(env):
    for transport in records.TRANSPORTS:
        assert env.client.get(f"/sshim/build/{transport}").status_code == 200
        url = _save(env, transport=transport)
        assert env.client.post(url, json=_payload(note="edited")).status_code == 200
    assert env.acquired == [] and env.count(models.Session) == 0 and env.count(models.Profile) == 0

    assert env.client.post("/sshim/mint", data={"rendezvous_host": "x.example"}).status_code == 201
    assert env.acquired == ["sshim-relay"] and env.count(models.Session) == 1


@pytest.mark.parametrize("path", ["/sshim/mint", "/sshim/profiles"])
def test_direct_can_no_longer_be_minted_or_saved_as_a_profile(env, path):
    resp = env.client.post(path, data={"name": "d", "topology": "direct_socks", "anchor_host": "a.example"})
    assert resp.status_code == 400 and "Use the Direct builder" in resp.text
    assert env.acquired == [] and env.count(models.Session) == 0 and env.count(models.Profile) == 0


def test_a_record_has_no_status_and_no_link_to_a_session():
    for table in (models.SavedCommand.__table__, models.CommandRevision.__table__):
        assert not [c.name for c in table.columns if "status" in c.name or "session" in c.name]
        assert {fk.column.table.name for fk in table.foreign_keys} <= {"sshim_saved_commands"}


# ── round trip, recall, tenancy ───────────────────────────────────────────────

def test_a_record_gives_back_the_exact_text(env):
    url = _save(env)
    with env.session_factory() as db:
        row = db.scalars(select(models.SavedCommand)).one()
        assert row.commands == [{"label": "You: OpenSSH", "text": TEXT}]
        assert row.inputs == _payload()["inputs"] and row.owner_id == row.updated_by == env.actor.id
    page = env.client.get(url).text
    assert "&lt;b&gt;&amp;amp; -- ops@dmz.example </pre>" in page, "escaped, and not trimmed"
    assert "dmz.example</dd>" in page and "by you" in page
    assert 'value="dmz.example"' in env.client.get(url + "/edit").text


def test_every_page_renders_inside_a_host_base_that_sets_its_own_names(env):
    """A name set at the top level of lotek's base.html hides a macro of the same name in a page."""
    env.app.jinja_loader = ChoiceLoader([env.app.jinja_loader, DictLoader({"host.html": (
        "{% set who = {'login': 'op'} %}{% set _nav = [] %}{% set _running = 0 %}"
        "HOST {% block content %}{% endblock %}{% block body_extra %}{% endblock %}")})])
    env.app.extensions["sshim"].base_template = "host.html"
    url = _save(env)
    assert env.client.post(url, json=_payload(note="edited")).status_code == 200
    minted = env.client.post("/sshim/mint", data={"rendezvous_host": "x.example"})
    assert minted.status_code == 201 and "HOST" in minted.text
    for path in (url, url + "/edit", "/sshim/commands", "/sshim/build/reverse", "/sshim/build/direct",
                 "/sshim/mint", "/sshim/profiles", "/sshim/"):
        page = env.client.get(path)
        assert page.status_code == 200 and "HOST" in page.text, path
    assert "replaced by you" in env.client.get(url).text


def test_records_are_found_by_client_engagement_and_host(env):
    _save(env)
    _save(env, client="100% Co", engagement="Internal", inputs={"anchor_host": "10.0.0.9"})
    for query, found, hidden in [
        ("client=abc", "ABC Corp", "100% Co"), ("engagement=q3", "ABC Corp", "100% Co"),
        ("host=10.0", "100% Co", "ABC Corp"), ("client=%25", "100% Co", "ABC Corp"),
    ]:
        page = env.client.get(f"/sshim/commands?{query}").text
        assert f">{found}</td>" in page and f">{hidden}</td>" not in page, query
    assert "No saved command matches" in env.client.get("/sshim/commands?client=abc&host=10.0").text


def test_only_the_owner_and_an_admin_reach_a_record(env):
    url = _save(env)
    env.actor.id = uuid.uuid7()
    assert "ABC Corp" not in env.client.get("/sshim/commands?client=abc").text
    assert env.client.get(url).status_code == env.client.get(url + "/edit").status_code == 404
    assert env.client.post(url, json=_payload(note="x")).status_code == 404
    assert env.client.post(url + "/delete").status_code == 404
    assert env.count(models.SavedCommand) == 1
    env.actor.role = "admin"
    assert env.client.get(url).status_code == 200


def test_a_viewer_can_read_but_not_write(env):
    url = _save(env)
    env.actor.can_write = False
    assert env.client.get(url).status_code == 200
    for path in ("/sshim/commands", url, url + "/delete"):
        assert env.client.post(path, json=_payload(note="x")).status_code == 403
    assert env.count(models.SavedCommand) == 1 and env.count(models.CommandRevision) == 0


def test_an_unresolved_identity_cannot_save(env):
    env.actor.id = None
    assert env.client.post("/sshim/commands", json=_payload()).status_code == 403
    assert env.count(models.SavedCommand) == 0


# ── edit, history, delete ─────────────────────────────────────────────────────

def test_an_edit_replaces_the_text_and_keeps_the_old_one(env):
    url, creator = _save(env), env.actor.id
    env.actor.id, env.actor.role = uuid.uuid7(), "admin"
    for host in ("10.0.0.2", "10.0.0.3"):
        edit = _payload(note=host, inputs={"anchor_host": host},
                        commands=[{"label": "c", "text": f"ssh {host}"}])
        assert env.client.post(url, json=edit).status_code == 200
    with env.session_factory() as db:
        row = db.scalars(select(models.SavedCommand)).one()
        assert row.commands[0]["text"] == "ssh 10.0.0.3" and row.target_host == "10.0.0.3"
        assert (row.owner_id, row.updated_by) == (creator, env.actor.id)
        newest, oldest = row.revisions
        assert newest.commands[0]["text"] == "ssh 10.0.0.2"
        assert oldest.commands[0]["text"] == TEXT and oldest.inputs == _payload()["inputs"]
        assert oldest.note == "DMZ\nbastion" and oldest.replaced_by == env.actor.id and oldest.replaced_at
    assert "edited 2 times" in env.client.get("/sshim/commands").text
    assert "ssh 10.0.0.2</pre>" in env.client.get(url).text


def test_a_save_without_a_change_adds_no_history(env):
    url = _save(env)
    assert env.client.post(url, json=_payload(client="ABC Corporation")).status_code == 200
    assert env.count(models.CommandRevision) == 0
    assert "ABC Corporation" in env.client.get(url).text


def test_delete_leaves_nothing_behind(env):
    url = _save(env)
    env.client.post(url, json=_payload(note="x"))
    assert env.count(models.CommandRevision) == 1
    assert env.client.post(url + "/delete").status_code == 302
    assert env.count(models.SavedCommand) == env.count(models.CommandRevision) == 0


# ── refusals ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("change", [
    {"transport": "relay"}, {"transport": None}, {"commands": []}, {"commands": "ssh x"},
    {"commands": [{"label": "c", "text": ""}]}, {"commands": [{"label": "c", "text": "ssh x\nid"}]},
    {"commands": [{"label": "c", "text": "ssh \u202ex"}]}, {"commands": [{"text": "ssh x"}]},
    {"commands": [{"label": "c", "text": "x" * (records.MAX_COMMAND_TEXT + 1)}]},
    {"commands": [{"label": "c", "text": "x"}] * (records.MAX_COMMANDS + 1)},
    {"inputs": None}, {"inputs": {"a": {"b": 1}}}, {"inputs": {"<x>": "1"}},
    {"client": "x" * (models.MAX_NAME + 1)}, {"client": 7}, {"note": "x" * (models.MAX_NOTE + 1)},
])
def test_a_malformed_record_is_refused(env, change):
    resp = env.client.post("/sshim/commands", json=_payload(**change))
    assert resp.status_code == 400 and resp.json["error"]
    assert env.count(models.SavedCommand) == 0


def test_a_body_that_is_not_a_json_object_is_refused(env):
    for kw in ({"data": "x"}, {"json": []}, {"json": None}):
        assert env.client.post("/sshim/commands", **kw).status_code == 400


def test_the_longest_allowed_values_are_kept_whole(env):
    _save(env, client="c" * models.MAX_NAME, note="n" * models.MAX_NOTE,
          commands=[{"label": "c", "text": "x" * records.MAX_COMMAND_TEXT}] * records.MAX_COMMANDS)
    with env.session_factory() as db:
        row = db.scalars(select(models.SavedCommand)).one()
        assert len(row.commands) == records.MAX_COMMANDS
        assert {len(c["text"]) for c in row.commands} == {records.MAX_COMMAND_TEXT}


# ── rows from before Direct was a builder ─────────────────────────────────────

@pytest.fixture
def old_db(tmp_path):
    """A file database as the previous release left it: one row of each topology, in both tables."""
    engine = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    create_all(engine)
    owner, key = uuid.uuid7(), secretbox.key_path(tmp_path)
    with make_session_factory(engine)() as db:
        for topology in ("direct_socks", *plan.TOPOLOGIES):
            prof = plan.Profile(name=f"p-{topology}", topology=topology, rendezvous_host="vps.example",
                                rendezvous_port=22,  # what that release stored for a blank port
                                anchor_host="dmz.example", anchor_port=2222, cidr="192.168.7.0/24")
            service.create_profile(db, prof, owner_id=owner, standalone=False)
            db.add(models.Session(
                owner_id=owner, profile_name=prof.name, topology=topology, socks_port=40001, jump_port=40002,
                expires_at=service.now_utc() + timedelta(minutes=30), ssh_user="pdeadbeef",
                ssh_password=secretbox.seal("s3cret", key_path=key), params=plan.profile_params(prof),
            ))
        db.commit()
    return SimpleNamespace(engine=engine, owner=owner, key=key, path=tmp_path)


def _mount(old_db):
    app = Flask(__name__)
    sshim.register(app, old_db.engine, instance_path=old_db.path)
    return app.test_client()


def test_direct_rows_become_saved_commands_and_nothing_is_lost(old_db):
    _mount(old_db)
    with make_session_factory(old_db.engine)() as db:
        found = {r.inputs["socks_port"]: r for r in db.scalars(select(models.SavedCommand))}
        profile, session = found.pop(1080), found.pop(40001)
        assert not found
        assert {r.transport for r in (profile, session)} == {"direct"}
        assert {r.owner_id for r in (profile, session)} == {old_db.owner}
        assert profile.note == "p-direct_socks" and profile.target_host == "dmz.example"
        assert profile.inputs["anchor_port"] == 2222 and profile.inputs["cidr"] == "192.168.7.0/24"
        assert " -- dmz.example " in profile.commands[0]["text"], "no pinned user, so no user@"
        assert {p.topology for p in db.scalars(select(models.Profile))} == set(plan.TOPOLOGIES)

        # The live session stays, with its password, and the record has the text it was minted with.
        row = db.scalars(select(models.Session).where(models.Session.topology == "direct_socks")).one()
        rendered = service.plan_for(row, secret_key_path=old_db.key)
        assert rendered.session.ssh_password == "s3cret"
        assert {c["label"]: c["text"] for c in session.commands} == rendered.operator
        assert "pdeadbeef@dmz.example" in session.commands[0]["text"]
        assert session.inputs["anchor_user"] == "pdeadbeef" and "s3cret" not in str(session.inputs)


def test_reclassifying_again_adds_nothing_and_a_deleted_record_stays_deleted(old_db):
    client = _mount(old_db)
    factory = make_session_factory(old_db.engine)
    assert records.reclassify_direct(factory) == 0
    with factory() as db:
        for row in db.scalars(select(models.SavedCommand)).all():
            assert client.post(f"/sshim/commands/{row.id}/delete").status_code == 302
    _mount(old_db)
    with factory() as db:
        assert db.scalars(select(models.SavedCommand)).all() == []


def test_a_process_that_loses_the_race_changes_nothing(old_db):
    """Two workers start together. The record keeps the row's id, so the second insert fails whole."""
    factory = make_session_factory(old_db.engine)
    with factory() as db:
        taken = db.scalars(select(models.Profile.id).where(models.Profile.topology == "direct_socks")).one()
        db.add(models.SavedCommand(id=taken, transport="direct", commands=[], inputs={}))
        db.commit()
    assert records.reclassify_direct(factory) == 0
    with factory() as db:
        assert len(db.scalars(select(models.SavedCommand)).all()) == 1
        assert len(db.scalars(select(models.Profile)).all()) == 3


def test_an_unreadable_direct_row_does_not_stop_the_mount(old_db):
    factory = make_session_factory(old_db.engine)
    with factory() as db:
        direct = models.Profile.topology == "direct_socks"
        db.scalars(select(models.Profile).where(direct)).one().anchor_host = None
        db.commit()
    assert _mount(old_db).get("/sshim/profiles").status_code == 200
    with factory() as db:
        assert len(db.scalars(select(models.SavedCommand)).all()) == 1, "the session still moved"
        assert len(db.scalars(select(models.Profile)).all()) == 3, "the bad row is kept, not dropped"


def test_sshuttle_rows_are_relay_with_the_toggle_on_and_keep_their_subnet(old_db):
    client = _mount(old_db)
    assert "<td>Relay + sshuttle</td>" in client.get("/sshim/profiles").text
    mint = client.get("/sshim/mint").text
    assert 'data-topology="relay_sshuttle"' in mint and 'data-cidr="192.168.7.0/24"' in mint
    with make_session_factory(old_db.engine)() as db:
        row = db.scalars(select(models.Session).where(models.Session.topology == "relay_sshuttle")).one()
        text = service.plan_for(row, secret_key_path=old_db.key).operator["sshuttle"]
        assert "sshuttle --dns" in text and "192.168.7.0/24" in text
