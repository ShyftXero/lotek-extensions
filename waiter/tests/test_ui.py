"""The operator surface: who gets in, what it refuses, and how evidence leaves."""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from conftest import record
from sqlalchemy import event

from waiter import blueprint

HOSTILE = "<script>alert(1)</script>\"'><img src=x onerror=alert(1)>"


def _events(text: str) -> list[tuple[str, Any]]:
    found = []
    for block in text.split("\n\n"):
        fields = dict(line.split(": ", 1) for line in block.splitlines() if ": " in line and line[0] != ":")
        if "event" in fields:
            found.append((fields["event"], json.loads(fields["data"])))
    return found


@pytest.fixture
def stored(operator, client, fake_client):
    """A stopped session with three interactions, the first of them hostile."""
    session_id = operator.collecting()
    fake_client.feed(record(**{"raw-request": HOSTILE, "full-id": HOSTILE, "remote-address": HOSTILE}))
    fake_client.feed(record())
    fake_client.feed("cut off {")
    operator.until(session_id, lambda row: row.stored_count == 3)
    client.post(f"/waiter/sessions/{session_id}/stop")
    operator.until(session_id, lambda row: row.state == "stopped")
    return session_id


def _every_route(app, session_id, interaction_id):
    with app.test_request_context():
        for rule in app.url_map.iter_rules():
            if rule.endpoint.startswith("waiter."):
                values = {"session_id": session_id, "interaction_id": interaction_id, "filename": "waiter.js"}
                path = app.url_for(rule.endpoint, **{k: v for k, v in values.items() if k in rule.arguments})
                yield ("POST" if "POST" in rule.methods else "GET"), path


@pytest.mark.parametrize("who,status", [
    ("nobody", 401), ("viewer", 403), ("no host", 401), ("no role hook", 403),
])
def test_no_route_opens_for_anyone_but_an_operator(app, cfg, client, host, operator, stored, who, status):
    interaction_id = operator.interactions(stored)[0].id
    if who == "nobody":
        host.user = None
    elif who == "viewer":
        host.operator = False
    elif who == "no host":
        cfg.extras.clear()
    else:
        del cfg.extras["can_write"]
    routes = list(_every_route(app, stored, interaction_id))
    assert len(routes) == 11
    for method, path in routes:
        assert client.open(path, method=method).status_code == status, path


def test_one_operator_controls_the_session_of_another(client, host, operator):
    session_id = operator.collecting()
    host.user.id, host.user.username = uuid.uuid7(), "bob"
    assert client.get("/waiter/sessions.json").json[0]["created_by"] == "alice"
    client.post(f"/waiter/sessions/{session_id}/stop")
    assert operator.session(session_id).state == "stopping"


def test_private_mode_is_off_with_its_reason_and_never_becomes_public(client):
    page = client.get("/waiter/").text
    assert 'value="private" disabled' in page and "offers no private capture hosting" in page
    reply = client.post("/waiter/sessions", data={"mode": "private", "server": "oast.me"})
    assert reply.status_code == 409 and "offers no private capture hosting" in reply.text
    assert client.get("/waiter/sessions.json").json == []


@pytest.mark.parametrize("data", [
    {"mode": "public", "server": "evil.example"}, {"mode": "public"}, {"server": "oast.me"}, {},
])
def test_a_start_names_a_mode_and_a_listed_server(client, data):
    assert client.post("/waiter/sessions", data=data).status_code == 409
    assert client.get("/waiter/sessions.json").json == []


def test_the_active_limit_refuses_the_next_start_and_a_stopped_session_frees_it(client, host, operator):
    host.settings["max_active_sessions"] = 1
    first = operator.start()
    reply = client.post("/waiter/sessions", data={"mode": "public", "server": "oast.me"})
    assert reply.status_code == 409 and "the limit is 1" in reply.text
    client.post(f"/waiter/sessions/{first}/stop")
    operator.until(first, lambda row: row.ended_at)
    operator.start()


def test_webhook_site_is_only_a_link(client):
    page = client.get("/waiter/").text
    assert page.count("https://webhook.site/") == 1
    assert '<a href="https://webhook.site/" target="_blank" rel="noopener noreferrer">' in page


def test_the_stream_replays_after_the_cursor_and_ends_with_the_session(client, stored):
    events = _events(client.get(f"/waiter/sessions/{stored}/stream").text)
    assert [name for name, _ in events] == ["status", "interactions", "end"]
    assert [row["seq"] for row in events[1][1]] == [1, 2, 3]
    later = _events(client.get(f"/waiter/sessions/{stored}/stream", headers={"Last-Event-ID": "2"}).text)
    assert [row["seq"] for row in later[1][1]] == [3]
    bad = client.get(f"/waiter/sessions/{stored}/stream", headers={"Last-Event-ID": "x"})
    assert bad.status_code == 400


