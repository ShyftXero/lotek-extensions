"""The create form in Chromium: paste an image, see it, file it, and what the person sees when it fails.

The app is mounted away from the root, behind real CSRF protection and the image rules of lotek's CSP.
``HOST_BASE`` carries the one thing the host's own ``base.html`` adds to this page: a ``fetch`` that sends
the CSRF token. Skips when no browser binary is installed.
"""

from __future__ import annotations

import base64
import threading

import pytest
from conftest import FakeBlobs, FakeUser, _register_kit_assets_shim
from flask import Flask
from jinja2 import DictLoader
from sqlalchemy import create_engine, func, select
from werkzeug.serving import make_server

import bugreport
from bugreport import service
from bugreport.models import Attachment, PendingUpload, Report

pytest.importorskip("playwright.sync_api")
pytest.importorskip("flask_wtf")
from flask_wtf.csrf import CSRFProtect  # noqa: E402
from playwright.sync_api import expect, sync_playwright  # noqa: E402

MOUNT = "/mounted/capture"
CSP = (
    "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; connect-src 'self'"
)
HOST_BASE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<script>
  var send = window.fetch;
  window.fetch = function (url, init) {
    init = init || {};
    if (init.method === "POST") {
      init.headers = new Headers(init.headers || {});
      init.headers.set("X-CSRFToken", "{{ csrf_token() }}");
    }
    return send.call(this, url, init);
  };
