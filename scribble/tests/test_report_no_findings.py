"""The no-findings report mode (#470).

A report *style* (a Layout) for an engagement that produced no findings, or only Informational ones. It
is structurally close to the compliance-first Layout and carries two editable prose blocks that answer
"why aren't there any findings?": Goals (standing prose with an honest generated default) and Identified
Strengths (authored-only, omit-when-empty). Recommendations are the existing Strategic Recommendations
block, and the Summary already renders the clean "No Findings" narrative at zero findings.

What is pinned here:

- the ``no-findings`` Layout is selectable (listed, resolvable) and renders the structure,
- Goals renders a generated default and an operator override replaces it,
- Identified Strengths omits entirely when empty and renders when authored,
- both new blocks are OFF everywhere else, so a standard report is byte-identical to before they existed,
- the editor prefill / dedup defaults line up with what the report renders,
- the ``.docx`` honors the same two blocks through the persisted section order,
- a finding the Summary names is printed, its links resolve, and figures number without a gap,
- authored prose resolves the engagement's variables, in both deliverables,
- one empty section of a larger report can carry its own no-findings statement.
"""

from __future__ import annotations

import io
import re
from html import unescape

import docx
import pytest
from docx.oxml.ns import qn

from scribble import prose
from scribble.content import schema
from scribble.enums import ArtifactKind, ArtifactPlacement
from scribble.models import (
    Artifact,
    BoardFinding,
    EngagementDiagram,
    FindingGroup,
    ReportBoard,
)
from scribble.reporting import build_report_context
from scribble.reporting.layouts import (
    DEFAULT_SECTION_ORDER,
    get_layout,
    list_layouts,
    resolve_section_order,
)
from scribble.reporting.render_docx import render_report_docx
from scribble.reporting.render_html import _GOALS_LEAD, render_report_html

_GOALS_ACME = _GOALS_LEAD.replace("{{COMPANY_NAME}}", "Acme")


def _clean_engagement(session_factory, **cols) -> int:
    """A delivered engagement that produced NO findings — the whole reason the mode exists."""
    with session_factory() as db:
        eng = ReportBoard(name="Quiet Quarter", company_name="Acme", scope_type="external", **cols)
        db.add(eng)
        db.commit()
        return eng.id


def _findings_engagement(session_factory, **cols) -> int:
    """An engagement WITH a finding — to prove the two new blocks never leak into a standard report."""
    with session_factory() as db:
        eng = ReportBoard(name="Loud Quarter", company_name="Acme", scope_type="external", **cols)
        grp = FindingGroup(engagement=eng, name="External", order_index=0)
        BoardFinding(
            engagement=eng, group=grp, title="SMB signing not required", severity="medium",
            order_index=0, target_host="10.0.0.5",
            content_json={"description": schema.doc_from_text("Finding body.")},
        )
        db.add_all([eng, grp])
        db.commit()
        return eng.id


def _render(session_factory, eid: int, **kw) -> str:
    with session_factory() as db:
        return render_report_html(build_report_context(db.get(ReportBoard, eid)), **kw)


# --- the Layout is selectable ------------------------------------------------------------------------

def test_no_findings_layout_is_listed_and_resolvable():
    names = [lay.name for lay in list_layouts()]
    assert "no-findings" in names
    lay = get_layout("no-findings")
    assert lay.name == "no-findings"
    assert lay.label == "No findings"
    # It answers "why no findings?" in prose, so it drops the findings analysis.
    for analysis_block in ("rollups", "severity_ratings", "chains", "retest"):
        assert analysis_block not in lay.blocks
    # The figure-bearing blocks stay, in the order context.number_figures counts them.
    figures = [b for b in lay.blocks if b in ("findings", "diagrams", "evidence")]
    assert figures == ["findings", "diagrams", "evidence"]
    # and it DOES carry the two no-findings prose blocks.
    assert "goals" in lay.blocks and "strengths" in lay.blocks


