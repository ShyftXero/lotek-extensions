"""Board mutation algorithms — the ONE copy, shared by the cookie UI and the PAT machine API.

Extracted from ``engagement_ui.py`` when the machine API grew findings CRUD (ext#41). Before that, the
board's ordering/grouping logic existed only inside cookie view functions defined *inside*
``engagement_ui.register()``, so a machine route could not call it and would have had to re-implement it.
Two implementations of "where does this finding land, and what do the neighbours' ``order_index`` values
become" is precisely the drift that makes a report render in an order nobody chose — and the ordering
rules here are subtle enough (see :func:`place_finding`) that a second copy would not stay identical.

What lives here: the state changes. What does NOT: request parsing, error envelopes, authorization. The
two surfaces have genuinely different contracts for those (``jsonify(error=…)`` + the blueprint-wide
``authz`` gate on the cookie side; ``{"error","detail"}`` + a per-route ``can_view_engagement`` on the
machine side), and collapsing them would mean one surface silently inheriting the other's refusal shape.
So every function here assumes its caller has already ANSWERED "may this actor touch this engagement?"
and validated the input — nothing in this module authorizes anything.

Session handling is the caller's too: these functions mutate ORM objects in the caller's open session and
never commit (:func:`detach_children` flushes, which is not a commit — see its docstring for why the order
matters). :func:`delete_finding` hands back the on-disk artifact paths instead of unlinking them, so the
caller deletes files only AFTER its transaction commits (a rolled-back delete must not leave the bytes
gone — the same order ``engagement_ui.delete_finding``/``engagement_delete`` already used).
"""

from __future__ import annotations

import ipaddress
import uuid
from datetime import date
from typing import NamedTuple

from sqlalchemy import delete, func, select, update

from scribble import enrichment
from scribble.artifacts_api import _as_uuid  # noqa: E402 -- one shared body-id parser (lotek#335)
from scribble.enums import (
    FindingStatus,
    OrderMode,
    RetestOutcome,
    report_visible,
    severity_rank,
)
from scribble.models import (
    AssessmentType,
    BoardFinding,
    CollabDoc,
    EngagementChecklistItem,
    FindingGroup,
    ReportBoard,
    ReportRender,
    Retest,
    VariableValue,
    VulnerabilityTemplate,
)

# ── every FK column in the schema that references ``scribble_findings.id`` ───────────────────────────
#
# THE SET, enumerated, because handling one member of it is indistinguishable from handling all of them
# until prod hits the one you missed. ``detach_children`` fixed ``parent_id`` and nothing else, and a
# ``DELETE`` of any finding a human had merely OPENED in the editor still answered 500
# (``sqlite3.IntegrityError``/``ForeignKeyViolation``, whole transaction rolled back, audit row lost) —
# adversarial review round 2 reproduced it for three of the five siblings. None of these columns carries an
# ``ondelete`` and only ``Artifact``/``tags`` have an ORM relationship, so nothing clears them for us.
#
# The classification is the decision, and it is the same one ``delete_group``/``detach_children`` make: a
# row that IS this finding's state dies with it; a row that merely POINTS AT the finding from a structure
# of its own survives with the link cleared. Getting that backwards destroys an author's work either way
# (a deleted checklist, or a leaked CRDT blob that resurrects prose into the next finding to reuse the id).
#
#   scribble_collab_docs.finding_id       -> DELETE. Yjs CRDT state for one of THIS finding's blocks; the
#                                            prose it encodes is going with the finding.
#   scribble_variable_values.finding_id   -> DELETE. A per-finding variable binding (the per-host values
#                                            promotion writes); scoped to the finding, meaningless without.
#   scribble_engagement_checklist_items   -> NULL. The item belongs to a CHECKLIST, and a coverage
#     .finding_id                            checklist must not lose an item because the finding that
#                                            documented it was deleted — it reverts to "no finding linked".
#   scribble_findings.parent_id           -> NULL, by :func:`detach_children` (see it for why children
#                                            survive), or :func:`flatten_nesting` on the engagement path.
#   scribble_artifacts.finding_id         -> DELETE, by :func:`delete_finding` itself, which also hands the
#                                            on-disk paths back to its caller to unlink post-commit.
#   scribble_finding_tags.finding_id      -> DELETE, by the ORM: ``BoardFinding.tags`` is a
#                                            ``secondary`` relationship, and SQLAlchemy removes the
#                                            association rows when the parent goes. VERIFIED, not assumed
#                                            (``test_delete_finding_clears_every_referring_row``); it is the
#                                            one referrer that was already safe.
#
# ``_FINDING_FK_HANDLED_ELSEWHERE`` exists so the guard test can assert the union of these three sets is
# EXACTLY the FK set in ``Base.metadata`` — a SIXTH referrer added later fails that test loudly instead of
# becoming the next prod 500.
_FINDING_OWNED_STATE = (CollabDoc, VariableValue)
_FINDING_CROSSLINKS = (EngagementChecklistItem,)
_FINDING_FK_HANDLED_ELSEWHERE = frozenset({
    ("scribble_findings", "parent_id"),          # detach_children / flatten_nesting
    ("scribble_artifacts", "finding_id"),        # delete_finding, explicitly (rows AND files)
    ("scribble_finding_tags", "finding_id"),     # ORM secondary cascade on BoardFinding.tags
    ("scribble_retests", "finding_id"),          # ORM delete-orphan cascade on BoardFinding.retests
})

