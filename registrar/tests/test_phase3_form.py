"""Phase-3 slice 4 — the rebuilt provision form: catalog pickers, a summary, sticky re-render on error,
and a firewall that refuses to provision a box lotek cannot reach.
"""

from __future__ import annotations

import json

import pytest
from sqlalchemy import select

from registrar import service
from registrar.drivers import NullCompute
from registrar.models import Server, StagedAction
from tests.conftest import install_setting

_VALID_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIexampleblob op@laptop"


def _form(**values) -> dict:
    """A complete, valid submit as the browser sends it. ``None`` leaves a field out (an unticked box)."""
    data = {"name": "edge-1", "provider": "null", "size": "s-1vcpu-1gb", "region": "nyc1",
            "image": "ubuntu-22-04-x64", "username": "operator", "ssh_public_key": _VALID_KEY,
            "fw_inbound_rules": "", "fw_outbound_open": "1", "fw_outbound_rules": "", **values}
    return {k: v for k, v in data.items() if v is not None}


def _inbound(rules):
    return [(r["protocol"], r["port"], r["source"]) for r in rules if r["direction"] == "inbound"]


@pytest.fixture
def created(monkeypatch):
    """What reached the null driver, one dict per created box."""
    boxes = []
    real = NullCompute.create_node

    def record(self, **kw):
        boxes.append(kw)
        return real(self, **kw)

    monkeypatch.setattr(NullCompute, "create_node", record)
    return boxes


def test_form_shows_catalog_pickers_and_summary(app, client):
    install_setting(app, fw_relay_host="203.0.113.1")
    r = client.get("/registrar/provision?provider=null")
    assert r.status_code == 200
    body = r.data
    assert b"s-1vcpu-1gb" in body            # a size option from the null catalog
    assert b"What will be created" in body    # the summary card
    assert b"203.0.113.1" in body             # resolved relay shown in the firewall preview
    assert b'name="fw_add_current_ip"' in body  # the current-IP opt-in control


def test_form_says_so_when_the_relay_does_not_resolve(app, client, monkeypatch):
    install_setting(app, fw_relay_host="lotek-pentest.com")
    monkeypatch.setattr(service, "resolve_relay_ip", lambda h: None)
    r = client.get("/registrar/provision?provider=null")
    assert r.status_code == 200
    assert b"unresolved" in r.data


def test_unresolved_relay_refuses_the_create(app, client, session_factory, monkeypatch):
    """lotek must always be able to reach a box it made, so no address for the relay means no box."""
    install_setting(app, fw_relay_host="lotek-pentest.com")
    monkeypatch.setattr(service, "resolve_relay_ip", lambda h: None)
    r = client.post("/registrar/provision", data=_form())
    assert r.status_code == 400
    assert b"does not resolve" in r.data
    with session_factory() as db:
        assert db.scalars(select(Server)).all() == []


def test_form_provider_switch_reloads_catalog(app, client):
    install_setting(app, fw_relay_host="203.0.113.1")
    # The null catalog has a static image slug a live DO probe would not return, proving the selected
    # provider's catalog is what populated the pickers.
    r = client.get("/registrar/provision?provider=null")
    assert b"Kali Linux (marketplace)" in r.data


def test_form_engagement_picker_offers_names_not_uuids(app, client, hooks):
    # The engagement field is a BY-NAME <select> ("Client — Engagement"), built from the host
    # engagement_summaries hook; the opaque UUID is only the option value (submitted over the wire).
    import uuid
    e1, e2 = uuid.uuid4(), uuid.uuid4()
    hooks["engagement_summaries"] = [
        {"id": e1, "name": "Q4 External", "client_id": uuid.uuid4(), "client_name": "Acme Corp"},
        {"id": e2, "name": "Red Team", "client_id": uuid.uuid4(), "client_name": "Beta LLC"},
    ]
    install_setting(app, fw_relay_host="203.0.113.1")
    r = client.get("/registrar/provision?provider=null")
    assert r.status_code == 200
    body = r.data
    assert b'<select class="pv-select" name="engagement_id"' in body   # a name picker, not UUID free-text
    assert b"Acme Corp" in body and b"Q4 External" in body             # client + engagement name shown
    assert b"Beta LLC" in body and b"Red Team" in body
    assert str(e1).encode() in body and str(e2).encode() in body       # UUID is the option value


