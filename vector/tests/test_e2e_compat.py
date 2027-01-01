"""Real-browser contract evidence for both input forms and the public kit recipe."""
from __future__ import annotations

import json
import socket
import threading
from pathlib import Path

import pytest
from lotek_kit.attackpath import normalize as kit_normalize
from lotek_kit.flask_assets import ensure_registered
from test_compat_contract import pipeline
from test_e2e_editor import browser as browser
from test_e2e_editor import server as server

from vector.render import json_for_script
from vector.schema import normalize


def download_json(page):
    with page.expect_download() as download:
        page.click("#ved-export-json")
    return json.loads(Path(download.value.path()).read_text())


def assert_full_flow(page):
    page.wait_for_function("() => document.querySelectorAll('.vap-dataflow path.edge').length === 3")
    assert page.locator(".data-node").count() == 4
    assert sorted(page.locator(".elabel").all_text_contents()) == ["batch", "data", "sensitive"]
    assert page.locator(".controls").is_hidden()
    assert page.locator(".detail-tab").count() == 0


@pytest.mark.parametrize("alias", [False, True])
def test_both_forms_all_flows_roundtrip_open_and_reverse_controls(server, browser, tmp_path, alias):
    page = browser.new_page(viewport={"width": 1440, "height": 900})
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    raw = pipeline(alias)
    # Hostile labels must stay text in preview, export and Open.
    raw["nodes"][0]["label"] = '</script><img src=x onerror="window.__xss=1">'
    doc = normalize(raw)
    page.goto(f"{server}/vector/")
    page.set_input_files("#vec-import-file", {
        "name": f"compat-{alias}.json", "mimeType": "application/json", "buffer": json.dumps(raw).encode(),
    })
    page.wait_for_selector(f'table.vec-tbl a:text-is("compat-{alias}")')
    page.click(f'table.vec-tbl a:text-is("compat-{alias}")')
    assert_full_flow(page)
    assert page.locator("#ved-mode").input_value() == "dataflow"
    assert download_json(page) == doc
    page.screenshot(path=str(tmp_path / f"compat-{alias}-desktop.png"), full_page=True)
    page.set_viewport_size({"width": 390, "height": 844})
    page.screenshot(path=str(tmp_path / f"compat-{alias}-narrow.png"), full_page=True)
    page.set_viewport_size({"width": 1440, "height": 900})
    with page.expect_download() as download:
        page.click("#ved-export-html")
    path = tmp_path / f"compat-{alias}.html"
    download.value.save_as(path)
    exported = browser.new_page()
    exported.goto(path.as_uri())
    assert_full_flow(exported)
    assert exported.evaluate("window.__xss") is None
    assert exported.locator(".vap img").count() == 0
    assert exported.locator("#vap-model").evaluate("el => JSON.parse(el.textContent)") == doc
    exported.screenshot(path=str(tmp_path / f"compat-{alias}-export.png"), full_page=True)
    exported.close()
    with page.expect_popup() as popup:
        page.click("#ved-open-html")
    opened = popup.value
    assert_full_flow(opened)
    assert opened.evaluate("window.__xss") is None
    assert opened.locator("#vap-model").evaluate("el => JSON.parse(el.textContent)") == doc
    opened.close()
    for mode in ["", "tour"]:
        page.select_option("#ved-mode", mode)
        page.click('.ved-tab[data-tab="edges"]')
        page.locator("[data-panel] details").evaluate_all("els => els.forEach(el => { el.open = true; })")
        assert [page.locator(f'[data-bind="edges.{i}.kind"]').input_value() for i in range(3)] == [
            "data", "batch", "sensitive",
        ]
        control = page.locator('[data-bind="edges.2.kind"]')
        control.focus()
        control.press("Tab")
        expected = json.loads(json.dumps(doc))
        if mode:
            expected["meta"]["mode"] = mode
        else:
            expected["meta"].pop("mode")
        assert download_json(page) == expected
        page.click("#ved-save")
        page.wait_for_selector(".ved-toast:text-is('Saved')")
        page.reload()
        page.click('.ved-tab[data-tab="edges"]')
        assert [page.locator(f'[data-bind="edges.{i}.kind"]').input_value() for i in range(3)] == [
            "data", "batch", "sensitive",
        ]
    # Change a retained kind using the keyboard. The visible choice must update the model.
    control = page.locator('[data-bind="edges.2.kind"]')
    page.locator("[data-panel] details").evaluate_all("els => els.forEach(el => { el.open = true; })")
    control.focus()
    control.press("Home")
    control.press("Tab")
    assert control.input_value() == "attack"  # attack catalog's first entry
    assert download_json(page)["edges"][2]["kind"] == control.input_value()
    page.select_option("#ved-mode", "dataflow")
    assert_full_flow_count = page.locator(".vap-dataflow path.edge")
    page.wait_for_function("() => document.querySelectorAll('.vap-dataflow path.edge').length === 3")
    assert assert_full_flow_count.count() == 3
    assert page.evaluate("window.__xss") is None
    assert errors == []
    page.close()


