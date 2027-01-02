"""scribble/promote.py — promote lotek scan findings into a Scribble engagement.

Ported from the deleted lotek ``app/api_v1_scribble.py`` (``scribble_promote_job`` /
``scribble_add_finding`` / ``_resolve_vuln_template`` / ``_get_or_create_parent``), rewired to the host
contract (CONTRACT.md §1, CONTRACT-FACTS.md §4): every scan finding this module sees is a
``host_contract.FindingDTO``-shaped object — duck-typed, this module never imports lotek — and the vuln-
DB mapping table is Scribble's OWN ``ScribbleVulnMap`` (a real foreign key: Scribble always has its own
``scribble_vuln_templates``, so unlike the deleted core-side ``VulnMap`` there is no capability gating
here at all — ``parent_id``/``source_finding_id``/``target_host`` are unconditional columns).

Report-variable values (``{{AFFECTED}}``, ``{{DOMAIN}}``, …) are computed per finding via
``scribble.facts.resolve_variables``/``synthesize_parent_variables`` against the DB-declared
``TemplateVariable.from_facts`` rules (CONTRACT-FACTS.md §4.1/§4.2) and stored on
``BoardFinding.variables`` — plus, for a ``target_column``-declared key (``TARGET_HOST``/
``TARGET_URL``/…), onto the matching column itself. Nothing in this file names a tool or branches on
``dto.source`` — the only source-shaped thing here is ``ScribbleVulnMap``, which is a DATA lookup an
operator curates, not a Python branch.
"""

from __future__ import annotations

import fnmatch
import logging
import re
import uuid
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from scribble.artifacts_storage import MAX_OBJECT_BYTES, persist_bytes
from scribble.dispositions import confidence_from_dto, snapshot_source_facts, status_from_dto
from scribble.enrichment import enrich_promoted, fill_new_parents
from scribble.enums import ArtifactKind, ArtifactPlacement
from scribble.facts import resolve_variables, synthesize_parent_variables
from scribble.metadata import (
    REF_SOURCE_SCAN,
    REF_SOURCE_TEMPLATE,
    derive_owasp,
    merge_references,
    normalize_cve_ids,
    normalize_cwe_ids,
)
from scribble.models import (
    PROMOTE_DEDUP_INDEX as _UQ_PROMOTE_DEDUP,
)
from scribble.models import (
    Artifact,
    BoardFinding,
    ScribbleVulnMap,
    TemplateVariable,
    VulnerabilityTemplate,
)

# Scan dispositions that NEVER become a client-facing finding (#1323). These are the
# ``FindingStatus`` values a host ``FindingDTO.status`` carries for a finding the operator closed as
# not-a-finding; promote (whole-job or selected) skips them. String values, not an enum import — this
# module duck-types the DTO and never imports lotek.
_SKIP_STATUSES = frozenset({"false_positive", "accepted_risk"})

_LOG = logging.getLogger("scribble.promote")


class CrossEngagementPromote(Exception):
    """A job was promoted into a report board NOT anchored to that job's core engagement (lotek#845).

    A report board is anchored to exactly ONE core engagement (``ReportBoard.core_engagement_id``).
    Core's ``Job.engagement_id`` is THE tenancy key. Promoting a job that belongs to a DIFFERENT core
    engagement would silently mix two tenants' findings into one report, so it is refused. The machine
    route translates this into a 409 with an actionable operator message (``api_pat.py``); it is never a
    bare 500. Carries the two ids (both already visible to the authorized caller) for that message.
    """

    def __init__(self, anchor: Any, job_engagement_id: Any) -> None:
        self.anchor = anchor
        self.job_engagement_id = job_engagement_id
        super().__init__(f"job core engagement {job_engagement_id!r} != report anchor {anchor!r}")


def _norm_core_id(value: Any) -> str | None:
    """Canonicalise a soft core id for comparison. ``ReportBoard.core_engagement_id`` round-trips as a
    ``uuid.UUID`` on v2 core; ``JobDTO.engagement_id`` arrives as its canonical str — both must collapse
    to the same text. A legacy/standalone host's sequential int falls back to ``str``. ``None`` stays
    ``None`` so the guard below can fail closed on it."""
    if value is None:
        return None
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, AttributeError, TypeError):
        return str(value)


def assert_promote_anchor(engagement: Any, job_engagement_id: Any) -> None:
    """Refuse promoting a job whose core engagement is not this report board's anchor (lotek#845).

    This is the SINGLE home for the tenancy check — every promote path routes through ``promote_job``
    below, which calls this first; do NOT inline a copy at a call site. Fails CLOSED when either side is
    absent: a real deployment always has both (``Job.engagement_id`` is NOT NULL — the tenancy key; every
    report board is created against a core engagement, so ``core_engagement_id`` is always set — see
    ``scribble/tests/conftest.py``). A missing value is therefore not a state the product produces, and a
    silent pass would be exactly the leak this guard exists to stop.
    """
    anchor = _norm_core_id(getattr(engagement, "core_engagement_id", None))
    job = _norm_core_id(job_engagement_id)
    if anchor is None or job is None or anchor != job:
        raise CrossEngagementPromote(getattr(engagement, "core_engagement_id", None), job_engagement_id)


# Columns a declaration may ALSO write directly onto the created row (besides ``variables``). Mirrors
# ``TemplateVariable.target_column``'s own allowlist (models.py) -- enforced again here, at the one place
# that actually performs the write, so a hand-edited row can never steer a write at an arbitrary column.
_ALLOWED_TARGET_COLUMNS = frozenset({"target_host", "target_port", "target_url"})


def _match_title(pattern: str, title: str) -> bool:
    """Case-insensitive glob match of a ``ScribbleVulnMap.title_pattern`` against a finding's title."""
    return fnmatch.fnmatchcase(title.lower(), pattern.lower())


CAPTION_MAX = 255


def _caption(text: str) -> str:
    """Fit a derived artifact caption to the bounded caption column, if one is ever reintroduced.

    A caption is a DISPLAY LABEL, not evidence: the full URL stays on the finding (``target_url``, now
    TEXT) and in ``source_facts``. ``Artifact.caption`` is TEXT today, so this is a no-op for realistic
    lengths; it stays as a guard because a bounded caption column aborted the whole promotion with
    StringDataRightTruncation before (#402).
    """
    text = (text or "").strip()
    if len(text) <= CAPTION_MAX:
        return text
    return text[: CAPTION_MAX - 1] + "\u2026"