# …and the SAME question one table over, asked because asking it about ``scribble_findings`` and stopping
# there would repeat the exact mistake this enumeration exists to fix. Six columns reference
# ``scribble_report_boards.id``; five are covered by an ``ReportBoard`` relationship cascading
# ``delete-orphan`` (groups, findings, artifacts, variable_values, checklists). The sixth,
# ``scribble_report_renders.engagement_id``, has NO relationship and NO cascade, so a single row made
# ``POST /engagements/<id>/delete`` an FK violation — reproduced at 500. It is LATENT today (nothing
# instantiates ``ReportRender``; the table is schema-frozen for a later phase), which is precisely why it
# would have shipped: the first code to write one would have broken engagement delete, far from here.
#
# Obligation for whoever writes the first ``ReportRender``: ``path`` names a file, and this deletes only the
# ROW. Collect the paths before the cascade and unlink after the commit, exactly as ``engagement_delete``
# already does for ``Artifact`` — see :func:`delete_finding`'s contract for why that order matters.
_ENGAGEMENT_UNCASCADED = (ReportRender,)


def _coerce_uuid(value) -> uuid.UUID | None:
    """Tolerant UUID parse for an id inside a client-supplied ORDER LIST. ``None`` for anything
    unparseable, so a stale/garbage entry in a reorder payload is skipped rather than 500ing — the
    defensive posture ``reorder_groups`` documents. Delegates to :func:`artifacts_api._as_uuid`, the
    one shared body-id parser (lotek#335) — Scribble ids are UUIDv7, not ints, since the PK migration."""
    return _as_uuid(value)


def display_order(findings, order_mode: OrderMode) -> list[BoardFinding]:
    """Board display order for one group's findings.

    Mirrors ``reporting/context.py::_order_findings`` (auto_severity = worst-first then order_index;
    manual = order_index only) but WITHOUT the ``include_in_report`` filter — authors need to see (and
    re-include) excluded findings on the board, unlike the rendered report.
    """
    items = list(findings)
    if order_mode == OrderMode.manual:
        return sorted(items, key=lambda f: f.order_index)
    return sorted(items, key=lambda f: (severity_rank(f.severity), f.order_index))


def ungrouped_display_order(engagement: ReportBoard, *, exclude_id: uuid.UUID | None = None) -> list:
    """The ungrouped bucket in the order the board shows it: severity-first, then ``order_index``.

    The bucket has no ``order_mode`` of its own (it is not a ``FindingGroup``), which is exactly why this
    is a named function rather than an inline ``sorted`` — an ``auto_severity`` default guessed at a call
    site is how the two surfaces would diverge on the one collection that has no mode to read.
    """
    return sorted(
        (f for f in engagement.findings if f.group_id is None and f.id != exclude_id),
        key=lambda f: (severity_rank(f.severity), f.order_index),
    )


def nested_child_ids(findings) -> set[uuid.UUID]:
    """The ids in ``findings`` that the RENDERER nests under a parent instead of rendering top-level.

    ONE copy of the nesting rule, shared with ``reporting/context.py::_nest_findings`` (which calls this)
    and with :func:`rendered_top_level_count`. A finding counts as nested only when its ``parent_id``
    resolves to another finding IN THIS SAME list that is itself a true parent (``parent_id is None``) —
    one level of nesting, no queries. A child whose parent is missing from the list (excluded from the
    report, or sitting in a different bucket) renders top-level, so it is NOT nested here either.
    """
    by_id = {f.id: f for f in findings}
    nested: set[uuid.UUID] = set()
    for finding in findings:
        if finding.parent_id is None:
            continue
        parent = by_id.get(finding.parent_id)
        if parent is not None and parent.parent_id is None:
            nested.add(finding.id)
    return nested


class ProposalGroup(NamedTuple):
    """Severity proposals that one answer settles (see :func:`proposal_groups`)."""

    card: BoardFinding  # what the board shows for them
    nested: bool  # the rows are hosts under ``card``
    rows: list  # of (EnrichmentProposal, BoardFinding), never empty


def proposal_groups(db, engagement, *, finding=None) -> list[ProposalGroup]:
    """The pending severity proposals of a board, worst first, one group for each thing to decide: the same
    severity for the same reason, on one card or on flat findings of one title. A vulnerability on forty
    hosts is one decision. With ``finding``, only the rows its own page speaks for: itself and its hosts."""
    nested = nested_child_ids(engagement.findings)
    by_id = {f.id: f for f in engagement.findings}
    cards = {by_id[child].parent_id for child in nested}
    groups: dict[tuple, ProposalGroup] = {}
    for proposal, row in enrichment.pending_proposals(db, engagement):
        card = by_id[row.parent_id] if row.id in nested else row
        if finding is not None and finding.id not in (row.id, card.id):
            continue
        same = card.id if card.id in cards else card.title
        key = (same, proposal.suggested_severity, proposal.reason)
        groups.setdefault(key, ProposalGroup(card, card.id in cards, [])).rows.append((proposal, row))
    return list(groups.values())


