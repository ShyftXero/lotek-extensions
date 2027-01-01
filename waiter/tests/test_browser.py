"""The live pages in Chromium: they update without a reload, and captured content stays text."""

from __future__ import annotations

import threading
import uuid

import pytest
from conftest import record
from werkzeug.serving import make_server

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
