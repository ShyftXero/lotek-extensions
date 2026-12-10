"""Browser proof at a non-default host mount, with session cookies, CSRF, and the host image CSP.

Run on an allowed browser host. The object store uses the injected host contract, not a sibling import.
"""
from __future__ import annotations

import base64
import os
import threading
from pathlib import Path

import pytest
from conftest import FakeBlobs, FakeUser, _register_kit_assets_shim
from flask import Flask, redirect, session
from flask_wtf.csrf import CSRFProtect
from playwright.sync_api import expect, sync_playwright
from sqlalchemy import create_engine
from werkzeug.serving import make_server

import bugreport
from bugreport.models import Attachment, Report

MOUNT = "/mounted/capture"
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        yield browser
        browser.close()


@pytest.fixture
def mounted(tmp_path):
    app = Flask(__name__)
    app.config["SECRET_KEY"] = "browser-test-only"
    csrf = CSRFProtect(app)
    cfg = bugreport.register(
        app, create_engine(f"sqlite:///{tmp_path / 'mounted.db'}"),
        url_prefix=MOUNT, instance_path=tmp_path,
    )
    _register_kit_assets_shim(app)
    people = {
        "alice": FakeUser("alice"), "bob": FakeUser("bob"), "admin": FakeUser("admin", "admin")
    }
    blobs = FakeBlobs()
    cfg.extras.update({
        "current_actor": lambda: people.get(str(session.get("who", ""))),
        "can_write": lambda: session.get("who") != "viewer",
        "blobs": blobs,
    })
    csrf.exempt(app.blueprints["bugreport_machine"])

    @app.get("/as/<who>")
    def login(who):
        session["who"] = who
        return redirect(MOUNT + "/")

    @app.after_request
    def policy(response):
        if response.mimetype == "text/html":
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
                "img-src 'self' data:; connect-src 'self'"
            )
        return response

    server = make_server("127.0.0.1", 0, app, threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}", cfg, blobs
    server.shutdown()
    thread.join(timeout=5)


@pytest.fixture
def page(browser, mounted):
    page = browser.new_page()
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.add_init_script("""
      window.__csp = [];
      document.addEventListener('securitypolicyviolation', function (e) {
        window.__csp.push({ directive: e.violatedDirective, uri: e.blockedURI });
      });
    """)
    page.goto(mounted[0] + "/as/alice")
    yield page
    page.close()
    assert not errors, errors


def _surface(page, selector="[data-br-save]"):
    return page.locator(selector + " .fr-editor-surface").first


def _create(page):
    form = page.locator("[data-br-save]").first
    form.locator('[name="title"]').fill("Upload regression")
    _surface(page).fill("keep this draft")
    form.locator('button[type="submit"]').click()
    expect(page.locator("[data-report-id]")).to_have_count(1)
    card = page.locator("[data-report-id]")
    card.locator("summary").click()
    return card


def _insert(page, surface, path, *, kind="drop", name="shot.png", content_type="image/png"):
    surface.evaluate("""(el, args) => {
      var bytes = Uint8Array.from(atob(args.bytes), function (c) { return c.charCodeAt(0); });
      var dt = new DataTransfer();
      dt.items.add(new File([bytes], args.name, { type: args.type }));
      if (args.kind === 'paste') {
        el.dispatchEvent(new ClipboardEvent('paste', { clipboardData: dt, bubbles: true, cancelable: true }));
      } else {
        el.dispatchEvent(new DragEvent('drop', { dataTransfer: dt, bubbles: true, cancelable: true }));
      }
    }""", {"bytes": base64.b64encode(path).decode(), "kind": kind, "name": name, "type": content_type})


