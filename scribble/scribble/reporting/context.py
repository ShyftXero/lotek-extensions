"""Build the ``ReportContext`` for an engagement — the single source both renderers consume.

Ordering rules (PLAN.md §4 "Grouping & ordering UX"):
- Groups render in ``FindingGroup.order_index`` order; a synthetic "Ungrouped" bucket (if any findings
  have no group) renders last.
- Within a group: ``auto_severity`` sorts worst-first then by ``order_index``; ``manual`` sorts by
  ``order_index`` only.
- ``include_in_report`` on group / artifact filters what enters the context; a FINDING is filtered
  by ``enums.report_visible`` (that veto ANDed with its status' disposition -- lotek#618).
"""

from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy.orm import object_session

from scribble import finding_grouping_adapter, findings_service, host, metadata
from scribble.enums import (
    DISPOSITION_LIVE,
    DISPOSITIONS,
    OrderMode,
    RetestOutcome,
    Severity,
    counts_toward_risk,
    finding_status_label,
    report_disposition,
    report_visible,
    risk_rating,
    severity_rank,
)
from scribble.models import normalize_strategic_recommendations
from scribble.reporting import narrative as _narrative
from scribble.reporting.layouts import enabled_section_keys, is_no_findings_mode
from scribble.templating import build_context
from scribble.templating.resolver import client_display_name, substitute_keys


@dataclass
class ArtifactCtx:
    id: int
    kind: str
    filename: str
    caption: str
    content_type: str | None
    # WHERE THE BYTES ARE, not necessarily a path: either a disk path relative to ``artifact_root`` or
    # an ``obj:<uuid>`` reference into the core object store (``Artifact.storage_path``, carried
    # through verbatim). The paired ``artifact_bytes`` reader resolves whichever it is, so a renderer
    # never has to know, and this stays a plain copy of the column rather than a second opinion on it.
    storage_path: str
    # What the row recorded for this file, so a renderer can decide whether to carry its bytes WITHOUT
    # reading them first (``render_html``'s inlining budget). Advisory only -- the bytes on disk stay the
    # authority, and the field is additive + defaulted, so an existing consumer is unaffected.
    byte_size: int | None = None
    # ADDITIVE (ext#117): the report-wide figure number, assigned by :func:`number_figures` in document
    # order. ``None`` only for a context assembled by hand in a test that never called it.
    figure_number: int | None = None
    # ADDITIVE (#626): the content hash recorded at upload (``Artifact.sha256``, hex, or None for a row
    # persisted before hashing existed). Carried verbatim so the renderers can publish an evidence
    # integrity manifest without re-reading the bytes; a plain copy of the column, not a second opinion.
    sha256: str | None = None


@dataclass
class FindingCtx:
    id: int
    title: str
    severity: str
    cvss_score: float | None
    cvss_vector: str | None
    target_host: str | None
    target_port: str | None
    target_url: str | None
    blocks_html: dict[str, str]  # block_name -> rendered, variable-resolved HTML
    artifacts: list[ArtifactCtx]
    # Nested per-host instances of the same vuln TYPE (``BoardFinding.parent_id`` -> this finding's
    # id). Populated only for a PARENT finding; a finding with no children leaves this ``[]`` and
    # renders exactly as before nesting existed. Children themselves are never top-level (they don't
    # appear in ``GroupCtx.findings`` once nested) -- see ``_nest_findings``.
    children: list[FindingCtx] = field(default_factory=list)
    # The report-variable overlay for THIS finding (``BoardFinding.variables``, filled by promote --
    # see ``scribble.facts``/``scribble.promote``). Also the source of ``facts_line`` (a tight per-host
    # evidence line built from these values, replacing a truncated copy of the parent's description --
    # see ``render_html._child_summary_text``/``render_docx`` equivalent).
    variables: dict = field(default_factory=dict)
    facts_line: str = ""
    # ADDITIVE (lotek#618): the finding's STATUS, as the same raw/derived/display triple
    # ``ChecklistItemCtx`` already carries (``status`` / ``bucket`` / ``bucket_label``) -- the shape is
    # reused rather than reinvented because it is the same problem: an internal vocabulary a
    # deliverable must not print verbatim.
    #
    #   ``status``        the raw ``FindingStatus`` value -- internal, what the operator set;
    #   ``disposition``   what it means for the report (``scribble.enums.report_disposition``);
    #   ``status_label``  the client-facing string, EMPTY when nothing should render.
    #
    # Defaults describe a plain untriaged finding, so a ``FindingCtx`` built by an older caller (or a
    # test constructing one directly) behaves exactly as it did before these fields existed.
    status: str = ""
    disposition: str = DISPOSITION_LIVE
    status_label: str = ""
    # Structured references (#624): the NON-suppressed ``{label, url, source}`` value objects, in stored
    # order — what the renderers show as an omit-when-empty labeled-link block. Empty => the block is
    # omitted (a finding with no non-suppressed refs renders exactly as before this field existed).
    references: list = field(default_factory=list)
    # Structured metadata (#625): id lists for the finding-header chips + the CWE/CVE index columns.
    # Empty => no chip, no index cell content — an unenriched finding is byte-identical to today.
    cve_ids: list = field(default_factory=list)
    cwe_ids: list = field(default_factory=list)
    owasp_categories: list = field(default_factory=list)
    # Threat-intel display (#625): ``{kev, epss, as_of, source}`` reduced from the dated ``threat_intel``
    # snapshot (KEV if ANY CVE is listed; EPSS = the max across the finding's CVEs), or ``None`` when there
    # is nothing to show — the KEV/EPSS chips carry ``as_of`` so they never assert a stale fact as current.
    threat_intel: dict | None = None
    # Report composition (per-section suppression): the SECTION KEYS the operator omitted for this
    # finding (``BoardFinding.suppressed_sections``). ``build_report_context`` already makes a suppressed
    # section's DATA absent — dropped content blocks, empty ``artifacts``/``references`` — so most sections
    # need nothing here; this set is what the two renderers consult for the DERIVED sections they compute
    # themselves (``affected_assets`` from children, the ``reproduction`` request list), so those skip too.
    suppressed: frozenset = frozenset()
    # ADDITIVE (LOT-48/4): the deterministic, templated one-sentence summary of this finding
    # (``narrative.render_finding_one_liner``) -- severity, location, CVE, KEV, in one voice, no model.
    # Defaults "" so a ``FindingCtx`` built by an older caller (or a test constructing one
    # directly) is byte-identical to before; ``build_report_context`` fills it. Advisory prose only: it
    # summarizes fields already present, it never adds or reclassifies a fact.
    one_liner: str = ""


