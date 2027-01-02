"""Reading a read-limited paste in a real browser (#458): double-click guard, CSRF token and colours.

The guard must stop a double click from spending two reads, and must never leave the buttons dead: not
after Back (Chromium restores the page with its old script state) and not after a request that never got
an answer. Playwright turns the back/forward cache off by default, which would hide the first case, so
the browser is started with the cache on.

The second half runs behind the CSRF rule of lotek: a SameSite=Strict session cookie, and a redirect to the
login page for a POST whose token does not fit the session.

Skips when no browser binary is installed.
"""

from __future__ import annotations

import contextlib
import io
import socket
import threading
import time

import pytest
from flask import redirect, request
from flask_wtf import CSRFProtect
from flask_wtf.csrf import CSRFError, generate_csrf
from sqlalchemy import select
from werkzeug.serving import make_server

from pastel.models import Paste
from pastel.service import create, upload_file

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
    """The app on a real port. ``fault`` decides what happens to a request with ``fault_method`` before
    the app sees it."""

    def __init__(self, app):
        self._app = app
        self.fault = None  # None | "slow" | "hang" | "drop"
        self.fault_method = "POST"
        self.release = threading.Event()
        self.server = make_server("127.0.0.1", 0, self, threaded=True)
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def __call__(self, environ, start_response):
        if environ["REQUEST_METHOD"] == self.fault_method:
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
        return create(db, title="t", body="BODY-MARK", author_id=author_id, **{"max_reads": 5, **kw}).guid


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


# --------------------------------------------------------------------------- behind the host's CSRF rule


@pytest.fixture
def csrf_site(app, site):
    """``site`` with the CSRF rule of lotek core. Core's base page issues a token on every page."""
    app.config.update(SESSION_COOKIE_SAMESITE="Strict", WTF_CSRF_CHECK_DEFAULT=False)
    csrf = CSRFProtect(app)

    @app.before_request
    def _host_rule():
        if request.method == "POST":
            csrf.protect()
        elif request.path != "/login":
            generate_csrf()

    @app.errorhandler(CSRFError)
    def _expired(_exc):
        return redirect("/login?reason=expired")

    @app.get("/login")
    def _login():
        return "LOGIN"

    return site


def _open_from_mail(page, *urls):
    """Open each link in a tab of its own from a page of another site, as a mail or a chat does."""
    links = "".join(f'<a target="_blank" href="{u}">link {i}</a>' for i, u in enumerate(urls))
    page.route("http://mail.example/", lambda route: route.fulfill(body=links, content_type="text/html"))
    page.goto("http://mail.example/")
    tabs = []
    for i in range(len(urls)):
        with page.expect_popup() as popup:
            page.get_by_text(f"link {i}").click()
        popup.value.wait_for_load_state()
        tabs.append(popup.value)
    return tabs


@pytest.mark.parametrize("second", [5, None], ids=["limited", "unlimited"])
@pytest.mark.parametrize("button", ["Open paste", "Open raw"])
def test_a_second_link_does_not_lock_the_first(csrf_site, page, session_factory, button, second):
    guid = _paste(session_factory)
    other = _paste(session_factory, max_reads=second)
    tab, _ = _open_from_mail(page, *(f"{csrf_site.url}/pastel/p/{g}" for g in (guid, other)))
    tab.get_by_role("button", name=button).click()
    expect(tab.get_by_text("BODY-MARK")).to_be_visible()
    assert _reads(session_factory, guid) == 1


@pytest.mark.parametrize("button", ["view raw", "notes.txt"])
def test_a_second_link_does_not_lock_the_opened_paste(csrf_site, page, session_factory, blobs, button):
    """With two reads there is none left to come back with, so the button must work the first time."""
    guid = _paste(session_factory, max_reads=2, allow_uploads=True)
    with session_factory() as db:
        upload_file(
            db, blobs, guid, stream=io.BytesIO(b"FILE-MARK"), display_name="notes.txt",
            claimed_type="text/plain",
        )
    (tab,) = _open_from_mail(page, f"{csrf_site.url}/pastel/p/{guid}")
    _open_paste(tab)
    _open_from_mail(page, f"{csrf_site.url}/pastel/p/{_paste(session_factory)}")
    if button == "notes.txt":
        with tab.expect_download() as download:
            tab.get_by_role("button", name=button).click()
        assert download.value.path().read_bytes() == b"FILE-MARK"
    else:
        tab.get_by_role("button", name=button).click()
        tab.wait_for_url("**/raw")
        expect(tab.get_by_text("BODY-MARK")).to_be_visible()
    assert _reads(session_factory, guid) == 2


