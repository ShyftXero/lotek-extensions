"""bugreport.render_html — ProseMirror-JSON -> sanitized HTML for report bodies.

Pure functions, no app. The security claims (escape by construction, scheme-checked links, artifact-only
images, depth bound) are the point of these tests: the body is attacker-influenced once the machine API
can author one, and it is rendered back into a page an admin reads.
"""

from __future__ import annotations

import json

import pytest

from bugreport.render_html import body_to_doc, render_body, text_to_doc


def _art(aid):
    return f"/bugreport/api/artifacts/{aid}/raw"


def test_plain_text_body_is_escaped_and_paragraphed():
    html = str(render_body("first line\nsecond line\n\nnew para <script>alert(1)</script>"))
    assert "<script>" not in html
    assert "&lt;script&gt;" in html
    assert html.count("<p>") == 2
    assert "first line<br>second line" in html


def test_doc_renders_headings_lists_marks():
    doc = {
        "type": "doc",
        "content": [
            {"type": "heading", "attrs": {"level": 2}, "content": [{"type": "text", "text": "Title"}]},
            {"type": "paragraph", "content": [
                {"type": "text", "text": "bold", "marks": [{"type": "bold"}]},
                {"type": "text", "text": " plain"},
            ]},
            {"type": "bulletList", "content": [
                {"type": "listItem", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "a"}]}]},
            ]},
            {"type": "codeBlock", "content": [{"type": "text", "text": "x = 1 < 2"}]},
        ],
    }
    html = str(render_body(doc))
    assert "<h2>Title</h2>" in html
    assert "<strong>bold</strong> plain" in html
    assert "<ul><li><p>a</p></li></ul>" in html
    assert "<pre><code>x = 1 &lt; 2</code></pre>" in html  # code text is escaped


def test_link_scheme_is_enforced():
    doc = {"type": "doc", "content": [{"type": "paragraph", "content": [
        {"type": "text", "text": "safe", "marks": [{"type": "link", "attrs": {"href": "https://ok.example/x"}}]},
        {"type": "text", "text": "evil", "marks": [{"type": "link", "attrs": {"href": "javascript:alert(1)"}}]},
    ]}]}
    html = str(render_body(doc))
    assert '<a href="https://ok.example/x"' in html
    assert "javascript:" not in html          # the dangerous href is dropped...
    assert ">evil<" in html or "evil" in html  # ...but the text is kept


AID = "0199aaaa-bbbb-7ccc-8ddd-eeeeeeeeeeee"


def _inline(node):
    return {"type": "doc", "content": [{"type": "paragraph", "content": [node]}]}


def test_inline_image_resolves_to_the_reports_own_artifact():
    node = {"type": "inlineImage", "attrs": {"artifactId": AID, "alt": "shot"}}
    html = str(render_body(_inline(node), _art))
    assert html == f'<p><img class="br-inline-image" src="/bugreport/api/artifacts/{AID}/raw" alt="shot"></p>'


@pytest.mark.parametrize("src", [
    "/admin/some-get-endpoint?x=1",
    f"/bugreport/api/artifacts/{AID}/raw",  # no exception for a path that only looks like ours
    "https://evil.example/track.gif",
    "//evil.example/track.gif",
    "",
])
def test_image_src_from_the_body_is_never_fetched(src):
    html = str(render_body(_inline({"type": "image", "attrs": {"src": src, "alt": "a <b> shot"}}), _art))
    assert html == "<p>[image: a &lt;b&gt; shot]</p>"


def test_image_without_alt_or_attrs_is_a_plain_placeholder():
    assert str(render_body(_inline({"type": "image"}), _art)) == "<p>[image]</p>"


@pytest.mark.parametrize("aid", [
    "../../../../admin/go?x=1#", f"{AID}/../../../x", "abc", "", None, 7, {"a": 1},
])
def test_inline_image_with_a_non_uuid_artifact_id_is_dropped(aid):
    # url_for does not escape the id, and a browser resolves `..`, so this would reach any GET endpoint.
    html = str(render_body(_inline({"type": "inlineImage", "attrs": {"artifactId": aid}}), _art))
    assert html == "<p></p>"


def test_deeply_nested_document_is_bounded_not_a_stack_overflow():
    node = {"type": "paragraph", "content": [{"type": "text", "text": "deep"}]}
    for _ in range(500):
        node = {"type": "blockquote", "content": [node]}
    html = str(render_body({"type": "doc", "content": [node]}))  # must not raise
    assert html.count("<blockquote>") <= 41  # depth-bounded (_MAX_DEPTH + the top)


def test_body_to_doc_roundtrips_plain_and_json():
    d = text_to_doc("one\ntwo")
    assert d["type"] == "doc"
    assert d["content"][0]["content"][0]["text"] == "one"
    # a JSON-string body is recognized as a doc, not re-wrapped as text
    stored = json.dumps({"type": "doc", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "hi"}]}]})
    assert body_to_doc(stored)["content"][0]["content"][0]["text"] == "hi"
    # a legacy plain-text body becomes a paragraph doc
    assert body_to_doc("legacy")["content"][0]["content"][0]["text"] == "legacy"