def test_444_seeded_attack_projection_renders_every_authored_edge(server, browser, tmp_path):
    """Retain #444's seeded switch regression, but assert the complete authored flow count."""
    page = browser.new_page()
    page.goto(f"{server}/vector/")
    page.locator("tr", has=page.locator(".vec-badge")).locator("td.vec-name a").first.click()
    original = download_json(page)
    page.select_option("#ved-mode", "dataflow")
    count = len(original["edges"])
    page.wait_for_function(
        "n => document.querySelectorAll('.vap-dataflow path.edge').length === n", arg=count,
    )
    with page.expect_download() as download:
        page.click("#ved-export-html")
    path = tmp_path / "444-seeded.html"
    download.value.save_as(path)
    exported = browser.new_page()
    exported.goto(path.as_uri())
    exported.wait_for_function(
        "n => document.querySelectorAll('.vap-dataflow path.edge').length === n", arg=count,
    )
    assert exported.locator(".controls").is_hidden()
    page.select_option("#ved-mode", "")
    assert download_json(page) == original
    page.locator(".ved-preview .controls").wait_for(state="visible")
    page.click(".ved-preview [data-next]")
    page.wait_for_selector(".ved-preview path.edge", state="attached")
    exported.close()
    page.close()


@pytest.fixture(scope="module")
def public_server():
    from flask import Flask, Response
    from werkzeug.serving import make_server

    app = Flask(__name__)
    ensure_registered(app)

    @app.after_request
    def csp(response):
        response.headers["Content-Security-Policy"] = "script-src 'self'; style-src 'self'"
        return response

    @app.get("/<int:alias>")
    def public(alias):
        raw = pipeline(bool(alias))
        raw["nodes"][0]["label"] = '</script><img src=x onerror="window.__xss=1">'
        doc = kit_normalize(raw)
        return Response('<!doctype html><html><head><link rel="stylesheet" href="/_kit/vector-viewer.css">'
                        '</head><body><div id="vap"></div><script type="application/json" id="vap-model">'
                        + json_for_script(doc) + '</script><script src="/_kit/vector-viewer.js"></script>'
                        '</body></html>', mimetype="text/html")

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    srv = make_server("127.0.0.1", port, app)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{port}"
    srv.shutdown()
    thread.join()


@pytest.mark.parametrize("alias", [0, 1])
def test_public_normalize_first_recipe_under_strict_csp(public_server, browser, tmp_path, alias):
    page = browser.new_page()
    errors, refused = [], []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("console", lambda message: refused.append(message.text)
            if "Content Security Policy" in message.text else None)
    page.add_init_script("window.__csp=[]; document.addEventListener('securitypolicyviolation', "
                         "e => __csp.push(e.violatedDirective))")
    page.goto(f"{public_server}/{alias}")
    assert_full_flow(page)
    assert page.evaluate("window.__xss") is None
    assert page.evaluate("window.__csp") == []
    assert page.locator("#vap-model").evaluate("el => JSON.parse(el.textContent).meta.mode") == "dataflow"
    page.screenshot(path=str(tmp_path / f"kit-public-{alias}.png"), full_page=True)
    assert errors == [] and refused == []
    page.close()