def test_the_live_list_never_loads_the_raw_records(client, cfg, stored):
    """One batch holds 200 interactions, and each record may hold 4 MiB."""
    statements: list[str] = []
    event.listen(cfg.engine, "before_cursor_execute", lambda *args: statements.append(args[2]))
    events = _events(client.get(f"/waiter/sessions/{stored}/stream").text)
    assert len(events[1][1]) == 3
    reads = [text for text in statements if "FROM waiter_interactions" in text]
    assert reads and not [text for text in reads if "waiter_interactions.raw" in text]


def test_the_stream_sends_what_arrives_while_it_is_open(client, operator, fake_client, monkeypatch):
    session_id = operator.collecting()

    def arrive(_seconds):
        fake_client.feed(record())
        operator.until(session_id, lambda row: row.stored_count)
        monkeypatch.setattr(blueprint, "STREAM_SECONDS", 0)

    monkeypatch.setattr(blueprint.time, "sleep", arrive)
    stream = client.get(f"/waiter/sessions/{session_id}/stream").response
    text = ""
    for chunk in stream:
        text += chunk.decode()
        if "event: interactions" in text:
            break
    names = [name for name, _ in _events(text)]
    assert names[0] == "status" and names[-1] == "interactions"


def test_a_stream_ends_by_itself_so_that_access_is_checked_again(client, operator, monkeypatch):
    session_id = operator.collecting()
    monkeypatch.setattr(blueprint, "STREAM_SECONDS", 0)
    events = _events(client.get(f"/waiter/sessions/{session_id}/stream").text)
    assert [name for name, _ in events] == ["status"]


def test_hostile_content_is_escaped_on_the_detail_page(client, operator, stored):
    first = operator.interactions(stored)[0]
    page = client.get(f"/waiter/interactions/{first.id}").text
    assert "<script>alert" not in page and "<img" not in page
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page


def test_downloads_are_complete_attachments(client, operator, stored):
    reply = client.get(f"/waiter/sessions/{stored}/evidence.jsonl")
    lines = [json.loads(line) for line in reply.text.splitlines()]
    assert lines[0]["interaction"]["raw-request"] == HOSTILE
    assert lines[2]["raw"] == "cut off {"
    first = operator.interactions(stored)[0]
    raw = client.get(f"/waiter/interactions/{first.id}/raw")
    assert raw.text == first.raw
    for response in (reply, raw):
        assert response.headers["Content-Disposition"].startswith("attachment")
        assert response.headers["X-Content-Type-Options"] == "nosniff"
        assert response.headers["Cache-Control"] == "no-store"


def test_evidence_goes_only_when_an_operator_deletes_an_ended_session(client, operator, fake_client, host):
    session_id = operator.collecting()
    fake_client.feed(record())
    operator.until(session_id, lambda row: row.stored_count == 1)
    assert client.post(f"/waiter/sessions/{session_id}/delete").status_code == 409
    client.post(f"/waiter/sessions/{session_id}/stop")
    operator.until(session_id, lambda row: row.state == "stopped")
    assert len(operator.interactions(session_id)) == 1
    assert client.post(f"/waiter/sessions/{session_id}/delete").status_code == 302
    assert operator.session(session_id) is None and operator.interactions(session_id) == []
    assert [entry[0] for entry in host.audited] == [
        "ext:waiter:start_session", "ext:waiter:stop_session", "ext:waiter:delete_session"]


def test_an_audit_failure_keeps_the_evidence(app, client, cfg, operator, stored):
    def broken(*_args, **_kwargs):
        raise RuntimeError("audit is down")

    cfg.extras["audit"] = broken
    assert client.post(f"/waiter/sessions/{stored}/delete").status_code == 500
    assert len(operator.interactions(stored)) == 3


def test_an_unknown_session_or_interaction_is_404(client):
    for path in ("sessions/{}", "sessions/{}/stream", "sessions/{}/evidence.jsonl", "interactions/{}"):
        assert client.get("/waiter/" + path.format(uuid.uuid7())).status_code == 404
    for action in ("stop", "delete"):
        assert client.post(f"/waiter/sessions/{uuid.uuid7()}/{action}").status_code == 404


def test_every_form_carries_the_csrf_token_of_the_host(app, client, stored):
    app.jinja_env.globals["csrf_token"] = lambda: "host-token"
    for path in ("", f"sessions/{stored}"):
        page = client.get(f"/waiter/{path}").text
        forms = page.count("<form")
        assert forms and page.count('name="csrf_token" value="host-token"') == forms