def resolve_vuln_template(
    db: Any, *, source: str | None, title: str | None, dedupe_key: str | None,
    tags: Any = None, cwe: str | None = None,
) -> int | None:
    """Resolve a scan finding to a ``ScribbleVulnMap.template_id``, most-specific-first: ``dedupe_prefix``
    (longest match wins, ties broken by lowest id) > ``source`` + glob ``title_pattern`` > ``tag`` (one of
    the finding's ``tags`` -- the tool's own classification, e.g. nuclei ``sqli``/``lfi``) > ``cwe_id``
    (the finding's ``cwe``) > ``source`` alone. ``None`` when nothing matches. Does NOT re-check the
    resolved template is still active/exists -- callers that need the row (this module's own
    ``_matched_template``, and ``scribble/api_pat.py::scribble_resolve_template``) re-check themselves,
    since a stale mapping should resolve to "no template" rather than raise.

    ``tags``/``cwe`` come from the finding's neutral facts (``facts['tags']`` / ``facts['cwe']``). They
    sit BELOW title_pattern so a specific per-signature rule always wins over the broad class rule, and
    a tag match beats a cwe match beats the bare-source catch-all. Tag resolution is deterministic:
    map rows ordered by id, the first whose ``tag`` is one of the finding's tags wins.
    """
    tag_set = {str(t).strip().lower() for t in (tags or []) if str(t).strip()}
    cwe_norm = _normalize_cwe(cwe)
    if dedupe_key:
        rows = (
            db.execute(
                select(ScribbleVulnMap)
                .where(ScribbleVulnMap.dedupe_prefix.isnot(None))
                .order_by(ScribbleVulnMap.id)
            )
            .scalars()
            .all()
        )
        best = None
        for m in rows:
            if dedupe_key.startswith(m.dedupe_prefix) and (
                best is None or len(m.dedupe_prefix) > len(best.dedupe_prefix)
            ):
                best = m
        if best is not None:
            return best.template_id
    if source and title:
        rows = (
            db.execute(
                select(ScribbleVulnMap).where(
                    ScribbleVulnMap.source == source, ScribbleVulnMap.title_pattern.isnot(None)
                )
            )
            .scalars()
            .all()
        )
        for m in rows:
            if _match_title(m.title_pattern, title):
                return m.template_id
    if tag_set:
        rows = (
            db.execute(
                select(ScribbleVulnMap)
                .where(ScribbleVulnMap.tag.isnot(None))
                .order_by(ScribbleVulnMap.id)
            )
            .scalars()
            .all()
        )
        for m in rows:
            if m.tag.strip().lower() in tag_set:
                return m.template_id
    if cwe_norm:
        m = db.execute(
            select(ScribbleVulnMap).where(ScribbleVulnMap.cwe_id == cwe_norm).order_by(ScribbleVulnMap.id)
        ).scalars().first()
        if m is not None:
            return m.template_id
    if source:
        m = db.execute(
            select(ScribbleVulnMap).where(
                ScribbleVulnMap.source == source,
                ScribbleVulnMap.title_pattern.is_(None),
                ScribbleVulnMap.dedupe_prefix.is_(None),
                ScribbleVulnMap.tag.is_(None),
                ScribbleVulnMap.cwe_id.is_(None),
            )
        ).scalars().first()
        if m is not None:
            return m.template_id
    return None


def _normalize_cwe(cwe: Any) -> str | None:
    """``"89"`` / ``"cwe-89"`` / ``"CWE-89"`` -> ``"CWE-89"``; a list -> its first entry; else None. The
    seed stores ``cwe_id`` as ``CWE-<n>`` so the match is spelling-insensitive on both sides."""
    if isinstance(cwe, list | tuple):
        cwe = cwe[0] if cwe else None
    if cwe is None:
        return None
    import re
    m = re.search(r"(\d+)", str(cwe))
    return f"CWE-{m.group(1)}" if m else None


def _matched_template(db: Any, dto: Any) -> VulnerabilityTemplate | None:
    """The active, human-authored ``VulnerabilityTemplate`` this finding resolves to, or ``None`` (no
    mapping, a mapping to a deleted/retired template, a MACHINE-authored one, or nothing to match on).

    WHERE A PROMOTED FINDING'S PROSE COMES FROM, first match wins:

    1. a library template keyed to the finding's CVE. Somebody wrote it about exactly this vulnerability.
    2. a template matched by signature (``resolve_vuln_template``). Also written by a person, but about a
       class of problem: one "outdated software" rule covers hundreds of CVEs, so it must not hide (1).
    3. what the scanner wrote, and a CVE-detail lookup for the blocks that are still empty
       (``enrichment.enrich_promoted``). Nobody on the team has read either, so neither may displace (1)
       or (2).

    This is the AUTOMATIC path: promotion instantiates whatever a ``ScribbleVulnMap`` rule matches, with
    no human choosing the template and no tenancy check — the library is a single shared table and
    ``from_template`` copies ``content_json`` verbatim into a client-facing finding. A write-scoped PAT
    can already install a global vuln-map rule, so if it could also AUTHOR the content, agent-written
    prose would reach another tenant's deliverable unread. Machine-authored templates are therefore
    excluded HERE — they stay explicitly instantiable by id (a deliberate act by someone who already
    holds the destination engagement), just never silently adopted.
    """
    by_cve = _cve_template(db, normalize_cve_ids(getattr(dto, "cve", None)))
    if by_cve is not None:
        return by_cve
    facts = getattr(dto, "facts", None) or {}
    template_id = resolve_vuln_template(
        db,
        source=getattr(dto, "source", None),
        title=getattr(dto, "title", None),
        dedupe_key=getattr(dto, "dedupe_key", None),
        tags=facts.get("tags"),
        cwe=facts.get("cwe"),
    )
    if template_id is None:
        return None
    template = db.get(VulnerabilityTemplate, template_id)
    if template is None or not template.active:
        return None
    return None if getattr(template, "machine_authored", False) else template


def _cve_template(db: Any, cve_ids: list[str]) -> VulnerabilityTemplate | None:
    """The newest active, human-authored template keyed to one of ``cve_ids``, in the finding's own CVE
    order. Newest, so "save to library" takes effect even when an older write-up names the same CVE.

    ponytail: reads every template's id list, because JSON containment is not portable between the two
    backends and a library is hundreds of rows. A (cve_id, template_id) table is the step after that."""
    if not cve_ids:
        return None
    rows = db.execute(
        select(VulnerabilityTemplate.id, VulnerabilityTemplate.cve_ids)
        .where(VulnerabilityTemplate.active.is_(True), VulnerabilityTemplate.machine_authored.is_(False))
        .order_by(VulnerabilityTemplate.id.desc())
    ).all()
    for cve in cve_ids:
        for template_id, keyed in rows:
            if cve in (keyed or []):
                return db.get(VulnerabilityTemplate, template_id)
    return None


def _load_declarations(db: Any) -> list[tuple[str, str | None, list]]:
    """The ``scribble_variables`` fact-mapping registry, read fresh for this promote call: one
    ``(key, target_column, rules)`` tuple per row that declares at least one rule. Best effort: a row
    whose ``from_facts`` isn't a JSON list contributes no rules (dropped, never raises); a
    ``target_column`` outside the allowlist is dropped too (kept as ``None``, so the key's ``variables``
    entry is still computed, just never written onto a column).
    """
    rows = db.execute(
        select(TemplateVariable.key, TemplateVariable.target_column, TemplateVariable.from_facts)
    ).all()
    out: list[tuple[str, str | None, list]] = []
    for key, target_column, from_facts in rows:
        rules = from_facts if isinstance(from_facts, list) else []
        if not rules:
            continue
        col = target_column if target_column in _ALLOWED_TARGET_COLUMNS else None
        out.append((str(key), col, rules))
    return out


def _target_overrides(
    variables: dict[str, str], declarations: list[tuple[str, str | None, list]]
) -> dict[str, str]:
    """The subset of ``variables`` that a declaration also wants written onto a real
    ``BoardFinding`` column (``target_host``/``target_port``/``target_url``), keyed by that column
    name so it can be splatted straight into the constructor ``overrides``."""
    overrides: dict[str, str] = {}
    for key, target_column, _rules in declarations:
        if not target_column:
            continue
        value = variables.get(key)
        if value:
            overrides[target_column] = value
    return overrides


