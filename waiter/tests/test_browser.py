"""The live pages in Chromium: they update without a reload, and captured content stays text."""

from __future__ import annotations

import threading
import uuid
from datetime import datetime, timedelta

import pytest
from conftest import record
from werkzeug.serving import make_server

from waiter.models import CaptureSession

playwright = pytest.importorskip("playwright.sync_api")
from playwright.sync_api import sync_playwright  # noqa: E402

HOSTILE = '<img src=x onerror="window.__xss=1"><script>window.__xss=1</script>'


@pytest.fixture
def site(app):
    server = make_server("127.0.0.1", 0, app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


@pytest.fixture
def page():
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch()
        except playwright.Error as exc:
            pytest.skip(f"no browser: {exc}")
        page = browser.new_page()
        page.set_default_timeout(10_000)
        yield page
        browser.close()


def test_a_session_from_start_to_deletion_without_a_reload(site, page, operator, fake_client):
    asked: list[str] = []
    page.on("request", lambda request: asked.append(request.url))
    page.goto(f"{site}/waiter/")
    page.get_by_text("No sessions yet").wait_for()
    assert page.get_by_label("Private server").is_disabled()
    page.get_by_label("Interaction server").select_option("oast.me")
    page.get_by_role("button", name="Start capture").click()
    page.get_by_text("Nothing received yet.").wait_for()

    session_id = uuid.UUID(page.url.rsplit("/", 1)[1])
    operator.until(session_id, lambda row: row.address)
    page.get_by_text("abc.oast.me").wait_for()
    page.get_by_role("button", name="Received").click()  # the reader changes the sort

    fake_client.feed(record(**{"remote-address": HOSTILE, "raw-request": HOSTILE, "full-id": "http://abc.oast.me/"}))
    operator.until(session_id, lambda row: row.stored_count == 1)
    row = page.locator("tbody tr")
    row.wait_for()
    assert HOSTILE in row.inner_text()
    assert page.locator("th[aria-sort=ascending]").inner_text() == "Received"
    assert row.locator("a").count() == 1  # the detail page, never the captured address

    assert page.locator(".lk-table-more").is_hidden()

    row.locator("a").click()
    page.get_by_role("heading", name="Request").wait_for()
    assert page.locator("pre").first.inner_text() == HOSTILE
    page.go_back()

    page.get_by_role("button", name="Stop capture").click()
    operator.until(session_id, lambda row: row.ended_at)
    page.get_by_text("Stopped after a final drain").wait_for()
    assert page.get_by_role("button", name="Stop capture").is_hidden()
    page.get_by_text("Delete session", exact=True).click()
    page.get_by_role("button", name="Delete session and evidence").click()
    page.get_by_text("No sessions yet").wait_for()

    assert page.evaluate("window.__xss") is None
    assert all(url.startswith(site) for url in asked), asked


def test_a_lost_sign_in_is_said_aloud(site, page, operator, host, monkeypatch):
    from waiter import blueprint

    monkeypatch.setattr(blueprint, "STREAM_SECONDS", 0.5)
    session_id = operator.start()
    page.goto(f"{site}/waiter/sessions/{session_id}")
    page.get_by_text("Nothing received yet.").wait_for()
    host.user = None
    page.get_by_text("Live updates stopped.").wait_for()


def test_a_session_deleted_by_somebody_else_leaves_the_open_list(site, page, client, operator):
    gone, kept = operator.collecting(), operator.collecting()
    client.post(f"/waiter/sessions/{gone}/stop")
    operator.until(gone, lambda row: row.ended_at)
    page.goto(f"{site}/waiter/")
    page.get_by_text("2 rows").wait_for()
    client.post(f"/waiter/sessions/{gone}/delete")
    page.get_by_text("1 row", exact=True).wait_for()
    assert page.locator("tbody a").get_attribute("href").endswith(str(kept))


def _contact(cfg, session_id, minute: int) -> None:
    """The fake client never polls, so the time of a poll is written by hand."""
    with cfg.session_factory() as db:
        db.get(CaptureSession, session_id).contact_at = datetime(2027, 1, 1, 12) + timedelta(minutes=minute)
        db.commit()


def test_a_contact_leaves_what_the_reader_selected(site, page, operator, cfg):
    session_id = operator.collecting()
    _contact(cfg, session_id, 0)
    page.goto(f"{site}/waiter/sessions/{session_id}")
    address, contact = page.locator("[data-field=address]"), page.locator("[data-field=contact_at]")
    page.get_by_text("Nothing received yet.").wait_for()

    def contact_again(minute):
        _contact(cfg, session_id, minute)
        page.get_by_text(f"2027-01-01T12:0{minute}:00Z").wait_for()

    contact_again(1)
    address.evaluate("node => getSelection().selectAllChildren(node)")
    contact_again(2)
    assert page.evaluate("getSelection().toString()") == address.inner_text()
    # lotek makes each time focusable. The focus stays there when the time changes.
    contact.evaluate("node => { node.innerHTML = '<time tabindex=0>' + node.textContent + '</time>'; }")
    page.focus("time")
    contact_again(3)
    assert page.evaluate("document.activeElement.dataset.field") == "contact_at"


def test_a_page_without_contact_says_that_it_is_stale(site, page, operator, fake_client, monkeypatch):
    from waiter import blueprint

    monkeypatch.setattr(blueprint, "STREAM_SECONDS", 0.5)
    monkeypatch.setattr(blueprint, "STREAM_POLL_SECONDS", 0.1)
    session_id = operator.collecting()
    page.clock.install()
    page.goto(f"{site}/waiter/sessions/{session_id}")
    page.get_by_text("Nothing received yet.").wait_for()
    warning = page.get_by_text("This page is not up to date.")
    page.context.set_offline(True)
    page.wait_for_timeout(1000)  # offline cuts no open stream: it ends by itself, and no new one can start
    fake_client.feed(record())
    operator.until(session_id, lambda row: row.stored_count == 1)
    assert warning.is_hidden()  # a normal reconnect takes two seconds and says nothing
    page.clock.fast_forward(11_000)
    warning.wait_for()
    assert page.locator("tbody tr").count() == 0
    page.context.set_offline(False)
    page.locator("tbody tr").wait_for()
    assert warning.is_hidden()


def test_a_stream_that_goes_silent_is_stale_and_a_quiet_session_is_not(site, page, operator, monkeypatch):
    from waiter import blueprint

    monkeypatch.setattr(blueprint, "STREAM_POLL_SECONDS", 0.2)
    session_id = operator.collecting()
    page.clock.install()
    page.goto(f"{site}/waiter/sessions/{session_id}")
    page.get_by_text("Nothing received yet.").wait_for()
    warning = page.get_by_text("This page is not up to date.")
    for _ in range(3):  # 24 seconds in which nothing is captured
        page.clock.fast_forward(8_000)
        page.wait_for_timeout(500)
        assert warning.is_hidden()
    monkeypatch.setattr(blueprint, "STREAM_POLL_SECONDS", 4)  # the connection stays open and says nothing
    page.wait_for_timeout(500)
    page.clock.fast_forward(11_000)
    warning.wait_for()
    warning.wait_for(state="hidden")  # the next sign of life


@pytest.mark.parametrize("width", [390, 768, 1280, 1440, 1920])
def test_a_time_as_lotek_shows_it_stays_in_its_column(site, page, operator, cfg, fake_client, width):
    session_id = operator.collecting()
    fake_client.feed(record())
    operator.until(session_id, lambda row: row.stored_count == 1)
    _contact(cfg, session_id, 0)
    page.set_viewport_size({"width": width, "height": 900})
    for path in (f"sessions/{session_id}", f"interactions/{operator.interactions(session_id)[0].id}"):
        page.goto(f"{site}/waiter/{path}")
        # lotek's timefmt.js and kit.css: each time in the zone of the reader, on one line.
        found = page.evaluate("""() => {
          const wide = [];
          for (const dd of document.querySelectorAll('.wt-facts dd')) {
            if (!/^\\d{4}-.*Z/.test(dd.textContent)) continue;
            dd.innerHTML = '<time style="white-space:nowrap">2027-12-28 20:48:28 UTC+12:45</time>';
            wide.push(dd.firstChild.getBoundingClientRect().right - dd.getBoundingClientRect().right);
          }
          return wide;
        }""")
        assert len(found) == 2 and max(found) <= 0, found


def test_the_session_list_shows_all_its_columns_at_once(site, page, operator):
    operator.collecting()

    def as_lotek_shows_it(route):
        reply = route.fetch()
        time = "2026-12-29 10:33:28 UTC+13:45"  # the longest that timefmt.js writes
        long = {"address": "c" * 33 + ".oast.online", "server": "oast.online", "state": "interrupted",
                "label": "", "created_at": time, "contact_at": time}
        route.fulfill(response=reply, json=[row | long for row in reply.json()])

    page.route("**/sessions.json", as_lotek_shows_it)
    # In lotek's shell, a window of 1280 leaves the list 974.
    page.set_viewport_size({"width": 1006, "height": 900})
    page.goto(f"{site}/waiter/")
    page.locator("tbody tr").wait_for()
    box = page.locator(".lk-table-scroll")
    assert box.evaluate("node => node.parentNode.clientWidth") == 974
    assert box.evaluate("node => node.scrollWidth - node.clientWidth") == 0
    assert page.locator("th[aria-sort=descending]").inner_text() == "Started"