def test_form_engagement_picker_excludes_non_operable(app, client, hooks):
    # A visible-but-not-operable engagement is filtered out: resolve_staged_engagement requires operator
    # capability, so offering it would only 403 at submit.
    import uuid
    ok, nope = uuid.uuid4(), uuid.uuid4()
    hooks["engagement_summaries"] = [
        {"id": ok, "name": "MineEng", "client_id": uuid.uuid4(), "client_name": "MineClient"},
        {"id": nope, "name": "TheirsEng", "client_id": uuid.uuid4(), "client_name": "TheirsClient"},
    ]
    hooks["can_operate_on"] = lambda eid: eid == ok
    install_setting(app, fw_relay_host="203.0.113.1")
    r = client.get("/registrar/provision?provider=null")
    body = r.data
    assert str(ok).encode() in body and b"MineEng" in body
    assert str(nope).encode() not in body and b"TheirsEng" not in body


# --- the firewall that ships ---------------------------------------------------

def test_default_box_is_reachable_only_from_the_relay_on_ssh(app, client, created):
    install_setting(app, fw_relay_host="203.0.113.1")
    assert client.post("/registrar/provision", data=_form()).status_code == 302
    box = created[0]
    assert _inbound(box["firewall_rules"]) == [("tcp", 22, "203.0.113.1")]
    assert [r["protocol"] for r in box["firewall_rules"] if r["direction"] == "outbound"] == [
        "tcp", "udp", "icmp"]
    # The host firewall carries the same set: the relay on 22, and no other inbound allow.
    assert [line for line in box["user_data"].splitlines() if "ufw allow" in line] == [
        '  - "ufw allow from 203.0.113.1 proto tcp to any port 22"']
    assert "ufw default deny incoming" in box["user_data"]
    assert "ufw default allow outgoing" in box["user_data"]


def test_operator_ip_is_opt_in_and_not_taken_from_a_client_header(app, client, created):
    install_setting(app, fw_relay_host="203.0.113.1")
    spoofed = {"X-Forwarded-For": "6.6.6.6"}
    client.post("/registrar/provision", data=_form(), headers=spoofed)
    client.post("/registrar/provision", data=_form(fw_add_current_ip="1"), headers=spoofed)
    assert _inbound(created[0]["firewall_rules"]) == [("tcp", 22, "203.0.113.1")]
    assert _inbound(created[1]["firewall_rules"]) == [
        ("tcp", 22, "203.0.113.1"), ("tcp", 22, "127.0.0.1")]


def test_own_rules_reach_the_box_and_egress_can_be_restricted(app, client, created):
    install_setting(app, fw_relay_host="203.0.113.1")
    client.post("/registrar/provision", data=_form(
        fw_inbound_rules="tcp 443 0.0.0.0/0\nudp 8000-8010 198.51.100.7/24", fw_outbound_open=None,
        fw_outbound_rules="tcp 443 192.0.2.0/24"))
    rules = created[0]["firewall_rules"]
    assert _inbound(rules) == [("tcp", 22, "203.0.113.1"), ("tcp", 443, "0.0.0.0/0"),
                               ("udp", "8000-8010", "198.51.100.0/24")]
    assert [r for r in rules if r["direction"] == "outbound"] == [
        {"direction": "outbound", "protocol": "tcp", "port": 443, "destination": "192.0.2.0/24"}]
    user_data = created[0]["user_data"]
    assert "ufw default deny outgoing" in user_data
    assert "ufw allow out proto tcp from any to 192.0.2.0/24 port 443" in user_data
    assert "ufw allow from 198.51.100.0/24 proto udp to any port 8000:8010" in user_data


