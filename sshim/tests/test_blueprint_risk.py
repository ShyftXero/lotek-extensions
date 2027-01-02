"""Pin the two UI-facing Phase-1 fixes end to end, through a real mounted-enough Flask app.

Both blockers are page behaviour, so pinning them at the predicate level alone would not catch a
template that never includes the banner or a mint page that quietly ships a rendezvous default:

* the mint page opens with a BLANK rendezvous (no host, no fixed well-known port), and a blank one
  fails with a clear "configure a rendezvous host" message instead of a bare 400 page;
* the deviation-risk banner renders on BOTH the mint page and the session detail, fires on a pinned
  well-known port (on the detail page it is judged from the session's STORED snapshot), and stays
  silent for the secure default (random port + the one-use ephemeral password).

The predicate has one home (`plan.deviation_risks`); this file only proves the two surfaces agree with
it. A stub app proves the LOGIC — mounted tenancy/PAT lives in lotek's own suite.
"""
from __future__ import annotations

import re
from datetime import timedelta

import pytest
from flask import Flask
from sqlalchemy import create_engine

import sshim
from sshim import blueprint as BP
from sshim import models
from sshim.plan import WELL_KNOWN_SSH_PORTS, Profile, profile_params, random_port
from sshim.service import now_utc

BANNER = 'class="risk"'


@pytest.fixture
def client():
    app = Flask(__name__)
    app.secret_key = "test"  # noqa: S105 - a throwaway test app, no session data is used
    engine = create_engine("sqlite:///:memory:")
    sshim.register(app, engine, instance_path="/tmp/sshim-risk-test")
    with app.test_client() as c:
        yield c


def _mint_form(client, *, host="vps.example", port=22, topology="relay_reverse_socks", **extra):
    data = {
        "name": "t",
        "topology": topology,
        "rendezvous_host": host,
        "rendezvous_port": str(port),
        "rendezvous_user": "sshim",
        "anchor_host": "",
        "anchor_port": "22",
        "anchor_user": "sshim",
        "cidr": "",
        "ttl_minutes": "30",
    }
    data.update(extra)
    return client.post("/sshim/mint", data=data)


# ── an empty rendezvous field, and a message that says what to do ────────────

def test_the_mint_page_opens_with_a_blank_rendezvous_and_no_port_default(client):
    html = client.get("/sshim/mint").get_data(as_text=True)
    assert re.search(r'name="rendezvous_host" value=""', html), "the rendezvous field must start empty"
    # no `443` (or any host) survives as a page default, and the shipped default is not pre-filled
    assert 'value="shyft.us:443"' not in html
    assert BANNER not in html, "the banner must be silent while nothing is pinned"


def test_a_blank_rendezvous_is_a_clear_400_not_a_bare_error_page(client):
    resp = _mint_form(client, host="", port=22)
    html = resp.get_data(as_text=True)
    assert resp.status_code == 400
    assert "Rendezvous host is required" in html
    # the operator's own values survive the rejection (the form re-renders, it does not wipe input)
    assert 'class="err"' in html


# ── the banner fires on a pinned port, and stays silent on the default ───────

@pytest.mark.parametrize("port", [22, 443])
def test_the_banner_fires_on_the_detail_page_for_a_pinned_port(client, port):
    resp = _mint_form(client, port=port)
    assert resp.status_code == 201
    html = resp.get_data(as_text=True)
    assert BANNER in html, f"a pinned port {port} must raise the deviation-risk banner"
    assert f"Inbound port {port}" in html
    # it states the risk; it never blocks the action
    assert "Non-blocking" in html


def test_the_banner_is_silent_on_the_detail_page_for_the_secure_default(client):
    port = random_port()
    while port in WELL_KNOWN_SSH_PORTS:  # keep the draw honest: the predicate flags pinned service ports
        port = random_port()
    resp = _mint_form(client, port=port)
    assert resp.status_code == 201
    html = resp.get_data(as_text=True)
    assert BANNER not in html
    assert "Security note" not in html


def test_the_banner_survives_a_re_fetch_of_the_stored_session(client):
    """Detail is the RE-FETCH surface: it judges the stored snapshot, not the mint-time form."""
    minted = _mint_form(client, port=443).get_data(as_text=True)
    found = re.search(r"/sshim/sessions/([0-9a-f-]+)/kill", minted)
    assert found, "the mint response must link its kill route"
    session_id = found.group(1)
    html = client.get(f"/sshim/sessions/{session_id}").get_data(as_text=True)
    assert BANNER in html
    assert "Inbound port 443" in html