@dataclass
class DiagramCtx:
    """A linked vector attack-path diagram, ready to embed (ext#48). ``embed_html`` is a self-contained
    HTML snapshot (vector's ``export.html``) — the renderer puts it straight into a sandboxed iframe,
    never parses or re-fetches it. See ``scribble.models.EngagementDiagram`` for why this is a stored
    snapshot rather than a live cross-extension fetch."""

    id: int
    diagram_ref: str
    caption: str
    embed_html: str
    # ADDITIVE (ext#117): see ``ArtifactCtx.figure_number``. A diagram is a figure like any other — it
    # is numbered in the same continuous sequence so "Figure 4" means one thing across the report.
    figure_number: int | None = None


@dataclass
class ChainStepCtx:
    """One ordered stage of an attack-chain narrative (#628). ``number`` is the 1-based position assigned
    in ``_chain_ctxs`` (document order), so a renderer prints "1. …/2. …" without keeping its own counter."""

    number: int
    title: str
    description: str
    # PROVENANCE (LOT-48/7): the per-step citation surfaced from ``AttackChainStep.finding_id`` /
    # ``rule_id`` (LOT-69). Soft refs, stringified for display — a step cites the one finding + rule it is
    # evidenced by, or "" when the authoring route (``scribble_link_attack_chain``) left it unpopulated.
    finding_id: str = ""
    rule_id: str = ""


@dataclass
class ChainCtx:
    """A report-included attack-chain narrative (#628): the authored walk-through of how findings chain
    into a broader compromise. ``embed_html`` is an OPTIONAL self-contained snapshot (same shape as
    ``DiagramCtx.embed_html``) so the HTML renderer can reuse ``render_html._render_diagram_item`` to draw
    the chain's visual beside its prose; empty for a pure-narrative chain."""

    id: int
    title: str
    summary: str
    steps: list[ChainStepCtx]
    diagram_ref: str = ""
    embed_html: str = ""
    # CHAIN QUALITY FOR THIS INSTANCE (ext#248), surfaced from ``AttackChain.status``: untested / valid /
    # worked / partially_worked / failed. A legacy chain (NULL status) reads as ``untested``, so the badge
    # is always a known value and a renderer never special-cases absence.
    status: str = "untested"
    # COPY-PASTEABLE COMMAND APPENDIX (ext#248), from ``AttackChain.commands``: exploiteer's numbered
    # reproduction block, stored verbatim. Empty for a prose-only / legacy chain, so no appendix renders.
    commands: str = ""
    # PROVENANCE (LOT-48/7): chain-level citations surfaced from ``AttackChain.source_finding_ids`` /
    # ``rule_ids`` (LOT-69) — the deterministic sources the chain was minted from, stringified. Empty
    # lists for a legacy / hand-authored chain that carries no provenance, so it renders exactly as before.
    source_finding_ids: list[str] = field(default_factory=list)
    rule_ids: list[str] = field(default_factory=list)


@dataclass
class RetestCloseoutRow:
    """One row of the Retest Closeout table (#622): a report-visible finding and its MOST-RECENT retest
    outcome. Built only for findings that have a recorded retest, so a report with none carries an empty
    list and renders identically to before this view existed. ``finding_id`` is the same id the findings
    block anchors on (``id="finding-<id>"``), so the closeout links back to the finding without a second
    id scheme; the builder only emits rows for findings that actually render at top level, so the link
    never dangles."""

    finding_id: int
    finding_title: str
    severity: str        # Severity value string, e.g. "high"
    outcome: str         # RetestOutcome value of the latest round, e.g. "partially_remediated"
    outcome_label: str   # client-facing label for ``outcome``
    tested_on: str       # ISO date the round was performed, or "" when the author left it blank
    rounds: int          # how many retest rounds are recorded against the finding


@dataclass
class StrategicRecCtx:
    """One authored Strategic Recommendation (#623): a longer-horizon, engagement-level item. ``number``
    is precomputed once in the builder (1..N in authored order) so both renderers print the same sequence
    off one context, exactly as ``ChainStepCtx`` does."""

    number: int
    text: str


@dataclass
class GroupCtx:
    id: int | None
    name: str
    type_slug: str | None
    color: str | None
    findings: list[FindingCtx]
    # #470: the section's authored no-findings statement; rendered only while ``findings`` is empty.
    no_findings_text: str = ""


@dataclass
class SeverityRollup:
    counts: dict[str, int]
    total: int
    overall: str
    # ADDITIVE (lotek#618): how many findings sit in each report disposition -- live / remediated /
    # accepted / excluded. ``counts``/``total``/``overall`` describe the LIVE set only (a remediated
    # or false-positive finding must not drive the client's headline risk), so without this a reader
    # could not tell "we found one issue" from "we found four and three are closed out". Defaults
    # empty: a caller that builds a rollup directly is unaffected.
    disposition_counts: dict[str, int] = field(default_factory=dict)


@dataclass
class ChecklistItemCtx:
    section: str | None
    text: str
    guidance: str | None
    framework: str | None
    control_ref: str | None
    status: str
    bucket: str  # satisfied | deficient | not_applicable | open
    bucket_label: str
    note: str | None
    finding_id: int | None
    finding_title: str | None  # resolved from the engagement's findings for a coverage cross-link


@dataclass
class ChecklistCtx:
    id: int
    name: str
    kind: str  # coverage | reminder | compliance
    rollup: dict[str, int]  # bucket -> count
    total: int
    items: list[ChecklistItemCtx]


@dataclass
class ActivityEntry:
    """One row of the engagement activity trail (lotek#442) — a timestamped, report-relevant action
    (finding added, evidence uploaded, diagram created), assembled from scribble's own TimestampMixin
    ``created_at`` columns. No cross-seam sourcing; this is scribble's view of its own engagement."""
    timestamp: str  # display string, UTC (empty if the row has no created_at)
    kind: str        # "engagement" | "finding" | "evidence" | "diagram"
    summary: str     # human-readable, e.g. "Finding added: SMB signing not required"


