"""Saved report prose and composition parity through the mounted host contract.

Set SCRIBBLE_TEST_PDF_URL to a Gotenberg instance for real PDF comparisons.
Run browser cases only on an allowed browser host.
"""
from __future__ import annotations

import base64
import io
import json
import os
import re
import subprocess
import uuid
import zipfile
from html.parser import HTMLParser
from types import SimpleNamespace
from xml.etree import ElementTree as ET

import pytest
from docx import Document

from scribble import prose
from scribble.content import schema
from scribble.enums import Severity
from scribble.models import Artifact, BoardFinding, FindingGroup, ReportBoard
from scribble.reporting import exporters

UI = "/scribble"
PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108020000009077"
    "53de0000000c4944415478da6360606000000005000166ff0f0e0000000049454e44ae426082"
)


class VisibleText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.chunks = []
        self.skip = 0
        self.in_main = False

    def handle_starttag(self, tag, attrs):
        if tag == "main":
            self.in_main = True
        if tag in {"script", "style"}:
            self.skip += 1

    def handle_endtag(self, tag):
        if tag == "main":
            self.in_main = False
        if tag in {"script", "style"}:
            self.skip -= 1

    def handle_data(self, data):
        if self.in_main and not self.skip:
            self.chunks.append(data)


def _text(payload, fmt):
    if fmt == "html":
        parser = VisibleText()
        parser.feed(payload.decode())
        text = " ".join(parser.chunks)
    elif fmt == "docx":
        xml = zipfile.ZipFile(io.BytesIO(payload)).read("word/document.xml")
        text = " ".join(ET.fromstring(xml).itertext())
    else:
        text = subprocess.check_output(["pdftotext", "-layout", "-", "-"], input=payload).decode()
    return re.sub(r"\s+", " ", text).strip()


def _rich(text, image_id=None):
    content = [
        {"type": "paragraph", "content": [
            {"type": "text", "text": text, "marks": [{"type": "bold"}]},
            {"type": "hardBreak"},
            {"type": "text", "text": "SECOND_LINE"},
            {"type": "text", "text": " SAFE_LINK", "marks": [
                {"type": "link", "attrs": {"href": "https://example.test/reference"}}]},
        ]},
        {"type": "bulletList", "content": [{"type": "listItem", "content": [
            {"type": "paragraph", "content": [{"type": "text", "text": "BULLET_CONTENT"}]}]}]},
        {"type": "orderedList", "content": [{"type": "listItem", "content": [
            {"type": "paragraph", "content": [{"type": "text", "text": "NUMBER_CONTENT"}]}]}]},
    ]
    if image_id:
        content.append({"type": "paragraph", "content": [
            {"type": "inlineImage", "attrs": {"artifactId": str(image_id), "alt": "PROSE_IMAGE"}}]})
    return json.dumps({"type": "doc", "content": content})


@pytest.fixture
def saved_report(client, session_factory, stub_host):
    """Mount authorization and storage hooks. Save prose through the real form route."""
    with session_factory() as db:
        board = ReportBoard(name="ALPHA_REPORT", client_id=uuid.uuid7(), company_name="Fixture Company",
                            strategic_recommendations=["REPORT_ALPHA_RECOMMENDATION"])
        group = FindingGroup(engagement=board, name="ALPHA_GROUP", order_index=0)
        finding = BoardFinding(engagement=board, group=group, title="REPORT_ALPHA_FINDING",
                               severity=Severity.high,
                     target_host="alpha.test", content_json={
                         "description": schema.doc_from_text("REPORT_ALPHA_DESCRIPTION"),
                         "remediation": schema.doc_from_text("REPORT_ALPHA_REMEDIATION")})
        db.add(board)
        db.commit()
        board_id = board.id
        stub_host.group_findings_value = [SimpleNamespace(
            key="alpha.test", count=1, label="ALPHA_KIND", severity="high", cves=[], cwe_ids=[],
            hosts=["alpha.test"], items=[SimpleNamespace(
                id=finding.id, label="REPORT_ALPHA_FINDING", payload=SimpleNamespace(f=finding))])]
    upload = client.post("/scribble/api/artifacts", data={
        "engagement_id": str(board_id), "caption": "REPORT_ALPHA_EVIDENCE",
        "file": (io.BytesIO(PNG), "alpha.png"),
    }, content_type="multipart/form-data")
    assert upload.status_code == 201
    aid = upload.get_json()["id"]
    values = {"methodology_text": _rich("REPORT_ALPHA_METHOD", aid),
              "scope_limitations_text": _rich("REPORT_ALPHA_SCOPE")}
    assert client.post(f"{UI}/engagements/{board_id}/report/prose", data=values).status_code == 302
    with session_factory() as db:
        reloaded = db.get(ReportBoard, board_id)
        assert json.loads(reloaded.methodology_text)["content"]
        assert "REPORT_ALPHA_SCOPE" in reloaded.scope_limitations_text
    return board_id, aid, values


