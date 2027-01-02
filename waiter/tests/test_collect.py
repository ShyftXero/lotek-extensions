"""Collection with no browser: from the client in the container to rows in the database."""

from __future__ import annotations

import time
from datetime import datetime, timedelta

import pytest
from conftest import record, wait_for
from flask import Flask
from sqlalchemy import create_engine, update

import waiter
from waiter import collect
from waiter.collector import collector
from waiter.db import utcnow
from waiter.models import CaptureSession


def _set(cfg, session_id, **values):
    with cfg.session_factory() as db:
        db.execute(update(CaptureSession).where(CaptureSession.id == session_id).values(**values))
        db.commit()


def test_interactions_are_stored_whole_without_any_browser(operator, fake_client):
    session_id = operator.collecting()
    line = record(**{"protocol": "dns", "q-type": "AAAA", "later-field": {"kept": [1]}})
    fake_client.feed(line)
    row = operator.until(session_id, lambda row: row.stored_count == 1)
    assert row.address == "abc.oast.me" and row.stored_bytes == len(line)
    [item] = operator.interactions(session_id)
    assert item.raw == line  # unknown fields too
    assert (item.protocol, item.q_type, item.remote_address) == ("dns", "AAAA", "192.0.2.7")
    assert item.occurred_at == datetime(2027, 1, 1, 15, 26, 27, 34509)


def test_a_reply_that_another_worker_already_stored_is_not_stored_twice(operator, cfg, fake_client):
    session_id = operator.collecting()
    fake_client.feed(record())
    operator.until(session_id, lambda row: row.stored_count == 1)
    stale = {"records": [{"seq": 1, "raw": record(), "truncated": False}]}
    assert collect._apply(cfg, session_id, 0, stale) == 1
    assert len(operator.interactions(session_id)) == 1


def test_a_worker_that_lost_the_race_reads_on_from_the_row(operator, cfg, box, fake_client, monkeypatch):
    monkeypatch.setattr(collector, "MAX_BATCH_BYTES", 2 * len(record(n=0)))
    session_id = operator.collecting()
    lines = [record(n=n) for n in range(7)]
    for line in lines:
        fake_client.feed(line)
    held = box.server.RequestHandlerClass.collector.get(str(session_id))
    wait_for(lambda: len(held._records) == 7)

    real, others = collect._call, []

    def call(cfg, url, method, path, body=None):
        reply = real(cfg, url, method, path, body)
        if reply and method == "GET" and "after=" in path and not others:
            # Another worker read earlier, when only the first record was there, and stores it first.
            others.append(collect._apply(cfg, session_id, 0, reply | {"records": reply["records"][:1]}))
        return reply

    monkeypatch.setattr(collect, "_call", call)
    collect._advance(cfg, session_id, "collecting", "oast.me", 0)
    assert others == [1]
    assert [item.raw for item in operator.interactions(session_id)] == lines


@pytest.mark.parametrize("line", [
    "not json", "[1]", record(**{"full-id": "a\x00b\ud800", "timestamp": 5}), "[" * 99999,
], ids=["text", "list", "nul and surrogate", "deep nesting"])
def test_hostile_or_broken_records_are_kept_and_stop_nothing(operator, fake_client, line):
    session_id = operator.collecting()
    fake_client.feed(line)
    fake_client.feed(record())
    operator.until(session_id, lambda row: row.stored_count == 2)
    first = operator.interactions(session_id)[0]
    assert first.raw == line
    assert "\x00" not in first.full_id
    first.full_id.encode()  # a lone surrogate would raise here, and in the database driver


def test_a_stop_drains_before_it_ends(operator, client, fake_client):
    session_id = operator.collecting()
    fake_client.flag("late", record() + "\n")
    client.post(f"/waiter/sessions/{session_id}/stop")
    row = operator.until(session_id, lambda row: row.state == "stopped")
    assert row.stored_count == 1 and row.gap_count == 0
    assert row.outcome.startswith("Stopped after a final drain")


def test_a_drain_whose_polls_failed_is_a_gap(operator, client, box, fake_client):
    session_id = operator.collecting()
    relay = box.server.RequestHandlerClass.collector.get(str(session_id))._relay
    relay.note("/poll", "HTTP status 502")
    client.post(f"/waiter/sessions/{session_id}/stop")
    row = operator.until(session_id, lambda row: row.state == "stopped")
    assert "the final drain failed" in row.outcome and "HTTP status 502" in row.outcome
    assert row.gap_count == 1 and "HTTP status 502" in row.gap_reason