@dataclass
class ReportContext:
    engagement_id: int
    engagement_name: str
    company_name: str
    client_name: str | None
    scope_type: str | None
    assessor: str | None
    start_date: str | None
    end_date: str | None
    groups: list[GroupCtx] = field(default_factory=list)
    rollup: SeverityRollup | None = None
    checklists: list[ChecklistCtx] = field(default_factory=list)
    variables: dict[str, str] = field(default_factory=dict)
    # ADDITIVE extension to this frozen contract (2026-08-17, ext#40): engagement-level evidence —
    # artifacts attached to the ENGAGEMENT with no ``finding_id``. Until this field existed the renderers
    # could only reach ``finding.artifacts``, so an upload with no ``finding_id`` was stored, answered
    # 201 with a URL, and then could never appear in any deliverable — a silent, invisible loss of client
    # evidence. Existing consumers are unaffected: new field, defaults empty, nothing reordered or
    # renamed. Rendered by ``render_html``'s Evidence appendix block.
    artifacts: list[ArtifactCtx] = field(default_factory=list)
    # ADDITIVE (2026-08-19, ext#48): linked vector attack-path diagrams. Defaults empty — an engagement
    # with none renders BYTE-IDENTICALLY to before this field existed (see
    # ``render_html._render_diagrams``/``_render_document``'s empty-block filter, and
    # ``tests/test_report_attack_path.py`` which pins that guarantee).
    diagrams: list[DiagramCtx] = field(default_factory=list)
    # ADDITIVE (#628): authored attack-chain narratives. Defaults empty — an engagement with none renders
    # identically to before this field existed (see ``render_html._render_chains``'s empty short-circuit,
    # pinned by ``tests/test_report_attack_path.py``).
    chains: list[ChainCtx] = field(default_factory=list)
    # ADDITIVE (#622): the retest closeout — report-visible findings that carry a recorded retest, each
    # with its most-recent outcome. Defaults empty, so an engagement with no retest renders identically to
    # before this field existed (see ``render_html._render_retest_closeout``'s empty short-circuit, pinned
    # by ``tests/test_report_print_media.py``).
    retest_closeout: list[RetestCloseoutRow] = field(default_factory=list)
    # ADDITIVE (#623): authored strategic (longer-horizon) recommendations. Defaults empty — an engagement
    # with none renders identically to before this field existed (see
    # ``render_html._render_strategic_recommendations``'s empty short-circuit, pinned by
    # ``tests/test_strategic_recommendations.py``).
    strategic_recommendations: list[StrategicRecCtx] = field(default_factory=list)
    # Generated executive-summary narrative paragraph (see ``_build_narrative``) -- synthesized from
    # ``rollup`` + the worst top-level finding titles, not authored by hand.
    narrative: str = ""
    # ADDITIVE (lotek#442): OPT-IN engagement activity trail, rendered as an appendix ONLY when a
    # template includes the ``activity_log`` block (the "checkbox"). Built from the engagement's own
    # created_at timestamps in ``build_report_context``. Defaults empty — an engagement renders
    # identically to before unless a template opts the block in.
    activity_log: list[ActivityEntry] = field(default_factory=list)
    # ADDITIVE (lotek#620): operator override of the COMPUTED overall risk band (``rollup.overall``).
    # ``risk_override`` None = no override → an engagement renders BYTE-IDENTICALLY to before this field
    # existed (the renderers' override branch is dormant). ``rollup.overall`` is left as the honest
    # computed band; when an override is present the renderers show it AS the headline with an
    # "assessor-adjusted" marker, the original computed band, and ``risk_override_rationale`` — an
    # authored judgement, never a silent replacement (see render_html._render_summary / render_docx).
    risk_override: str | None = None
    risk_override_rationale: str | None = None
    # ADDITIVE (finding-grouping Phase 1b): the by-vulnerability / by-host rollups of the
    # REPORT-VISIBLE findings, bucketed through the ONE shared core bucketer via the host seam
    # (`host.group_findings` -> `app.finding_grouping`) — the SAME grouping the board shows, so the
    # deliverable and the board can't drift. Each is a list of core `Bucket` objects. Defaults empty:
    # the seam returns [] off-mount (the ~20 offline render tests), and `render_html`'s rollup block
    # omits-when-empty, so an unmounted render is BYTE-IDENTICAL to before this field existed. Built over
    # the visible/ordered ORM findings (NOT `engagement.findings`) so excluded findings never leak into
    # the client rollup, then `flatten_for_grouping` drops promotion shell-parents.
    findings_by_kind: list = field(default_factory=list)
    findings_by_host: list = field(default_factory=list)
    # ADDITIVE: the resolved report SECTION ORDER — enabled block keys in the operator's per-report order
    # (``ReportBoard.section_order`` via ``layouts.resolve_section_order``; NULL => the default composition).
    # BOTH renderers loop this so the HTML preview and the DOCX/PDF deliverable render the SAME sections in
    # the SAME order. Defaults to the standard enabled order, so an off-mount/legacy build (or a renderer
    # that never sets it) is byte-identical to before this field existed.
    section_order: tuple[str, ...] = field(default_factory=lambda: enabled_section_keys(None))
    # Cover LOGO bytes + content type — the operator's picked library logo (ReportBoard.cover_logo_id) or the
    # stock lotek mark (reporting.logos.resolve_cover_logo), resolved in build_report_context so BOTH
    # renderers embed the SAME image. Empty default: a manually-built ctx (unit tests) simply renders no
    # cover logo; the real report path always sets it (to at least the stock mark).
    cover_logo: bytes = b""
    cover_logo_content_type: str = "image/png"
    # Editable standing-prose overrides (#Q4): the operator's per-report Methodology and Scope/limitations
    # text. "" => use the generated standing text; a value REPLACES it. Both renderers branch on these.
    methodology_text: str = ""
    scope_limitations_text: str = ""
    # #470 no-findings mode prose overrides. ``goals_text`` falls back to the generated standing Goals
    # default at render; ``strengths_text`` empty => the Identified Strengths section omits entirely.
    goals_text: str = ""
    strengths_text: str = ""


def findings_block_omitted(ctx: ReportContext, blocks: tuple[str, ...]) -> bool:
    """True when the ``findings`` block renders nothing: the no-findings mode (#470) with no finding to
    print and no section statement. The one predicate for the HTML block, its contents entries and the
    ``.docx``. Asks for findings that RENDER, not ``rollup.total``: a remediated one still prints."""
    return is_no_findings_mode(blocks) and not any(g.findings or g.no_findings_text for g in ctx.groups)


def _order_findings(group_findings, order_mode: OrderMode):
    included = [f for f in group_findings if report_visible(f)]
    if order_mode == OrderMode.auto_severity:
        return sorted(included, key=lambda f: (severity_rank(f.severity), f.order_index))
    return sorted(included, key=lambda f: f.order_index)


_FACTS_LINE_KEYS = ("DOMAIN", "AFFECTED", "TARGET_URL")