def test_a_bad_rule_is_refused_with_its_text_and_every_value_kept(app, client, session_factory):
    install_setting(app, fw_relay_host="203.0.113.1", fw_outbound_open=True, fw_allow_current_ip=True)
    r = client.post("/registrar/provision", data=_form(
        name="keep-me", fw_inbound_rules="tcp 99999 0.0.0.0/0", fw_outbound_open=None,
        fw_outbound_rules="udp 53 192.0.2.53", size="s-2vcpu-4gb"))
    assert r.status_code == 400
    page = r.get_data(as_text=True)
    assert "bad port" in page and "tcp 99999 0.0.0.0/0</textarea>" in page
    assert "udp 53 192.0.2.53</textarea>" in page
    assert 'value="keep-me"' in page and '<option value="s-2vcpu-4gb" selected>' in page
    # A box the operator unticked stays unticked, although the setting would tick it.
    assert 'name="fw_add_current_ip" value="1"  >' in page
    with session_factory() as db:
        assert db.scalars(select(Server)).all() == []


def test_settings_seed_the_firewall_and_the_provider(app, client):
    install_setting(app, fw_relay_host="203.0.113.1", default_provider="null", fw_outbound_open=False,
                    fw_inbound_rules="tcp 443 0.0.0.0/0; udp 53 198.51.100.9",
                    fw_outbound_rules="tcp 80 192.0.2.1")
    page = client.get("/registrar/provision").get_data(as_text=True)
    assert '<option value="null" selected>' in page
    assert "tcp 443 0.0.0.0/0\nudp 53 198.51.100.9</textarea>" in page
    assert "tcp 80 192.0.2.1</textarea>" in page
    assert "whole internet" in page  # a world-open source is marked


def test_a_remote_guacd_source_keeps_ssh_reach_and_a_loopback_one_adds_nothing(app, client, created):
    install_setting(app, fw_relay_host="203.0.113.1", guacd_source="198.51.100.4")
    client.post("/registrar/provision", data=_form())
    install_setting(app, fw_relay_host="203.0.113.1", guacd_host="127.0.0.1")
    client.post("/registrar/provision", data=_form())
    assert _inbound(created[0]["firewall_rules"]) == [
        ("tcp", 22, "203.0.113.1"), ("tcp", 22, "198.51.100.4")]
    assert _inbound(created[1]["firewall_rules"]) == [("tcp", 22, "203.0.113.1")]


def test_staged_request_holds_the_relay_ip_of_that_day(app, client, session_factory, hooks):
    install_setting(app, fw_relay_host="203.0.113.1")
    hooks["is_interactive"] = False
    client.post("/registrar/provision", data=_form())
    with session_factory() as db:
        args = json.loads(db.scalars(select(StagedAction)).one().args_json)
    assert _inbound(args["firewall_rules"]) == [("tcp", 22, "203.0.113.1")]


# --- keys, images, reload ------------------------------------------------------

def test_zero_one_or_several_keys(app, client, created):
    install_setting(app, fw_relay_host="203.0.113.1")
    second = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIsecondblob"
    for keys in ("", _VALID_KEY, f"{_VALID_KEY}\n\n{second}\n{second}"):
        assert client.post("/registrar/provision", data=_form(ssh_public_key=keys)).status_code == 302
    counts = [box["user_data"].count("      - ssh-ed25519") for box in created]
    assert counts == [0, 1, 2]
    assert "ufw default deny incoming" in created[0]["user_data"]  # a keyless box is still locked down


def _save_keys(app, text):
    app.extensions["registrar"].extras["extension_user_setting"] = (
        lambda key, default=None: text if key == "ssh_public_keys" else default)


_SAVED = ["ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIsavedone", "ssh-rsa AAAAB3NzaC1yc2EAAAADAQABsavedtwo"]


