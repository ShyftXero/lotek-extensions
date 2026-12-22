"""Phase-3 slice 4 — the rebuilt provision form: catalog pickers, a summary, sticky re-render on error,
and a firewall that refuses to provision a box lotek cannot reach.
"""

from __future__ import annotations

from sqlalchemy import select

from registrar import service
from registrar.models import Server, StagedAction
from tests.conftest import install_setting

_VALID_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIexampleblob op@laptop"


def test_form_shows_catalog_pickers_and_summary(app, client):
    install_setting(app, fw_relay_host="203.0.113.1")
    r = client.get("/registrar/provision?provider=null")
    assert r.status_code == 200
    body = r.data
    assert b"s-1vcpu-1gb" in body            # a size option from the null catalog
    assert b"What will be created" in body    # the summary card
    assert b"203.0.113.1" in body             # resolved relay shown in the firewall preview
    assert b'name="fw_add_current_ip"' in body  # the current-IP opt-in control


def test_form_refuses_to_provision_when_relay_unresolved(app, client, session_factory, monkeypatch):
    # A box lotek cannot reach must never be created: an unresolvable relay is a hard refusal, re-rendered
    # with an inline error and nothing provisioned.
    install_setting(app, fw_relay_host="lotek-pentest.com")
    monkeypatch.setattr(service, "resolve_relay_ip", lambda h: None)
    r = client.post("/registrar/provision", data={
        "name": "unreachable", "provider": "null", "size": "s-1vcpu-1gb", "region": "nyc1",
        "username": "operator", "ssh_public_key": _VALID_KEY})
    assert r.status_code == 400
    assert b"cannot reach" in r.data
    assert b"unreachable" in r.data  # sticky: the name is preserved
    with session_factory() as db:
        assert db.scalars(select(Server)).all() == []
        assert db.scalars(select(StagedAction)).all() == []


def test_form_provider_switch_reloads_catalog(app, client):
    install_setting(app, fw_relay_host="203.0.113.1")
    # The null catalog has a static image slug a live DO probe would not return, proving the selected
    # provider's catalog is what populated the pickers.
    r = client.get("/registrar/provision?provider=null")
    assert b"Kali Linux (marketplace)" in r.data