# ── the mint form's reachability + primary profile ──────────────────────────
#
# Two reported defects, both page shape rather than logic:
#   * a topology that needs the anchor reported "requires anchor_host" while the anchor inputs lived
#     inside a collapsed <details> — an error naming a field the form never showed;
#   * the primary rendezvous had to be hand-typed even though the lotek host IS an sshd.


def test_anchor_fields_are_reachable_without_opening_advanced(client):
    """The anchor inputs must exist OUTSIDE the Advanced disclosure, in a group the toggle can show."""
    html = client.get("/sshim/mint").get_data(as_text=True)
    group_at = html.find("<div data-shuttle>")
    assert -1 < group_at < html.find('name="anchor_host"') < html.find("<details>")


def test_sshuttle_is_a_toggle_of_relay_and_direct_is_not_minted_here(client):
    html = client.get("/sshim/mint").get_data(as_text=True)
    assert re.search(r'type="checkbox" name="topology" value="relay_sshuttle"', html)
    assert "direct_socks" not in html
    modes = re.findall(r"<b>([^<]+)</b><span>", html)
    assert modes == ["Relay", "Reverse / Callback", "Direct"], "the modes, in this order"
    assert re.search(r'href="/sshim/mint" aria-current="page"', html)


def test_the_toggle_decides_between_plain_relay_and_sshuttle(client):
    off = {"rendezvous_host": "vps.example", "rendezvous_port": "22022"}
    assert "sshuttle --dns" not in client.post("/sshim/mint", data=off).get_data(as_text=True)
    on = {**off, "topology": "relay_sshuttle", "anchor_host": "pi.example", "cidr": "10.9.0.0/16"}
    html = client.post("/sshim/mint", data=on).get_data(as_text=True)
    assert "sshuttle --dns" in html and "10.9.0.0/16" in html


def test_the_lotek_host_is_the_primary_profile(client):
    """The primary profile resolves to THIS dashboard's host — no hardcoded name, no saved row."""
    html = client.get("/sshim/mint").get_data(as_text=True)
    assert "lotek host (this dashboard)" in html
    assert 'value="__lotek_host__"' in html
    assert " selected" in html.split('value="__lotek_host__"')[1][:200], (
        "the primary profile must be preselected — that is what makes Mint a single click"
    )


def test_the_primary_profile_mints_against_this_host(client):
    """The sentinel profile uses the request host, even with JS off, and keeps the port that was typed."""
    resp = client.post("/sshim/mint", data={
        "profile_id": BP.PRIMARY_PROFILE_ID,
        "topology": "relay_reverse_socks",
        "rendezvous_host": "",          # deliberately blank: the sentinel supplies it
        "rendezvous_port": "22022",
        "rendezvous_user": "sshim",
        "ttl_minutes": "5",
    })
    assert resp.status_code in (200, 201), resp.get_data(as_text=True)[:400]
    html = resp.get_data(as_text=True)
    assert "localhost" in html, "the plan should dial the request host"
    assert "-p 22022" in html, "the typed port must not be replaced"


# ── the rendezvous port: blank by default, pinned only when typed (#378) ─────


def _port_field(html):
    found = re.search(r'<input[^>]*name="rendezvous_port"[^>]*>', html)
    assert found
    return found.group(0)


def _primary_option(html):
    found = re.search(r'<option value="__lotek_host__".*?</option>', html, re.S)
    assert found
    return found.group(0)


@pytest.fixture
def relay(monkeypatch):
    """The host offers a relay container. Returns the answer `acquire` gives; a test may change it."""
    answer = {"got": {"handle_id": "h", "host": "relay.example", "port": 31047,
                      "ssh_user": "pcore", "ssh_private_key": "fake-relay-key"}}
    monkeypatch.setattr(BP, "exclusive_container_acquire", lambda: lambda name, **kw: answer["got"])
    return answer


def test_with_a_relay_the_form_says_random_and_shows_no_port(client, relay):
    html = client.get("/sshim/mint").get_data(as_text=True)
    assert 'value=""' in _port_field(html)
    assert "blank = random per pivot" in _port_field(html)
    assert "localhost · random port" in _primary_option(html)
    assert ":22" not in _primary_option(html)
    assert "A typed <b>Port</b> does not change it" in html
    assert BANNER not in html