@pytest.mark.parametrize("separator", [", ", "\n", ""])  # "" is what a one-line field makes of pasted lines
def test_saved_keys_are_listed_and_ticked(app, client, separator):
    install_setting(app, fw_relay_host="203.0.113.1")
    _save_keys(app, separator.join([f"{_SAVED[0]} me@laptop", f"{_SAVED[1]} me@desk"]) + ", not-a-key")
    page = client.get("/registrar/provision?provider=null").get_data(as_text=True)
    assert [f'name="ssh_keys" value="{k}" checked' in page for k in _SAVED] == [True, True]
    assert page.count('name="ssh_keys"') == 2
    assert "me@laptop</span>" in page


def test_only_the_ticked_saved_keys_and_the_pasted_ones_reach_the_box(app, client, created):
    install_setting(app, fw_relay_host="203.0.113.1")
    _save_keys(app, ",".join(_SAVED))
    client.post("/registrar/provision", data=_form(ssh_keys=[_SAVED[1]]))
    assert _SAVED[0] not in created[0]["user_data"]
    assert _SAVED[1] in created[0]["user_data"] and "exampleblob" in created[0]["user_data"]


def test_an_unticked_saved_key_stays_unticked_after_an_error(app, client):
    install_setting(app, fw_relay_host="203.0.113.1")
    _save_keys(app, ",".join(_SAVED))
    r = client.post("/registrar/provision", data=_form(name="", ssh_keys=[_SAVED[1]]))
    page = r.get_data(as_text=True)
    assert r.status_code == 400
    assert f'value="{_SAVED[0]}" >' in page and f'value="{_SAVED[1]}" checked>' in page


def test_a_failing_key_lookup_leaves_the_form_usable(app, client):
    install_setting(app, fw_relay_host="203.0.113.1")

    def boom(key, default=None):
        raise RuntimeError("host down")

    app.extensions["registrar"].extras["extension_user_setting"] = boom
    r = client.get("/registrar/provision?provider=null")
    assert r.status_code == 200 and b'name="ssh_keys"' not in r.data


def test_images_are_grouped_by_distribution(app, client):
    install_setting(app, fw_relay_host="203.0.113.1")
    page = client.get("/registrar/provision?provider=null").get_data(as_text=True)
    assert page.index('<optgroup label="Debian">') < page.index('<optgroup label="Ubuntu">')


def test_reload_keeps_the_values_and_creates_nothing(app, client, session_factory):
    """The provider picker submits with ``reload``: new lists, same entries, no box."""
    install_setting(app, fw_relay_host="203.0.113.1")
    r = client.post("/registrar/provision", data=_form(name="half-typed", ssh_public_key="ssh-", reload="1"))
    page = r.get_data(as_text=True)
    assert r.status_code == 200
    assert 'value="half-typed"' in page and "ssh-</textarea>" in page
    with session_factory() as db:
        assert db.scalars(select(Server)).all() == []


_RULES_PAGE = {"fw_inbound_rules": "tcp 443 0.0.0.0/0\ntcp 99999 1.2.3.4"}


@pytest.mark.parametrize("values, message, kept", [
    (_RULES_PAGE, "bad port", "<td>443</td>"),
    ({**_RULES_PAGE, "provider": "digitalocean"}, "bad port", "<td>443</td>"),  # a switched provider
    ({"fw_outbound_open": None, "fw_outbound_rules": "udp 53 192.0.2.53\ntcp 80 example.com"},
     "bad address", "<td>53</td>"),
    ({"fw_inbound_rules": "\n".join(f"tcp {n} 1.2.3.4" for n in range(100, 150))},
     "more than 50 inbound", "<td>149</td>"),
])
def test_preview_names_a_bad_rule_and_still_shows_the_good_ones(app, client, do_api, values, message, kept):
    install_setting(app, fw_relay_host="203.0.113.1", digitalocean_key="tok")
    r = client.post("/registrar/provision", data=_form(**values, reload="1"))
    page = r.get_data(as_text=True)
    assert r.status_code == 200
    assert message in page and kept in page
    assert "This firewall cannot be used yet" in page and "No server was created" not in page