def _source_overrides(dto: Any) -> dict[str, Any]:
    """The DTO-derived fields promote stamps on EVERY promoted row, whether or not a template matched
    (map #616 / #617): ``confidence``/``status`` mapped onto their typed columns (which previously sat
    silently at ``medium``/``new`` because promote never mapped them), the structured metadata
    ``cve_ids``/``cwe_ids``/``owasp_categories`` (#625 -- ``cve_ids`` from the scalar ``DTO.cve``,
    ``cwe_ids`` from ``DTO.facts["cwe"]`` with NO DTO widening, ``owasp_categories`` DERIVED from the CWEs
    via the offline map), and the FULL DTO captured verbatim in ``source_facts`` so ``BoardFinding``
    is a lossless superset of the scan finding. ``references`` is stamped separately (it needs the matched
    template too -- see ``_reference_override``).

    Applied via the constructor ``overrides``, so it wins on BOTH paths -- ``from_template`` (which builds
    the row from a library template and would otherwise leave these at defaults / drop the source values)
    and ``from_lotek_finding``. Every derivation is DEFENSIVE (unknown value -> empty/default;
    ``scribble.metadata``/``scribble.dispositions``) -- a scan must never break a promote."""
    cwe_ids = normalize_cwe_ids((getattr(dto, "facts", None) or {}).get("cwe"))
    return {
        "confidence": confidence_from_dto(dto),
        "status": status_from_dto(dto),
        "cve_ids": normalize_cve_ids(getattr(dto, "cve", None)),
        "cwe_ids": cwe_ids,
        "owasp_categories": derive_owasp(cwe_ids),
        "source_facts": snapshot_source_facts(dto),
        "observed_as": [_observation(dto)],
    }


def _reference_override(dto: Any, template: VulnerabilityTemplate | None) -> list[dict]:
    """The structured ``references`` for a promoted row (#624): the UNION of the matched library
    template's ``references`` (source ``template``) and the scan ``DTO.references`` (source ``scan``),
    deduped by normalized url with the template winning a collision. No template -> scan refs only. An
    operator's later edits (source ``author``) are never merged here -- re-promote is fill-NULL-only and
    skips an existing row, so an operator suppress/edit is never clobbered (#617 Q5 / #624 operator-wins)."""
    template_refs = template.references if template is not None else []
    return merge_references(
        template_refs, getattr(dto, "references", None),
        sources=(REF_SOURCE_TEMPLATE, REF_SOURCE_SCAN),
    )


def _own_card(
    db: Any, *, engagement_id: uuid.UUID, template: VulnerabilityTemplate
) -> BoardFinding | None:
    """The ONE parent ``BoardFinding`` this template's matched instances nest under, if it exists yet.

    Idempotency key: ``(engagement_id, template_id, parent_id IS NULL, source_finding_id IS NULL,
    title == template.name)`` -- the null parent_id/source_finding_id pair is exactly what distinguishes
    a parent WE created here from an ordinary child/flat row (every row promoted from a real scan finding
    always stamps ``source_finding_id``).
    """
    return (
        db.execute(
            select(BoardFinding)
            .where(
                BoardFinding.engagement_id == engagement_id,
                BoardFinding.template_id == template.id,
                BoardFinding.parent_id.is_(None),
                BoardFinding.source_finding_id.is_(None),
                BoardFinding.title == template.name,
            )
            .order_by(BoardFinding.id)
        )
        .scalars()
        .first()
    )


def _new_card(
    db: Any, *, engagement_id: uuid.UUID, template: VulnerabilityTemplate, actor: str | None,
    order_index: int,
) -> BoardFinding:
    parent = BoardFinding.from_template(
        template,
        engagement_id=engagement_id,
        group_id=None,
        parent_id=None,
        order_index=order_index,
        created_by=actor,
    )
    db.add(parent)
    db.flush()  # assign parent.id so children can set parent_id in the same transaction
    return parent


def _cves(source: Any) -> frozenset[str]:
    """The CVEs of a scan finding."""
    return frozenset(normalize_cve_ids(getattr(source, "cve", None)))


def _observation(dto: Any) -> dict[str, Any]:
    """What a scan finding said, as ``BoardFinding.observed_as`` keeps it."""
    return {"title": getattr(dto, "title", None) or "Untitled",
            "cves": normalize_cve_ids(getattr(dto, "cve", None))}


def observations(row: BoardFinding) -> list[dict[str, Any]]:
    """Every scan finding ``row`` stands for, oldest first. Empty for a row no scan has touched.

    Two findings that resolve to one template on one host share a row. ``source_facts`` holds only the last
    of them and ``cve_ids`` only the first, so neither says what the row is. A row from before the column
    existed has no more than those two."""
    if row.observed_as:
        return row.observed_as
    first = [{"title": None, "cves": list(row.cve_ids or [])}] if row.source_finding_id is not None else []
    return first + ([_observation(SimpleNamespace(**row.source_facts))] if row.source_facts else [])


def cve_lists(row: BoardFinding) -> list[list[str]]:
    """The CVEs of each finding ``row`` stands for. ``cve_ids`` speaks for the one that made the row, since
    a person may have corrected it there."""
    seen = [o["cves"] for o in observations(row)]
    if row.source_finding_id is None:  # a person made it
        return [row.cve_ids, *seen] if row.cve_ids else seen
    return [row.cve_ids or [], *seen[1:]]


def row_cves(row: BoardFinding) -> list[str]:
    """Every CVE ``row`` stands for, each once."""
    return list(dict.fromkeys(cve for cves in cve_lists(row) for cve in cves))


def _refresh(row: BoardFinding, dto: Any) -> bool:
    """Another scan finding turned out to be what ``row`` stands for: keep its snapshot as the latest
    evidence, and remember it. No typed column changes, so an operator's edit is never clobbered. Says
    whether it brought a CVE the row did not have."""
    before = set(row_cves(row))
    seen, now = observations(row), _observation(dto)
    row.observed_as = seen if now in seen else [*seen, now]
    row.source_facts = snapshot_source_facts(dto)
    return not before.issuperset(row_cves(row))


def _keyed_cves(dto: Any, template: VulnerabilityTemplate | None) -> frozenset[str]:
    """Those of ``dto``'s CVEs that ``template`` is keyed to. Only then is the CVE itself what the finding
    is about, and not one detail of a broader rule."""
    return _cves(dto).intersection(template.cve_ids or []) if template is not None else frozenset()


class _Observed:
    """The scan rows a board already holds, found by what was OBSERVED and not by the template they came
    from. A saved template or a changed vuln-map rule gives the next scan of the same host another template,
    and looking under that template's card alone would put the finding in the report a second time.

    A row is the same observation when host, port and URL agree and one of the findings it stands for either
    has the same title and shares a CVE (or both have none), or shares a CVE the template is keyed to. A
    scanner may add to a CVE list between two scans, so the lists need not be equal, but an equal one comes
    first. The same title with other CVEs is another finding. Rows a person wrote or added by hand are
    matched only once a scan has seen them."""

    def __init__(self, findings: list[BoardFinding]) -> None:
        self._at: dict[tuple, list[tuple[BoardFinding, str | None, frozenset[str]]]] = {}
        self._cards: dict[str, set[tuple[uuid.UUID, frozenset[str]]]] = {}
        for f in findings:
            seen = [(o["title"], frozenset(o["cves"])) for o in observations(f)]
            if not seen:
                continue
            seen.append((None, frozenset(f.cve_ids or [])))  # what a person typed counts as well
            for title, cves in seen:
                self._at.setdefault((f.target_host, f.target_port, f.target_url), []).append((f, title, cves))
                for cve in cves if f.parent_id is not None else ():
                    self._cards.setdefault(cve, set()).add((f.parent_id, cves))

    def find(
        self, dto: Any, *, title: str, target: tuple, template: VulnerabilityTemplate | None
    ) -> BoardFinding | None:
        cves = _cves(dto)
        host, _port, url = target
        keyed = _keyed_cves(dto, template) if host or url else frozenset()  # no host: a CVE says too little
        rows = self._at.get(target, [])
        same_title = [(f, seen) for f, seen_title, seen in rows if seen_title == title]
        return next((f for f, seen in same_title if seen == cves), None) \
            or next((f for f, seen in same_title if seen & cves), None) \
            or next((f for f, _title, seen in rows if keyed and seen == cves), None) \
            or next((f for f, _title, seen in rows if seen & keyed), None)

    def cards(self, dto: Any, template: VulnerabilityTemplate) -> set[uuid.UUID]:
        """The ids of the cards that hold a CVE ``template`` is keyed to and ``dto`` has. Those with a row
        of exactly ``dto``'s CVEs, where there are any."""
        cves = _cves(dto)
        hits = {hit for cve in _keyed_cves(dto, template) for hit in self._cards.get(cve, ())}
        return {card for card, seen in hits if seen == cves} or {card for card, _seen in hits}