def _facts_line(variables: dict) -> str:
    """A tight, single-line evidence summary for a per-host child row, built from THIS finding's own
    report-variable overlay (``BoardFinding.variables`` — see ``scribble.facts``/``scribble.promote``),
    never from its content blocks: every child promoted under the same vuln-DB template shares the
    template's ``content_json`` verbatim with its parent, so summarizing ``blocks_html`` would repeat the
    parent's write-up for every host instead of showing what's actually different about this one. Reads
    only generic variable KEYS (``DOMAIN``/``AFFECTED``/``TARGET_URL``, the same vocabulary every
    ``{{TOKEN}}`` in a write-up already uses) — no tool/source name is referenced here."""
    if not variables:
        return ""
    domain = str(variables.get("DOMAIN") or "").strip()
    affected = str(variables.get("AFFECTED") or "").strip()
    if domain and affected and affected != domain:
        return f"{domain} — {affected}"
    for key in _FACTS_LINE_KEYS:
        value = str(variables.get(key) or "").strip()
        if value:
            return value
    return ""


def _artifact_ctxs(artifacts, *, engagement_id=None) -> list[ArtifactCtx]:
    """``ArtifactCtx``\\s for an evidence gallery, in board order, honoring ``include_in_report`` and
    skipping ``inline``-placed artifacts (those are already embedded in a content block's HTML).

    ``engagement_id``, when given, is a defence-in-depth cross-check (ext#52): a gallery must never
    render an artifact whose ``engagement_id`` differs from the one it is being built for, even if one
    somehow slipped past the write-time tenancy check. Every legitimate row already carries the right
    ``engagement_id`` (routes set it to the finding's own engagement), so this can never drop a real
    artifact -- it only guards against the write-time check having a gap.
    """
    return [
        ArtifactCtx(
            id=a.id,
            kind=a.kind.value,
            filename=a.filename,
            caption=a.caption or "",
            content_type=a.content_type,
            storage_path=a.storage_path,
            byte_size=a.byte_size,
            sha256=a.sha256,
        )
        for a in sorted(artifacts, key=lambda a: (a.order_index, a.id))
        if a.include_in_report
        and a.placement.value == "attached"
        and (engagement_id is None or a.engagement_id == engagement_id)
    ]


def _diagram_ctxs(diagrams) -> list[DiagramCtx]:
    """``DiagramCtx``\\s for the report's Attack Paths block, in board order, honoring
    ``include_in_report`` and skipping any row whose snapshot never got attached (``embed_html`` empty
    — e.g. a link record created before the snapshot POST completed)."""
    return [
        DiagramCtx(
            id=d.id,
            diagram_ref=d.diagram_ref or "",
            caption=d.caption or "",
            embed_html=d.embed_html,
        )
        for d in sorted(diagrams, key=lambda d: (d.order_index, d.id))
        if d.include_in_report and d.embed_html
    ]


def _chain_ctxs(chains) -> list[ChainCtx]:
    """``ChainCtx``\\s for the report's Attack Chains block (#628), in board order, honoring
    ``include_in_report``. Steps are ordered the same way and numbered 1..N here so both renderers print
    the same sequence off one context. Unlike a diagram, a narrative chain with no ``embed_html`` is still
    shown — its prose IS the content — so this filters only on ``include_in_report``."""
    return [
        ChainCtx(
            id=c.id,
            title=c.title,
            summary=c.summary or "",
            steps=[
                ChainStepCtx(
                    number=i,
                    title=s.title,
                    description=s.description or "",
                    finding_id=str(s.finding_id) if s.finding_id else "",
                    rule_id=s.rule_id or "",
                )
                for i, s in enumerate(
                    sorted(c.steps, key=lambda s: (s.order_index, s.id)), start=1
                )
            ],
            diagram_ref=c.diagram_ref or "",
            embed_html=c.embed_html or "",
            status=c.status or "untested",
            commands=c.commands or "",
            source_finding_ids=[str(x) for x in (c.source_finding_ids or [])],
            rule_ids=[str(x) for x in (c.rule_ids or [])],
        )
        for c in sorted(chains, key=lambda c: (c.order_index, c.id))
        if c.include_in_report
    ]


def _strategic_rec_ctxs(engagement) -> list[StrategicRecCtx]:
    """``StrategicRecCtx``\\s for the report's Strategic Recommendations block (#623), in authored order,
    numbered 1..N. Reads through the shared ``normalize_strategic_recommendations`` so a legacy NULL row,
    a stray blank line, or a non-string entry can never reach the renderers."""
    recs = normalize_strategic_recommendations(engagement.strategic_recommendations)
    return [StrategicRecCtx(number=i, text=text) for i, text in enumerate(recs, start=1)]


# Client-facing label per retest outcome. Deliberately weaker than the enum value — "Remediated", not
# "Fixed (verified)" — for the same reason ``test_report_standing_prose.py`` pins: the deliverable must
# not assert stronger work than was recorded. Single-sourced here, on the contract both renderers consume,
# so the .docx and HTML print the same words for the same outcome.
_RETEST_OUTCOME_LABEL: dict[RetestOutcome, str] = {
    RetestOutcome.remediated: "Remediated",
    RetestOutcome.partially_remediated: "Partially remediated",
    RetestOutcome.not_remediated: "Not remediated",
    RetestOutcome.accepted_risk: "Risk accepted",
    RetestOutcome.not_tested: "Not tested",
}


def _retest_closeout_rows(engagement, rendered_ids: set) -> list[RetestCloseoutRow]:
    """``RetestCloseoutRow``\\s for every report-visible finding that carries a recorded retest (#622),
    worst-severity-first then by title.

    ``rendered_ids`` is the set of finding ids that actually render at TOP LEVEL in this report (the
    ``FindingCtx.id``\\s in ``groups_out``). Restricting to it does two things at once: it keeps the
    closeout in step with what the report shows (a finding in an excluded group, or a per-host child folded
    into its parent, is not a separate closeout line), and it guarantees every row's ``finding_id`` has a
    matching ``id="finding-<id>"`` anchor to link to. Inclusion beyond that is ``enums.report_visible``
    — the SAME predicate that built ``rendered_ids``, not a second one. #622 landed a private
    ``_closeout_disposition_included`` here because ext#166's ``report_disposition`` was unmerged and left
    a TODO to collapse it on merge; this is that collapse. Re-stating half the rule in a section-local
    helper is the exact fork ``tests/test_report_disposition_single_source.py`` sweeps for, so the call is
    redundant-by-construction on purpose rather than a cheaper local check."""
    by_id = {f.id: f for f in engagement.findings}
    included = [
        by_id[fid]
        for fid in rendered_ids
        if by_id.get(fid) is not None
        and by_id[fid].retests
        and report_visible(by_id[fid])
    ]
    included.sort(key=lambda f: (severity_rank(f.severity), f.title))
    rows: list[RetestCloseoutRow] = []
    for f in included:
        latest = f.retests[-1]  # relationship is order_by=Retest.created_at, so [-1] is the most recent
        rows.append(
            RetestCloseoutRow(
                finding_id=f.id,
                finding_title=f.title,
                severity=f.severity.value,
                outcome=latest.outcome.value,
                outcome_label=_RETEST_OUTCOME_LABEL.get(
                    latest.outcome, latest.outcome.value.replace("_", " ").capitalize()
                ),
                tested_on=latest.tested_on.isoformat() if latest.tested_on else "",
                rounds=len(f.retests),
            )
        )
    return rows