def test_with_a_relay_a_typed_port_is_not_the_one_dialled(client, relay):
    """The container's port is core's. So the page must not claim the typed one, nor warn about it."""
    html = _mint_form(client, port=22).get_data(as_text=True)
    assert "-p 31047" in html and "-p 22 " not in html
    assert BANNER not in html


def test_without_a_relay_the_form_asks_for_the_port_and_never_says_random(client):
    html = client.get("/sshim/mint").get_data(as_text=True)
    assert 'value=""' in _port_field(html)
    assert "random" not in _port_field(html)
    assert "enter its SSH port" in _primary_option(html)
    assert ":22" not in _primary_option(html)


@pytest.mark.parametrize("profile_id", ["", BP.PRIMARY_PROFILE_ID])
def test_a_blank_port_rides_the_relay_port_without_a_banner(client, relay, profile_id):
    resp = _mint_form(client, port="", profile_id=profile_id)
    html = resp.get_data(as_text=True)
    assert resp.status_code == 201
    assert "-p 31047" in html
    assert BANNER not in html


@pytest.mark.parametrize("hook", ["absent", "returns None"])
@pytest.mark.parametrize("profile_id", ["", BP.PRIMARY_PROFILE_ID])
def test_a_blank_port_without_a_container_is_refused(client, request, hook, profile_id):
    if hook == "returns None":
        request.getfixturevalue("relay")["got"] = None
    resp = _mint_form(client, port="", profile_id=profile_id)
    html = resp.get_data(as_text=True)
    assert resp.status_code == 400
    assert "Rendezvous port is required" in html
    assert BANNER not in html
    assert "/kill" not in client.get("/sshim/").get_data(as_text=True).replace("bulk-kill", "")


def test_a_rejected_mint_keeps_the_typed_port_host_and_profile_choice(client):
    """The page script re-applies a profile on load. After a rejection that would swap in another host."""
    html = _mint_form(client, port=22, profile_id="", rendezvous_user="bad user").get_data(as_text=True)
    assert 'value="22"' in _port_field(html)
    assert 'name="rendezvous_host" value="vps.example"' in html
    assert BANNER in html, "an explicit 22 is a pin"
    assert "selected" not in _primary_option(html)
    assert re.search(r'<option value="" selected', html)
    assert not re.search(r"^\s*applyProfile\(\);", html, re.M)
    assert re.search(r"^\s*applyProfile\(\);", client.get("/sshim/mint").get_data(as_text=True), re.M)


@pytest.mark.parametrize("typed,dialled", [("", 2200), ("2201", 2201)])
def test_an_admin_port_is_used_until_another_is_typed(client, monkeypatch, typed, dialled):
    monkeypatch.setattr(BP, "default_relay_host", lambda: "relay.example:2200")
    page = client.get("/sshim/mint").get_data(as_text=True)
    assert 'value="2200"' in _port_field(page)
    assert "relay.example:2200" in _primary_option(page)
    html = _mint_form(client, port=typed, profile_id=BP.PRIMARY_PROFILE_ID).get_data(as_text=True)
    assert f"-p {dialled}" in html


def _reject_primary_mint(client, monkeypatch, *, reason, port):
    """Reject a mint on the primary profile, because the container fails or because of a bad user."""
    if reason == "no container":
        def acquire(name, **kw):
            raise RuntimeError("no free port")
        monkeypatch.setattr(BP, "exclusive_container_acquire", lambda: acquire)
    user = "bad user" if reason == "bad user" else ""
    resp = _mint_form(client, port=port, profile_id=BP.PRIMARY_PROFILE_ID, rendezvous_user=user)
    assert resp.status_code == 400
    return resp.get_data(as_text=True)


@pytest.mark.parametrize("reason", ["no container", "bad user"])
@pytest.mark.parametrize("admin_port", [22, 443, 2200])
def test_a_rejected_mint_with_a_relay_hides_the_admin_port(client, relay, monkeypatch, reason, admin_port):
    """Nobody typed that port and the container would not use it, so it is neither shown nor a risk."""
    monkeypatch.setattr(BP, "default_relay_host", lambda: f"relay.example:{admin_port}")
    html = _reject_primary_mint(client, monkeypatch, reason=reason, port="")
    assert 'value=""' in _port_field(html)
    assert 'name="rendezvous_host" value="relay.example"' in html
    assert BANNER not in html