def _card_for(
    db: Any, cards: dict[Any, BoardFinding], *, engagement: Any, observed: _Observed,
    template: VulnerabilityTemplate, dto: Any, actor: str | None, order_index: int,
) -> tuple[BoardFinding, bool]:
    """The card ``dto``'s row goes under, and whether it was made just now.

    For a CVE-keyed template, the card that already holds its CVE comes first, whichever template made it:
    a template saved halfway through an engagement must not split one vulnerability over two cards, with
    some hosts under each. Where several hold it, the template's own card is preferred. Everything else goes
    under the template's own card.

    ``observed`` shows the board as it was before the run and is asked first, so the order of the findings
    does not matter. ``cards`` remembers the other answers of the run. Its key is the CVEs for a keyed
    template, so that two templates for the same CVEs share a card."""
    holders = observed.cards(dto, template)
    if holders:
        own = _own_card(db, engagement_id=engagement.id, template=template) if len(holders) > 1 else None
        card_id = own.id if own is not None and own.id in holders else min(holders)  # else the oldest
        return db.get_one(BoardFinding, card_id), False
    key = _cves(dto) if _keyed_cves(dto, template) else template.id
    if key in cards:
        return cards[key], False
    card = _own_card(db, engagement_id=engagement.id, template=template)
    created = card is None
    if card is None:
        card = _new_card(
            db, engagement_id=engagement.id, template=template, actor=actor, order_index=order_index)
    cards[key] = card
    return card, created


def promote_one(
    db: Any, *, engagement: Any, group: Any, dto: Any, actor_username: str | None, order_index: int
):
    """Promote ONE lotek scan finding (``dto``) into ``engagement`` -- always FLAT (attached to ``group``,
    or top-level when ``group`` is ``None``); parent/child nesting only ever happens in bulk
    ``promote_job``. Resolves a library template via ``ScribbleVulnMap``; falls back to bridging the raw
    finding verbatim (``from_lotek_finding``) when nothing matches. Report-variable values are computed
    from ``dto.facts``/attributes via the DB-declared mapping and stored on
    ``BoardFinding.variables`` -- plus, for any ``target_column``-declared key, onto the matching
    column. Adds the created row to ``db`` (a caller may ``db.add`` it again defensively -- a harmless
    no-op on an already-pending object).

    Dedup is the CALLER's job (``scribble/api_pat.py::scribble_add_finding`` checks
    ``source_finding_id`` before ever calling this) -- this function does not re-check.
    """
    declarations = _load_declarations(db)
    variables = resolve_variables(dto, declarations)
    overrides: dict[str, Any] = {
        "engagement_id": engagement.id,
        "group_id": group.id if group is not None else None,
        "order_index": order_index,
        "created_by": actor_username,
        "source_finding_id": getattr(dto, "id", None),
        "variables": variables,
    }
    overrides.update(_target_overrides(variables, declarations))
    overrides.update(_source_overrides(dto))

    template = _matched_template(db, dto)
    overrides["references"] = _reference_override(dto, template)
    finding = (
        BoardFinding.from_template(template, **overrides)
        if template is not None
        else BoardFinding.from_lotek_finding(dto, **overrides)
    )
    db.add(finding)
    return finding


def is_promote_dedup_conflict(exc: BaseException) -> bool:
    """Is ``exc`` the ``(engagement_id, source_finding_id)`` partial-unique index refusing a duplicate?

    The two backends name it differently and neither is structured: Postgres quotes the INDEX
    (``duplicate key value violates unique constraint "uq_scribble_findings_engagement_source"``),
    SQLite names the COLUMNS (``UNIQUE constraint failed: scribble_findings.engagement_id,
    scribble_findings.source_finding_id``). Match both, and match NOTHING else -- a retry is only correct
    for the conflict we know how to resolve by re-reading, and swallowing an unrelated ``IntegrityError``
    here would hide a real bug behind a silent second attempt.
    """
    text = f"{getattr(exc, 'orig', None) or exc}"
    return _UQ_PROMOTE_DEDUP in text or (
        "UNIQUE constraint failed" in text and "scribble_findings.source_finding_id" in text
    )


class FindingNotInJob(Exception):
    """Raised by :func:`select_job_findings` when a requested finding id is not among the job's own
    findings. The route turns this into a 404 — a selection id outside the job is indistinguishable from
    a missing one (no existence leak), exactly like the host's own not-found/unauthorized collapse."""

    def __init__(self, missing: list[str]) -> None:
        self.missing = missing
        super().__init__(f"{len(missing)} finding id(s) not in this job")


def select_job_findings(dtos: list, finding_ids: Any) -> list:
    """The subset of ``dtos`` (a job's host ``FindingDTO``s) the caller selected, by id (#1323).

    THE single home for "these ids belong to this job": every requested id MUST be among ``dtos`` or
    this raises :class:`FindingNotInJob` — so the per-finding promote route can never pour a finding from
    another job onto the board, and a bogus id leaks nothing (the route 404s identically to a missing
    job). Ids compared as strings (a core finding id is a UUID; the body carries it as text). Order and
    de-duplication follow ``dtos``, so the promote order is the job's own, not the request's."""
    by_id = {str(d.id): d for d in dtos}
    requested = [str(i) for i in (finding_ids or [])]
    missing = [i for i in requested if i not in by_id]
    if missing:
        raise FindingNotInJob(missing)
    want = set(requested)
    return [d for d in dtos if str(d.id) in want]


# ── scan-screenshot evidence (ext#309): auto-attach the host-page shot to a promoted web finding ────
#
# httpx `-ss` writes a PNG per live page to `.../screenshot/<host[_port]>/<name>.png`; the leader
# ingests the whole job tree into the host object store verbatim as `kind=artifact` blobs keyed by the
# job (object_store.ingest_job_artifacts). So the evidence an operator used to upload by hand already
# exists — this matches it to the finding by WEB HOST and bolts it on as a `screenshot` Artifact, at the
# ONE shared promotion point so whole-job and selected promotes (and their per-host children) all get it.

# `.../screenshot/<seg>/<file>.png` — <seg> is httpx's sanitized host dir (e.g. `shyft.us`,
# `127.0.0.1_8080`). Anchored to the `screenshot/` path segment so an unrelated PNG (a logo) is ignored.
_SCREENSHOT_PATH_RE = re.compile(r"(?:^|/)screenshot/([^/]+)/[^/]+\.png$", re.IGNORECASE)
# idempotency_key prefix for an auto-attached scan screenshot — keyed by (finding, source sha256) so a
# re-promote of the same shot refreshes (skips) rather than duplicating.
_SCAN_SS_KEY_PREFIX = "scan-ss:"


def _screenshot_host_segment(filename: str | None) -> str | None:
    """The `<host>` dir of a `.../screenshot/<host>/<name>.png` object path, lowercased, or None."""
    m = _SCREENSHOT_PATH_RE.search(filename or "")
    return m.group(1).lower() if m else None


