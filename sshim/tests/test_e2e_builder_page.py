"""The builder pages in a real browser: they work with the server gone, and save, edit and report.

Skips when Playwright's browser is not installed, like vector's browser tests."""
from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest
from flask import Flask
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool
from werkzeug.serving import make_server

import sshim
from sshim.models import Session

playwright = pytest.importorskip("playwright.sync_api")


@pytest.fixture(scope="module")
def browser():
    with playwright.sync_playwright() as p:
        try:
            chromium = p.chromium.launch()
        except playwright.Error as exc:
            pytest.skip(f"no browser: {exc}")
        yield chromium
        chromium.close()


@pytest.fixture
def site(tmp_path, browser):
    app = Flask(__name__)
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    cfg = sshim.register(app, engine, instance_path=tmp_path)
    server = make_server("127.0.0.1", 0, app)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    running = [server]

    def stop():
        if running:
            running.pop().shutdown()
            server.server_close()

    page = browser.new_page()
    page.set_default_timeout(10_000)
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    yield SimpleNamespace(page=page, url=f"http://127.0.0.1:{server.server_port}/sshim", stop=stop, cfg=cfg)
    page.close()
    stop()
    assert errors == []


def _commands(page) -> list[str]:
    return page.locator("#builder-out pre").all_text_contents()


@pytest.mark.parametrize("transport,count", [("direct", 3), ("reverse", 3)])
def test_the_builder_works_with_the_server_gone(site, transport, count):
    page = site.page
    page.goto(f"{site.url}/build/{transport}")
    site.stop()
    requests: list[str] = []
    page.on("request", lambda r: requests.append(r.url))

    assert "Fill in: " in page.locator("#builder-out").inner_text()
    assert page.locator("#builder-save").is_disabled()
    if transport == "reverse":
        page.get_by_label("Server host").fill("ops.example")
    page.get_by_label("Anchor host").fill("dmz.example")
    assert len(_commands(page)) == count
    page.get_by_label("SOCKS port").fill("9050")
    assert any("-D 127.0.0.1:9050 " in c for c in _commands(page)), "the text follows each keystroke"
    assert requests == [], "no request to compute a command"

    page.locator("#builder-save").click()
    page.get_by_text("Not saved:").wait_for()
    assert len(_commands(page)) == count and page.locator("#builder-save").is_enabled()


def test_a_bad_field_is_named_and_removes_the_commands(site):
    page = site.page
    page.goto(f"{site.url}/build/direct")
    page.get_by_label("Anchor host").fill("a.example; id")
    assert _commands(page) == [] and page.locator("#builder-save").is_disabled()
    assert page.locator("#error-anchor_host").inner_text() == "use a host name or an IP address"
    assert page.get_by_label("Anchor host").get_attribute("aria-invalid") == "true"


@pytest.mark.parametrize("transport,fields", [
    ("direct", ["anchor_port", "socks_port", "keepalive"]),
    ("reverse", ["server_port", "publish_port", "anchor_port", "socks_port", "keepalive"]),
])
def test_a_half_typed_number_is_an_error_and_not_the_default(site, transport, fields):
    """The browser reports an empty value for such text, and empty means "use the default"."""
    page = site.page
    page.goto(f"{site.url}/build/{transport}")
    if transport == "reverse":
        page.get_by_label("Server host").fill("ops.example")
    page.get_by_label("Anchor host").fill("dmz.example")
    for name in fields:
        field = page.locator(f"[name={name}]")
        before = field.input_value()
        field.fill("")
        field.press_sequentially("2222-")
        assert _commands(page) == [], name
        assert page.locator(f"#error-{name}").inner_text().startswith("use a number from "), name
        field.fill(before)
        assert _commands(page), name


def test_copy_then_save_then_edit(site):
    page = site.page
    page.context.grant_permissions(["clipboard-read", "clipboard-write"])
    page.goto(f"{site.url}/build/direct")
    page.get_by_label("Anchor host").fill("10.0.0.1")
    shown = _commands(page)
    page.get_by_role("button", name="Copy You: OpenSSH").click()
    page.get_by_text("copied ✓").wait_for()
    assert page.evaluate("navigator.clipboard.readText()") == shown[0]

    page.get_by_label("Client").fill("ABC Corp")
    page.locator("#builder-save").click()
    page.wait_for_url("**/sshim/commands/*")
    assert page.locator(".pane pre").all_text_contents() == shown

    page.get_by_role("link", name="Edit").click()
    assert _commands(page) == shown, "the saved inputs give the saved text"
    page.get_by_label("Anchor host").fill("10.0.0.2")
    edited = _commands(page)
    page.get_by_role("button", name="Save edit").click()
    page.wait_for_url("**/sshim/commands/*")
    assert page.locator(".pane pre").all_text_contents() == edited + shown
    page.goto(f"{site.url}/commands?client=abc")
    assert "edited 1 time" in page.locator("#commands-table").inner_text()


def test_a_refused_save_says_why(site):
    page = site.page
    page.goto(f"{site.url}/build/direct")
    page.get_by_label("Anchor host").fill("10.0.0.1")
    site.cfg.extras["can_write"] = lambda: False
    page.locator("#builder-save").click()
    page.get_by_text("Not saved: the server refused it (403)").wait_for()


def test_the_sshuttle_toggle_shows_its_fields_and_survives_a_refused_mint(site):
    page = site.page
    page.goto(f"{site.url}/mint")
    subnet = page.get_by_label("CIDR")
    assert not subnet.is_visible()
    page.get_by_label("sshuttle").check()
    subnet.fill("10.9.0.0/16")
    page.get_by_role("button", name="Mint").click()
    page.locator("#form-error").wait_for()
    assert page.get_by_label("sshuttle").is_checked() and subnet.input_value() == "10.9.0.0/16"