FIGURE_SEPARATOR = " — "  # "Figure 3 — Payload firing in the browser"

# What an UNCAPTIONED attack-path diagram's figure caption says. Lives here, on the contract both
# renderers consume, because the two deliverables must print one figure number under ONE caption --
# the .docx used to fall back to the model's own ``meta.title`` while the HTML said "Attack path",
# giving the same figure two names.
DIAGRAM_CAPTION_FALLBACK = "Attack path"


def figure_label(number: int | None) -> str:
    """``"Figure 3"`` for a numbered figure, ``""`` for an un-numbered one.

    Single-sourced here rather than formatted in each renderer, because ext#117's requirement is that
    the two deliverables agree — a figure that is "Figure 3" on screen and unnumbered in Word is worse
    than neither. Same reason :func:`number_figures` assigns the numbers here and not in a renderer."""
    return "" if number is None else f"Figure {number}"


def figure_caption(number: int | None, caption: str) -> str:
    """``"Figure 3 — <caption>"``; degrades to just the number, or just the caption, or ``""``."""
    label = figure_label(number)
    text = (caption or "").strip()
    if label and text:
        return label + FIGURE_SEPARATOR + text
    return label or text


def figure_anchor(number: int | None) -> str:
    """The stable in-document id a cross-reference targets (``fig-3``); ``""`` when un-numbered."""
    return "" if number is None else f"fig-{number}"


def number_figures(
    groups: list[GroupCtx], diagrams: list[DiagramCtx], artifacts: list[ArtifactCtx]
) -> int:
    """Stamp a continuous, report-wide ``figure_number`` (1-based) on every figure, in DOCUMENT order.
    Returns the count assigned.

    Document order is: each finding's evidence in board order (each nested child's artifacts, then the
    parent's own gallery -- see the comment in the loop for why that way round) -> attack-path diagrams
    -> the engagement-level evidence appendix. That is the order the ``default`` AND ``compliance`` HTML
    templates render (``reporting/layouts.py``: ``findings`` -> ``diagrams`` -> ``evidence``) and the
    order ``render_docx.render_report_docx`` appends its post-render sections in, so the two
    deliverables number the same figure the same way *structurally* — not by two renderers separately
    remembering to.

    That is structural for the Layouts that exist, not for every Layout that could. ``layouts.py``
    advertises that a Layout may reorder or DROP whole blocks, and the ``.docx`` has no Layout concept
    at all — so a Layout that dropped ``diagrams`` would leave a gap in the HTML sequence that the
    ``.docx`` does not have. Every registered Layout (``default``, ``compliance``, ``no-findings``) keeps
    ``findings`` -> ``diagrams`` -> ``evidence`` in relative order, so the two agree TODAY. Anyone
    adding another should either keep that relative order or make this function Layout-aware.

    EVERY gallery artifact is numbered, embeddable or not. Whether an artifact's bytes actually make it
    into a given deliverable depends on that renderer's inlining budget and on whether the caller
    supplied an artifact reader at all, so numbering off embed success would hand the same report
    different figure numbers in HTML and DOCX — precisely the defect ext#117 is about."""
    n = 0

    def _stamp(items: list[ArtifactCtx] | list[DiagramCtx]) -> None:
        nonlocal n
        for item in items:
            n += 1
            item.figure_number = n

    for group in groups:
        for finding in group.findings:
            # CHILDREN FIRST, deliberately. The .docx template emits ``{{r f.body }}`` -- which carries
            # the "Affected Hosts" list and the children's evidence -- BEFORE the parent's own evidence
            # loop (``report_templates/build_default_docx.py``), and that order is baked into a binary
            # template. Numbering the parent first made Word print "Figure 3" above "Figure 1".
            # ``render_html._render_finding`` renders children before the gallery to match, so both
            # documents count upward as the reader scrolls.
            #
            # Skip a finding whose ``evidence`` section is suppressed: BOTH renderers then drop its
            # children block AND its own gallery (context empties ``finding.artifacts`` for it, and each
            # renderer omits ``_render_children``/the body children list), so numbering them would burn
            # figure numbers nothing renders — a visible gap in the sequence. The parent's OWN artifacts
            # are already empty here in that case; the children's are not, so they must be skipped
            # explicitly. Parity is unaffected either way (both deliverables skip the same numbers).
            if "evidence" not in finding.suppressed:
                for child in finding.children:
                    _stamp(child.artifacts)
            _stamp(finding.artifacts)
    _stamp(diagrams)
    _stamp(artifacts)
    return n


def _finding_ctx(finding, *, artifact_url) -> FindingCtx:
    engagement = finding.engagement
    # Report composition: sections the operator chose to omit for this finding. A suppressed CONTENT block
    # is dropped from ``blocks_html``; suppressed ``evidence``/``references`` are made empty below; the
    # DERIVED sections (affected_assets, reproduction) carry ``suppressed`` to the renderer.
    suppressed = frozenset(finding.suppressed_sections or ())
    session = object_session(finding)
    # ONE home for the per-finding overlay + block render (scribble.templating.lint) — the SAME path the
    # live preview (templating_api) uses, so a preview resolves {{AFFECTED}}/{{TARGET_URL}}/{{DOMAIN}}/
    # custom vars AND renders the verbatim reproduction block identically to the deliverable (no drift).
    from scribble.templating.lint import finding_overlay_variables, resolve_finding
    variables = finding_overlay_variables(session, finding)
    blocks_html = resolve_finding(session, finding, artifact_url=artifact_url, suppressed=suppressed)
    artifacts = [] if "evidence" in suppressed else _artifact_ctxs(
        finding.artifacts, engagement_id=engagement.id
    )
    fctx = FindingCtx(
        id=finding.id,
        title=finding.title,
        severity=finding.severity.value,
        cvss_score=finding.cvss_score,
        cvss_vector=finding.cvss_vector,
        target_host=finding.target_host,
        target_port=finding.target_port,
        target_url=finding.target_url,
        blocks_html=blocks_html,
        artifacts=artifacts,
        variables=variables,
        facts_line=_facts_line(variables),
        status=finding.status.value if hasattr(finding.status, "value") else str(finding.status or ""),
        disposition=report_disposition(finding.status),
        status_label=finding_status_label(finding.status),
        # #624/#625: structured references (non-suppressed only) + metadata for the renderers. All read
        # through ``scribble.metadata`` so "which refs are visible" / "what the threat-intel chips show"
        # is computed in ONE place both renderers consume (one-predicate-one-home).
        references=[] if "references" in suppressed else metadata.visible_references(finding.references),
        suppressed=suppressed,
        cve_ids=list(finding.cve_ids or []),
        cwe_ids=list(finding.cwe_ids or []),
        owasp_categories=list(finding.owasp_categories or []),
        threat_intel=metadata.threat_intel_display(finding.threat_intel),
    )
    # LOT-48/4: the deterministic one-liner, built from the fields just assembled above (no model).
    fctx.one_liner = _narrative.render_finding_one_liner(fctx)
    return fctx