def test_polls_that_keep_failing_are_a_gap_with_their_reason(operator, cfg, box, fake_client):
    session_id = operator.collecting()
    relay = box.server.RequestHandlerClass.collector.get(str(session_id))._relay
    relay.contact_at = time.time() - collect.CONTACT_GAP.total_seconds() - 5
    relay.note("/poll", "HTTP status 502")
    collect.tick(cfg)
    row = operator.session(session_id)
    assert row.gap_count == 1 and "HTTP status 502" in row.gap_reason and "HTTP status 502" in row.error


def test_a_refused_registration_fails_with_its_reason(operator, fake_client):
    fake_client.flag("refuse")
    row = operator.until(operator.start(), lambda row: row.state == "failed")
    assert row.address is None
    assert "oast.me" in row.outcome and "certificate verification failed" in row.outcome


def test_a_collector_restart_ends_the_session_and_never_mints_a_new_address(operator, box, fake_client):
    session_id = operator.collecting()
    fake_client.feed(record())
    operator.until(session_id, lambda row: row.stored_count == 1)
    fake_client.name("second")
    box.restart()
    row = operator.until(session_id, lambda row: row.state == "interrupted")
    assert row.address == "abc.oast.me" and row.gap_count == 1 and row.stored_count == 1


@pytest.mark.parametrize("known,reported,state", [
    (None, "abc.evil.example", "failed"),
    (None, "abcoast.me", "failed"),
    ("abc.oast.me", "def.oast.me", "interrupted"),
])
def test_an_address_elsewhere_or_a_changed_one_is_refused(operator, cfg, known, reported, state):
    session_id = operator.start()
    _set(cfg, session_id, address=known)
    reply = {"state": "running", "address": reported, "outcome": None, "error": None, "errors": 0,
             "dropped": 0, "contact_at": None, "contact_error": None, "records": [], "more": False}
    assert collect._apply(cfg, session_id, 0, reply) is None
    row = operator.session(session_id)
    assert (row.state, row.address, row.gap_count) == (state, known, 1)


def test_an_unreachable_collector_is_shown_and_collection_recovers(operator, cfg, box, fake_client):
    session_id = operator.collecting()
    url, box.url, cfg.collector_url = box.url, None, None
    row = operator.until(session_id, lambda row: row.error)
    assert row.state == "collecting" and "not running" in row.error
    fake_client.feed(record())
    box.url = url
    row = operator.until(session_id, lambda row: row.stored_count == 1)
    assert row.error is None


def test_the_host_is_asked_for_the_collector_once_until_it_fails(operator, cfg, box):
    asked = []
    cfg.extras["shared_container_url"] = lambda name: asked.append(name) or box.url
    session_id = operator.collecting()
    collect.tick(cfg)
    assert asked == [collect.SERVICE]
    box.restart()  # on another port, as Docker does
    operator.until(session_id, lambda row: row.state == "interrupted")
    assert len(asked) == 2


def test_a_host_without_docker_says_so(operator, cfg):
    cfg.extras["shared_container_url"] = lambda name: None
    cfg.extras["ensure_service_container"] = None
    session_id = operator.start()
    assert "Docker is not available" in operator.until(session_id, lambda row: row.error).error
    _set(cfg, session_id, created_at=utcnow() - collect.START_LIMIT - timedelta(seconds=1))
    assert operator.until(session_id, lambda row: row.state == "failed").ended_at


def test_a_stop_ends_even_when_the_collector_is_gone(operator, cfg, client, box):
    session_id = operator.collecting()
    box.url = cfg.collector_url = None
    client.post(f"/waiter/sessions/{session_id}/stop")
    collect.tick(cfg)
    assert operator.session(session_id).state == "stopping"
    _set(cfg, session_id, stop_requested_at=utcnow() - collect.STOP_LIMIT - timedelta(seconds=1))
    row = operator.until(session_id, lambda row: row.state == "stopped")
    assert "without a final drain" in row.outcome and row.gap_count == 1


@pytest.mark.parametrize("deleted", [False, True], ids=["ended", "deleted"])
def test_a_capture_whose_session_ended_out_of_reach_is_released(operator, cfg, client, box, deleted):
    session_id, other = operator.collecting(), operator.collecting()
    held = box.server.RequestHandlerClass.collector
    process = held.get(str(session_id))._process
    url, box.url, cfg.collector_url = box.url, None, None
    client.post(f"/waiter/sessions/{session_id}/stop")
    _set(cfg, session_id, stop_requested_at=utcnow() - collect.STOP_LIMIT - timedelta(seconds=1))
    operator.until(session_id, lambda row: row.state == "stopped")
    if deleted:
        client.post(f"/waiter/sessions/{session_id}/delete")
    assert process.poll() is None
    box.url = url
    collect.tick(cfg)  # the other session finds the collector again
    collect.tick(cfg)
    assert held.held() == [str(other)]
    assert process.wait(5) is not None