def _web_host_tokens(url: str | None) -> set[str]:
    """The screenshot-dir tokens httpx may have written for a web URL: ``{host, host_port}`` lowercased
    (httpx omits the port for default ports, includes `_<port>` otherwise — see the samples in
    ``lotek/tests/test_screenshots.py``). Empty set when there is no parseable host — which is also the
    WEB gate: a finding with no URL (a port-scan/host finding) yields no tokens and gets no screenshot,
    so a web host-page shot never lands as misleading evidence on a non-web finding sharing the host."""
    if not url:
        return set()
    parts = urlsplit(url if "://" in url else "//" + url)
    host = (parts.hostname or "").lower()
    if not host:
        return set()
    tokens = {host}
    if parts.port:
        tokens.add(f"{host}_{parts.port}")
    return tokens


def _dto_web_url(dto: Any, target_url: str | None) -> str | None:
    """The web URL a promoted finding is about: its resolved ``target_url`` column, else the DTO's own
    ``facts['url']`` (the aliased `matched_at` a web tool emits). None ⇒ not a web finding."""
    return target_url or (getattr(dto, "facts", None) or {}).get("url")


def _scan_screenshots_for_job(objects: Any, actor: Any, job_id: Any) -> list[tuple[str, Any]]:
    """``(host_segment, object_ref)`` for every host-page screenshot the job produced, or [] on any
    refusal. Best-effort — a screenshot is evidence to enrich with, never a reason to fail a promote."""
    if job_id is None:
        return []
    try:
        refs = objects.list(actor, job_id=job_id, kind="artifact")
    except (PermissionError, RuntimeError, OSError, TypeError):
        return []
    out: list[tuple[str, Any]] = []
    for ref in refs:
        # ponytail: O(n) over a job's artifact list (dozens of files); a job never has enough objects
        # to want an index. Add server-side path filtering to HostObjects.list if that stops holding.
        seg = _screenshot_host_segment(getattr(ref, "filename", "") or "")
        if seg is not None:
            out.append((seg, ref))
    return out


def _read_object_bytes(objects: Any, actor: Any, object_id: Any) -> bytes | None:
    """Bounded read of one object's bytes, or None (absent / too large / refused)."""
    if object_id is None:
        return None
    try:
        with objects.open(actor, object_id) as body:
            data = body.read(MAX_OBJECT_BYTES + 1)
    except (KeyError, PermissionError, RuntimeError, OSError):
        return None
    return None if not data or len(data) > MAX_OBJECT_BYTES else data


def _attach_scan_screenshots(db: Any, *, engagement: Any, targets: list, actor: Any) -> None:
    """Attach each promoted web finding's host-page httpx screenshot as a ``screenshot`` Artifact
    (ext#309). ``targets`` is ``[(finding, job_id, url), ...]`` — the rows this promote created OR
    refreshed, both the new per-host children and the deduped ones, so a re-promote keeps the evidence.

    The bytes are COPIED out of the job's ``kind=artifact`` object into scribble's OWN ``kind=evidence``
    object (``persist_bytes``), never referenced in place: a scribble Artifact deleted later tombstones
    its backing blob, and that must not reach into the shared job artifact. Idempotent per
    ``(finding, source sha256)`` via ``idempotency_key`` — a re-promote of the same shot is a no-op.
    Best-effort and tool-agnostic throughout: no object surface, no core anchor, a refused read, or no
    matching shot just means no evidence is added."""
    from . import host as _host

    objects = _host.objects()
    core_eng_id = getattr(engagement, "core_engagement_id", None)
    if objects is None or not core_eng_id or not targets:
        return
    created_by = getattr(actor, "username", None)
    existing_keys = {a.idempotency_key for a in engagement.artifacts if a.idempotency_key}
    shots_by_job: dict[Any, list[tuple[str, Any]]] = {}
    for finding, job_id, url in targets:
        tokens = _web_host_tokens(url)
        if not tokens or getattr(finding, "id", None) is None:
            continue
        if job_id not in shots_by_job:
            shots_by_job[job_id] = _scan_screenshots_for_job(objects, actor, job_id)
        for seg, ref in shots_by_job[job_id]:
            if seg not in tokens:
                continue
            source_sha = getattr(ref, "sha256", None) or str(getattr(ref, "id", ""))
            key = f"{_SCAN_SS_KEY_PREFIX}{finding.id}:{source_sha}"
            if key in existing_keys:
                continue
            data = _read_object_bytes(objects, actor, getattr(ref, "id", None))
            if not data:
                continue
            filename = (getattr(ref, "filename", "") or "screenshot.png").rsplit("/", 1)[-1]
            content_type = getattr(ref, "content_type", None) or "image/png"
            try:
                storage_path, digest, size = persist_bytes(
                    core_engagement_id=core_eng_id, filename=filename, data=data,
                    content_type=content_type,
                )
            except (PermissionError, RuntimeError):
                continue
            db.add(Artifact(
                engagement_id=engagement.id,
                finding_id=finding.id,
                kind=ArtifactKind.screenshot,
                placement=ArtifactPlacement.attached,
                filename=filename,
                content_type=content_type,
                storage_path=storage_path,
                byte_size=size,
                sha256=digest,
                caption=_caption(f"Scan screenshot: {url}") if url else "Scan screenshot",
                include_in_report=True,
                created_by=created_by,
                idempotency_key=key,
            ))
            existing_keys.add(key)


def promote_job(
    db: Any, *, engagement: Any, findings: list, actor_username: str | None, job_engagement_id: Any,
    actor: Any = None,
) -> dict:
    """Bulk-promote a lotek scan job's findings (host ``FindingDTO``s) into ``engagement``.

    Findings that resolve to the SAME library template are grouped under ONE parent
    ``BoardFinding`` (the vuln-DB write-up, built from the template) with each scan finding becoming
    a CHILD (``parent_id`` set; its own ``target_host``/``variables`` derived from its OWN facts, so the
    per-host rows in a report show real per-host evidence, never a copy of the parent). A finding that
    matches no template is bridged verbatim (``from_lotek_finding``) and stays flat/ungrouped -- there is
    no reliable signature to group unmapped findings by.

    Idempotent: re-running skips any finding already promoted into this engagement (precise
    ``source_finding_id`` dedup, plus a legacy title fallback for rows promoted before that column
    existed). Never touches the lotek ``Job`` -- recording the promotion is the host contract's own write
    (``host.mark_job_promoted``, called by ``scribble/api_pat.py`` in a separate transaction after this
    one commits).

    That idempotence is CONCURRENT, not merely sequential (ext#257). The dedup below reads
    ``engagement.findings`` into Python sets and then inserts, and two simultaneous promotions of the
    same job -- a double-clicked "Add to report", a client retry, the browser and the machine API at
    once -- both pass that read before either commits. The database settles it:
    ``uq_scribble_findings_engagement_source`` (a partial-unique index on non-null
    ``source_finding_id``) refuses the loser's rows. This function then does what the loser WOULD have
    done had it read a moment later: the whole insert batch runs inside a SAVEPOINT, a conflict rolls
    that savepoint back (touching nothing the caller wrote before calling in), ``engagement`` is expired
    so the collection re-reads the winner's committed rows, and the build runs once more -- where the
    ordinary dedup now sees those rows and reports them as ``skipped``. So a lost race answers exactly
    like a sequential re-promote, not with a 500 and not with a doubled deliverable.

    ONE retry, then the ``IntegrityError`` propagates: a second conflict is no longer this race (the
    re-read already saw the winner), and a loop here would spin against a real defect instead of
    surfacing it. An ``IntegrityError`` from any OTHER constraint is never retried
    (:func:`is_promote_dedup_conflict`).

    Returns ``{"promoted": int, "skipped": int, "parents": int, "refs": dict}`` — ``refs`` maps each
    represented scan-finding id to the ``BoardFinding`` id it lives on (#1323), for the caller's
    per-finding ``mark_finding_promoted`` stamp.

    Refuses (``CrossEngagementPromote``) unless ``job_engagement_id`` (the SOURCE job's core engagement,
    ``JobDTO.engagement_id``) matches ``engagement.core_engagement_id`` — a report board only aggregates
    jobs from its own core engagement (lotek#845). Checked FIRST, before any row is read or written.
    """
    assert_promote_anchor(engagement, job_engagement_id)
    for last_attempt in (False, True):
        savepoint = db.begin_nested()
        try:
            # _promote_findings flushes internally (to resolve new rows' PKs for `refs`), so the
            # uq_scribble_findings_engagement_source conflict already surfaces INSIDE this try, inside the
            # savepoint — no separate db.flush() here is needed (it would be a no-op after that flush).
            result = _promote_findings(
                db, engagement=engagement, findings=findings, actor_username=actor_username
            )
        except IntegrityError as exc:
            savepoint.rollback()
            if last_attempt or not is_promote_dedup_conflict(exc):
                raise
            # Re-read: the collection in memory predates the winner's commit, which is precisely why
            # the dedup missed it.
            db.expire(engagement)
            continue
        savepoint.commit()
        # Evidence attach runs AFTER the savepoint commits — once, on the attempt that stuck — so a
        # dedup-conflict rollback/retry can never orphan a `persist_bytes` blob in the object store
        # (the rolled-back attempt's findings are gone and its would-be screenshots were never written).
        # The Artifact rows join the caller's open transaction, committed with the findings they evidence.
        ss_targets = result.pop("_ss_targets", [])
        # Lookups run here for the same reason: a lost race must not send a client's CVEs out twice. Only
        # new rows, CVEs new to a row and CVEs without a KEV answer, so a plain re-promote sends nothing once
        # the KEV feed has answered, and only new rows are filled.
        enrich_promoted(db, engagement, result.pop("_new"), grown=result.pop("_grown"),
                        met=[row for row, *_ in ss_targets], new_parents=result.pop("_new_parents"))
        if actor is not None:
            _attach_scan_screenshots(db, engagement=engagement, targets=ss_targets, actor=actor)
        _attach_poc_screenshots(
            db, engagement=engagement, findings=findings,
            refs=result["refs"], actor_username=actor_username,
        )
        return result
    raise AssertionError("unreachable: the loop returns or raises on both attempts")  # pragma: no cover


