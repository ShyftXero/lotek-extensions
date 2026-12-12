"""Browser e2e: author a diagram in the editor and confirm the preview + exported HTML render.

Runs a real standalone server + Chromium via Playwright. Skips cleanly when Playwright or a browser
binary is unavailable (so a plain ``pytest`` on a bare box no-ops it instead of failing).
"""

from __future__ import annotations

import os
import socket
import tempfile
import threading
import time

import pytest

playwright = pytest.importorskip("playwright.sync_api")
from playwright.sync_api import sync_playwright  # noqa: E402


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


@pytest.fixture(scope="module")
def server():
    from werkzeug.serving import make_server

    from vector.standalone import create_app

    d = tempfile.mkdtemp()
    app = create_app(db_path=os.path.join(d, "e2e.sqlite"), instance_path=d, testing=True, seed=True)
    port = _free_port()
    srv = make_server("127.0.0.1", port, app)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    time.sleep(0.3)
    yield f"http://127.0.0.1:{port}"
    srv.shutdown()


@pytest.fixture(scope="module")
def browser():
    try:
        with sync_playwright() as p:
            try:
                b = p.chromium.launch()
            except Exception as exc:  # noqa: BLE001 - no browser binary installed
                pytest.skip(f"chromium unavailable: {exc}")
            yield b
            b.close()
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"playwright unavailable: {exc}")


def test_example_renders_and_advances(server, browser):
    page = browser.new_page()
    page.goto(f"{server}/vector/")
    # open the seeded example
    page.click("table.vec-tbl tbody tr:first-child a")
    page.wait_for_selector(".ved-preview svg.map g.node", state="attached")
    assert page.locator(".ved-preview svg.map g.node").count() > 0
    # advance a phase via the preview's Next button; an edge should draw
    page.click(".ved-preview [data-next]")
    page.wait_for_selector(".ved-preview svg.map path.edge", state="attached")
    assert page.locator(".ved-preview svg.map path.edge").count() > 0


def test_divider_resizes_the_split(server, browser):
    page = browser.new_page()
    page.goto(f"{server}/vector/new")
    page.wait_for_selector(".ved-divider")
    left = page.locator(".ved-left")
    before = left.bounding_box()["width"]
    box = page.locator(".ved-divider").bounding_box()
    # drag the divider ~180px to the right → the editor column widens
    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    page.mouse.down()
    page.mouse.move(box["x"] + 180, box["y"] + box["height"] / 2, steps=6)
    page.mouse.up()
    after = left.bounding_box()["width"]
    assert after > before + 50  # the split actually moved


def test_author_new_diagram_and_export(server, browser, tmp_path):
    page = browser.new_page()
    page.goto(f"{server}/vector/new")
    page.wait_for_selector(".ved")
    # add a zone, a node, and a phase via the editor
    page.click('.ved-tab[data-tab="zones"]')
    page.click('[data-action="add-zone"]')
    page.click('.ved-tab[data-tab="nodes"]')
    page.click('[data-action="add-node"]')
    page.click('.ved-tab[data-tab="phases"]')
    page.click('[data-action="add-phase"]')
    # preview should now show the added node (wait for it, don't race the debounced refresh)
    page.wait_for_selector(".ved-preview svg.map g.node", state="attached")
    assert page.locator(".ved-preview svg.map g.node").count() > 0

    # export HTML -> a download that is a self-contained document
    with page.expect_download() as dl:
        page.click("#ved-export-html")
    path = dl.value.path()
    html = open(path, encoding="utf-8").read()
    assert "__VECTOR_MODEL__" in html and "VectorViewer" in html
    assert "<link" not in html