def test_no_findings_layout_renders_the_structure(session_factory):
    eid = _clean_engagement(session_factory)
    html = _render(session_factory, eid, layout="no-findings")
    # Goals, Methodology, Summary all present and in the issue's order (goals -> methodology -> summary).
    assert 'id="sec-goals"' in html
    assert 'id="sec-methodology"' in html
    assert 'id="sec-summary"' in html
    assert html.index('id="sec-goals"') < html.index('id="sec-methodology"') < html.index('id="sec-summary"')
    # The Summary carries the clean "No Findings" verdict at zero findings — the Assessment Summary.
    assert "No Findings" in html
    # No findings-centric sections rendered their anchors.
    assert 'id="sec-findings"' not in html
    assert 'id="sec-rollups"' not in html


# --- Goals: standing prose with an honest generated default ------------------------------------------

def test_goals_renders_the_generated_default(session_factory):
    eid = _clean_engagement(session_factory)
    html = _render(session_factory, eid, layout="no-findings")
    assert _GOALS_ACME in html


def test_goals_default_without_a_client_name_prints_no_tag(session_factory):
    with session_factory() as db:
        eng = ReportBoard(name="Nameless")
        db.add(eng)
        db.commit()
        eid = eng.id
    html = _render(session_factory, eid, layout="no-findings")
    assert _GOALS_LEAD.replace("{{COMPANY_NAME}}", "the client") in html


def test_goals_override_replaces_the_default(session_factory):
    eid = _clean_engagement(session_factory, goals_text="Confirm the segmentation controls hold.")
    html = _render(session_factory, eid, layout="no-findings")
    assert "Confirm the segmentation controls hold." in html
    assert _GOALS_ACME not in html  # the override REPLACES the generated default, never appends


def test_goals_default_matches_the_editor_prefill():
    # The editor is prefilled with prose.goals_default_text(); it must be the SAME text the report
    # renders, so an operator overrides from the real baseline and dedup-on-save works.
    assert prose.goals_default_text() == _GOALS_LEAD


# --- Identified Strengths: authored-only, omit-when-empty --------------------------------------------

def test_strengths_omitted_when_empty(session_factory):
    eid = _clean_engagement(session_factory)
    html = _render(session_factory, eid, layout="no-findings")
    assert 'id="sec-strengths"' not in html
    assert "Identified Strengths" not in html


def test_strengths_renders_when_authored(session_factory):
    eid = _clean_engagement(
        session_factory, strengths_text="MFA was enforced on every externally reachable service."
    )
    html = _render(session_factory, eid, layout="no-findings")
    assert 'id="sec-strengths"' in html
    assert "Identified Strengths" in html
    assert "MFA was enforced on every externally reachable service." in html


def test_strengths_storage_dedup_rule():
    # No standing default: an empty box clears the section (NULL), any non-blank text is stored.
    assert prose.override_for_storage("", "") is None
    assert prose.override_for_storage("   ", "") is None
    assert prose.override_for_storage("Strong MFA posture.", "") == "Strong MFA posture."


def test_goals_storage_dedups_against_the_default():
    # Saving the prefilled default untouched stores NULL (fall back to the generated text).
    assert prose.override_for_storage(prose.goals_default_text(), prose.goals_default_text()) is None
    assert prose.override_for_storage("A real, edited goal.", prose.goals_default_text()) == (
        "A real, edited goal."
    )


# --- the new blocks never leak into any other report ------------------------------------------------

def test_new_blocks_are_off_by_default_everywhere_else(session_factory):
    # Even with both prose fields authored, a STANDARD report renders neither block: they are not in the
    # default/compliance Layouts, and they are disabled in the default section composition.
    eid = _clean_engagement(
        session_factory, goals_text="Goal prose.", strengths_text="Strength prose.",
    )
    for layout in (None, "default", "compliance"):
        html = _render(session_factory, eid, layout=layout)
        assert 'id="sec-goals"' not in html
        assert 'id="sec-strengths"' not in html
        assert "Goal prose." not in html
        assert "Strength prose." not in html


def test_default_section_order_disables_the_new_blocks():
    specs = {s.key: s.enabled for s in resolve_section_order(None)}
    assert specs["goals"] is False
    assert specs["strengths"] is False
    # And the vocabulary still covers every block key (the assertion in layouts.py), so a new report
    # that saved no order never silently gains them.
    assert {"goals", "strengths"} <= set(DEFAULT_SECTION_ORDER)