def flatten_for_grouping(findings) -> list[BoardFinding]:
    """The findings to feed the by-vulnerability / by-host rollups (Phase 1b).

    Promotion aggregation produces a SHELL PARENT per vuln type with the per-host instances as CHILDREN
    (see ``BoardFinding.parent_id``). For a re-pivot by vulnerability/host we want the leaves — the
    children carry ``target_host``, so an N-host vuln reports N hosts, not N+1 with an empty "Unknown
    host" contributed by the aggregation shell. So drop the shell parents (a finding some other finding
    nests under) and keep their children plus every childless finding. Uses the ONE nesting rule
    (:func:`nested_child_ids`) rather than re-deriving parent/child membership.
    """
    items = list(findings)
    nested = nested_child_ids(items)
    by_id = {f.id: f for f in items}
    shell_parent_ids = {by_id[c].parent_id for c in nested}
    return [f for f in items if f.id not in shell_parent_ids]


def rendered_top_level_count(engagement: ReportBoard) -> int:
    """How many findings the REPORT renders at TOP level — the number to quote as "N findings".

    A flat count of ``engagement.findings`` is NOT that number: promotion produces a parent per vuln type
    with the per-host instances as CHILDREN, and the renderer nests those inside their parent's card, so a
    caller counting board rows over-reports (a 1-parent/2-child cluster is one finding in the deliverable,
    three on the board). Excluded groups drop out too, and so does any finding ``enums.report_visible``
    rejects — the operator's ``include_in_report`` veto AND a status whose disposition is ``excluded`` —
    exactly as ``reporting/context.py::build_report_context`` drops them.

    Mirrors that function's bucket walk and CALLS its inclusion predicate rather than re-deriving it.
    Re-deriving is not hypothetical: this function filtered on ``include_in_report`` alone until
    lotek#618's follow-up, so the ``top_level_count`` the machine API publishes as "what the client
    sees" over-reported the deliverable by exactly the number of false positives. The parity test
    ``test_top_level_count_matches_what_the_renderer_produces`` asserts equality against the renderer's
    own output over a board that CARRIES statuses (it did not, which is how the bug stayed green).
    """
    buckets = [
        [f for f in group.findings if report_visible(f)]
        for group in engagement.groups
        if group.include_in_report
    ]
    buckets.append([f for f in engagement.findings if f.group_id is None and report_visible(f)])
    return sum(len(bucket) - len(nested_child_ids(bucket)) for bucket in buckets)


def reindex(items) -> None:
    """Assign sequential order_index (0..n-1) to items in their current list order. The single place
    that decides on-disk order_index values for a reorder/move — no gaps, no duplicates."""
    for index, item in enumerate(items):
        item.order_index = index


def place_finding(
    finding: BoardFinding, target_group: FindingGroup | None, requested_index: int
) -> FindingGroup | None:
    """Move ``finding`` into ``target_group`` (``None`` = the ungrouped bucket) at ``requested_index``.

    Returns the finding's PREVIOUS group when the move changed groups, else ``None`` — the caller needs
    that to report which two groups it touched.

    Caller's obligations, none of which this function re-checks: ``target_group`` belongs to the SAME
    engagement as ``finding`` (a cross-engagement move is a tenancy break, refused by both surfaces
    before they get here), and the actor may write this engagement.

    The ordering rule is the subtle part, and it is the reason this is shared code rather than two
    copies. Both affected lists are computed BEFORE ``finding`` is mutated, so the reads reflect the
    pre-move state unambiguously, independent of session autoflush timing. And the caller's
    ``order_index`` is a slot in the RENDERED order — the browser board reads DOM position, and for an
    ``auto_severity`` group the board renders severity-ranked, NOT order_index-ranked. So the destination
    siblings must be arranged the SAME way the board displayed them before inserting at the requested
    index; otherwise the finding lands among the wrong neighbours and the reindex below freezes an order
    the user never chose (board order != document order).

    Any move into a group flips it to ``OrderMode.manual`` — a drag IS a deliberate manual placement.
    "Re-rank by severity" (setting ``order_mode`` back to ``auto_severity``) is the explicit way back.
    """
    old_group = finding.group
    old_group_id = old_group.id if old_group is not None else None
    new_group_id = target_group.id if target_group is not None else None
    same_group = old_group_id == new_group_id

    if target_group is not None:
        dest_siblings = display_order(
            [f for f in target_group.findings if f.id != finding.id], target_group.order_mode
        )
    else:
        dest_siblings = ungrouped_display_order(finding.engagement, exclude_id=finding.id)

    index = max(0, min(requested_index, len(dest_siblings)))
    dest_siblings.insert(index, finding)

    remaining = None
    if not same_group and old_group is not None:
        remaining = sorted(
            (f for f in old_group.findings if f.id != finding.id), key=lambda f: f.order_index
        )

    reindex(dest_siblings)
    if remaining is not None:
        reindex(remaining)

    # Assign the RELATIONSHIP, not the ``group_id`` column. Setting the FK alone leaves the ORM's
    # in-memory graph stale: ``FindingGroup.findings`` is an already-loaded collection and SQLAlchemy only
    # syncs a backref when the relationship attribute is set, so the destination group would not contain
    # the finding until the session expired it.
    #
    # That is invisible for ONE move per session (which is all the cookie board ever does) and wrong for
    # several: the bulk machine move places findings in a loop, and with the FK assignment every finding
    # after the first computed ``dest_siblings`` from a collection that still looked empty, so they all
    # landed at index 0 and the caller's order was silently discarded. Caught by
    # ``test_bulk_move_preserves_the_listed_order``; recorded here because the FK version looks correct and
    # passes every single-move test.
    finding.group = target_group
    # …and the column too, deliberately. The relationship assignment above only writes ``group_id`` when
    # the session FLUSHES, so a caller that reads ``finding.group_id`` to build its response (both move
    # routes do) would otherwise report the PREVIOUS group. Setting both is redundant at flush time — they
    # agree — and it keeps the object correct to read immediately, without every caller remembering to
    # flush first.
    finding.group_id = new_group_id
    if target_group is not None:
        target_group.order_mode = OrderMode.manual

    return None if same_group else old_group