@pytest.mark.parametrize("restored", [False, True])
def test_an_expired_token_is_renewed(app, csrf_site, page, session_factory, restored):
    app.config["WTF_CSRF_TIME_LIMIT"] = 1
    guid = _paste(session_factory)
    page.goto(f"{csrf_site.url}/pastel/p/{guid}")
    page.evaluate("window.kept = 1")
    if restored:
        page.goto(f"{csrf_site.url}/login")
    page.wait_for_timeout(2500)
    if restored:
        _back_from_cache(page)
    _open_paste(page)
    expect(page.get_by_text("BODY-MARK")).to_be_visible()
    assert _reads(session_factory, guid) == 1


@pytest.mark.parametrize("button", ["Open paste", "view raw"])
def test_a_double_click_during_the_token_request_spends_one_read(
    csrf_site, page, session_factory, button
):
    guid = _paste(session_factory)
    page.goto(f"{csrf_site.url}/pastel/p/{guid}")
    if button == "view raw":
        _open_paste(page)
    before = _reads(session_factory, guid)
    csrf_site.fault, csrf_site.fault_method = "slow", "GET"
    box = page.get_by_role("button", name=button).bounding_box()
    for _ in range(2):
        page.mouse.click(box["x"] + 5, box["y"] + 5)
        page.wait_for_timeout(150)
    page.wait_for_timeout(1500)
    assert _reads(session_factory, guid) == before + 1


def test_leaving_during_the_token_request_spends_nothing(csrf_site, page, session_factory):
    guid = _paste(session_factory)
    page.goto(f"{csrf_site.url}/pastel/p/{guid}")
    page.evaluate("window.kept = 1")
    csrf_site.fault, csrf_site.fault_method = "hang", "GET"
    page.get_by_role("button", name="Open paste").click()
    page.wait_for_timeout(200)
    page.goto("about:blank")
    csrf_site.fault = None
    _back_from_cache(page)
    csrf_site.release.set()  # the old request ends now, and must not send the form after all
    page.wait_for_timeout(500)
    assert _reads(session_factory, guid) == 0
    _open_paste(page)
    assert _reads(session_factory, guid) == 1


@pytest.mark.parametrize("fault", ["drop", "hang"])
def test_without_an_answer_to_the_token_request_the_form_is_sent_as_it_is(
    csrf_site, page, session_factory, fault
):
    guid = _paste(session_factory)
    page.goto(f"{csrf_site.url}/pastel/p/{guid}")
    csrf_site.fault, csrf_site.fault_method = fault, "GET"
    page.get_by_role("button", name="Open paste").click()
    expect(page.get_by_text("BODY-MARK")).to_be_visible(timeout=10_000)
    assert _reads(session_factory, guid) == 1


def test_a_used_up_paste_answers_404_and_not_the_login_page(csrf_site, page, session_factory):
    guid = _paste(session_factory, max_reads=1)
    (tab,) = _open_from_mail(page, f"{csrf_site.url}/pastel/p/{guid}")
    _open_paste(tab)
    _open_from_mail(page, f"{csrf_site.url}/pastel/p/{_paste(session_factory)}")
    tab.get_by_role("button", name="view raw").click()
    expect(tab.get_by_role("heading", name="Not Found")).to_be_visible()


def test_the_buttons_work_without_javascript(csrf_site, browser, session_factory):
    guid = _paste(session_factory)
    context = browser.new_context(java_script_enabled=False)
    page = context.new_page()
    page.goto(f"{csrf_site.url}/pastel/p/{guid}")
    _open_paste(page)
    expect(page.get_by_text("BODY-MARK")).to_be_visible()
    context.close()