def test_findings_report_is_unaffected(session_factory):
    eid = _findings_engagement(session_factory, goals_text="G", strengths_text="S")
    html = _render(session_factory, eid)  # the report's own (default) order
    assert 'id="sec-findings"' in html
    assert 'id="sec-goals"' not in html
    assert 'id="sec-strengths"' not in html


# --- the .docx honors the same two blocks -----------------------------------------------------------

def _docx_text(data: bytes) -> str:
    doc = docx.Document(io.BytesIO(data))
    return "".join(t.text or "" for t in doc.element.body.iter(qn("w:t")))


def _no_findings_order() -> list[dict]:
    """The section order a report gets when the 'No findings' composer preset is applied."""
    return [{"key": k, "enabled": True} for k in get_layout("no-findings").blocks]


def test_docx_renders_goals_and_authored_strengths(session_factory):
    eid = _clean_engagement(
        session_factory,
        section_order=_no_findings_order(),
        goals_text="Validate the new segmentation.",
        strengths_text="Patch hygiene was excellent across the fleet.",
    )
    with session_factory() as db:
        data = render_report_docx(build_report_context(db.get(ReportBoard, eid)))
    text = _docx_text(data)
    assert "Goals" in text
    assert "Validate the new segmentation." in text
    assert "Identified Strengths" in text
    assert "Patch hygiene was excellent across the fleet." in text


def test_docx_omits_strengths_when_empty_and_defaults_goals(session_factory):
    eid = _clean_engagement(session_factory, section_order=_no_findings_order())
    with session_factory() as db:
        data = render_report_docx(build_report_context(db.get(ReportBoard, eid)))
    text = _docx_text(data)
    assert "Goals" in text
    assert _GOALS_ACME in text  # no override -> the generated default renders
    assert "Identified Strengths" not in text  # authored-only, omitted when empty


# --- Informational (and worse) findings in this mode -------------------------------------------------

def _one_finding(session_factory, severity="info", *, evidence=False, diagram=False, status=None) -> int:
    with session_factory() as db:
        eng = ReportBoard(name="Nearly Quiet", company_name="Acme", section_order=_no_findings_order())
        grp = FindingGroup(engagement=eng, name="External", order_index=0)
        finding = BoardFinding(
            engagement=eng, group=grp, title="Banner disclosed", severity=severity, order_index=0,
            content_json={"description": schema.doc_from_text("The server names its version.")},
        )
        if status:
            finding.status = status
        db.add(eng)
        db.flush()
        rows = [(finding.id, "one.png"), (finding.id, "two.png"), (None, "three.png")] if evidence else []
        for i, (finding_id, name) in enumerate(rows):
            db.add(Artifact(
                engagement_id=eng.id, finding_id=finding_id, kind=ArtifactKind.screenshot,
                placement=ArtifactPlacement.attached, filename=name, storage_path=name,
                content_type="image/png", byte_size=1, caption=name, order_index=i,
            ))
        if diagram:
            db.add(EngagementDiagram(
                engagement_id=eng.id, diagram_ref="d1", caption="Path", embed_html="<p>x</p>",
            ))
        db.commit()
        return eng.id


def _render_docx_text(session_factory, eid: int) -> str:
    with session_factory() as db:
        return _docx_text(render_report_docx(build_report_context(db.get(ReportBoard, eid))))


def _dead_links(html: str) -> set[str]:
    body = html.split("<script>")[0]
    return set(re.findall(r'href="#([^"]+)"', body)) - set(re.findall(r'\bid="([^"]+)"', body))


@pytest.mark.parametrize("severity", ["info", "critical"])
def test_a_finding_is_printed_and_every_link_has_a_target(session_factory, severity):
    eid = _one_finding(session_factory, severity)
    html = _render(session_factory, eid, layout="no-findings")
    assert "The server names its version." in html
    assert _dead_links(html) == set()
    assert "The server names its version." in _render_docx_text(session_factory, eid)