@pytest.mark.parametrize("kind", ["paste", "drop"])
def test_unsaved_insertion_never_posts_and_validation_keeps_input(page, kind):
    uploads = []
    page.on("request", lambda req: uploads.append(req.url)
            if req.method == "POST" and "artifacts" in req.url else None)
    form = page.locator("[data-br-save]").first
    surface = _surface(page)
    surface.fill("keep this draft")
    expect(form.get_by_title("Save this report before inserting images.", exact=True)).to_be_disabled()
    _insert(page, surface, PNG, kind=kind)
    expect(form.locator(".fr-editor-status")).to_have_text("Save this report before inserting images.")
    expect(surface).to_have_text("keep this draft")
    assert uploads == []
    assert page.evaluate("window.__csp") == []
    form.locator('[name="title"]').fill("   ")
    form.locator('button[type="submit"]').click()
    expect(form.locator("[data-br-status]")).to_contain_text("draft is unchanged")
    expect(form.locator('[name="title"]')).to_have_value("   ")
    expect(surface).to_have_text("keep this draft")
    form.locator('[name="title"]').fill("retry once")
    form.locator('button[type="submit"]').click()
    expect(page.locator("[data-report-id]")).to_have_count(1)


@pytest.mark.parametrize("kind", ["paste", "drop", "picker"])
def test_saved_image_upload_persists_renders_and_downloads(page, mounted, kind):
    card = _create(page)
    rid = card.get_attribute("data-report-id")
    surface = card.locator(".fr-editor-surface")
    posts = []
    page.on("request", lambda req: posts.append(req)
            if req.method == "POST" and "artifacts" in req.url else None)
    if kind == "picker":
        card.locator('.fr-editor-toolbar input[type="file"]').set_input_files(
            {"name": "shot.png", "mimeType": "image/png", "buffer": PNG}
        )
    else:
        _insert(page, surface, PNG, kind=kind)
    expect(surface.locator('img[data-artifact-id]')).to_have_count(1)
    image = surface.locator("img")
    aid = image.get_attribute("data-artifact-id")
    expect(image).to_have_js_property("naturalWidth", 1)
    assert len(posts) == 1
    assert posts[0].url == f"{mounted[0]}{MOUNT}/{rid}/api/artifacts"
    # The CSRF-enforcing host accepts this multipart request. A token-free request fails below.
    card.locator('[data-br-save] button[type="submit"]').click()
    expect(page.locator(".br-body img")).to_have_count(1)
    page.reload()
    expect(page.locator(".br-body img")).to_have_js_property("naturalWidth", 1)
    page.locator("[data-report-id] summary").click()
    download = page.locator(".br-files a").first.get_attribute("href")
    assert page.request.get(mounted[0] + download).body() == PNG
    assert page.request.get(f"{mounted[0]}{MOUNT}/{rid}/api/artifacts/{aid}/raw").body() == PNG
    with mounted[1].session_factory() as db:
        assert db.query(Attachment).count() == 1
        assert aid in db.query(Report).one().body
    assert page.evaluate("window.__csp") == []


def test_local_preview_uses_data_url_and_save_waits_for_upload(page, mounted):
    card = _create(page)
    surface = card.locator(".fr-editor-surface")
    # Hold the real outbox before its network attempt. The preview must work under the host CSP.
    page.evaluate("""() => {
      window.__enqueue = LotekReportingOutbox.enqueueUpload;
      LotekReportingOutbox.enqueueUpload = function (op) { window.__held = op; };
    }""")
    _insert(page, surface, PNG)
    preview = surface.locator("img[data-fr-preview]")
    expect(preview).to_have_js_property("naturalWidth", 1)
    assert preview.get_attribute("src").startswith("data:image/png;base64,")
    if directory := os.environ.get("BUGREPORT_SCREENSHOT_DIR"):
        Path(directory).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(directory) / "bugreport-data-preview.png"), full_page=True)
    card.locator('[data-br-save] button[type="submit"]').click()
    expect(card.locator("[data-br-status]")).to_contain_text("Wait for the image upload")
    with mounted[1].session_factory() as db:
        assert db.query(Attachment).count() == 0
        assert "inlineImage" not in db.query(Report).one().body
    page.evaluate("() => { LotekReportingOutbox.enqueueUpload = __enqueue; __enqueue(__held); }")
    expect(surface.locator("img[data-artifact-id]")).to_have_count(1)
    assert page.evaluate("window.__csp") == []