def reorder_groups(engagement: ReportBoard, requested_order) -> list[uuid.UUID]:
    """Apply a client-supplied group order to ``engagement``; returns the ids in their new order.

    Defensive by design: an id that is unparseable, duplicated, or belongs to another engagement is
    ignored, and anything belonging to this engagement that the client did NOT mention (a stale/partial
    payload — e.g. a group created concurrently in another tab) keeps its relative order and is appended
    after the ones explicitly placed. So no group is ever silently dropped or left with an undefined
    position, and a stale payload is not a 500.
    """
    existing = {g.id: g for g in engagement.groups}
    ordered_ids: list[uuid.UUID] = []
    seen: set[uuid.UUID] = set()
    for raw_id in requested_order:
        gid = _coerce_uuid(raw_id)
        if gid is not None and gid in existing and gid not in seen:
            ordered_ids.append(gid)
            seen.add(gid)

    leftover = sorted(
        (g for g in existing.values() if g.id not in seen), key=lambda g: g.order_index
    )
    ordered_ids.extend(g.id for g in leftover)

    for index, gid in enumerate(ordered_ids):
        existing[gid].order_index = index
    return ordered_ids


def create_group(db, engagement: ReportBoard, *, name: str, assessment_type=None,
                 machine_authored: bool = False) -> FindingGroup:
    """Append a new ``FindingGroup`` to ``engagement`` (last position). Flushed, not committed, so the
    caller can read the assigned PK and still roll the whole request back.

    ``machine_authored=True`` records that the ADOPT path created this section and nobody chose it (see
    ``FindingGroup.machine_authored``); every other caller — the UI's create-group route, the PAT API,
    the demo seed — leaves the default, i.e. "a person authored this". Default-off is the conservative
    answer: an unmarked section is never removed by a destructive un-adopt."""
    group = FindingGroup(
        engagement_id=engagement.id,
        assessment_type=assessment_type,
        name=name,
        order_index=len(engagement.groups),
        machine_authored=machine_authored,
    )
    db.add(group)
    db.flush()
    return group


# Assessment scope -> report-section name. Conservative: only the scopes we can name confidently.
# external/internal are the reliable `Job.scope_type` values; a webapp/AD/cloud SURFACE is NOT carried
# by scope_type (it needs the job's run-type template category, which the current jobs don't set), so
# those are deliberately left for a later signal rather than guessed from a job name. This is the
# per-finding FALLBACK (``section_type_for_finding``) for a finding whose own identifier is a hostname
# and so can't be classified on its own.
_SCOPE_SECTION = {"external": "External", "internal": "Internal"}

# Core finding ``category`` strings the AD rollup (``scripts/lotek_ad_rollup.py``) stamps on findings that
# are inherently internal-network work. ``credential`` is deliberately NOT here: it is shared with non-AD
# credential testing (brutus SSH/RDP/DB), and an AD credential finding targets a DC — an internal IP the
# identifier check below already catches. ponytail: AD detection keys on these strings; a missed AD
# category falls through to the IP/scope check (never wrong-tenant) — widen this set on a confirmed miss.
_AD_CATEGORIES = frozenset({"ad-acl", "adcs", "delegation"})


def section_name_for_scope(scope_type) -> str | None:
    """The report section an adopted job's assessment SCOPE maps to, or None to leave it unsectioned."""
    return _SCOPE_SECTION.get((scope_type or "").strip().lower())