def _attach_poc_screenshots(
    db: Any, *, engagement: Any, findings: list, refs: dict, actor_username: str | None
) -> None:
    """#1343 final hop: link each promoted dalfox finding's PoC screenshot to its ``BoardFinding`` so the
    deliverable shows the proof the XSS fired with ZERO manual re-screenshot/correlate.

    ``FindingDTO.facts['poc_screenshot']`` is the job-output-relative path the dalfox XSS follow-on
    captured (normalizer ``parse_dalfox_jsonl``); the bytes already live in the core object store as the
    runner-uploaded screenshot blob. This creates a scribble ``Artifact`` that REFERENCES that blob
    (``obj:<uuid>``) — never a byte copy, and it REUSES the existing attach path (the same
    ``Artifact(finding_id=…, storage_path=obj:…)`` shape the evidence-upload route writes), so nothing
    about correlation or storage is rebuilt here.

    Best-effort by design: no object store, the blob not found yet, or an insert failure degrades to "no
    screenshot linked" — it must NEVER fail the promote (which would lose the findings). Runs in its own
    SAVEPOINT so a failed link rolls back only the artifacts, not the promoted rows. Idempotent: a
    re-promote finds the same ``(finding_id, obj:<uuid>)`` already linked and skips it.
    """
    from scribble import host
    from scribble.artifacts_storage import OBJECT_REF_PREFIX, _acting_principal
    from scribble.enums import ArtifactKind, ArtifactPlacement
    from scribble.models import Artifact

    surface = host.objects()
    if surface is None:
        return  # no object store — evidence linkage degrades, exactly as before the store existed

    # Only findings that actually carry a shot, so no principal/list work on a screenshot-less promote.
    wanted = [
        dto for dto in findings
        if isinstance((getattr(dto, "facts", None) or {}).get("poc_screenshot"), str)
        and (getattr(dto, "facts", None) or {}).get("poc_screenshot")
        and getattr(dto, "id", None) is not None
        and refs.get(getattr(dto, "id", None)) is not None
        and getattr(dto, "job_id", None) is not None
    ]
    if not wanted:
        return

    principal = _acting_principal()
    by_job: dict[str, dict[str, Any]] = {}  # job_id -> {object filename: ObjectRef}

    savepoint = db.begin_nested()
    try:
        for dto in wanted:
            rel = dto.facts["poc_screenshot"]
            bf_id = refs[dto.id]
            job_key = str(dto.job_id)
            index = by_job.get(job_key)
            if index is None:
                try:
                    index = {
                        r.filename: r for r in surface.list(principal, job_id=dto.job_id)
                        if getattr(r, "filename", None)
                    }
                except (PermissionError, RuntimeError, OSError, ValueError, KeyError):
                    index = {}
                by_job[job_key] = index
            ref = index.get(rel)
            if ref is None:
                continue  # not uploaded yet / swept — nothing to reference
            storage_path = f"{OBJECT_REF_PREFIX}{ref.id}"
            already = db.execute(
                select(Artifact.id)
                .where(Artifact.finding_id == bf_id, Artifact.storage_path == storage_path)
                .limit(1)
            ).first()
            if already:
                continue  # re-promote: this shot is already linked to this finding
            db.add(Artifact(
                engagement_id=engagement.id,
                finding_id=bf_id,
                kind=ArtifactKind.screenshot,
                placement=ArtifactPlacement.attached,
                filename=rel.rsplit("/", 1)[-1],
                content_type=getattr(ref, "content_type", None) or "image/png",
                storage_path=storage_path,
                byte_size=getattr(ref, "size", None),
                sha256=getattr(ref, "sha256", None),
                caption="XSS payload fired (dalfox PoC)",
                include_in_report=True,
                created_by=actor_username,
            ))
        db.flush()
        savepoint.commit()
    except Exception:  # noqa: BLE001 — a screenshot link must never take down a promote
        savepoint.rollback()
        _LOG.warning("scribble: PoC screenshot linkage failed (non-fatal); promote stands", exc_info=True)