def _save_profile(site):
    site.page.request.post(f"{site.url}/profiles", form={
        "name": "acme-dmz", "topology": "relay_reverse_socks",
        "rendezvous_host": "vps.example", "rendezvous_port": "22022"})


@pytest.mark.parametrize("choice", ["ad-hoc", "profile", "lotek host"])
@pytest.mark.parametrize("mistake", ["bad user", "no anchor"])
def test_a_corrected_mint_uses_the_rendezvous_the_page_shows(site, choice, mistake):
    page = site.page
    _save_profile(site)
    page.goto(f"{site.url}/mint")
    profile = page.locator("#profile_id")
    host, port, user = (page.locator(f"[name=rendezvous_{n}]") for n in ("host", "port", "user"))
    if choice == "ad-hoc":
        profile.select_option("")
        host.fill("vps.example")
        port.fill("22022")
    elif choice == "profile":
        profile.select_option(label="acme-dmz")
    else:
        port.fill("2201")  # without a relay container nobody knows this host's sshd port
    chosen = profile.input_value()
    user.fill("a b" if mistake == "bad user" else "me")
    if mistake == "no anchor":
        page.get_by_label("sshuttle").check()
    page.get_by_role("button", name="Mint").click()
    page.locator("#form-error").wait_for()

    shown = (host.input_value(), port.input_value())
    assert shown == (("127.0.0.1", "2201") if choice == "lotek host" else ("vps.example", "22022"))
    assert profile.input_value() == chosen
    user.fill("me")
    if mistake == "no anchor":
        page.locator("#anc-host").fill("10.9.0.5")
    page.get_by_role("button", name="Mint").click()
    page.get_by_text("Operator leg").wait_for()
    with site.cfg.session_factory() as db:
        (row,) = db.query(Session).all()
        assert (row.params["rendezvous_host"], str(row.params["rendezvous_port"])) == shown
        assert str(row.profile_id or "") == (chosen if choice == "profile" else "")


def test_a_port_left_blank_stays_blank_after_a_refused_mint(site):
    page = site.page
    page.goto(f"{site.url}/mint")
    page.locator("#profile_id").select_option("")
    page.locator("#rv-host").fill("")
    page.get_by_role("button", name="Mint").click()
    page.locator("#form-error").wait_for()
    assert page.locator("[name=rendezvous_port]").input_value() == ""


def test_the_controls_of_a_session_leg_stay_together_on_a_phone(site):
    page = site.page
    page.set_viewport_size({"width": 390, "height": 800})
    page.goto(f"{site.url}/mint")
    page.locator("[name=rendezvous_port]").fill("22022")
    page.get_by_role("button", name="Mint").click()
    page.get_by_text("Operator leg").wait_for()
    for leg in ("operator", "anchor"):
        controls = page.locator(f"[data-leg={leg}] .row > *")
        boxes = [controls.nth(i).bounding_box() for i in range(controls.count())]
        assert len(boxes) == 5
        for left, right in zip(boxes, boxes[1:], strict=False):
            if right["x"] > left["x"]:  # on the same line
                assert right["x"] - left["x"] - left["width"] <= 11, "only the gap of the row"


LONG_HOST = "bastion01.prod.internal.northwindtraders.example"


def _fits(page) -> None:
    wide = page.evaluate("[document.documentElement.scrollWidth, document.documentElement.clientWidth]")
    assert wide[0] <= wide[1], f"{page.url} scrolls sideways: {wide}"


@pytest.mark.parametrize("transport", ["direct", "reverse"])
@pytest.mark.parametrize("host,client", [
    (LONG_HOST, ""), ("2001:db8:85a3::8a2e:370:7334", ""), ("dmz.example", "NorthwindTradersInternational")])
def test_long_names_break_on_a_phone(site, transport, host, client):
    page = site.page
    page.set_viewport_size({"width": 390, "height": 800})
    page.goto(f"{site.url}/build/{transport}")
    if transport == "reverse":
        page.get_by_label("Server host").fill(host)
    page.get_by_label("Anchor host").fill(host)
    page.get_by_label("Client").fill(client)
    assert _commands(page)
    _fits(page)
    page.locator("#builder-save").click()
    page.wait_for_url("**/sshim/commands/*")
    assert page.locator("h1").inner_text() == (client or host)
    _fits(page)
    page.get_by_role("link", name="Edit").click()
    assert _commands(page)
    _fits(page)
    page.get_by_label("Note").fill("edited")
    page.get_by_role("button", name="Save edit").click()
    page.wait_for_url("**/sshim/commands/*")
    page.locator("details summary").click()
    _fits(page)
    page.goto(f"{site.url}/commands")
    _fits(page)


def test_the_list_shows_the_link_to_a_record_with_long_names(site):
    page = site.page
    page.set_viewport_size({"width": 1008, "height": 800})  # a box of 960, as inside lotek at 1280
    page.goto(f"{site.url}/build/direct")
    page.get_by_label("Anchor host").fill(LONG_HOST)
    page.get_by_label("Client").fill("NorthwindTradersInternational")
    page.get_by_label("Engagement").fill("ExternalPerimeterAssessment2027")
    page.get_by_label("Note").fill("pivot for the DMZ bastion, " + "x" * 40)
    page.locator("#builder-save").click()
    page.wait_for_url("**/sshim/commands/*")
    page.goto(f"{site.url}/commands")
    box = page.locator(".table-scroll").bounding_box()
    link = page.get_by_role("link", name="open →").bounding_box()
    assert box["width"] == 960
    assert link["x"] + link["width"] <= box["x"] + box["width"]