def _nest_findings(ordered_findings, *, artifact_url) -> list[FindingCtx]:
    """Build ``FindingCtx``\\s for one already-ordered/filtered finding list, nesting children
    (``parent_id`` set) under their parent's ``.children`` instead of leaving them top-level.

    A finding is treated as a child only when its ``parent_id`` resolves to *another* finding in this
    same list that is itself a true parent (``parent_id is None``) -- one level of nesting, matching
    the model (no ORM relationship, no extra query: this is a single pass over ``ordered_findings``).
    A finding whose ``parent_id`` doesn't resolve within this list (missing / excluded / cross-group
    parent) falls back to rendering top-level, exactly as it would have before nesting existed.

    That rule lives in ``findings_service.nested_child_ids`` rather than here, because the machine API's
    board listing has to answer "how many findings does the report actually show?" with the SAME rule --
    it counted a promoted parent's children as three top-level findings when the report renders one.
    """
    nested = findings_service.nested_child_ids(ordered_findings)
    children_by_parent: dict[int, list] = {}
    top_level: list = []
    for f in ordered_findings:
        if f.id in nested:
            children_by_parent.setdefault(f.parent_id, []).append(f)
        else:
            top_level.append(f)

    result: list[FindingCtx] = []
    for f in top_level:
        ctx = _finding_ctx(f, artifact_url=artifact_url)
        kids = children_by_parent.get(f.id, [])
        if kids:
            ctx.children = [_finding_ctx(c, artifact_url=artifact_url) for c in kids]
        result.append(ctx)
    return result


def _kind_key(fc: FindingCtx) -> str:
    """Host-independent identity of a vulnerability KIND — the SAME rule the board and the by-vuln
    rollup use (core ``app.finding_grouping.kind_group_key``): the CVE set if present, else the
    normalized title. Deliberately NOT ``target_host`` / the finding's dedup signature, which are
    per-instance — keying on those is what rendered one card per host."""
    cves = tuple(sorted({c.upper() for c in (fc.cve_ids or []) if c}))
    if cves:
        return "cve:" + "+".join(cves)
    return "title:" + " ".join((fc.title or "").split()).lower()


def _collapse_by_kind(top_level: list[FindingCtx]) -> list[FindingCtx]:
    """Collapse the detailed findings section to ONE card per vulnerability KIND.

    Same-kind per-host findings fold into the FIRST occurrence (which is the worst-severity instance,
    because ``_order_findings`` already severity-ordered the list) as extra ``children`` — so the card
    renders the write-up once and lists every affected host inside it (``render_html._affected_assets``
    already aggregates hosts from ``children``, and ``_render_children`` prints the "Affected hosts (N)"
    table). A report whose findings are all distinct vulns is unchanged: every kind has one finding, so
    nothing folds. This is what stops a 134-instance / 17-vuln engagement rendering 134 repeated cards
    and a 134-row table of contents — the 73-page deliverable Eli hit.

    One level only, matching ``_render_children``: a folded finding that was itself a promoted parent
    contributes its own children as siblings under the representative, never a second nesting level."""
    reps: dict[str, FindingCtx] = {}
    order: list[str] = []
    for fc in top_level:
        key = _kind_key(fc)
        rep = reps.get(key)
        if rep is None:
            reps[key] = fc
            order.append(key)
            continue
        folded_kids = fc.children
        fc.children = []
        rep.children.append(fc)          # the folded finding becomes a host instance …
        rep.children.extend(folded_kids)  # … and any children it already had stay one level deep
    return [reps[key] for key in order]


def _top_finding_titles(groups: list[GroupCtx]) -> list[str]:
    """The worst LIVE finding titles (critical/high), in group/finding order, deduped, capped at 3.

    LIVE only (lotek#618): a remediated or risk-accepted finding still renders its card, but naming it
    as a "most significant exposure" would present a closed-out issue -- or a false positive, before it
    was excluded outright -- as present risk."""
    top_titles: list[str] = []
    seen: set[str] = set()
    for group in groups:
        for finding in group.findings:
            if finding.disposition != DISPOSITION_LIVE:
                continue
            if finding.severity in ("critical", "high") and finding.title not in seen:
                seen.add(finding.title)
                top_titles.append(finding.title)
    return top_titles[:3]


def _build_narrative(
    company_name: str,
    rollup: SeverityRollup,
    groups: list[GroupCtx],
    *,
    path_count: int = 0,
    coverage_limited_jobs: int = 0,
) -> str:
    """The executive-summary paragraph -- a deterministic, templated (Jinja, no model) synthesis of
    ``rollup`` (severity counts), the worst finding titles, the discovered cradle-to-DA attack-path
    count, and the could-not-run coverage posture. ADDS to (never replaces) the risk banner / KPI tiles
    ``_render_summary``/``_build_context`` already render. See ``scribble.reporting.narrative`` (LOT-48/4):
    it states tested / found / could-not-run in that order and never reads "no issues" for a job that
    did not run (plan §5, INV-DATA-08)."""
    return _narrative.render_executive_summary(
        company_name=company_name,
        rollup=rollup,
        top_titles=_top_finding_titles(groups),
        path_count=path_count,
        coverage_limited_jobs=coverage_limited_jobs,
    )


def _build_checklists(engagement) -> list[ChecklistCtx]:
    """Build report contexts for the engagement's assigned checklists that opt into the report
    (``include_in_report``). Non-blocking reminders that stay internal are simply absent here."""
    from scribble import checklists as _cl

    finding_titles = {f.id: f.title for f in engagement.findings}
    out: list[ChecklistCtx] = []
    for ec in sorted(engagement.checklists, key=lambda c: c.order_index):
        if not ec.include_in_report:
            continue
        items: list[ChecklistItemCtx] = []
        for it in sorted(ec.items, key=lambda i: i.order_index):
            bucket = _cl.status_bucket(it.status)
            items.append(
                ChecklistItemCtx(
                    section=it.section,
                    text=it.text,
                    guidance=it.guidance,
                    framework=it.framework,
                    control_ref=it.control_ref,
                    status=it.status,
                    bucket=bucket,
                    bucket_label=_cl.BUCKET_LABEL.get(bucket, bucket),
                    note=it.note,
                    finding_id=it.finding_id,
                    finding_title=finding_titles.get(it.finding_id),
                )
            )
        out.append(
            ChecklistCtx(
                id=ec.id,
                name=ec.name,
                kind=ec.kind.value if hasattr(ec.kind, "value") else str(ec.kind),
                rollup=_cl.rollup(ec.items),
                total=len(ec.items),
                items=items,
            )
        )
    return out