def _ip_internality(identifier) -> bool | None:
    """True = an internal (RFC1918 / non-global) IP literal or CIDR, False = a global IP, None = not an IP
    literal at all (a hostname — undecidable from the string alone).

    Mirrors lotek core ``normalizer.is_internal_identifier``'s IP math (pure stdlib ``ipaddress``, no DB /
    ORM), but keeps the hostname case DISTINCT from "external" so a hostname can defer to the job's
    assessment scope instead of being forced to External the way the core predicate's bool collapses it.
    ponytail: core exposes no host-seam hook for this predicate; call through it instead if one ever lands.
    """
    s = (identifier or "").strip()
    if not s:
        return None
    try:
        obj = ipaddress.ip_network(s, strict=False) if "/" in s else ipaddress.ip_address(s)
    except ValueError:
        return None  # a hostname -> defer to scope
    return not obj.is_global


def section_type_for_finding(finding, *, scope_default: str | None = None) -> str | None:
    """The report section one adopted finding belongs to (ext#346 item 2):

    1. AD findings are ALWAYS Internal (core category in ``_AD_CATEGORIES``) — "AD findings are never
       External", whatever the job's scope.
    2. Otherwise an internal IP identifier -> Internal, a global IP -> External.
    3. A hostname / identifier-less finding falls back to ``scope_default`` (the job's assessment scope),
       which may be ``None`` to leave it ungrouped rather than guess a junk section.
    """
    facts = finding.source_facts or {}
    category = (getattr(finding, "category", None) or facts.get("category") or "").strip().lower()
    if category in _AD_CATEGORIES:
        return "Internal"
    identifier = (getattr(finding, "target_host", None) or facts.get("target_host")
                  or facts.get("asset_identifier") or "")
    internal = _ip_internality(identifier)
    if internal is None:
        return scope_default
    return "Internal" if internal else "External"


def _find_or_create_section(db, engagement: ReportBoard, name: str) -> FindingGroup:
    """The engagement's ``FindingGroup`` for section ``name``, find-or-creating both the shared
    ``AssessmentType`` (keyed on ``slug``) and the group. Flushed, not committed.

    PROVENANCE (ext#402): only the CREATE branch marks the group ``machine_authored`` — this is the
    adopt path's own section, so a destructive un-adopt may remove it once it is empty. A section that
    already existed is REUSED and left unmarked: someone made it (possibly naming it "External" through
    the board's own compose form, which sets the same ``assessment_type_id``), and reusing it is not
    authority to delete it."""
    slug = name.lower()
    at = db.scalar(select(AssessmentType).where(AssessmentType.slug == slug))
    if at is None:
        at = AssessmentType(name=name, slug=slug)
        db.add(at)
        db.flush()
    grp = db.scalar(select(FindingGroup).where(
        FindingGroup.engagement_id == engagement.id,
        FindingGroup.assessment_type_id == at.id,
    ))
    if grp is None:
        grp = create_group(db, engagement, name=name, assessment_type=at, machine_authored=True)
    return grp


def auto_section_job_findings(db, engagement: ReportBoard, *, job_id, scope_type) -> int:
    """Route a just-adopted job's findings into the report section EACH ONE belongs to (ext#346 item 2),
    find-or-creating the shared ``AssessmentType`` + the engagement's ``FindingGroup`` per section.
    :func:`section_type_for_finding` decides per finding (AD -> Internal; an internal/external IP ->
    Internal/External; a hostname / identifier-less finding -> the job's ``scope_type`` section, and when
    that is unknown too it is left ungrouped rather than guessed). Returns the number of findings moved.

    NON-CLOBBERING + idempotent: only findings still unsectioned (``group_id is None``) are moved, so a
    manual placement and a second run are both safe. The per-host CHILDREN carry ``source_facts.job_id``;
    the aggregation PARENT shell does not (``source_facts == {}``), so a matched child also drags its
    parent into ITS section — otherwise the board (which collapses children under the parent) would show
    the parent still unsectioned. ponytail: a parent whose children split across sections follows
    whichever child is placed first; fine until a job is genuinely mixed.
    """
    scope_default = section_name_for_scope(scope_type)
    rows = db.scalars(select(BoardFinding).where(
        BoardFinding.engagement_id == engagement.id,
        BoardFinding.group_id.is_(None),
    )).all()
    by_id = {f.id: f for f in rows}
    jid = str(job_id)
    sections: dict[str, FindingGroup] = {}
    moved = 0
    for f in rows:
        if str((f.source_facts or {}).get("job_id") or "") != jid:
            continue
        name = section_type_for_finding(f, scope_default=scope_default)
        if name is None:
            continue
        grp = sections.get(name)
        if grp is None:
            grp = sections[name] = _find_or_create_section(db, engagement, name)
        if f.group_id is None:
            f.group_id = grp.id
            moved += 1
        parent = by_id.get(f.parent_id) if f.parent_id is not None else None
        if parent is not None and parent.group_id is None:
            parent.group_id = grp.id
            moved += 1
    return moved


def delete_group(db, group: FindingGroup) -> None:
    """Delete a group, DETACHING its findings (``group_id`` -> NULL) rather than deleting them.

    Removing a report *section* must never silently destroy authored findings — the board is a two-level
    tree, not a hierarchy of ownership over content. Contrast :func:`delete_finding`.
    """
    for finding in list(group.findings):
        finding.group_id = None
    db.delete(group)