def test_failed_image_retry_keeps_selected_text_and_does_not_duplicate(page, mounted):
    card = _create(page)
    surface = card.locator(".fr-editor-surface")
    page.route("**/api/artifacts", lambda route: route.fulfill(
        status=403, json={"error": "Upload permission denied."}))
    surface.evaluate("""el => {
      el.focus(); var range = document.createRange(); range.selectNodeContents(el);
      var selection = window.getSelection(); selection.removeAllRanges(); selection.addRange(range);
    }""")
    _insert(page, surface, PNG)
    expect(card.locator(".fr-editor-status")).to_contain_text("Upload permission denied")
    expect(surface.locator("img")).to_have_count(0)
    expect(surface).to_have_text("keep this draft")
    with mounted[1].session_factory() as db:
        assert db.query(Attachment).count() == 0
    page.unroute("**/api/artifacts")
    _insert(page, surface, PNG)
    expect(surface.locator("img[data-artifact-id]")).to_have_count(1)
    expect(surface).to_have_text("keep this draft")
    with mounted[1].session_factory() as db:
        assert db.query(Attachment).count() == 1


def test_file_attachment_errors_and_success_keep_the_unsaved_edit(page, mounted):
    card = _create(page)
    surface = card.locator(".fr-editor-surface")
    surface.fill("unsaved edit stays here")
    form = card.locator("[data-br-upload]")
    form.locator('[name="file"]').set_input_files(
        {"name": "trace.txt", "mimeType": "text/plain", "buffer": b"trace"})
    page.route("**/attachments", lambda route: route.fulfill(
        status=503, json={"error": "File storage is unavailable."}))
    form.get_by_text("Attach", exact=True).click()
    expect(form.locator("[data-br-status]")).to_contain_text("storage is unavailable")
    expect(surface).to_have_text("unsaved edit stays here")
    assert form.locator('[name="file"]').evaluate("el => el.files[0].name") == "trace.txt"
    page.unroute("**/attachments")
    form.get_by_text("Attach", exact=True).click()
    expect(card.locator(".br-files a")).to_have_text("trace.txt")
    expect(surface).to_have_text("unsaved edit stays here")
    link = card.locator(".br-files a").get_attribute("href")
    response = page.request.get(mounted[0] + link)
    assert response.body() == b"trace"
    assert response.headers["content-type"].startswith("application/octet-stream")
    assert response.headers["content-disposition"].startswith("attachment")
    with mounted[1].session_factory() as db:
        assert db.query(Attachment).count() == 1


def test_csrf_and_visibility_are_enforced_at_the_mounted_routes(page, mounted):
    card = _create(page)
    rid = card.get_attribute("data-report-id")
    endpoint = f"{mounted[0]}{MOUNT}/{rid}/api/artifacts"
    no_csrf = page.request.post(endpoint, multipart={
        "file": {"name": "shot.png", "mimeType": "image/png", "buffer": PNG}
    })
    assert no_csrf.status == 400
    _insert(page, card.locator(".fr-editor-surface"), PNG)
    image = card.locator("img[data-artifact-id]")
    expect(image).to_have_count(1)
    raw = image.get_attribute("src")
    aid = image.get_attribute("data-artifact-id")
    download = f"{mounted[0]}{MOUNT}/attachments/{aid}/download"
    page.goto(mounted[0] + "/as/bob")
    assert page.locator("[data-report-id]").count() == 0
    assert page.request.get(mounted[0] + raw).status == 404
    assert page.request.get(download).status == 404
    csrf = page.locator('[name="csrf_token"]').first.input_value()
    denied = page.request.post(endpoint, multipart={
        "csrf_token": csrf, "file": {"name": "shot.png", "mimeType": "image/png", "buffer": PNG}
    })
    assert denied.status == 404
    page.goto(mounted[0] + "/as/admin")
    assert page.locator("[data-admin-report-id]").count() == 1
    assert page.request.get(download).status == 200


