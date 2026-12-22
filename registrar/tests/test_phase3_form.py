"""Phase-3 slice 4 — the rebuilt provision form: catalog pickers, a summary, sticky re-render on error,
and a firewall that refuses to provision a box lotek cannot reach.
"""

from __future__ import annotations

from sqlalchemy import select

from registrar import service
from registrar.models import Server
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


def test_form_firewall_preview_shows_unresolved_relay(app, client, monkeypatch):
    # The firewall preview resolves the relay for DISPLAY. An unresolvable relay shows "unresolved" in the
    # preview (an operator signal) — it does not fabricate an IP.
    install_setting(app, fw_relay_host="lotek-pentest.com")
    monkeypatch.setattr(service, "resolve_relay_ip", lambda h: None)
    r = client.get("/registrar/provision?provider=null")
    assert r.status_code == 200
    assert b"unresolved" in r.data


def test_form_create_source_stays_authoritative_not_relay_override(app, client, session_factory, monkeypatch):
    # The create's firewall source stays the admin's authoritative guacd source (fail-closed), NOT a
    # hardcoded relay override — so an unresolved relay never blocks provisioning and the guacd SSH bridge
    # is never fenced out. The relay-default inbound posture lives in the engine/preview + set_firewall_rules.
    install_setting(app, fw_relay_host="lotek-pentest.com")
    monkeypatch.setattr(service, "resolve_relay_ip", lambda h: None)  # relay unresolvable
    r = client.post("/registrar/provision", data={
        "name": "still-created", "provider": "null", "size": "s-1vcpu-1gb", "region": "nyc1",
        "username": "operator", "ssh_public_key": _VALID_KEY})
    assert r.status_code in (302, 303)  # provisioning is NOT blocked by an unresolved preview relay
    with session_factory() as db:
        assert len(db.scalars(select(Server)).all()) == 1


def test_form_provider_switch_reloads_catalog(app, client):
    install_setting(app, fw_relay_host="203.0.113.1")
    # The null catalog has a static image slug a live DO probe would not return, proving the selected
    # provider's catalog is what populated the pickers.
    r = client.get("/registrar/provision?provider=null")
    assert b"Kali Linux (marketplace)" in r.data