def _render(client, board_id, monkeypatch, *, pdf=False, query=""):
    result = {}
    for fmt in ("html", "docx", "pdf") if pdf else ("html", "docx"):
        response = client.get(f"{UI}/engagements/{board_id}/report/export?format={fmt}{query}")
        assert response.status_code == 200, response.get_data(as_text=True)[:400]
        result[fmt] = response.data
    live = client.get(f"{UI}/engagements/{board_id}/report?{query.lstrip('&')}")
    assert live.status_code == 200
    assert _text(live.data, "html") == _text(result["html"], "html")
    return result


@pytest.mark.parametrize("order", [
    ["summary", "methodology", "findings", "strategic", "evidence", "host_appendix", "activity_log"],
    ["evidence", "strategic", "methodology", "summary", "findings", "host_appendix", "activity_log"],
    ["findings", "strategic"],
    [],
])
def test_saved_prose_content_order_and_visibility(client, session_factory, saved_report, monkeypatch, order):
    board_id, _aid, _values = saved_report
    with session_factory() as db:
        db.get(ReportBoard, board_id).section_order = (
            order if order else [{"key": "summary", "enabled": False}])
        db.commit()
    url = os.environ.get("SCRIBBLE_TEST_PDF_URL")
    if url:
        monkeypatch.setattr(exporters, "_gotenberg_url", url)
    rendered = _render(client, board_id, monkeypatch, pdf=bool(url))
    for fmt, payload in rendered.items():
        text = _text(payload, fmt)
        for section, sentinel in [("summary", "REPORT_ALPHA_SCOPE"), ("methodology", "REPORT_ALPHA_METHOD"),
                                  ("findings", "REPORT_ALPHA_DESCRIPTION"),
                                  ("strategic", "REPORT_ALPHA_RECOMMENDATION"),
                                  ("evidence", "REPORT_ALPHA_EVIDENCE")]:
            assert (sentinel in text) == (section in order), (fmt, section)
        sentinels = {"summary": "REPORT_ALPHA_SCOPE", "methodology": "REPORT_ALPHA_METHOD",
                     "findings": "REPORT_ALPHA_DESCRIPTION", "strategic": "REPORT_ALPHA_RECOMMENDATION",
                     "evidence": "REPORT_ALPHA_EVIDENCE"}
        positions = [text.index(sentinels[k]) for k in order if k in sentinels]
        assert positions == sorted(positions), fmt
        assert "REPORT_ALPHA_REMEDIATION" in text if "findings" in order else True
        assert ("host appendix" in text.casefold()) == ("host_appendix" in order)
        assert ("activity" in text.casefold()) == ("activity_log" in order)
    html = rendered["html"].decode()
    if "methodology" in order:
        assert "<strong>REPORT_ALPHA_METHOD</strong>" in html
        assert "<ul>" in html and "<ol>" in html
        assert base64.b64encode(PNG).decode() in html
        assert 'src="data:image/png;base64,' in html
        assert '/__scribble_inline__/' not in re.sub(r"<script>.*?</script>", "", html, flags=re.S)
        media = zipfile.ZipFile(io.BytesIO(rendered["docx"]))
        assert any(media.read(n) == PNG for n in media.namelist() if n.startswith("word/media/"))
    assert ('href="#sec-methodology"' in html) == ("methodology" in order)
    assert ('href="#sec-host_appendix"' in html) == ("host_appendix" in order)