@pytest.mark.parametrize("reason", ["no container", "bad user"])
def test_a_rejected_mint_with_a_relay_keeps_a_typed_port(client, relay, monkeypatch, reason):
    monkeypatch.setattr(BP, "default_relay_host", lambda: "relay.example:2200")
    html = _reject_primary_mint(client, monkeypatch, reason=reason, port=22)
    assert 'value="22"' in _port_field(html)
    assert BANNER in html


def test_a_rejected_mint_without_a_relay_shows_the_admin_port_it_would_dial(client, monkeypatch):
    monkeypatch.setattr(BP, "default_relay_host", lambda: "relay.example:22")
    html = _reject_primary_mint(client, monkeypatch, reason="bad user", port="")
    assert 'value="22"' in _port_field(html)
    assert BANNER in html


def test_a_profile_saved_without_a_port_stays_without_one(client):
    page = client.get("/sshim/profiles").get_data(as_text=True)
    assert "value=" not in _port_field(page)
    resp = client.post("/sshim/profiles", data={
        "name": "floating", "topology": "relay_reverse_socks",
        "rendezvous_host": "vps.example", "rendezvous_port": "",
    })
    assert resp.status_code == 302
    page = client.get("/sshim/profiles").get_data(as_text=True)
    assert "vps.example · no fixed port" in page
    option = re.search(r'data-rhost="vps.example"\s+data-rport="([^"]*)"',
                       client.get("/sshim/mint").get_data(as_text=True))
    assert option and option.group(1) == ""


def test_a_stored_direct_pivot_shows_no_made_up_rendezvous_port(client):
    """Direct is no longer minted, but a session from before that still has its page."""
    prof = Profile(name="t", topology="direct_socks", anchor_host="a.example", anchor_port=22022)
    with client.application.extensions["sshim"].session_factory() as db:
        row = models.Session(
            profile_name="t", topology=prof.topology, socks_port=40001, jump_port=40002, ssh_user="pdeadbeef",
            expires_at=now_utc() + timedelta(minutes=30), params=profile_params(prof),
        )
        db.add(row)
        db.commit()
        url = f"/sshim/sessions/{row.id}"
    resp = client.get(url)
    html = resp.get_data(as_text=True)
    assert resp.status_code == 200 and "-p 22022" in html
    assert "—:22" not in html and ":None" not in html


# ── kill needs a confirmation ───────────────────────────────────────────────
#
# A kill is one-way: the operator re-stages the anchor and dials again. One click from the detail page
# was too cheap for that, so the POST renders a confirmation unless it carries confirm=1.


def _mint_one(client):
    resp = client.post("/sshim/mint", data={
        "profile_id": "", "topology": "relay_reverse_socks",
        "rendezvous_host": "vps.example", "rendezvous_port": "22",
        "rendezvous_user": "sshim", "ttl_minutes": "30",
    })
    assert resp.status_code in (200, 201)
    html = resp.get_data(as_text=True)
    import re as _re
    m = _re.search(r"/sshim/sessions/([0-9a-f-]{36})", html)
    assert m, "could not find the session id on the detail page"
    return m.group(1)


def test_kill_without_confirm_asks_first_and_does_not_kill(client):
    sid = _mint_one(client)
    resp = client.post(f"/sshim/sessions/{sid}/kill", data={})
    assert resp.status_code == 200, "an unconfirmed kill must not perform the kill"
    html = resp.get_data(as_text=True)
    assert "Kill this pivot?" in html
    assert 'name="confirm" value="1"' in html
    # still alive
    detail = client.get(f"/sshim/sessions/{sid}").get_data(as_text=True)
    assert "Kill this pivot" in detail


def test_kill_with_confirm_performs_it(client):
    sid = _mint_one(client)
    resp = client.post(f"/sshim/sessions/{sid}/kill", data={"confirm": "1"})
    assert resp.status_code in (302, 303)
    detail = client.get(f"/sshim/sessions/{sid}").get_data(as_text=True)
    assert "Kill this pivot" not in detail, "a confirmed kill must take effect"


def test_the_confirmation_never_claims_nothing_is_connected(client):
    """Phase 1 cannot see the rendezvous, so it must say it does not know — not 'nothing attached'."""
    sid = _mint_one(client)
    html = client.post(f"/sshim/sessions/{sid}/kill", data={}).get_data(as_text=True)
    assert "cannot see this rendezvous" in html