def _build_activity_log(engagement) -> list[ActivityEntry]:
    """Chronological engagement activity trail from scribble's OWN timestamps (TimestampMixin) — no
    cross-seam sourcing. Rows: engagement creation, each report-included finding added, each evidence
    upload, each attack-path diagram. Oldest-first; a row with no ``created_at`` sorts last. Filtered by
    ``report_visible`` so the appendix never leaks an excluded draft -- or a false positive -- into the
    deliverable. (Artifacts and diagrams have no disposition, so they stay on plain ``include_in_report``.)"""
    def _fmt(dt) -> str:
        return dt.strftime("%Y-%m-%d %H:%M UTC") if dt is not None else ""

    events: list[tuple[object, ActivityEntry]] = []
    created = getattr(engagement, "created_at", None)
    if created is not None:
        events.append((created, ActivityEntry(_fmt(created), "engagement",
                                               f"ReportBoard created: {engagement.name}")))
    for f in engagement.findings:
        if not report_visible(f):
            continue
        events.append((f.created_at, ActivityEntry(_fmt(f.created_at), "finding",
                                                    f"Finding added: {f.title}")))
    for a in engagement.artifacts:
        if not getattr(a, "include_in_report", True):
            continue
        events.append((a.created_at, ActivityEntry(_fmt(a.created_at), "evidence",
                                                    f"Evidence uploaded: {a.filename}")))
    for d in engagement.diagrams:
        if not getattr(d, "include_in_report", True):
            continue
        label = d.caption or "attack path"
        events.append((d.created_at, ActivityEntry(_fmt(d.created_at), "diagram",
                                                    f"Diagram added: {label}")))
    # Oldest-first; None created_at sorts last. The leading bool keeps None out of a datetime comparison
    # (tuples stop at the first differing element, so a present vs None row never compares the datetimes).
    events.sort(key=lambda e: (e[0] is None, e[0]))
    return [entry for _, entry in events]


def _derive_assessor(engagement) -> str | None:
    """Assessor(s) = the display name(s) of whoever OWNS the source scan jobs -- not who typed the
    engagement (``created_by``). A report aggregating jobs run by several operators (one runs internal,
    another external) resolves to "Assessment Team"; one owner -> that person's name; none -> None (the
    row is then omitted). Owner is resolved through the host's cosmetic ``job_owners`` + ``display_identity``
    seams (owner_id is attribution-only, never an authz key), so no per-viewer actor is needed."""
    job_ids = {
        str(sf.get("job_id"))
        for f in engagement.findings
        if (sf := (f.source_facts or {})).get("job_id")
    }
    if not job_ids:
        return None
    owners = host.job_owners(job_ids) or {}
    names = set()
    for owner_id in set(owners.values()):
        if not owner_id:
            continue
        ident = host.display_identity(owner_id)
        name = getattr(ident, "name", None) if ident is not None else None
        if name:
            names.add(name)
    if not names:
        return None
    return next(iter(names)) if len(names) == 1 else "Assessment Team"