def _promote_findings(
    db: Any, *, engagement: Any, findings: list, actor_username: str | None
) -> dict:
    """The insert batch :func:`promote_job` runs (and, on a lost race, re-runs) inside a SAVEPOINT.

    Split out ONLY so the retry can re-run it against a freshly-read ``engagement.findings``; the tenancy
    guard stays in ``promote_job`` because it must answer once, before anything is read or written. Do
    not call this directly -- it has no anchor check and no conflict handling.

    DISPOSITION SKIP (#1323): a ``false_positive`` / ``accepted_risk`` scan finding is never promoted —
    whole-job OR selected — because both paths route through here. Filtered on ``dto.status``.

    DEDUP, two layers (#1323):
      * ``source_finding_id`` (unchanged) — the SAME scan finding re-promoted into this engagement, the
        same-job re-promote case, refreshes the snapshot and skips.
      * OBSERVATION identity — a DIFFERENT scan finding (a repeat scan: new job, new id) that observed the
        SAME host:port:url. ``source_finding_id`` can't see it, so a nested child dedups on
        ``(parent_id, target_host, target_port, target_url)`` and a flat/unmapped row on
        ``(title, target_host, target_port, target_url)``. A hit refreshes ``source_facts`` (evidence /
        last-seen via ``updated_at``) on the existing row instead of inserting a sibling — so a report
        never grows a second affected-host row for the same observation. Before either of these keys, the
        whole board is searched (:class:`_Observed`), since the template a finding resolves to can change
        between two scans.

    Returns ``{"promoted", "skipped", "parents", "refs"}`` where ``refs`` maps each represented scan
    finding's id to the ``BoardFinding`` id it lives on (new OR deduped-into), so the caller can stamp the
    core finding via ``mark_finding_promoted``.
    """
    declarations = _load_declarations(db)

    promoted_source_ids = {
        f.source_finding_id for f in engagement.findings if f.source_finding_id is not None
    }
    # Legacy fallback: rows promoted before ``source_finding_id`` existed carry NULL there, so the
    # precise dedup above can't see them -- guard those by title instead (scoped to null-source rows,
    # which is also where a PARENT row itself always lives). A row made from a template, a card with scan
    # rows under it and a host added to a card are not such rows: their title says nothing about which
    # scan finding was promoted, and a card must go on taking new hosts.
    cards_with_scan_rows = {f.parent_id for f in engagement.findings if f.source_finding_id is not None}
    legacy_titles = {
        f.title for f in engagement.findings
        if f.source_finding_id is None and f.template_id is None and f.parent_id is None
        and f.id not in cards_with_scan_rows
    }
    # Pre-existing rows keyed by their source finding id, for the re-promote source_facts refresh below.
    existing_by_source = {
        f.source_finding_id: f for f in engagement.findings if f.source_finding_id is not None
    }
    # Observation-identity indexes (#1323), seeded from rows that came from a PROMOTE (source_finding_id
    # set) or any nested child — never an authored write-up / synthesized parent / coverage note (those
    # carry NULL source_finding_id AND NULL parent_id, so they are legitimately exempt and must not be
    # deduped onto). Updated as this run inserts, so two findings in ONE batch collapse too.
    child_by_target: dict[tuple, BoardFinding] = {}
    flat_by_sig: dict[tuple, BoardFinding] = {}
    for f in engagement.findings:
        if f.parent_id is not None:
            child_by_target.setdefault(
                (f.parent_id, f.target_host, f.target_port, f.target_url), f
            )
        elif f.source_finding_id is not None and f.group_id is None:
            flat_by_sig.setdefault((f.title, f.target_host, f.target_port, f.target_url), f)
    observed = _Observed(engagement.findings)
    rows_by_id = {f.id: f for f in engagement.findings}
    siblings = [f for f in engagement.findings if f.group_id is None]

    order_index = len(siblings)
    cards: dict[Any, BoardFinding] = {}  # see ``_card_for``
    # Every card this run put a row under or refreshed one of, and its NEW rows, both by the card's id: two
    # templates can share a card (see ``_card_for``).
    touched_parents: dict[uuid.UUID, BoardFinding] = {}
    parent_children: dict[uuid.UUID, list[Any]] = {}
    # Scan-finding id -> the BoardFinding it is represented by. Existing/deduped rows resolve their id
    # immediately; freshly-inserted rows get their uuid7 PK only on flush, so they are resolved AFTER the
    # flush below (`new_by_source`).
    refs: dict[Any, Any] = {}
    new_by_source: dict[Any, BoardFinding] = {}
    # (finding, job_id, url) for every row this promote created OR refreshed, fed to the ext#309
    # scan-screenshot attach AFTER the final flush (so new rows' PKs exist). Deduped/refreshed rows are
    # included too, so a re-promote keeps the evidence (the attach is idempotent per source sha256).
    screenshot_targets: list[tuple[Any, Any, str | None]] = []
    created_rows: list[BoardFinding] = []
    grown: list[BoardFinding] = []  # rows that got another CVE from a scan finding
    new_parents: list[BoardFinding] = []
    skipped = 0

    for dto in findings:
        title = getattr(dto, "title", None) or "Untitled"
        dto_id = getattr(dto, "id", None)
        # #1323: never promote a disposition the operator already closed as not-a-finding.
        if getattr(dto, "status", None) in _SKIP_STATUSES:
            skipped += 1
            continue
        if dto_id in promoted_source_ids or title in legacy_titles:
            # Re-promote: refresh the verbatim snapshot on the already-promoted row (source truth), but
            # touch NO typed column -- an operator edit is never clobbered (#617 Q5, fill-NULL-only). Only
            # a precise source_finding_id match identifies the row; the legacy-title fallback cannot, so it
            # just skips. `existing_by_source` holds pre-existing rows only, so a within-run duplicate id
            # (not a real re-promote) correctly finds nothing to refresh.
            existing = existing_by_source.get(dto_id) if dto_id is not None else None
            if existing is not None:
                if _refresh(existing, dto):
                    grown.append(existing)
                if dto_id is not None:
                    refs[dto_id] = existing.id
                screenshot_targets.append(
                    (existing, getattr(dto, "job_id", None),
                     _dto_web_url(dto, getattr(existing, "target_url", None)))
                )
            skipped += 1
            continue

        variables = resolve_variables(dto, declarations)
        overrides: dict[str, Any] = {
            "engagement_id": engagement.id,
            "group_id": None,
            "order_index": order_index,
            "created_by": actor_username,
            "source_finding_id": dto_id,
            "variables": variables,
        }
        overrides.update(_target_overrides(variables, declarations))
        overrides.update(_source_overrides(dto))
        t_host = overrides.get("target_host")
        t_port = overrides.get("target_port")
        t_url = overrides.get("target_url")
        job_id = getattr(dto, "job_id", None)
        web_url = _dto_web_url(dto, t_url)

        template = _matched_template(db, dto)
        overrides["references"] = _reference_override(dto, template)
        seen = observed.find(dto, title=title, target=(t_host, t_port, t_url), template=template)
        if seen is not None:
            if _refresh(seen, dto):
                grown.append(seen)
            if seen.parent_id in rows_by_id:
                touched_parents[seen.parent_id] = rows_by_id[seen.parent_id]
            if dto_id is not None:
                refs[dto_id] = seen.id
                promoted_source_ids.add(dto_id)
            screenshot_targets.append((seen, job_id, web_url))
            skipped += 1
            continue
        if template is not None:
            parent, created = _card_for(
                db, cards, engagement=engagement, observed=observed, template=template, dto=dto,
                actor=actor_username, order_index=order_index,
            )
            touched_parents[parent.id] = parent
            if created:
                order_index += 1
                new_parents.append(parent)
            # Observation dedup (#1323): a child for this host:port:url already under this parent (a
            # repeat scan) refreshes evidence instead of adding a sibling affected-host row.
            dedup_key = (parent.id, t_host, t_port, t_url)
            existing_child = child_by_target.get(dedup_key)
            if existing_child is not None:
                if _refresh(existing_child, dto):
                    grown.append(existing_child)
                if dto_id is not None:
                    refs[dto_id] = existing_child.id
                    promoted_source_ids.add(dto_id)
                screenshot_targets.append((existing_child, job_id, web_url))
                skipped += 1
                continue
            overrides["parent_id"] = parent.id
            overrides["order_index"] = order_index
            finding = BoardFinding.from_template(template, **overrides)
            parent_children.setdefault(parent.id, []).append(dto)
            child_by_target[dedup_key] = finding
        else:
            # Flat/unmapped observation dedup (#1323): (title, host, port, url) within the engagement —
            # url included (Plague #298 r1) so two distinct web findings on the same host:port but
            # different paths stay separate rows, matching the nested child key.
            flat_key = (title, t_host, t_port, t_url)
            existing_flat = flat_by_sig.get(flat_key)
            if existing_flat is not None:
                if _refresh(existing_flat, dto):
                    grown.append(existing_flat)
                if dto_id is not None:
                    refs[dto_id] = existing_flat.id
                    promoted_source_ids.add(dto_id)
                screenshot_targets.append((existing_flat, job_id, web_url))
                skipped += 1
                continue
            finding = BoardFinding.from_lotek_finding(dto, **overrides)
            flat_by_sig[flat_key] = finding

        order_index += 1
        db.add(finding)
        if dto_id is not None:
            promoted_source_ids.add(dto_id)
            new_by_source[dto_id] = finding
        screenshot_targets.append((finding, job_id, web_url))
        created_rows.append(finding)

    # One deterministic synthesis pass per parent, once every one of its children is known.
    # Fold in the parent's EXISTING board children (Plague #298 r1 CONCERN 1): synthesizing over ONLY
    # this run's new children would overwrite the parent write-up's affected-host rollup with just the
    # subset on an incremental/selected promote — the aggregate would then contradict its own child rows.
    # Existing children are reconstructed as DTO-shaped objects from their verbatim ``source_facts``
    # snapshot (``_raw_value`` reads ``.facts`` + allowlisted attrs, all present in the snapshot), so the
    # rollup reflects ALL of the parent's children, old and new. A deduped-this-run finding already
    # refreshed its existing child's ``source_facts``, so the latest evidence is what gets folded in.
    existing_children_by_parent: dict[Any, list[Any]] = {}
    for f in engagement.findings:
        if f.parent_id is not None and f.source_finding_id is not None:
            existing_children_by_parent.setdefault(f.parent_id, []).append(
                SimpleNamespace(**(f.source_facts or {}))
            )
    for parent in touched_parents.values():
        children = (existing_children_by_parent.get(parent.id) or []) + (
            parent_children.get(parent.id) or []
        )
        if children:
            parent.variables = synthesize_parent_variables(children, declarations)
            # target-A: mirror the synthesized single-value targets onto the parent's OWN columns so the
            # finding form (which reads the columns) and the report prose (which reads {{TARGET_*}}) agree.
            # For a MULTI-host parent TARGET_HOST/URL synthesize to "" (scalar shape — children disagree),
            # so _target_overrides writes nothing and the column stays blank: the Affected-hosts table is
            # the source of truth. For a single-host parent both the column and {{TARGET_HOST}} show it.
            for _col, _val in _target_overrides(parent.variables, declarations).items():
                setattr(parent, _col, _val)

    # Resolve freshly-inserted rows' PKs for the refs map. This flush is also where the
    # ``uq_scribble_findings_engagement_source`` conflict surfaces — caught + retried by ``promote_job``.
    db.flush()
    for dto_id, finding in new_by_source.items():
        refs[dto_id] = finding.id

    return {
        "promoted": len(created_rows), "skipped": skipped, "parents": len(new_parents), "refs": refs,
        "_ss_targets": screenshot_targets, "_new": created_rows, "_new_parents": new_parents,
        # A row of this very run is among the new ones already.
        "_grown": [f for f in dict.fromkeys(grown) if f.id in rows_by_id],
    }