def test_a_remediated_finding_is_printed_too(session_factory):
    # It counts toward no severity (rollup total 0) but the Summary still links it.
    eid = _one_finding(session_factory, "low", status="fixed")
    html = _render(session_factory, eid, layout="no-findings")
    assert "The server names its version." in html
    assert _dead_links(html) == set()


def test_figures_number_without_a_gap(session_factory):
    eid = _one_finding(session_factory, evidence=True, diagram=True)
    html = _render(session_factory, eid, layout="no-findings")
    for text in (html, _render_docx_text(session_factory, eid)):
        numbers = list(dict.fromkeys(int(n) for n in re.findall(r"Figure (\d+) — ", text)))
        assert numbers == [1, 2, 3, 4]


def test_a_clean_report_prints_no_empty_findings_section(session_factory):
    eid = _clean_engagement(session_factory, section_order=_no_findings_order())
    with session_factory() as db:
        db.add(FindingGroup(engagement_id=eid, name="Perimeter", order_index=0))
        db.commit()
    html = _render(session_factory, eid, layout="no-findings")
    assert "No findings in this section." not in html
    assert _dead_links(html) == set()
    assert "No findings in this section." not in _render_docx_text(session_factory, eid)


@pytest.mark.parametrize(
    ("severity", "layout", "export_url", "warned"),
    [
        ("critical", "no-findings", "/export", True),
        ("critical", "no-findings", None, False),  # an exported deliverable never carries it
        ("info", "no-findings", "/export", False),
        ("critical", "default", "/export", False),
    ],
)
def test_the_preview_warns_about_findings_above_informational(
    session_factory, severity, layout, export_url, warned
):
    eid = _one_finding(session_factory, severity)
    html = _render(session_factory, eid, layout=layout, export_url=export_url)
    assert ('id="no-findings-warning"' in html) is warned


# --- variables in authored prose ---------------------------------------------------------------------

@pytest.mark.parametrize(
    "field", ["goals_text", "strengths_text", "methodology_text", "scope_limitations_text"]
)
def test_authored_prose_resolves_engagement_variables(session_factory, field):
    eid = _clean_engagement(
        session_factory, section_order=_no_findings_order(),
        **{field: "Prose for {{COMPANY_NAME}}, {{NOT_A_KEY}}."},
    )
    # An unknown tag stays visible, as it does in a finding.
    expected = "Prose for Acme, {{NOT_A_KEY}}."
    assert expected in _render(session_factory, eid, layout="no-findings")
    assert expected in _render_docx_text(session_factory, eid)


@pytest.mark.parametrize(
    "field", ["goals_text", "strengths_text", "methodology_text", "scope_limitations_text"]
)
def test_prose_posted_by_a_browser_keeps_its_paragraphs_and_lines(client, session_factory, field):
    """A browser posts a textarea's line ends as CRLF. Paragraphs and list lines must come out as typed."""
    eid = _clean_engagement(session_factory, section_order=_no_findings_order())
    r = client.post(f"/scribble/engagements/{eid}/report/prose",
                    data={field: "First para.\r\n\r\n- one\r\n- two"})
    assert r.status_code == 302
    with session_factory() as db:
        data = render_report_docx(build_report_context(db.get(ReportBoard, eid)))
    paras = [p.text for p in docx.Document(io.BytesIO(data)).paragraphs]
    at = paras.index("First para.")
    assert paras[at + 1] == "- one\n- two"
    html = _render(session_factory, eid, layout="no-findings")
    assert "<p>First para.</p><p>- one<br/>- two</p>" in html