</script>
{% block head_extra %}{% endblock %}</head>
<body style="margin:0">{% block content %}{% endblock %}</body></html>"""
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)
UPLOAD = f"**{MOUNT}/pending/artifacts"

_INSERT = """(surface, args) => {
  var bytes = Uint8Array.from(atob(args.data), function (c) { return c.charCodeAt(0); });
  var dt = new DataTransfer();
  dt.items.add(new File([bytes], args.name, { type: args.type }));
  surface.focus();
  surface.dispatchEvent(args.how === "paste"
    ? new ClipboardEvent("paste", { clipboardData: dt, bubbles: true, cancelable: true })
    : new DragEvent("drop", { dataTransfer: dt, bubbles: true, cancelable: true }));
}"""


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as p:
        try:
            b = p.chromium.launch()
        except Exception as exc:  # noqa: BLE001 - no browser binary installed
            pytest.skip(f"chromium unavailable: {exc}")
        yield b
        b.close()


@pytest.fixture
def host(tmp_path):
    app = Flask(__name__)
    app.config["SECRET_KEY"] = "test"
    app.jinja_loader = DictLoader({"host_base.html": HOST_BASE})
    CSRFProtect(app)
    cfg = bugreport.register(
        app, create_engine(f"sqlite:///{tmp_path / 'b.db'}"), url_prefix=MOUNT, instance_path=tmp_path,
        base_template="host_base.html",
    )
    _register_kit_assets_shim(app)
    alice = FakeUser("alice")
    cfg.extras.update(
        current_actor=lambda: alice, blobs=FakeBlobs(),
        extension_setting=lambda key, default: 1 if key == "max_attachment_mb" else default,
    )

    @app.after_request
    def _csp(resp):
        resp.headers.setdefault("Content-Security-Policy", CSP)
        return resp

    server = make_server("127.0.0.1", 0, app, threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    cfg.extras["url"] = f"http://127.0.0.1:{server.server_port}{MOUNT}/"
    yield cfg
    server.shutdown()
    thread.join(timeout=5)


@pytest.fixture
def page(browser, host):
    pg = browser.new_page(viewport={"width": 390, "height": 800})
    problems: list[str] = []
    pg.on("pageerror", lambda e: problems.append(str(e)))
    pg.on("console", lambda m: problems.append(m.text) if "Content Security Policy" in m.text else None)
    # Retry quickly: the production backoff takes half a minute to give up.
    pg.add_init_script("window.__lotekReportingOutboxConfig = { maxAttempts: 2, baseDelayMs: 20 };")
    pg.goto(host.extras["url"])
    yield pg
    pg.close()
    assert problems == []


def form(page):
    return page.locator("form", has=page.locator('[name="submission"]'))


def surface(page):
    return form(page).locator(".fr-editor-surface")


def draft(page, text="keep this text"):
    form(page).locator('[name="title"]').fill("It broke")
    surface(page).fill(text)


def insert(page, data=PNG, *, how="paste", name="shot.png", type="image/png"):
    if how == "pick":
        form(page).locator('input[type="file"]').set_input_files(
            {"name": name, "mimeType": type, "buffer": data}
        )
    else:
        surface(page).evaluate(
            _INSERT, {"data": base64.b64encode(data).decode(), "how": how, "name": name, "type": type}
        )


def submit(page):
    form(page).locator('button[type="submit"]').click()


def assert_shown(image):
    expect(image).to_have_js_property("complete", True)
    expect(image).to_have_js_property("naturalWidth", 1)


def assert_fits(page):
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def count(host, model) -> int:
    with host.session_factory() as db:
        return db.scalar(select(func.count()).select_from(model))


@pytest.mark.parametrize("how", ["paste", "drop", "pick"])
def test_an_image_shows_before_filing_and_stays_after_it(page, host, how):
    draft(page)
    insert(page, how=how)
    image = surface(page).locator("img[data-artifact-id]")
    assert_shown(image)
    assert image.get_attribute("src").startswith(f"{MOUNT}/pending/artifacts/")
    assert (count(host, Report), count(host, PendingUpload)) == (0, 1)
    assert_fits(page)

    submit(page)
    expect(page.get_by_text("Report filed.")).to_be_visible()
    for _ in range(2):
        card = page.locator("[data-report-id]")
        assert_shown(card.locator(".br-body img"))
        expect(card.locator(".br-body")).to_contain_text("keep this text")
        card.locator("summary").click()
        expect(card.get_by_text("Files (1)")).to_be_visible()
        assert_shown(card.locator(".fr-editor-surface img"))  # and in the editor of the saved report
        assert_fits(page)
        page.reload()
    assert (count(host, Attachment), count(host, PendingUpload)) == (1, 0)


def test_the_preview_shows_while_the_upload_runs_and_filing_waits_for_it(page, host):
    held = []
    page.route(UPLOAD, lambda route: held.append(route))
    draft(page)
    insert(page)
    assert_shown(surface(page).locator("img[data-fr-preview]"))
    submit(page)
    expect(form(page).get_by_role("status")).to_contain_text("waits for images")
    page.wait_for_timeout(200)
    assert count(host, Report) == 0
    held[0].continue_()
    expect(page.get_by_text("Report filed.")).to_be_visible()
    assert_shown(page.locator(".br-body img"))


def test_filing_stops_when_the_image_it_waits_for_fails(page, host):
    held = []
    page.route(UPLOAD, lambda route: held.append(route))
    draft(page)
    insert(page)
    submit(page)
    page.wait_for_timeout(100)
    held[0].fulfill(status=400, json={"error": "the image could not be read"})
    page.get_by_role("alertdialog").get_by_role("button").click()
    expect(form(page).get_by_role("alert")).to_contain_text("an image was not added")
    assert count(host, Report) == 0
    submit(page)  # the person goes on without it
    expect(page.get_by_text("Report filed.")).to_be_visible()


def _answer(status, **kw):
    return lambda route: route.fulfill(status=status, **kw)


@pytest.mark.parametrize("answer,upload,reason,retry", [
    (None, {"data": PNG + b"\0" * 1024**2}, "larger than 1 MB", False),
    (None, {"data": b"%PDF-1.7", "how": "drop"}, "not a PNG, JPEG, GIF or WebP", False),
    ("too many", {}, "0 images waiting", False),
    (_answer(403, body="<h1>Forbidden</h1>"), {}, "do not have permission", False),
    (_answer(413, json={"error": "request too large"}), {}, "too large", False),
    (_answer(200, body="<h1>Sign in</h1>"), {}, "no longer signed in", False),
    (_answer(503), {}, "storage is unavailable", True),
    (lambda route: route.abort(), {}, "connection was lost", True),
], ids=[
    "too-large", "wrong-type", "too-many", "no-permission", "host-limit", "signed-out", "storage", "offline",
])
def test_a_failed_upload_says_why_and_what_to_do(page, monkeypatch, answer, upload, reason, retry):
    if answer == "too many":
        monkeypatch.setattr(service, "MAX_PENDING_PER_PERSON", 0)
    elif answer:
        page.route(UPLOAD, answer)
    draft(page)
    surface(page).press("Control+a")  # a paste over selected text must not cost the text either
    insert(page, **upload)
    dialog = page.get_by_role("alertdialog")
    expect(dialog).to_contain_text(reason)
    assert ("add the image again" in dialog.inner_text()) is retry
    assert_fits(page)
    box = dialog.bounding_box()
    assert box["x"] >= 0 and box["x"] + box["width"] <= 390
    page.wait_for_timeout(300)
    expect(dialog).to_be_visible()
    page.keyboard.press("Enter")  # its button has the focus
    expect(dialog).to_have_count(0)
    expect(surface(page)).to_be_focused()
    assert surface(page).inner_text().strip() == "keep this text"
    expect(surface(page).locator("img")).to_have_count(0)


@pytest.mark.parametrize("answer,reason", [
    (_answer(500, body="<h1>Error</h1>"), "could not save"),
    (_answer(400, json={"error": "csrf_expired"}), "no longer be signed in"),
    (_answer(400, json={"error": "title is required"}), "title is required"),
    (lambda route: route.abort(), "connection was lost"),
], ids=["server", "csrf", "refused", "offline"])
def test_a_failed_filing_keeps_the_draft_and_its_image(page, host, answer, reason):
    draft(page)
    insert(page)
    assert_shown(surface(page).locator("img[data-artifact-id]"))
    page.route(host.extras["url"], answer, times=1)
    submit(page)
    expect(form(page).get_by_role("alert")).to_contain_text(reason)
    expect(surface(page)).to_contain_text("keep this text")
    assert_fits(page)
    submit(page)
    expect(page.get_by_text("Report filed.")).to_be_visible()
    assert (count(host, Report), count(host, Attachment)) == (1, 1)


def test_a_saved_report_can_still_be_edited(page, host):
    draft(page)
    submit(page)
    card = page.locator("[data-report-id]")
    card.locator("summary").click()
    edit = card.locator("form", has=page.locator("[data-br-editor]"))
    edit.locator(".fr-editor-surface").evaluate(
        _INSERT,
        {"data": base64.b64encode(PNG).decode(), "how": "paste", "name": "a.png", "type": "image/png"},
    )
    edit.get_by_role("button", name="Save").click()
    expect(page.get_by_text("Report updated.")).to_be_visible()
    assert_shown(page.locator(".br-body img"))
    assert (count(host, Attachment), count(host, PendingUpload)) == (1, 0)


def test_filing_works_without_javascript(browser, host):
    context = browser.new_context(java_script_enabled=False)
    page = context.new_page()
    page.goto(host.extras["url"])
    page.locator('[name="title"]').fill("It broke")
    page.locator('textarea[name="body"]').fill("plain text")
    expect(page.locator("[data-br-hint]")).to_be_hidden()
    submit(page)
    expect(page.get_by_text("Report filed.")).to_be_visible()
    expect(page.locator(".br-body")).to_have_text("plain text")
    context.close()


def test_the_upload_route_is_csrf_protected(page, host):
    resp = page.request.post(
        host.extras["url"] + "pending/artifacts",
        multipart={"file": {"name": "a.png", "mimeType": "image/png", "buffer": PNG}},
    )
    assert resp.status == 400 and "CSRF" in resp.text()
    assert count(host, PendingUpload) == 0