@pytest.mark.parametrize("mode", ["override", "untouched", "reset", "empty-doc", "legacy-whitespace"])
def test_real_pdf_saved_fixture_parity(client, session_factory, saved_report, monkeypatch, mode):
    url = os.environ.get("SCRIBBLE_TEST_PDF_URL")
    if not url:
        pytest.skip("Set SCRIBBLE_TEST_PDF_URL for real Gotenberg PDF comparisons.")
    monkeypatch.setattr(exporters, "_gotenberg_url", url)
    monkeypatch.setattr(exporters, "_gotenberg_token", None)
    board_id, _aid, _values = saved_report
    if mode != "override":
        if mode == "untouched":
            values = {"methodology_text": json.dumps(prose.prose_document(prose.methodology_default_text())),
                      "scope_limitations_text": prose.scope_limitations_default_text()}
        elif mode == "empty-doc":
            values = {"methodology_text": json.dumps(schema.empty_doc()), "scope_limitations_text": " "}
        else:
            values = {"methodology_text": " ", "scope_limitations_text": ""}
        assert client.post(f"{UI}/engagements/{board_id}/report/prose", data=values).status_code == 302
        with session_factory() as db:
            board = db.get(ReportBoard, board_id)
            assert board.methodology_text is None and board.scope_limitations_text is None
            if mode == "legacy-whitespace":
                board.methodology_text = " \n "
                board.scope_limitations_text = "\t"
                db.commit()
    import scribble.reporting.render_html as html_renderer
    monkeypatch.setattr(html_renderer, "_METHODOLOGY_LEAD", "DEFAULT_METHOD_SENTINEL")
    monkeypatch.setattr(html_renderer, "_LIMITATIONS", ("DEFAULT_SCOPE_SENTINEL",))
    rendered = _render(client, board_id, monkeypatch, pdf=True)
    for fmt, payload in rendered.items():
        text = _text(payload, fmt)
        assert ("REPORT_ALPHA_METHOD" in text) == (mode == "override"), fmt
        assert ("REPORT_ALPHA_SCOPE" in text) == (mode == "override"), fmt
        assert ("DEFAULT_METHOD_SENTINEL" in text) == (mode != "override"), fmt
        assert ("DEFAULT_SCOPE_SENTINEL" in text) == (mode != "override"), fmt
        for sentinel in ("REPORT_ALPHA_FINDING", "REPORT_ALPHA_DESCRIPTION", "REPORT_ALPHA_REMEDIATION",
                         "REPORT_ALPHA_RECOMMENDATION", "REPORT_ALPHA_EVIDENCE"):
            assert sentinel in text, (fmt, sentinel)
        if mode == "override":
            for sentinel in ("SECOND_LINE", "SAFE_LINK", "BULLET_CONTENT", "NUMBER_CONTENT"):
                assert sentinel in text, (fmt, sentinel)
    images = subprocess.check_output(["pdfimages", "-list", "-"], input=rendered["pdf"]).decode()
    assert re.search(r"\n\s*\d+\s+\d+\s+image", images)


@pytest.mark.parametrize("query", ["&layout=compliance", "&template=compliance"])
def test_preset_selection_is_consistent_for_exports(client, saved_report, monkeypatch, query):
    board_id, _aid, _values = saved_report
    for fmt, payload in _render(client, board_id, monkeypatch, query=query).items():
        text = _text(payload, fmt)
        assert text.index("REPORT_ALPHA_METHOD") < text.index("REPORT_ALPHA_DESCRIPTION"), fmt
    direct = client.get(f"{UI}/engagements/{board_id}/report.docx?{query.lstrip('&')}")
    assert direct.status_code == 200
    text = _text(direct.data, "docx")
    assert text.index("REPORT_ALPHA_METHOD") < text.index("REPORT_ALPHA_DESCRIPTION")