def delete_auto_section_if_empty(db, group: FindingGroup) -> bool:
    """Remove ``group`` IFF the adopt path created it AND it now holds no findings; return whether it
    went. The one place that decides "is this an empty automatically-created section" (ext#402).

    Called by the destructive un-adopt after it deleted a job's rows, for every section one of those
    rows sat in. Both conditions are REQUIRED and each rules out a documented harm:

      * ``machine_authored`` false -> the section was authored by a person. #402: "Do not delete a
        manually authored section silently." An empty hand-made section keeps showing its "Drop findings
        here." card, which is the operator's own arrangement, not a stale job block.
      * non-empty -> the section still holds findings this un-adopt did not remove (another job's rows,
        a hand-authored finding, a detached child). That is the "two-job shared-section case": clearing
        one job out of a shared section must never take the whole section with it.

    Emptiness is read from the DATABASE, not from ``group.findings``: the caller deletes findings through
    ``delete_finding`` and this may run in the same session, so a relationship collection loaded earlier
    would be stale. The delete itself is a plain ``db.delete`` — not ``delete_group``, whose only job is
    DETACHING findings, which cannot apply to a section proven empty here. Flushed, not committed.
    """
    if not getattr(group, "machine_authored", False):
        return False
    remaining = db.scalar(
        select(func.count()).select_from(BoardFinding).where(BoardFinding.group_id == group.id)
    )
    if remaining:
        return False
    db.delete(group)
    db.flush()
    return True


def detach_children(db, finding: BoardFinding) -> list[uuid.UUID]:
    """NULL the ``parent_id`` of every finding nested under ``finding``; returns their ids in board order.

    Nothing else clears that column. ``BoardFinding.parent_id`` is a self-FK with **no** ``ondelete``
    and **no** ORM relationship (the model keeps the self-ref config deliberately trivial), so neither the
    database nor the unit of work detaches a child for us: deleting a parent while a child still points at
    it raises ``IntegrityError`` on SQLite and ``ForeignKeyViolation`` on Postgres, and the whole
    transaction dies. That is the DEFAULT shape, not a corner case — ``promote.promote_job`` creates a
    parent per matched vuln template with every per-host instance as a child, so a promoted finding was
    precisely the thing a delete was most likely to be handed.

    Children are DETACHED, never deleted, for :func:`delete_group`'s reason: the parent is a synthesized
    umbrella row built from the vuln-DB template, while the CHILD is the row carrying the irreplaceable
    per-host evidence (its own ``target_host``, ``variables``, ``source_finding_id`` and artifacts). One
    DELETE must not destroy N per-host findings the caller never named. Detached children keep their group
    and ``order_index``, so they stay where the board already showed them and simply render top-level —
    the shape ``reporting/context.py::_nest_findings`` already handles for an unresolvable parent.

    Flushed here on purpose: the UPDATEs must reach the database BEFORE the caller's ``db.delete(finding)``
    issues its DELETE, and relying on the unit of work's internal save-before-delete ordering for that
    would make an FK violation an implementation detail away.
    """
    children = db.scalars(
        select(BoardFinding)
        .where(BoardFinding.parent_id == finding.id)
        .order_by(BoardFinding.order_index, BoardFinding.id)
    ).all()
    for child in children:
        child.parent_id = None
    if children:
        db.flush()
    return [child.id for child in children]


def clear_finding_referrers(db, finding_ids) -> None:
    """Clear every OTHER table's reference to ``finding_ids`` so the findings can be DELETEd.

    Handles the non-``parent_id``, non-``artifact`` members of the FK set enumerated at the top of this
    module: ``_FINDING_OWNED_STATE`` rows are deleted, ``_FINDING_CROSSLINKS`` rows keep their own identity
    with ``finding_id`` set to NULL. Callers: :func:`delete_finding` (one id) and
    :func:`prepare_engagement_delete` (every finding in an engagement).

    Core statements, not per-object assignment, for :func:`flatten_nesting`'s reason: on the engagement path
    the findings are already marked deleted and the unit of work emits no UPDATE for an object it is
    deleting, so an ORM-level assignment would simply be dropped and the FK would fail anyway. ``in_`` over
    the whole id list keeps this ONE statement per referring table however many findings are going.

    Flushed, like :func:`detach_children` and for the same reason: these statements must reach the database
    BEFORE the caller's DELETE, and ``session.execute`` on a Core statement does not by itself order itself
    against a later unit-of-work flush.
    """
    ids = [fid for fid in finding_ids if fid is not None]
    if not ids:
        return
    for model in _FINDING_OWNED_STATE:
        db.execute(delete(model).where(model.finding_id.in_(ids)))
    for model in _FINDING_CROSSLINKS:
        db.execute(update(model).where(model.finding_id.in_(ids)).values(finding_id=None))
    db.flush()