def test_a_bad_rule_in_the_settings_is_named_on_the_fresh_form(app, client):
    install_setting(app, fw_relay_host="203.0.113.1",
                    fw_inbound_rules="tcp 443 0.0.0.0/0; tcp 80 example.com")
    page = client.get("/registrar/provision?provider=null").get_data(as_text=True)
    assert "bad address" in page and "<td>443</td>" in page and "whole internet" in page


def test_a_good_preview_shows_no_banner(app, client):
    install_setting(app, fw_relay_host="203.0.113.1")
    page = client.post("/registrar/provision", data=_form(reload="1")).get_data(as_text=True)
    assert 'role="alert"' not in page and "(not offered)" not in page


def test_a_default_that_is_not_offered_stays_selected_and_is_named(app, client, do_api):
    service._catalog_cache.clear()
    install_setting(app, fw_relay_host="203.0.113.1", digitalocean_key="tok", default_size="s-8vcpu-16gb",
                    digitalocean_region="ams3", default_image="debian-11-x64")
    page = client.get("/registrar/provision").get_data(as_text=True)
    for value in ("s-8vcpu-16gb", "ams3", "debian-11-x64"):
        assert f'<option value="{value}" selected>{value} (not offered)</option>' in page
        assert f"<code>{value}</code> is not in the list" in page


def test_a_missing_built_in_image_is_named_too(app, client, do_api):
    service._catalog_cache.clear()
    do_api.withdrawn = {"ubuntu-22-04-x64"}
    install_setting(app, fw_relay_host="203.0.113.1", digitalocean_key="tok")
    page = client.get("/registrar/provision").get_data(as_text=True)
    assert "<code>ubuntu-22-04-x64</code> is not in the list" in page
    r = client.post("/registrar/provision", data=_form(provider="digitalocean", image=""))
    assert r.status_code == 400 and b"is not offered by digitalocean" in r.data
    assert do_api.sent("POST", "/v2/droplets") == []


# --- end to end on DigitalOcean ------------------------------------------------

def test_digitalocean_create_puts_the_firewall_up_before_the_droplet(app, client, session_factory, do_api):
    service._catalog_cache.clear()
    install_setting(app, fw_relay_host="203.0.113.1", digitalocean_key="tok")
    r = client.post("/registrar/provision", data=_form(provider="digitalocean", image="ubuntu-24-04-x64"))
    assert r.status_code == 302, r.get_data(as_text=True)
    writes = [p for m, p, _ in do_api.calls if m == "POST"]
    assert writes == ["/v2/tags", "/v2/firewalls", "/v2/droplets"]
    droplet = do_api.sent("POST", "/v2/droplets")[0]
    assert droplet["image"] == "13"  # the chosen image, not the Ubuntu 22.04 fallback
    assert do_api.firewalls[0]["tags"][0] in droplet["tags"]
    assert [(i["ports"], i["sources"]["addresses"]) for i in do_api.firewalls[0]["inbound_rules"]] == [
        ("22", ["203.0.113.1"])]
    with session_factory() as db:
        assert db.scalars(select(Server)).one().provider_ref == "77"


def test_digitalocean_refusing_the_firewall_means_no_droplet(app, client, session_factory, do_api):
    service._catalog_cache.clear()
    install_setting(app, fw_relay_host="203.0.113.1", digitalocean_key="tok")
    do_api.fail_on = "/v2/firewalls"
    r = client.post("/registrar/provision", data=_form(provider="digitalocean"))
    assert r.status_code == 400 and b"Provision failed" in r.data
    assert len(do_api.sent("POST", "/v2/firewalls")) == 1  # it was asked for, and refused
    assert do_api.sent("POST", "/v2/droplets") == []