def test_nodes_panel_scrolls_and_add_button_stays_pinned(server, browser):
    """issue #251: a tall nodes tab must scroll inside the panel (not grow the page) and keep the
    "add node" button visible. Force a long list, then check the panel scrolls and the button sits
    inside the panel's visible box even scrolled to the top (where, unpinned, it would be far below)."""
    page = browser.new_page()
    page.set_viewport_size({"width": 1200, "height": 700})
    page.goto(f"{server}/vector/new")
    page.wait_for_selector(".ved")
    page.click('.ved-tab[data-tab="nodes"]')
    for _ in range(12):
        page.click('[data-action="add-node"]')

    panel = page.locator(".ved-panel")
    # the page itself must not grow past the viewport — the panel absorbs the overflow
    assert page.evaluate("() => document.documentElement.scrollHeight <= window.innerHeight + 1")
    assert panel.evaluate("el => el.scrollHeight > el.clientHeight + 1")  # actually scrollable

    panel.evaluate("el => el.scrollTop = 0")
    add = page.locator('.ved-panel > [data-action="add-node"]')
    pbox, bbox = panel.bounding_box(), add.bounding_box()
    # scrolled to the top of a long list, the pinned button is still within the panel's visible box
    assert bbox["y"] + bbox["height"] <= pbox["y"] + pbox["height"] + 1
    assert bbox["y"] >= pbox["y"] - 1


def test_malicious_style_cannot_inject(browser, tmp_path):
    """A crafted model.style accent must not break out of the inline style attribute (XSS guard)."""
    from vector.render import render_deliverable

    payload = '#000"><img src=x onerror="window.__pwned=1">'
    model = {
        "meta": {"title": "x"},
        "zones": [{"id": "z", "title": "Z", "accent": "red"}],
        "nodes": [{"id": "a", "zone": "z", "label": "n", "states": [{"at": 0, "state": "owned"}]}],
        "edges": [], "phases": [{"n": 1, "title": "p", "targets": ["a"]}],
        "style": {"nodeStates": {"owned": {"accent": payload, "precedence": 3, "fillNode": True}}},
    }
    out = tmp_path / "evil.html"
    out.write_text(render_deliverable(model), encoding="utf-8")
    page = browser.new_page()
    page.goto(out.as_uri())
    page.wait_for_selector("svg.map g.node", state="attached")
    assert page.evaluate("() => window.__pwned") in (None, False)
    assert page.locator("svg.map img").count() == 0  # no injected element survived


