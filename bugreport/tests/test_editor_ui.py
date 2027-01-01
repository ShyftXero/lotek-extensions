"""The list page after adopting the kit reporting editor: the create + edit forms mount the editor and
the read view renders the stored body as sanitized HTML instead of a raw ``<pre>`` dump.

These are Flask-client render checks (no browser), so they pin the MARKUP contract the editor's own JS
depends on (the container, the embedded doc, the hidden serialized field, the /_kit assets) and the
server-side render/escape — not the in-browser editing itself, which lands in a mounted Playwright run.
"""

from __future__ import annotations

import json
import re

import pytest
from conftest import FakeUser, file_report


def test_create_and_edit_forms_mount_the_kit_editor(client):
    client.post("/bugreport/", data={"title": "t", "body": "hello world"})
    html = client.get("/bugreport/").get_data(as_text=True)
    # create form + the report's (collapsed) edit form each carry an editor container + hidden body
    assert html.count("data-br-editor") >= 2
    assert 'data-api-base="/bugreport/' in html   # the edit form's report-scoped api base
    assert "data-br-body" in html                 # the hidden field the submit handler serializes into
    assert "reporting-editor.js" in html and "reporting-outbox.js" in html  # /_kit assets load


def test_read_view_renders_sanitized_html_not_a_raw_pre(client):
    client.post("/bugreport/", data={"title": "t", "body": "plain <script>x</script>"})
    html = client.get("/bugreport/").get_data(as_text=True)
    assert 'class="br-body"' in html
    assert "&lt;script&gt;" in html                    # escaped, never executable
    assert "<pre>plain <script>" not in html           # not the old raw dump


def test_a_prosemirror_json_body_renders_formatted(client):
    doc = ('{"type":"doc","content":[{"type":"heading","attrs":{"level":2},'
           '"content":[{"type":"text","text":"Big"}]}]}')
    client.post("/bugreport/", data={"title": "t", "body": doc})
    html = client.get("/bugreport/").get_data(as_text=True)
    assert "<h2>Big</h2>" in html                       # the JSON body rendered as a heading


def test_no_js_fallback_textarea_is_the_body_field(client):
    # Progressive enhancement: the body field is a real <textarea name="body"> that JS hides + serializes
    # into; with JS off it stays a working plain-text box, so a no-JS client can still file and an edit
    # never submits an empty body. The edit form prefills it with the stored body so it round-trips.
    client.post("/bugreport/", data={"title": "t", "body": "keep me"})
    html = client.get("/bugreport/").get_data(as_text=True)
    assert '<textarea name="body" data-br-body' in html
    assert ">keep me</textarea>" in html


def test_editor_body_field_has_no_finding_id_so_autosave_stays_off(client):
    # bugreport is a form-submit host: the editor mounts with no data-finding-id, so the kit's per-block
    # autosave loop short-circuits (the finding-id gate) and the form submit is the only persistence.
    html = client.get("/bugreport/").get_data(as_text=True)
    assert "data-br-editor" in html
    assert "data-finding-id" not in html


def test_an_admin_viewing_a_report_fetches_only_that_reports_own_artifacts(client, hooks):
    # The admin's browser GETs every <img src> with the admin's session, so a reporter must not pick one.
    aid = "0199aaaa-bbbb-7ccc-8ddd-eeeeeeeeeeee"
    rid = file_report(client, body=json.dumps({"type": "doc", "content": [{"type": "paragraph", "content": [
        {"type": "image", "attrs": {"src": "/admin/go"}},
        {"type": "inlineImage", "attrs": {"artifactId": "../../../../admin/go#"}},
        {"type": "inlineImage", "attrs": {"artifactId": aid}},
    ]}]}))
    hooks["actor"] = FakeUser(username="root", role="admin")
    html = client.get("/bugreport/").get_data(as_text=True)
    assert f'data-admin-report-id="{rid}"' in html
    assert re.findall(r'<img[^>]* src="([^"]*)"', html) == [f"/bugreport/{rid}/api/artifacts/{aid}/raw"]


def _paragraph(node):
    return [{"type": "paragraph", "content": [node]}]


@pytest.mark.parametrize("content", [
    *[
        _paragraph({"type": t, "attrs": bad})
        for t in ("image", "inlineImage", "variable") for bad in ("x", ["x"])
    ],
    *[[{"type": t, "attrs": bad}] for t in ("heading", "figure") for bad in ("x", ["x"])],
    [{"type": "heading", "attrs": {"level": float("inf")}}],
    _paragraph({"type": "text", "text": "x", "marks": [{"type": "link", "attrs": "x"}]}),
    _paragraph({"type": "text", "text": "x", "marks": [{"type": "link", "attrs": ["x"]}]}),
    _paragraph({"type": "text", "text": "x", "marks": [{"type": ["bold"]}]}),
    _paragraph({"type": "text", "text": "x", "marks": 7}),
    [{"type": "codeBlock", "content": [{"type": "text", "text": 7}]}],
    7,
    [{"type": "paragraph", "content": 7}],
    [{"type": "bulletList", "content": 7}],
    [{"type": "bulletList", "content": [{"type": "listItem", "content": 7}]}],
    [{"type": "blockquote", "content": 7}],
    _paragraph({"type": "text", "text": "\ud800"}),
    _paragraph({"type": "image", "attrs": {"alt": "\ud800"}}),
], ids=str)
def test_a_malformed_body_does_not_take_the_list_down(client, hooks, caplog, content):
    bad = file_report(client, title="malformed", body=json.dumps({"type": "doc", "content": content}))
    file_report(client, title="healthy", body="still readable")
    for viewer in (hooks["actor"], FakeUser(username="root", role="admin")):
        hooks["actor"] = viewer
        caplog.clear()
        resp = client.get("/bugreport/")
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        assert "<p>This body cannot be shown.</p>" in html
        assert "<p>still readable</p>" in html
        assert bad in caplog.text  # the operator can find the row