@pytest.mark.parametrize("field", [
    "methodology_text", "scope_limitations_text", "goals_text", "strengths_text", "no_findings_text",
])
@pytest.mark.parametrize("probes", [
    "{{7*7}}",
    "{{1/0}}",
    "{{7*'7'}} {{'a'+1}} {{range(999999999)}} {{self}} {{lipsum}} {{config}} {{config.items()}} "
    "{{COMPANY_NAME.upper()}} {{.x}} {# note #} {% if 1 %}",
])
def test_a_template_injection_probe_prints_as_typed(session_factory, field, probes):
    """Prose names the payloads a tester sent. Only a known key resolves; nothing is ever evaluated."""
    sent = f"Sent {probes} to "
    cols = {field: sent + "{{COMPANY_NAME}}, {{ COMPANY_NAME }}."}
    eid = _clean_engagement(
        session_factory, section_order=_no_findings_order(),
        **({} if field == "no_findings_text" else cols),
    )
    if field == "no_findings_text":
        with session_factory() as db:
            db.add(FindingGroup(engagement_id=eid, name="Web", order_index=0, **cols))
            db.commit()
    expected = sent + "Acme, Acme."
    assert expected in unescape(_render(session_factory, eid, layout="no-findings"))
    assert expected in _render_docx_text(session_factory, eid)


def test_a_resolved_value_is_escaped_in_the_html(session_factory):
    eid = _clean_engagement(session_factory, goals_text="For {{COMPANY_NAME}}.")
    with session_factory() as db:
        db.get(ReportBoard, eid).company_name = "<b>R&D</b>"
        db.commit()
    html = _render(session_factory, eid, layout="no-findings")
    assert "For &lt;b&gt;R&amp;D&lt;/b&gt;." in html


# --- Recommendations ---------------------------------------------------------------------------------

def test_recommendations_intro_fits_a_clean_report(session_factory):
    recs = ["Retest after the migration."]
    clean = _clean_engagement(
        session_factory, section_order=_no_findings_order(), strategic_recommendations=recs
    )
    found = _findings_engagement(session_factory, strategic_recommendations=recs)
    html = _render(session_factory, clean, layout="no-findings")
    for text in (html, _render_docx_text(session_factory, clean)):
        assert "Retest after the migration." in text
        assert "future testing and continued hardening" in text
        assert "the findings above" not in text
    for text in (_render(session_factory, found), _render_docx_text(session_factory, found)):
        assert "the systemic causes behind the findings above" in text


# --- a no-findings section inside a larger report ----------------------------------------------------

def test_an_empty_section_prints_its_statement(client, session_factory):
    eid = _findings_engagement(session_factory)
    with session_factory() as db:
        ids = []
        for i, name in enumerate(("Wireless", "Physical"), start=1):
            grp = FindingGroup(engagement_id=eid, name=name, order_index=i, machine_authored=True)
            db.add(grp)
            db.flush()
            ids.append(grp.id)
        loud = db.get(ReportBoard, eid).groups[0].id
        db.commit()
    url = "/scribble/api/groups/{}"
    statement = "Tried rogue APs at {{COMPANY_NAME}}.\n\nNone was accepted."
    assert client.post(url.format(ids[1]), json={"no_findings_text": statement}).status_code == 200
    assert client.post(url.format(loud), json={"no_findings_text": "Unused."}).status_code == 200
    assert client.post(url.format(ids[0]), json={"no_findings_text": 7}).status_code == 400
    with session_factory() as db:
        assert db.get(FindingGroup, ids[1]).machine_authored is False  # a person authored this section now

    for text in (_render(session_factory, eid), _render_docx_text(session_factory, eid)):
        assert text.count("No findings in this section.") == 2
        # under ITS section, not under the other empty one
        assert text.rindex("Physical") < text.index("Tried rogue APs at Acme.")
        assert text.index("Tried rogue APs at Acme.") < text.index("None was accepted.")
        assert "Unused." not in text  # that section has a finding

    assert client.post(url.format(ids[1]), json={"no_findings_text": "  "}).status_code == 200
    with session_factory() as db:
        assert db.get(FindingGroup, ids[1]).no_findings_text is None


def test_a_section_statement_shows_in_the_no_findings_mode(session_factory):
    eid = _clean_engagement(session_factory, section_order=_no_findings_order())
    with session_factory() as db:
        db.add(FindingGroup(engagement_id=eid, name="Perimeter", no_findings_text="All ports were swept."))
        db.commit()
    assert "All ports were swept." in _render(session_factory, eid, layout="no-findings")
    assert "All ports were swept." in _render_docx_text(session_factory, eid)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-q"]))