@pytest.mark.parametrize("kind", ["paste", "drop", "picker"])
def test_invalid_image_type_and_size_do_not_post_or_change_text(page, mounted, kind):
    mounted[1].extras["extension_setting"] = lambda key, default: 1 if key == "max_attachment_mb" else default
    page.reload()
    card = _create(page)
    surface = card.locator(".fr-editor-surface")
    posts = []
    page.on("request", lambda req: posts.append(req.url)
            if req.method == "POST" and "artifacts" in req.url else None)
    if kind == "picker":
        card.locator('.fr-editor-toolbar input[type="file"]').set_input_files(
            {"name": "bad.svg", "mimeType": "image/svg+xml", "buffer": b"<svg/>"})
    else:
        _insert(page, surface, b"<svg/>", kind=kind, name="bad.svg", content_type="image/svg+xml")
    expect(card.locator(".fr-editor-status")).to_contain_text("Use a PNG, JPEG, GIF, or WebP image")
    expect(surface).to_have_text("keep this draft")
    card.locator('.fr-editor-toolbar input[type="file"]').set_input_files(
        {"name": "big.png", "mimeType": "image/png", "buffer": PNG + b"x" * (1024 * 1024)})
    expect(card.locator(".fr-editor-status")).to_contain_text("1048576 byte upload limit")
    expect(surface).to_have_text("keep this draft")
    assert posts == []


def test_invalid_image_content_returns_a_clear_error_without_a_row(page, mounted):
    card = _create(page)
    _insert(page, card.locator(".fr-editor-surface"), b"<html>not a PNG</html>")
    expect(card.locator(".fr-editor-status")).to_contain_text("matching file content")
    expect(card.locator(".fr-editor-surface")).to_have_text("keep this draft")
    with mounted[1].session_factory() as db:
        assert db.query(Attachment).count() == 0
    assert mounted[2].data == {}


def test_lost_image_response_retries_without_duplicate_attachments(page, mounted):
    card = _create(page)
    attempts = []

    def lose_first_response(route):
        attempts.append(route.request.url)
        if len(attempts) == 1:
            response = route.fetch()
            assert response.status == 200
            route.abort("failed")
        else:
            route.continue_()

    page.route("**/api/artifacts", lose_first_response)
    _insert(page, card.locator(".fr-editor-surface"), PNG)
    expect(card.locator("img[data-artifact-id]")).to_have_count(1, timeout=15000)
    expect(card.locator(".fr-editor-surface")).to_have_text("keep this draft")
    assert len(attempts) == 2
    with mounted[1].session_factory() as db:
        assert db.query(Attachment).count() == 1
    assert len(mounted[2].data) == 1


def test_lost_file_response_can_be_retried_without_duplicate_or_lost_draft(page, mounted):
    card = _create(page)
    surface = card.locator(".fr-editor-surface")
    surface.fill("unsaved edit stays here")
    form = card.locator("[data-br-upload]")
    form.locator('[name="file"]').set_input_files(
        {"name": "trace.txt", "mimeType": "text/plain", "buffer": b"trace"})

    def lose_response(route):
        response = route.fetch()
        assert response.status == 200
        route.abort("failed")

    page.route("**/attachments", lose_response)
    form.get_by_text("Attach", exact=True).click()
    expect(form.locator("[data-br-status]")).to_contain_text("Failed to fetch")
    expect(surface).to_have_text("unsaved edit stays here")
    page.unroute("**/attachments")
    form.get_by_text("Attach", exact=True).click()
    expect(card.locator(".br-files a")).to_have_text("trace.txt")
    expect(surface).to_have_text("unsaved edit stays here")
    with mounted[1].session_factory() as db:
        assert db.query(Attachment).count() == 1
    assert len(mounted[2].data) == 1