def test_templates_that_omit_sections_do_not_gain_them(client, saved_report, monkeypatch, tmp_path):
    from scribble.reporting.layouts import LAYOUTS, ReportLayout
    from scribble.reporting.theme_registry import ResolvedTheme
    board_id, _aid, _values = saved_report
    monkeypatch.setitem(LAYOUTS, "minimal", ReportLayout("minimal", "Minimal", ("findings",)))
    for fmt, payload in _render(client, board_id, monkeypatch, query="&layout=minimal").items():
        text = _text(payload, fmt)
        assert "REPORT_ALPHA_DESCRIPTION" in text
        assert "REPORT_ALPHA_METHOD" not in text and "REPORT_ALPHA_SCOPE" not in text
    # A custom DOCX template with no section markers must not gain generated appendices.
    custom = tmp_path / "minimal.docx"
    doc = Document()
    doc.add_paragraph("CUSTOM_TEMPLATE_CONTENT")
    doc.save(custom)
    monkeypatch.setattr(ResolvedTheme, "docx_template_path", lambda self: custom)
    response = client.get(f"{UI}/engagements/{board_id}/report/export?format=docx")
    text = _text(response.data, "docx")
    assert "CUSTOM_TEMPLATE_CONTENT" in text
    assert "REPORT_ALPHA_METHOD" not in text and "REPORT_ALPHA_RECOMMENDATION" not in text


@pytest.mark.parametrize("node", [
    {"type": "rawHtml", "attrs": {"html": "<script>alert(1)</script>"}},
    {"type": ["paragraph"], "content": []},
    {"type": "text", "text": "invalid mark", "marks": [{"type": ["bold"]}]},
    {"type": "image", "attrs": {"src": "https://external.test/leak.png"}},
    {"type": "text", "text": "unsafe", "marks": [
        {"type": "link", "attrs": {"href": "javascript:alert(1)"}}]},
])
def test_unsupported_prose_does_not_overwrite_saved_content(client, saved_report, session_factory, node):
    board_id, _aid, values = saved_report
    response = client.post(f"{UI}/engagements/{board_id}/report/prose", data={
        "methodology_text": json.dumps({"type": "doc", "content": [node]}), "scope_limitations_text": ""})
    assert response.status_code == 400
    with session_factory() as db:
        assert "REPORT_ALPHA_METHOD" in db.get(ReportBoard, board_id).methodology_text
        assert "REPORT_ALPHA_SCOPE" in db.get(ReportBoard, board_id).scope_limitations_text


def test_foreign_or_excluded_prose_images_do_not_resolve(client, saved_report, session_factory, monkeypatch):
    board_id, aid, _values = saved_report
    with session_factory() as db:
        other = ReportBoard(name="OTHER_REPORT", client_id=uuid.uuid7())
        db.add(other)
        db.commit()
        other_id = other.id
        db.get(Artifact, uuid.UUID(aid)).include_in_report = False
        db.commit()
    upload = client.post("/scribble/api/artifacts", data={
        "engagement_id": str(other_id), "caption": "FOREIGN_REPORT_EVIDENCE",
        "file": (io.BytesIO(PNG), "foreign.png"),
    }, content_type="multipart/form-data")
    assert upload.status_code == 201
    foreign_id = upload.get_json()["id"]
    for image_id in (aid, foreign_id):
        response = client.post(f"{UI}/engagements/{board_id}/report/prose", data={
            "methodology_text": _rich("REPORT_ALPHA_METHOD", image_id), "scope_limitations_text": ""})
        assert response.status_code == 302
        for fmt, payload in _render(client, board_id, monkeypatch).items():
            text = _text(payload, fmt)
            assert "image unavailable: PROSE_IMAGE" in text
            if fmt == "html":
                assert "external.test" not in payload.decode()


