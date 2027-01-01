"""The button page of a read-limited paste in a real browser (#458): its double-click guard and colours.

The guard must stop a double click from spending two reads, and must never leave the buttons dead: not
after Back (Chromium restores the page with its old script state) and not after a request that never got
an answer. Playwright turns the back/forward cache off by default, which would hide the first case, so
the browser is started with the cache on.

Skips when no browser binary is installed.
"""

from __future__ import annotations

import contextlib
import socket
import threading
import time

import pytest
from sqlalchemy import select
from werkzeug.serving import make_server

from pastel.models import Paste
from pastel.service import create

playwright = pytest.importorskip("playwright.sync_api")
from playwright.sync_api import Error as PlaywrightError  # noqa: E402
from playwright.sync_api import expect, sync_playwright  # noqa: E402

# Lotek's light theme: the page background and the accent its links use.
LIGHT = "html,body{background:#f3f5f7} :root{--accent:#0f766e}"

# WCAG contrast of an element's text against the first solid background behind it.
CONTRAST = """el => {
  const rgba = c => { const m = c.match(/[\\d.]+/g).map(Number); return m.length < 4 ? [...m, 1] : m; };
  const lum = c => c.slice(0, 3).map(v => v / 255)
    .map(v => v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4)
    .reduce((sum, v, i) => sum + v * [0.2126, 0.7152, 0.0722][i], 0);
  let box = el;
  while (rgba(getComputedStyle(box).backgroundColor)[3] === 0) box = box.parentElement;
  const [lo, hi] = [lum(rgba(getComputedStyle(el).color)), lum(rgba(getComputedStyle(box).backgroundColor))]
    .sort((a, b) => a - b);
  return (hi + 0.05) / (lo + 0.05);
}"""


class Site:
    """The app on a real port. ``fault`` decides what happens to a POST before the app sees it."""

    def __init__(self, app):
        self._app = app
        self.fault = None  # None | "slow" | "hang" | "drop"
        self.release = threading.Event()
        self.server = make_server("127.0.0.1", 0, self, threaded=True)
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def __call__(self, environ, start_response):
        if environ["REQUEST_METHOD"] == "POST":
            fault = self.fault
            if fault == "slow":
                time.sleep(0.5)
            elif fault in ("hang", "drop"):
                if fault == "hang":
                    self.release.wait(20)
                with contextlib.suppress(OSError):
                    environ["werkzeug.socket"].shutdown(socket.SHUT_RDWR)
                raise ConnectionAbortedError
        return self._app(environ, start_response)


@pytest.fixture
def site(app):
    s = Site(app)
    thread = threading.Thread(target=s.server.serve_forever, daemon=True)
    thread.start()
    yield s
    s.release.set()
    s.server.shutdown()
    thread.join(5)


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as p:
        try:
            b = p.chromium.launch(
                channel="chromium", ignore_default_args=["--disable-back-forward-cache"]
            )
        except PlaywrightError as exc:
            pytest.skip(f"no browser: {str(exc).splitlines()[0]}")
        yield b
        b.close()


@pytest.fixture
def page(browser):
    context = browser.new_context()
    yield context.new_page()
    context.close()


def _paste(session_factory, author_id=None, **kw) -> str:
    with session_factory() as db:
        return create(db, title="t", body="BODY-MARK", author_id=author_id, max_reads=5, **kw).guid


def _reads(session_factory, guid) -> int:
    with session_factory() as db:
        return db.scalar(select(Paste.read_count).where(Paste.guid == guid))


def _open_paste(page):
    page.get_by_role("button", name="Open paste").click()
    expect(page.locator(".px-open")).to_have_count(0)


def _back_from_cache(page):
    page.go_back(wait_until="commit")
    expect(page.locator(".px-open")).to_be_visible()
    assert page.evaluate("window.kept") == 1, "loaded anew, so this shows nothing about a restored page"


@pytest.mark.parametrize("drop_box", [False, True])
def test_back_from_raw_leaves_the_buttons_working(site, page, session_factory, drop_box):
    """A drop box answers "Open raw" with 404. Back from there must work as well."""
    guid = _paste(session_factory, upload_only=drop_box, allow_uploads=drop_box)
    page.goto(f"{site.url}/pastel/p/{guid}")
    page.evaluate("window.kept = 1")
    page.get_by_role("button", name="Open raw").click()
    page.wait_for_url("**/raw")
    before = _reads(session_factory, guid)
    _back_from_cache(page)
    _open_paste(page)
    assert _reads(session_factory, guid) == before + 1


def test_back_from_a_lost_connection_leaves_the_buttons_working(site, page, session_factory):
    """Only "Open raw": the error page of "Open paste" has this page's URL and takes its place in the
    history, so there is no Back to this page."""
    guid = _paste(session_factory)
    page.goto(f"{site.url}/pastel/p/{guid}")
    page.evaluate("window.kept = 1")
    site.fault = "drop"
    page.get_by_role("button", name="Open raw").click()
    page.wait_for_function("location.protocol === 'chrome-error:'")
    site.fault = None
    _back_from_cache(page)
    _open_paste(page)
    assert _reads(session_factory, guid) == 1


@pytest.mark.parametrize("button", ["Open raw", "Open paste"])
def test_a_stopped_request_leaves_the_buttons_working(site, page, session_factory, button):
    """No Back here: the reader presses Stop and is still on the same page."""
    guid = _paste(session_factory)
    page.goto(f"{site.url}/pastel/p/{guid}")
    site.fault = "hang"
    page.get_by_role("button", name=button).click(no_wait_after=True)
    page.wait_for_timeout(300)
    page.context.new_cdp_session(page).send("Page.stopLoading")
    site.fault = None
    page.wait_for_timeout(2100)
    _open_paste(page)
    assert _reads(session_factory, guid) == 1


def test_a_double_click_spends_one_read(site, page, session_factory):
    guid = _paste(session_factory)
    page.goto(f"{site.url}/pastel/p/{guid}")
    site.fault = "slow"
    box = page.get_by_role("button", name="Open paste").bounding_box()
    x, y = box["x"] + 5, box["y"] + 5
    page.mouse.click(x, y)
    page.wait_for_timeout(150)  # a person's pace: Chromium merges two submits without a gap by itself
    page.mouse.click(x, y)
    expect(page.locator(".px-open")).to_have_count(0)
    page.wait_for_timeout(800)  # a second POST would be counted by now
    assert _reads(session_factory, guid) == 1


@pytest.mark.parametrize("theme", ["", LIGHT], ids=["dark", "light"])
def test_the_read_buttons_are_readable_in_both_themes(site, page, session_factory, hooks, theme):
    guid = _paste(session_factory, author_id=hooks["actor"].id)
    with session_factory() as db:
        owner_url = f"/pastel/{db.scalar(select(Paste.id).where(Paste.guid == guid))}"

    def contrast(name):
        page.add_style_tag(content=theme or "x{}")
        return page.get_by_role("button", name=name, exact=True).evaluate(CONTRAST)

    page.goto(f"{site.url}/pastel/p/{guid}")
    assert contrast("Open paste") >= 4.5
    assert contrast("Open raw") >= 4.5
    _open_paste(page)
    assert contrast("view raw") >= 4.5
    page.goto(f"{site.url}{owner_url}")
    assert contrast("raw") >= 4.5