def test_manual_dataflow_save_import_export_and_open(server, browser, tmp_path):
    """Hand-build a pipeline. Downloads and Open use the same complete shared viewer."""
    import json
    from pathlib import Path

    page = browser.new_page(viewport={"width": 1440, "height": 900})
    page.on("dialog", lambda dialog: dialog.accept())
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto(f"{server}/vector/new?mode=dataflow")
    assert page.locator("#ved-mode").input_value() == "dataflow"
    assert page.locator('.ved-tab[data-tab="phases"]').is_hidden()
    assert page.locator("[data-scrub]").is_hidden()
    page.click('.ved-tab[data-tab="zones"]')
    page.click('[data-action="add-zone"]')
    page.fill('[data-bind="zones.0.title"]', "Sources")
    page.locator('[data-bind="zones.0.title"]').press("Tab")
    page.click('[data-action="add-zone"]')
    page.fill('[data-bind="zones.1.title"]', "Store")
    page.locator('[data-bind="zones.1.title"]').press("Tab")
    zone_id = page.locator('[data-bind="zones.1.id"]').input_value()
    page.click('.ved-tab[data-tab="nodes"]')
    page.click('[data-action="add-node"]')
    page.click('[data-action="add-node"]')
    page.locator("[data-panel] details").evaluate_all("els => els.forEach(el => { el.open = true; })")
    page.select_option('[data-bind="nodes.0.dataType"]', "source")
    page.select_option('[data-bind="nodes.1.dataType"]', "store")
    page.select_option('[data-bind="nodes.1.zone"]', zone_id)
    page.click('.ved-tab[data-tab="edges"]')
    page.click('[data-action="add-edge"]')
    page.locator("[data-panel] details").evaluate_all("els => els.forEach(el => { el.open = true; })")
    page.fill('[data-bind="edges.0.label"]', "Event records")
    page.wait_for_selector(".ved-preview.vap-dataflow path.edge", state="attached")
    page.wait_for_selector('.ved-preview .elabel:text-is("Event records")', state="attached")
    assert page.locator(".ved-preview .data-node").count() == 2
    assert page.locator(".ved-preview .elabel").text_content() == "Event records"
    assert page.locator(".ved-preview .controls").is_hidden()
    assert page.locator(".ved-preview .detail-tab").count() == 0
    page.screenshot(path=str(tmp_path / "dataflow-editor.png"), full_page=True)

    with page.expect_download() as download:
        page.click("#ved-export-json")
    doc = json.loads(Path(download.value.path()).read_text())
    assert doc["meta"]["mode"] == "dataflow"
    assert [n["dataType"] for n in doc["nodes"]] == ["source", "store"]
    assert doc["edges"][0]["label"] == "Event records"
    with page.expect_download() as download:
        page.click("#ved-export-html")
    html_path = tmp_path / "pipeline.html"
    download.value.save_as(html_path)
    exported = browser.new_page()
    exported.goto(html_path.as_uri())
    exported.wait_for_selector(".vap-dataflow path.edge", state="attached")
    assert exported.locator(".data-node").count() == 2
    assert exported.locator(".elabel").text_content() == "Event records"
    exported.close()
    with page.expect_popup() as popup:
        page.click("#ved-open-html")
    opened = popup.value
    opened.wait_for_selector(".vap-dataflow path.edge", state="attached")
    assert opened.locator(".elabel").text_content() == "Event records"
    opened.close()
    with page.expect_navigation():
        page.click("#ved-save")
    assert "/vector/edit/" in page.url
    page.wait_for_selector(".vap-dataflow path.edge", state="attached")
    assert page.locator("#ved-mode").input_value() == "dataflow"
    page.goto(f"{server}/vector/")
    page.set_input_files("#vec-import-file", {
        "name": "pipeline.json", "mimeType": "application/json", "buffer": json.dumps(doc).encode(),
    })
    page.wait_for_selector('table.vec-tbl a:text-is("pipeline")')
    page.click('table.vec-tbl a:text-is("pipeline")')
    page.wait_for_selector(".vap-dataflow path.edge", state="attached")
    assert page.locator("#ved-mode").input_value() == "dataflow"
    assert errors == []
    page.close()


def test_mode_switch_is_nondestructive(server, browser):
    import json
    from pathlib import Path

    page = browser.new_page()
    page.goto(f"{server}/vector/")
    page.click("table.vec-tbl tbody tr:first-child a")
    page.wait_for_selector("#ved-mode")
    # Use the seeded attack path, not a diagram another test created.
    if page.locator("#ved-mode").input_value() != "":
        page.goto(f"{server}/vector/")
        page.locator("tr", has=page.locator(".vec-badge")).locator("td.vec-name a").first.click()
    with page.expect_download() as download:
        page.click("#ved-export-json")
    attack = json.loads(Path(download.value.path()).read_text())
    page.select_option("#ved-mode", "dataflow")
    page.wait_for_selector(".vap-dataflow", state="attached")
    assert page.locator('.ved-tab[data-tab="phases"]').is_hidden()
    with page.expect_download() as download:
        page.click("#ved-export-json")
    dataflow = json.loads(Path(download.value.path()).read_text())
    assert dataflow.pop("meta")["mode"] == "dataflow"
    assert dataflow == {k: v for k, v in attack.items() if k != "meta"}
    page.select_option("#ved-mode", "")
    page.wait_for_function("() => !document.querySelector('.vap-dataflow')")
    assert page.locator('.ved-tab[data-tab="phases"]').is_visible()
    with page.expect_download() as download:
        page.click("#ved-export-json")
    assert json.loads(Path(download.value.path()).read_text()) == attack
    page.close()