def remap_job_findings(db: Any, *, engagement: Any, job_finding_ids) -> dict:
    """Re-run vuln-map resolution over the FLAT scan rows a job poured onto ``engagement`` and reparent
    any that NOW resolve to a template, under its find-or-created parent. The "re-run the mapping on a
    job" action: after the ``ScribbleVulnMap`` grows (a new tag/source/signature row), an already-adopted
    job's ungrouped findings collapse into grouped per-host children WITHOUT re-adopting.

    NON-DESTRUCTIVE by design, and that is the whole point of reparent-over-repour: it only ever sets
    ``parent_id`` and re-synthesizes the touched parents' aggregate ``variables``. It never rebuilds a
    row's content, never rewrites a typed column, never touches an operator's edits, and never moves a
    row that is ALREADY grouped (``parent_id`` set) or an author-owned parent (no ``source_finding_id``).
    Idempotent: a second run finds nothing left flat that matches. The match inputs come from the row's
    own frozen ``source_facts`` (the verbatim DTO), so no host round-trip is needed.

    ``job_finding_ids`` scopes it to ONE job's scan findings (the same ``_job_finding_ids`` set un-adopt
    uses). Returns ``{reparented, parents_created}``.
    """
    ids = {str(x) for x in job_finding_ids}
    if not ids:
        return {"reparented": 0, "parents_created": 0}
    declarations = _load_declarations(db)
    flats = [
        f for f in engagement.findings
        if f.parent_id is None and f.source_finding_id is not None
        and str(f.source_finding_id) in ids
    ]
    observed = _Observed(engagement.findings)
    cards: dict[Any, BoardFinding] = {}  # see ``_card_for``
    touched: dict[uuid.UUID, BoardFinding] = {}
    reparented = 0
    new_parents: list[BoardFinding] = []
    order_index = len(engagement.findings)
    for f in flats:
        # The snapshot is the last finding the row stands for; its CVEs are those of all of them.
        dto = SimpleNamespace(**{
            **(f.source_facts or {}),
            "cve": [*(f.cve_ids or []), *(cve for o in observations(f) for cve in o["cves"])]})
        template = _matched_template(db, dto)
        if template is None:
            continue  # still no mapping for this signature -> leave it flat, exactly as before
        parent, created = _card_for(
            db, cards, engagement=engagement, observed=observed, template=template, dto=dto,
            actor=f.created_by, order_index=order_index,
        )
        if created:
            order_index += 1
            new_parents.append(parent)
        touched[parent.id] = parent
        f.parent_id = parent.id
        reparented += 1
    # Re-synthesize each touched parent from ALL its children now (existing + just-reparented),
    # reconstructed from their frozen source_facts -- the same pass promote_job runs after a pour.
    for parent in touched.values():
        child_dtos = [
            SimpleNamespace(**(c.source_facts or {}))
            for c in engagement.findings
            if c.parent_id == parent.id and c.source_facts
        ]
        if child_dtos:
            parent.variables = synthesize_parent_variables(child_dtos, declarations)
    # The report printed these rows' own text until now, and prints the new card's from here on.
    fill_new_parents(new_parents, flats)
    return {"reparented": reparented, "parents_created": len(new_parents)}


# ── un-adopt (#635): the inverse of promote_job — ONE home for "did job J enrich this finding" ──────


def finding_is_enriched(finding: Any, job_finding_ids, job_id: Any = None) -> bool:
    """Is ``finding`` a row a scan job POURED onto the board — i.e. one this un-adopt should remove?

    True iff it carries a ``source_finding_id`` (a synthesized parent write-up carries none, so it is
    author-owned content that survives an un-adopt) AND that id is one of the job's own scan-finding ids.

    ALSO true for the job's COVERAGE NOTE (lotek#656): it is written by the adopt path with
    ``source_job_id`` set and ``source_finding_id`` NULL, and its own prose says "job X was promoted into
    this engagement". Leaving it behind says the job still fed a board whose rows are gone, so a destroy
    that removes the findings must remove it too.

    THE single home for this predicate. A destructive un-adopt has two surfaces -- the PREVIEW that lists
    what would go, and the DELETE that removes it -- and they must agree exactly or the preview lies.
    Both reach this through :func:`enriched_findings` (its only caller), so "what preview lists" and "what
    delete removes" are the SAME set by construction, never two inline copies that drift. Guarded by
    ``scribble/tests/test_unadopt_single_predicate.py``.
    """
    if finding.source_finding_id is not None:
        return finding.source_finding_id in job_finding_ids
    if job_id is None:
        return False
    return (
        getattr(finding, "source_job_id", None) is not None
        and str(finding.source_job_id) == str(job_id)
    )


def enriched_findings(engagement: Any, job_finding_ids, job_id: Any = None) -> list:
    """Every ``BoardFinding`` on ``engagement`` that :func:`finding_is_enriched` selects for a job.
    The ONE caller of the predicate, shared by the un-adopt preview and the destructive delete."""
    return [f for f in engagement.findings if finding_is_enriched(f, job_finding_ids, job_id)]