def build_report_context(engagement, *, artifact_url=None) -> ReportContext:
    """Assemble a ``ReportContext`` from a loaded ``ReportBoard`` (with relationships available).

    ``artifact_url(artifact_id) -> str`` supplies inline-image src; None yields empty srcs (fine for
    tests / structure checks).
    """
    artifact_url = artifact_url or (lambda _id: "")

    groups_out: list[GroupCtx] = []
    counts: dict[Severity, int] = {}
    # The report-visible ORM findings, accumulated as they are ordered per group (and ungrouped), to
    # feed the by-vulnerability / by-host rollups below. Report-visible ONLY (excluded groups/findings
    # never enter here), unlike the board which groups ALL of engagement.findings.
    visible_findings: list = []

    disposition_counts: dict[str, int] = {d: 0 for d in DISPOSITIONS}

    def _tally(findings):
        # Only a LIVE finding drives the severity ladder (lotek#618). A remediated or risk-accepted
        # finding still renders -- the client should see it -- but counting it here is what made the
        # risk banner and the generated narrative overstate present risk.
        for f in findings:
            if counts_toward_risk(f.status):
                counts[f.severity] = counts.get(f.severity, 0) + 1

    def _tally_dispositions(group_findings):
        # Counted over the findings that pass the operator's veto, INCLUDING the excluded ones --
        # they are gone from the deliverable, but "3 excluded" is exactly what an operator needs to
        # see to know the report's shape (and it is the number lotek#633 surfaces on the board).
        for f in group_findings:
            if f.include_in_report:
                disposition_counts[report_disposition(f.status)] += 1

    for group in sorted(engagement.groups, key=lambda g: g.order_index):
        if not group.include_in_report:
            continue
        ordered = _order_findings(group.findings, group.order_mode)
        visible_findings.extend(ordered)
        _tally(ordered)
        _tally_dispositions(group.findings)
        at = group.assessment_type
        groups_out.append(
            GroupCtx(
                id=group.id,
                name=group.name,
                type_slug=at.slug if at else None,
                color=at.color if at else None,
                findings=_collapse_by_kind(_nest_findings(ordered, artifact_url=artifact_url)),
                no_findings_text=group.no_findings_text or "",
            )
        )

    # No ``include_in_report`` filter here: ``_tally_dispositions`` applies the operator's veto itself
    # and ``_order_findings`` applies the full ``report_visible`` predicate, so filtering here would be
    # a third statement of a rule that already has exactly one home.
    ungrouped = [f for f in engagement.findings if f.group_id is None]
    if ungrouped:
        _tally_dispositions(ungrouped)
        ordered = _order_findings(ungrouped, OrderMode.auto_severity)
        # The synthetic bucket appears only when it has something VISIBLE in it. Before dispositions
        # existed, ``ungrouped`` being non-empty implied that; now a bucket holding nothing but
        # false positives would render an empty "Ungrouped" heading in a client deliverable.
        if ordered:
            visible_findings.extend(ordered)
            _tally(ordered)
            groups_out.append(
                GroupCtx(
                    id=None,
                    name="Ungrouped",
                    type_slug=None,
                    color=None,
                    findings=_collapse_by_kind(_nest_findings(ordered, artifact_url=artifact_url)),
                )
            )

    rollup = SeverityRollup(
        counts={s.value: counts.get(s, 0) for s in Severity},
        total=sum(counts.values()),
        overall=risk_rating(counts).value,
        disposition_counts=disposition_counts,
    )
    # ``ReportBoard.client`` no longer exists (soft reference, no static relationship -- see
    # docs/LOTEK_ADOPTION.md §3.1 / scribble.models.ReportBoard.resolve_client). Resolve through the
    # SAME session the engagement is already attached to (every caller builds/loads it inside an open
    # ``with open_session() as db`` block) rather than widening this frozen-contract function's
    # signature to take a session explicitly.
    session = object_session(engagement)
    client = engagement.resolve_client(session) if session is not None else None
    company_name = engagement.company_name or client_display_name(client)
    # Assessor: the operator override wins; otherwise the derived display name(s) of the source-job owners
    # (not created_by). Overlaid onto the variable context below so {{ASSESSOR}}, the HTML masthead, and
    # the DOCX cover all read the ONE value.
    assessor = (getattr(engagement, "assessor", None) or "").strip() or _derive_assessor(engagement)
    variables = build_context(engagement)
    if assessor:
        variables["ASSESSOR"] = assessor
    if company_name:  # the host client's name counts too, as on the cover
        variables["COMPANY_NAME"] = company_name

    def _prose(text: str | None) -> str:
        # Every authored prose field resolves ``{{VARIABLE}}`` HERE, once, so both renderers read (and then
        # escape) the same text (#470). Keys only, never Jinja: this prose names the payloads that were sent.
        # A browser posts CRLF line ends, and the renderers split paragraphs on "\n\n".
        return substitute_keys(text or "", variables).replace("\r\n", "\n")

    for g in groups_out:
        g.no_findings_text = _prose(g.no_findings_text)
    # Cover logo: the report's picked library logo, or the stock lotek mark — one resolver for both renderers.
    from scribble.reporting.logos import resolve_cover_logo
    _cover_logo = resolve_cover_logo(engagement, session)
    # ReportBoard-level evidence: attached to the engagement, NOT to any finding (``finding_id`` null).
    # These have no finding gallery to appear in, so without this list they reached no deliverable at
    # all (ext#40). A finding's own artifacts stay where they were — in that finding's gallery.
    engagement_artifacts = _artifact_ctxs(
        [a for a in engagement.artifacts if a.finding_id is None], engagement_id=engagement.id
    )
    diagrams = _diagram_ctxs(engagement.diagrams)
    # ext#117: assigned HERE, once, so both renderers read the same numbers off the same context.
    number_figures(groups_out, diagrams, engagement_artifacts)
    # #622: the retest closeout is keyed to the findings that actually render at top level (so its
    # links never dangle and a per-host child is not a separate line) — collect those ids from the
    # assembled groups rather than re-deriving the nesting rule.
    rendered_finding_ids = {f.id for g in groups_out for f in g.findings}
    # By-vulnerability / by-host rollups of the REPORT-VISIBLE findings (finding-grouping Phase 1b),
    # through the SAME core bucketer the board uses (host seam -> app.finding_grouping), so the two
    # surfaces group identically. flatten_for_grouping drops promotion shell-parents, keeping the
    # per-host children. [] off-mount -> render_html's rollup block omits (byte-identical).
    group_rows = [
        finding_grouping_adapter.board_finding_to_group_row(f)
        for f in findings_service.flatten_for_grouping(visible_findings)
    ]
    findings_by_kind = host.group_findings(group_rows, by="kind")
    findings_by_host = host.group_findings(group_rows, by="host")
    # LOT-48/4 executive-summary facts. Built once, off structured data, no model:
    #  - discovered cradle-to-DA attack paths = the count of report-included attack chains (#628).
    #  - could-not-run posture = the scan-coverage limitation notes ``coverage.write_coverage_note``
    #    writes when an operator promotes an UNASSESSED job on an acknowledged gap (category "Scan
    #    coverage", #656). Their presence is the honest signal that a job did not run, so the summary
    #    must never read "no issues" (plan §5 / INV-DATA-08). Counted only over notes that actually
    #    render (``report_visible``), since the summary points the reader to the limitations "below".
    chain_ctxs = _chain_ctxs(engagement.chains)
    coverage_limited_jobs = sum(
        1 for f in engagement.findings
        if getattr(f, "category", None) == "Scan coverage" and report_visible(f)
    )
    narrative = _build_narrative(
        company_name,
        rollup,
        groups_out,
        path_count=len(chain_ctxs),
        coverage_limited_jobs=coverage_limited_jobs,
    )
    # Optional AI prose-polish seam (LOT-48 vision §2): OFF by default -> identity, so the report is
    # byte-for-byte deterministic. Never in the decision path; the deterministic ``narrative`` above is
    # the source of truth and is what ships unless an operator explicitly opts in AND a provider answers.
    narrative = _narrative.polish(narrative, kind="exec_summary")
    return ReportContext(
        engagement_id=engagement.id,
        engagement_name=engagement.name,
        company_name=company_name,
        client_name=client_display_name(client) or None,
        scope_type=engagement.scope_type,
        assessor=assessor,
        start_date=engagement.start_date.isoformat() if engagement.start_date else None,
        end_date=engagement.end_date.isoformat() if engagement.end_date else None,
        groups=groups_out,
        rollup=rollup,
        artifacts=engagement_artifacts,
        diagrams=diagrams,
        chains=chain_ctxs,
        retest_closeout=_retest_closeout_rows(engagement, rendered_finding_ids),
        strategic_recommendations=_strategic_rec_ctxs(engagement),
        checklists=_build_checklists(engagement),
        variables=variables,
        narrative=narrative,
        activity_log=_build_activity_log(engagement),
        # lotek#620: carry the operator override (Severity enum → its ``.value`` string) + rationale.
        # None when unset; the renderers keep ``rollup.overall`` as the honest computed band.
        risk_override=engagement.risk_override.value if engagement.risk_override else None,
        risk_override_rationale=engagement.risk_override_rationale,
        findings_by_kind=findings_by_kind,
        findings_by_host=findings_by_host,
        section_order=enabled_section_keys(getattr(engagement, "section_order", None)),
        cover_logo=_cover_logo[0],
        cover_logo_content_type=_cover_logo[1],
        methodology_text=_prose(engagement.methodology_text),
        scope_limitations_text=_prose(engagement.scope_limitations_text),
        goals_text=_prose(engagement.goals_text),
        strengths_text=_prose(engagement.strengths_text),
    )