def prepare_engagement_delete(db, engagement: ReportBoard) -> None:
    """Everything that must happen BEFORE ``db.delete(engagement)`` — call this, not the pieces.

    ``ReportBoard`` cascades ``delete-orphan`` to its groups/findings/artifacts/variable_values/checklists,
    which covers the rows the ORM knows are the engagement's. It does NOT cover a row that references a
    FINDING from outside that graph: a ``CollabDoc`` (no engagement column at all — the live co-editing room
    writes one the moment a human opens a block), a finding-scoped ``VariableValue`` whose ``engagement_id``
    is NULL, or an ``EngagementChecklistItem.finding_id`` whose own DELETE the ORM has no dependency edge to
    order against the findings'. Each of those made ``POST /engagements/<id>/delete`` a 500 — the engagement
    could not be deleted at all, the same shape :func:`flatten_nesting` was added for one referrer earlier.

    It also clears ``_ENGAGEMENT_UNCASCADED`` — the one column referencing
    ``scribble_report_boards.id`` that no relationship covers (see that constant). Latent today, and
    fixed anyway: the enumeration above would be
    theatre if it were only ever applied to the table that had already bitten us.

    So it is one named entry point rather than three calls a future engagement-delete route has to remember,
    because "remembered one of them" is precisely how this defect was shipped.
    """
    flatten_nesting(db, engagement)
    clear_finding_referrers(db, [f.id for f in engagement.findings])
    for model in _ENGAGEMENT_UNCASCADED:
        db.execute(delete(model).where(model.engagement_id == engagement.id))
    enrichment.drop_pending(db, engagement.id)
    db.flush()


def flatten_nesting(db, engagement: ReportBoard) -> None:
    """Clear every ``parent_id`` in ``engagement`` so a cascade delete of the whole engagement is
    ordering-independent.

    ``ReportBoard.findings`` cascades ``delete-orphan``, and with no ORM relationship on the self-FK (see
    :func:`detach_children`) SQLAlchemy has no dependency to sort those DELETEs by — it emits them in one
    executemany batch and the child rows' ``parent_id`` FK fails. So deleting an engagement that holds ANY
    promoted aggregation raised ``IntegrityError``/``ForeignKeyViolation``: the engagement could not be
    deleted at all. (Found while fixing :func:`detach_children`, not reported — a pre-existing defect of
    the same class on the cookie ``engagement_delete`` route.)

    A Core UPDATE, not per-object assignment: the findings are about to be marked deleted, and the unit of
    work does not emit an UPDATE for an object it is deleting — so the assignment would be dropped and the
    FK would fail anyway.
    """
    db.execute(
        update(BoardFinding)
        .where(
            BoardFinding.engagement_id == engagement.id,
            BoardFinding.parent_id.isnot(None),
        )
        .values(parent_id=None)
    )


class DeletedFinding(NamedTuple):
    """What :func:`delete_finding` leaves for its CALLER to finish.

    ``storage_paths`` are unlinked only after the caller commits; ``detached_child_ids`` are reported back
    to the caller so a delete that changed OTHER rows says so (the machine route puts them in its response
    body — a per-host child silently becoming a top-level finding would otherwise be invisible).
    """

    storage_paths: list[str]
    detached_child_ids: list[uuid.UUID]


def delete_finding(db, finding: BoardFinding) -> DeletedFinding:
    """Delete a finding AND its artifact rows, DETACHING any children; returns the artifacts'
    ``storage_path``s for the caller to unlink after it commits, plus the detached children's ids.

    Unlike :func:`delete_group`, a finding IS its content: deleting it must take its evidence with it.
    ``BoardFinding.artifacts`` carries no delete/delete-orphan cascade and ``Artifact.finding_id`` is
    nullable, so a bare ``db.delete(finding)`` would silently NULL out each artifact's ``finding_id``
    (orphaning the row and leaking the file) instead of removing it. The rows go explicitly, here.

    Nested CHILDREN are the opposite case and go the other way — see :func:`detach_children` for why they
    survive, and for why omitting that step made this an outright 500 on any promoted finding.

    ``Artifact`` and ``parent_id`` are TWO of the SIX columns that reference ``scribble_findings.id``, and
    handling only those two left this route answering 500 for any finding a human had opened in the editor
    (``CollabDoc``) or a checklist had linked to. The full set, its classification and who clears each
    member are enumerated at the top of this module; :func:`clear_finding_referrers` does the rest of them
    here, and a guard test fails if a seventh referrer is added without a decision.
    """
    storage_paths = [a.storage_path for a in finding.artifacts]
    for artifact in list(finding.artifacts):
        db.delete(artifact)
    clear_finding_referrers(db, [finding.id])
    enrichment.drop_pending(db, finding.engagement_id, finding=finding)
    detached_child_ids = detach_children(db, finding)
    db.delete(finding)
    return DeletedFinding(storage_paths, detached_child_ids)


# ── retest (lotek#621) ───────────────────────────────────────────────────────────────────────────
#
# How a retest OUTCOME moves the finding's STATUS, in exactly ONE place (the "one derived-state
# predicate, one home" rule). ``None`` = leave the status untouched: recording an UNTESTED round is not
# a verdict on the fix, so it must not silently reopen or close the finding. Every surface calls
# :func:`record_retest`; none sets ``finding.status`` from an outcome inline.
_RETEST_OUTCOME_STATUS: dict[RetestOutcome, FindingStatus | None] = {
    RetestOutcome.remediated: FindingStatus.fixed,
    RetestOutcome.partially_remediated: FindingStatus.needs_retest,
    RetestOutcome.not_remediated: FindingStatus.needs_retest,
    RetestOutcome.accepted_risk: FindingStatus.accepted_risk,
    RetestOutcome.not_tested: None,
}