def test_a_capture_is_released_when_no_session_is_active(operator, cfg, box, monkeypatch):
    session_id = operator.collecting()
    _set(cfg, session_id, state="failed")
    asked = []
    cfg.collector_url, cfg.looked_at = None, None
    cfg.extras["shared_container_url"] = lambda name: asked.append(name)
    collect.tick(cfg)
    collect.tick(cfg)
    assert len(asked) == 1  # each question is a docker call: an idle worker does not ask at every tick
    cfg.extras["shared_container_url"] = lambda name: box.url
    monkeypatch.setattr(collect, "LOOK_SECONDS", 0)
    collect.tick(cfg)
    assert box.server.RequestHandlerClass.collector.held() == []


def test_a_client_error_is_one_gap_and_stays_after_recovery(operator, cfg, fake_client):
    session_id = operator.collecting()
    fake_client.error("[ERR] The correlation id was not found (probably evicted due to inactivity)")
    operator.until(session_id, lambda row: row.gap_count)
    collect.tick(cfg)
    row = operator.session(session_id)
    assert row.gap_count == 1 and "evicted" in row.gap_reason


def test_lost_contact_is_one_gap_for_each_outage(operator, cfg):
    session_id = operator.collecting()
    for outage in (1, 2):
        _set(cfg, session_id, contact_at=utcnow() - collect.CONTACT_GAP - timedelta(seconds=5))
        collect.tick(cfg)
        collect.tick(cfg)
        assert operator.session(session_id).gap_count == outage
        _set(cfg, session_id, contact_at=utcnow())
        collect.tick(cfg)
        assert operator.session(session_id).out_of_contact is False


@pytest.mark.parametrize("key,which", [("max_session_mb", "session"), ("max_total_mb", "total")])
def test_the_storage_limit_refuses_visibly_and_removes_nothing(operator, host, fake_client, key, which):
    host.settings[key] = 1
    session_id = operator.collecting()
    exact = record(pad="")
    exact = record(pad="a" * (1024 * 1024 - len(exact)))
    fake_client.feed(exact)
    fake_client.feed("b")
    row = operator.until(session_id, lambda row: row.rejected_count)
    assert (row.stored_count, row.stored_bytes, row.rejected_count) == (1, 1024 * 1024, 1)
    assert f"The {which} storage limit" in row.rejected_reason
    host.settings[key] = 2
    fake_client.feed("c")
    assert operator.until(session_id, lambda row: row.stored_count == 2).rejected_count == 1


def _redeployed(tmp_path, host, folder: str, secret_key):
    """Waiter in a new dashboard container: nothing is left but the database and the host's secret key."""
    app = Flask(__name__, instance_path=str(tmp_path / folder))
    cfg = waiter.register(app, create_engine(f"sqlite:///{tmp_path / 'waiter.db'}"), drain=False)
    cfg.extras.update(host.extras)
    app.secret_key = secret_key
    return cfg


def test_a_redeploy_of_lotek_keeps_the_collector_and_goes_on(operator, app, host, fake_client, tmp_path):
    session_id = operator.collecting()
    operator.cfg = _redeployed(tmp_path, host, "new-container", app.secret_key)
    fake_client.feed(record())
    row = operator.until(session_id, lambda row: row.stored_count == 1 or row.error)
    assert (row.state, row.error, row.stored_count) == ("collecting", None, 1)


def test_the_collector_token_comes_from_the_secret_key_and_does_not_show_it(app, cfg, host, tmp_path):
    token = collect._token(cfg)
    assert len(token) >= 32 and app.secret_key not in token
    assert collect._token(_redeployed(tmp_path, host, "same", app.secret_key.encode())) == token
    assert collect._token(_redeployed(tmp_path, host, "other", "another key")) != token


def test_a_host_without_a_secret_key_says_so(operator, app):
    session_id = operator.start()
    app.secret_key = None
    assert "no secret key" in operator.until(session_id, lambda row: row.error).error


def test_the_first_request_to_any_page_starts_one_collection_thread(tmp_path, monkeypatch):
    import threading

    ticks = threading.Event()
    monkeypatch.setattr(collect, "tick", lambda cfg: ticks.set())
    app = Flask(__name__)
    waiter.register(app, create_engine(f"sqlite:///{tmp_path / 'x.db'}"))
    assert not ticks.is_set()
    client = app.test_client()
    client.get("/some/host/page")
    client.get("/some/host/page")
    assert ticks.wait(5)
    assert sum(t.name == "waiter-drain" for t in threading.enumerate()) == 1