def test_saved_prose_read_and_write_authorization(client, saved_report, stub_host):
    from tests.conftest import StubUser, _StubRole
    board_id, _aid, values = saved_report
    stub_host.current_user = StubUser(id=8, username="denied", role=_StubRole("viewer"))
    stub_host.viewable_client_ids = set()
    for suffix in ("report", "report.docx", "report/export?format=pdf"):
        assert client.get(f"{UI}/engagements/{board_id}/{suffix}").status_code == 404
    assert client.post(f"{UI}/engagements/{board_id}/report/prose", data=values).status_code in {403, 404}


def test_rich_prose_browser_round_trip_and_anchor_reveal(client, saved_report, session_factory):
    board_id, _aid, values = saved_report
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 1000})
        # Serve the real mounted route and its kit assets through Flask's test client.
        def route(request_route):
            path = request_route.request.url.split("http://fixture.test", 1)[-1]
            response = client.get(path)
            request_route.fulfill(status=response.status_code, body=response.data,
                                  content_type=response.content_type)
        page.route("http://fixture.test/**", route)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(f"http://fixture.test{UI}/engagements/{board_id}")
        page.locator(".scribble-report-prose").evaluate("el => el.open = true")
        page.wait_for_selector("[data-rp-editor] [contenteditable]")
        assert page.locator("[data-rp-editor]").first.locator("strong").inner_text() == "REPORT_ALPHA_METHOD"
        posted = page.evaluate("""() => {
            const form = document.querySelector('[data-prose-form]');
            form.addEventListener('submit', ev => ev.preventDefault());
            form.dispatchEvent(new Event('submit', {cancelable: true}));
            return Object.fromEntries(new FormData(form));
        }""")
        assert json.loads(posted["methodology_text"]) == json.loads(values["methodology_text"])
        assert client.post(f"{UI}/engagements/{board_id}/report/prose", data=posted).status_code == 302
        page.goto(f"http://fixture.test{UI}/engagements/{board_id}/report")
        page.locator('[data-action="collapse-all"]').click()
        assert not page.locator("#sec-methodology .sec-body").is_visible()
        page.locator('.tb-sections a[href="#sec-methodology"]').click()
        assert page.locator("#sec-methodology .sec-body").is_visible()
        page.locator('[data-action="collapse-all"]').click()
        page.locator('.tb-sections a[href="#sec-methodology"]').click()
        assert page.locator("#sec-methodology .sec-body").is_visible()
        page.locator('[data-action="expand-all"]').click()
        assert page.locator("#sec-methodology strong").inner_text() == "REPORT_ALPHA_METHOD"
        page.wait_for_function("""() => {
            const image = document.querySelector('#sec-methodology img');
            return image && image.complete && image.naturalWidth > 0;
        }""")
        assert errors == []
        screenshot = os.environ.get("SCRIBBLE_TEST_SCREENSHOT")
        if screenshot:
            page.screenshot(path=screenshot, full_page=True)
        page.close()
        browser.close()


def test_image_only_prose_is_not_a_default_reset(client, saved_report, session_factory, monkeypatch):
    board_id, aid, _values = saved_report
    method = {"type": "doc", "content": [{"type": "paragraph", "content": [
        {"type": "inlineImage", "attrs": {"artifactId": aid, "alt": "ONLY_IMAGE"}}]}]}
    assert client.post(f"{UI}/engagements/{board_id}/report/prose", data={
        "methodology_text": json.dumps(method), "scope_limitations_text": ""}).status_code == 302
    with session_factory() as db:
        assert db.get(ReportBoard, board_id).methodology_text is not None
    rendered = _render(client, board_id, monkeypatch)
    assert 'src="data:image/png;base64,' in rendered["html"].decode()
    for fmt, payload in rendered.items():
        assert "phases below" not in _text(payload, fmt)