def record_retest(
    db,
    finding: BoardFinding,
    outcome: RetestOutcome,
    *,
    notes: str | None = None,
    tested_by: str | None = None,
    tested_on: date | None = None,
) -> Retest:
    """Append one retest round to ``finding`` and transition its status accordingly — the ONE writer
    both surfaces (#622 UI + the machine API) call, so the outcome→status policy lives in a single place.

    Adds a :class:`~scribble.models.Retest` row and moves ``finding.status`` per
    :data:`_RETEST_OUTCOME_STATUS` (a ``not_tested`` outcome records the round but leaves the status
    untouched). Like every other function in this module it mutates in the caller's open session and does
    NOT commit — the caller owns the transaction boundary. Flushed so the caller can read the new row's PK
    (and so the status change is visible to a subsequent read in the same request).
    """
    retest = Retest(
        finding_id=finding.id,
        outcome=outcome,
        notes=notes,
        tested_by=tested_by,
        tested_on=tested_on,
    )
    db.add(retest)
    new_status = _RETEST_OUTCOME_STATUS[outcome]
    if new_status is not None:
        finding.status = new_status
    db.flush()
    return retest


# ── save a finding's write-up to the vuln library (#430) ─────────────────────────────────────────────


def library_cves(db, finding: BoardFinding) -> tuple[list[str], bool]:
    """The CVEs a template saved from ``finding`` can be keyed to, and whether a person has to choose.

    A parent card has none of its own, so they come from the scan rows under it. A row can stand for several
    scan findings. When those findings do not all have the same CVEs, the text is broader than any single
    one, and only a person can say which it is about."""
    from scribble.promote import cve_lists, observations

    lists = cve_lists(finding)
    if not any(lists):
        rows = db.scalars(
            select(BoardFinding)
            .where(BoardFinding.parent_id == finding.id)
            .order_by(BoardFinding.order_index)
        )
        lists = [cves for row in rows if observations(row) for cves in cve_lists(row)]
    cves = list(dict.fromkeys(cve for each in lists for cve in each))
    return cves, bool(cves) and len({frozenset(each) for each in lists}) > 1


def save_to_library(
    db, finding: BoardFinding, *, name: str = "", update: bool = False, chosen_cves=()
) -> VulnerabilityTemplate:
    """Store ``finding``'s write-up as a CVE-keyed library template called ``name``, or ``update`` the one
    it came from.

    The library is shared by every client, so only reusable parts go: description, remediation,
    references and CVE ids. ``details``/``reproduction`` hold this client's evidence and stay behind, as
    do pictures, which point at this engagement's artifacts. So does the title: a scanner may write the
    host into it, so a person gives the name. A new template also takes the category and rating. An update
    leaves name, category and rating alone, because the library's rating is not this host's.

    The new row is human-authored: a person pressed the button, so promotion may match it. An update
    never changes ``machine_authored``, so an agent's template does not become eligible by the back door
    (INV-EXT-02).

    ``chosen_cves`` counts only where :func:`library_cves` leaves the choice to a person.

    Only a flat scan finding points to the new template afterwards, so that the next save can update it. A
    parent card and the rows under it keep the template they came from: promotion finds the card by it. A
    finding somebody wrote keeps none: with a template of its own title it would look like a card, and the
    next scan would put its hosts there in place of the one that was typed."""
    from scribble.content import schema
    from scribble.content.render_html import render_block
    from scribble.metadata import normalize_cve_ids, visible_references
    from scribble.prosemirror_sanitize import sanitize_editor_doc

    template = finding.template if update else None
    if template is None:
        if not name:
            raise ValueError("a new library template needs a name")
        template = VulnerabilityTemplate(
            name=name[:512], category=finding.category, default_severity=finding.severity,
            cvss_score=finding.cvss_score, cvss_vector=finding.cvss_vector,
            content_json={}, content_html={}, references=[], active=True,
        )
        db.add(template)
    blocks = {}
    for block in ("description", "remediation"):
        doc = sanitize_editor_doc((finding.content_json or {}).get(block))
        if schema.has_content(doc):  # asked after the cleaning: what it emptied must not replace a text
            blocks[block] = doc
    template.content_json = {**(template.content_json or {}), **blocks}
    template.content_html = {
        **(template.content_html or {}), **{name: render_block(doc) for name, doc in blocks.items()}
    }
    links = [ref["url"] or ref["label"] for ref in visible_references(finding.references)]
    template.references = list(dict.fromkeys([*(template.references or []), *links]))
    cves, choose = library_cves(db, finding)
    if choose:
        cves = [cve for cve in cves if cve in chosen_cves]
    template.cve_ids = normalize_cve_ids([*(template.cve_ids or []), *cves])
    db.flush()
    if finding.parent_id is None and finding.source_finding_id is not None:
        finding.template_id = template.id
    return template
