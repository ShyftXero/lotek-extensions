"""Vuln enrichment — propose (never auto-apply) a higher severity for an under-rated finding.

The propose/apply seam (roadmap §3.2): a background lookup writes a **proposal** row (never a core
write); a human accepts or rejects; accept applies the promotion to the Scribble *report* side and
records the decision. Core scan data stays the scanner's ground truth.

**v2-native table** even though the rest of Scribble is still pre-v2 int-PK: this is a new table, so it
starts correct — UUIDv7 PK, and every core reference (``finding_id``, ``engagement_id``, ``decided_by``)
is ``sqlalchemy.Uuid`` (INV-INTEGRITY-03). ``engagement_id`` is **NOT NULL** and re-derived at proposal
time (INV-TENANCY-06) so a pending-proposal query can never disclose findings across engagements.
"""

from __future__ import annotations

import math
import re
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import DateTime, Enum, String, Text, Uuid, delete, or_, select
from sqlalchemy.orm import Mapped, mapped_column

from scribble.db import Base
from scribble.enums import Severity

# Severity order for the promote-only guard (a proposal never suggests a LOWER severity).
_ORDER = {
    Severity.info: 0, Severity.low: 1, Severity.medium: 2, Severity.high: 3, Severity.critical: 4,
}


class EnrichmentStatus:
    pending = "pending"
    accepted = "accepted"
    rejected = "rejected"


class EnrichmentProposal(Base):
    """A proposed severity promotion for one finding, awaiting a human decision."""

    __tablename__ = "scribble_enrichment_proposals"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid7)
    finding_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, index=True)   # see _subject_id
    engagement_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, index=True)  # NOT NULL (tenancy)
    current_severity: Mapped[Severity] = mapped_column(Enum(Severity))
    suggested_severity: Mapped[Severity] = mapped_column(Enum(Severity))
    reason: Mapped[str] = mapped_column(String(280))   # <= 1 sentence
    source: Mapped[str] = mapped_column(String(120))   # driver + record id
    status: Mapped[str] = mapped_column(String(16), default=EnrichmentStatus.pending, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(UTC))
    decided_by: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)  # core User
    decided_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)


# ── CVE -> severity derivation (replaces the product/version ABC) ──────────────────────────
#
# The original ``EnrichmentDriver`` ABC mapped ``(product, version) -> severity`` — a shape that never
# fit the CVE model (the operator: "don't shoehorn what doesn't fit"). A CVE already carries a CVSS
# base score, so the suggested severity is a PURE derivation from that score, not a second lookup. This
# is the primitive ``propose_severity`` derives ``suggested`` from; the score comes with the CVE detail.

def severity_from_cvss(score: float | int | None) -> Severity | None:
    """The CVSS v3 qualitative band for a base ``score``, or ``None`` when there is no usable score
    (``None``, a bool, NaN, out of the 0–10 range). The bands are the FIRST.org standard
    (0.0 none, 0.1–3.9 low, 4.0–6.9 medium, 7.0–8.9 high, 9.0–10.0 critical); 0.0 maps to ``info``
    (scribble has no ``none`` band). A bad score yields ``None`` -> NO proposal (never a wrong one)."""
    if score is None or isinstance(score, bool):
        return None
    try:
        value = float(score)
    except (TypeError, ValueError, OverflowError):
        return None
    if not 0 <= value <= 10:  # also true for NaN, which every other comparison lets through
        return None
    if value == 0:
        return Severity.info
    if value < 4.0:
        return Severity.low
    if value < 7.0:
        return Severity.medium
    if value < 9.0:
        return Severity.high
    return Severity.critical


def _severity(finding) -> Severity:
    """A finding's severity as OUR enum. It may be the host's equal-valued enum, or a bare ``str`` on a
    row built in this session and not yet reloaded."""
    return Severity(getattr(finding.severity, "value", finding.severity))


def is_promotion(current: Severity, suggested: Severity) -> bool:
    """Promote-only: a proposal is valid only if it RAISES severity."""
    return _ORDER.get(suggested, 0) > _ORDER.get(current, 0)


def propose(db, *, finding_id: uuid.UUID, engagement_id: uuid.UUID, current: Severity,
            suggested: Severity, reason: str, source: str) -> EnrichmentProposal | None:
    """Record a promotion proposal, or None if it is not a promotion (promote-only guard).

    IDEMPOTENT: at most ONE pending proposal per ``(engagement_id, finding_id, source)``. Re-running
    promotion over a finding a source already flagged brings the EXISTING pending row up to date instead
    of stacking a duplicate the operator would have to dismiss N times. A decided (accepted/rejected)
    proposal does not block a fresh one, only an undecided one does. The uniqueness is scoped to
    ``source`` so two different sources can each stand a proposal for the same finding, and to the board so
    that a row another board left behind is never taken for this one's.

    The guard is a SELECT, not a DB unique constraint: proposals are generated at promotion (serialized
    per engagement in one txn) so two racers for the same ``(finding_id, source)`` is not a path the
    product produces today. Add a partial-unique index if a concurrent generator ever lands.
    """
    if not is_promotion(current, suggested):
        return None
    existing = (
        db.execute(
            select(EnrichmentProposal).where(
                EnrichmentProposal.engagement_id == engagement_id,
                EnrichmentProposal.finding_id == finding_id,
                EnrichmentProposal.source == source[:120],
                EnrichmentProposal.status == EnrichmentStatus.pending,
            )
        )
        .scalars()
        .first()
    )
    if existing is not None:
        existing.current_severity = current
        existing.suggested_severity = suggested
        existing.reason = reason[:280]
        db.flush()
        return existing
    row = EnrichmentProposal(
        finding_id=finding_id, engagement_id=engagement_id, current_severity=current,
        suggested_severity=suggested, reason=reason[:280], source=source[:120],
    )
    db.add(row)
    db.flush()
    return row


def _subject_id(finding) -> uuid.UUID:
    """What the proposal table knows a row by: the core finding it was promoted from. A host somebody added
    by hand has none, and a legacy host's id is an int, so those go by the row's own id."""
    try:
        return uuid.UUID(str(finding.source_finding_id))
    except ValueError:
        return finding.id


def drop_pending(db, engagement_id: uuid.UUID, *, finding=None) -> None:
    """Delete the undecided proposals of ``finding``, or of the whole board without one. They go with what
    they are about: no foreign key does it, since ``finding_id`` mostly names a CORE finding. A decided
    proposal stays, as the record of who decided what."""
    doomed = delete(EnrichmentProposal).where(
        EnrichmentProposal.engagement_id == engagement_id,
        EnrichmentProposal.status == EnrichmentStatus.pending,
    )
    if finding is not None:
        doomed = doomed.where(EnrichmentProposal.finding_id == _subject_id(finding))
    db.execute(doomed)


def decide(db, proposal: EnrichmentProposal, *, accept: bool, decided_by: uuid.UUID | None,
           note: str | None = None) -> EnrichmentProposal:
    """Human decision — accept or reject. Records who + when (defensibility).

    On ACCEPT the promotion is APPLIED to the Scribble report side: the matching ``BoardFinding`` (the
    one ``proposal.finding_id`` names, see :func:`_subject_id`, scoped to the
    proposal's own ``engagement_id`` so the apply can never cross a tenant) has its rendered ``severity``
    raised to the proposal's ``suggested_severity``, and the decision is AUDITED (INV-AUDIT-04). This is
    what the review flagged as owed: before this, ``decide`` set a status and nothing a report reader
    could see changed. Core scan data is never touched — only the report row moves. Full provenance
    survives: the proposal row keeps ``current_severity`` -> ``suggested_severity`` with the
    ``reason``/``source``/``decided_by``, and the audit records the ``before`` severity, so the promotion
    is reconstructable and the original computed band is never lost. A reject applies nothing. Idempotent
    apply: a re-accept just re-asserts the same severity. If the finding is no longer on the board, or a
    person has rated it that high or higher since, the decision is still recorded and the audit notes
    ``applied: false``: accepting never LOWERS a severity.

    A per-host row sits under a parent card, and the report rates and orders by that card. So the parent
    is raised to at least the accepted severity too, or the accept would change nothing a reader sees.
    """
    from scribble.api_pat import _audit  # lazy: avoids an import cycle (api_pat imports enrichment-side)
    from scribble.models import BoardFinding

    proposal.status = EnrichmentStatus.accepted if accept else EnrichmentStatus.rejected
    proposal.decided_by = decided_by
    proposal.decided_at = datetime.now(UTC)
    proposal.note = note

    if accept:
        finding = (
            db.execute(
                select(BoardFinding).where(
                    BoardFinding.engagement_id == proposal.engagement_id,
                    or_(BoardFinding.source_finding_id == proposal.finding_id,
                        BoardFinding.id == proposal.finding_id),
                )
            )
            .scalars()
            .first()
        )
        if finding is not None and is_promotion(_severity(finding), proposal.suggested_severity):
            before = _severity(finding).value
            finding.severity = proposal.suggested_severity
            parent = db.get(BoardFinding, finding.parent_id) if finding.parent_id else None
            if parent is not None and is_promotion(_severity(parent), proposal.suggested_severity):
                _audit(
                    db, "enrichment_accepted", subject_type="finding", subject_id=parent.id,
                    before={"severity": _severity(parent).value},
                    after={"severity": proposal.suggested_severity.value, "raised_with": str(finding.id),
                           "proposal_id": str(proposal.id)},
                )
                parent.severity = proposal.suggested_severity
            _audit(
                db, "enrichment_accepted", subject_type="finding", subject_id=finding.id,
                before={"severity": before},
                after={"severity": proposal.suggested_severity.value, "reason": proposal.reason,
                       "source": proposal.source, "proposal_id": str(proposal.id)},
            )
        else:
            _audit(
                db, "enrichment_accepted", subject_type="finding", subject_id=proposal.finding_id,
                after={"severity": proposal.suggested_severity.value, "source": proposal.source,
                       "proposal_id": str(proposal.id), "applied": False},
            )

    db.flush()
    return proposal


def pending_proposals(db, engagement) -> list[tuple[EnrichmentProposal, Any]]:
    """``(proposal, finding)`` for each undecided proposal on this board, worst first. One that no longer
    raises anything is left out: its finding is gone, or a person has rated it that high since."""
    by_subject = {_subject_id(f): f for f in engagement.findings}
    rows = db.scalars(
        select(EnrichmentProposal).where(
            EnrichmentProposal.engagement_id == engagement.id,
            EnrichmentProposal.status == EnrichmentStatus.pending,
        ).order_by(EnrichmentProposal.id)
    ).all()
    pairs = [(p, by_subject.get(p.finding_id)) for p in rows]
    live = [(p, f) for p, f in pairs
            if f is not None and is_promotion(_severity(f), p.suggested_severity)]
    return sorted(live, key=lambda pair: -_ORDER[pair[0].suggested_severity])


# ── threat_intel (KEV/EPSS) enrichment driver (#642) ────────────────────────────────────────────────
#
# DISTINCT from the severity-promotion ``EnrichmentDriver`` above: that maps product+version -> a
# severity proposal; this produces a dated KEV/EPSS SNAPSHOT (via ``scribble.metadata.build_threat_intel``)
# for a finding's CVEs from the host's ``verdicts_for_cves`` hook and writes it to ``finding.threat_intel``.
# So it is a SIBLING class, not a distortion of that ABC.
#
# Built to the host's fixed ``(feed, health)`` contract and gated by per-engagement egress CONSENT + AUDIT
# + honest DEGRADATION.


def _today() -> str:
    """The ``as_of`` date for a snapshot — an aware UTC date, never an argless ``date.today()`` /
    ``datetime.now()``."""
    return datetime.now(UTC).date().isoformat()


def _storable(value: Any) -> Any:
    """A hook's answer without what a later step cannot take. Its values are third-party, and ``json.loads``
    lets all of this in: NUL, infinity and NaN, which Postgres refuses in a JSON column, and lone surrogates,
    which no report or page can encode."""
    if isinstance(value, str):
        return value.replace("\x00", "").encode("utf-8", "ignore").decode("utf-8")
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {_storable(key): _storable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_storable(item) for item in value]
    return value


def egress_consented(engagement) -> bool:
    """The ONE per-engagement egress-consent decision (#642, INV-EGRESS-02) — every caller reads consent
    through HERE, never inline (one derived-state predicate, one home).

    Default OFF, and FORCED OFF for INTERNAL engagements: an internal engagement's CVEs never leave the
    box to a third-party feed regardless of the flag. Fails closed (False) for a missing engagement."""
    if engagement is None:
        return False
    if (getattr(engagement, "scope_type", "") or "").strip().lower() == "internal":
        return False
    return bool(getattr(engagement, "threat_intel_egress_consent", False))


class ThreatIntelDriver:
    """Give findings their KEV/EPSS ``threat_intel`` snapshot from the host verdict feed.

    ``enrich(db, engagement, findings)`` gates on egress CONSENT first (no consent -> NO hook call, no
    lookup, no audit), then calls the host ``verdicts_for_cves`` hook ONCE for all of them, AUDITS the
    lookup (one row carrying the engagement, the driver, the CVEs and the health map: INV-EGRESS-02), and
    writes ``build_threat_intel(...)`` on each. A feed that is down writes nothing (INV-DEPLOY-02 /
    INV-DATA-07: a degraded control is never a clean "nothing exploitable"). The host answers as soon as ANY
    feed does, and then says ``kev: False`` also when the KEV catalogue was not read. So a "no" counts only
    while the KEV feed is ``ok``; else ``kev`` is stored as ``None``, not checked.

    Once, because a feed that is down costs its whole timeout on every call and a CVE without an answer is
    never cached: asked for each finding, one CVE on forty hosts would wait forty times.

    It asks for the CVEs of every scan finding a row stands for, except those whose KEV answer its snapshot
    already has. What is known is kept, and the snapshot then bears the OLDER date: never a stale fact as
    current. Returns the findings that turned out to have a CVE in KEV.
    """

    name = "exploiteer"

    def enrich(self, db, engagement, findings) -> list[Any]:
        # Lazy imports: this module is imported by models.py for side-effect registration, so a
        # module-level import of api_pat/host/metadata risks an import cycle (host is resolved LATE
        # everywhere in this package anyway).
        from scribble import host
        from scribble.api_pat import _audit
        from scribble.metadata import build_threat_intel

        # CONSENT gate FIRST. Off -> no hook call, no egress, no audit.
        if not egress_consented(engagement):
            return []
        hook = host.verdicts_for_cves()
        if hook is None:
            return []  # exploiteer unmounted: nothing was looked up, nothing changes
        lacking = [(f, missing) for f in findings if (missing := _kev_unknown(f))]
        cves = list(dict.fromkeys(cve for _, missing in lacking for cve in missing))
        if not cves:
            return []
        feed, health = _storable(hook(cves))
        # AUDIT one row per LOOKUP (consent ON + hook called): the disclosure record INV-EGRESS-02
        # requires, and, carrying ``health``, the degraded-state signal INV-DEPLOY-02 requires.
        _audit(
            db, "threat_intel_lookup", subject_type="engagement", subject_id=engagement.id,
            after={"engagement_id": str(engagement.id), "driver": self.name, "cves": cves,
                   "cve_count": len(cves), "health": health},
        )
        # What the hook leaves out is in no feed. That too is a "no" only if the KEV catalogue was read.
        unlisted = False if health.get("kev") == "ok" else None
        said = {cve: feed[cve] for cve in cves if isinstance(feed.get(cve), dict)}
        feed = {cve: {**said.get(cve, {}), "kev": said.get(cve, {}).get("kev") or unlisted}
                for cve in cves if cve in said or unlisted is False}
        exploited = []
        for finding, missing in lacking:
            # DEGRADATION: None when no feed said anything -> the finding keeps what it has, mostly None
            # (NOT a false "no threat"); the health above already recorded the degraded state.
            snap = build_threat_intel(missing, feed, as_of=_today(), source=self.name)
            if snap is None:
                continue
            if any(rec["kev"] for rec in snap["cves"].values()):
                exploited.append(finding)
            before = finding.threat_intel
            if before:
                merged = {**before["cves"]}
                for cve, rec in snap["cves"].items():
                    merged[cve] = {**merged.get(cve, {}), **rec}
                kept = any(key not in snap["cves"].get(cve, {}) for cve, rec in merged.items() for key in rec)
                snap = {**snap, "cves": merged,
                        "as_of": min(before["as_of"], snap["as_of"]) if kept else snap["as_of"]}
            finding.threat_intel = snap
        db.flush()
        return exploited


def _kev_unknown(finding) -> list[str]:
    """The CVEs ``finding`` stands for that nobody has checked against CISA KEV yet: never asked about, or
    asked while the KEV feed was down."""
    from scribble.promote import row_cves

    known = (finding.threat_intel or {}).get("cves") or {}
    return [cve for cve in row_cves(finding) if known.get(cve, {}).get("kev") is None]


def kev_unchecked(engagement, findings) -> list[str]:
    """The CVEs of ``findings`` a page must call unchecked, each once (INV-DEPLOY-02: an outage never reads
    as "not exploited"). Empty where this board or this host does no lookups, so nobody expects one."""
    from scribble import host

    if not egress_consented(engagement) or host.verdicts_for_cves() is None:
        return []
    return list(dict.fromkeys(cve for f in findings for cve in _kev_unknown(f)))


def _lacking_detail(findings) -> list[tuple[Any, list[str]]]:
    """``(finding, CVEs)`` for each finding that stands for a CVE its ``cve_detail`` does not have."""
    from scribble.promote import row_cves

    out = []
    for finding in findings:
        known = (finding.cve_detail or {}).get("cves") or {}
        missing = [cve for cve in row_cves(finding) if cve not in known]
        if missing:
            out.append((finding, missing))
    return out


# ── CVE detail: fill what is empty, suggest beside what is not, propose a severity ───────────────────

#: The blocks a lookup can fill, each from the field of the same name.
DETAIL_BLOCKS = ("description", "remediation")


def enrich_promoted(db, engagement, findings, *, grown=(), met=(), new_parents=()) -> None:
    """Look up the CVEs of freshly promoted findings. The ONE home for "enrich on promote".
    ``grown`` are rows that were there before and now stand for a scan finding with another CVE. They get
    the evidence and a proposal, but no text: somebody may have emptied a block on purpose.
    ``met`` are all rows this promotion came across. Of those, only CVEs without a KEV answer are asked about,
    so that an outage of that feed does not hide a known-exploited CVE for good.
    ``new_parents`` are the parent cards this promotion made (see :func:`fill_new_parents`).

    Consent is checked first: without it there is no hook call, no egress and no audit row. Call it with
    flushed rows, ``findings`` that nobody has edited yet, and only once they are sure to stay."""
    from scribble.promote import row_cves

    cited = [f for f in [*findings, *grown] if row_cves(f)]
    if not egress_consented(engagement):
        return
    exploited = ThreatIntelDriver().enrich(db, engagement, list(dict.fromkeys([*cited, *met])))
    _look_up_cve_detail(db, engagement, cited)
    for finding in findings:
        if finding.cve_detail:
            _fill_empty(finding)
    for finding in dict.fromkeys([*cited, *exploited]):
        propose_severity(db, finding)
    fill_new_parents(new_parents, cited)
    db.flush()


def _look_up_cve_detail(db, engagement, findings) -> None:
    """ONE hook call for the whole promotion, so a CVE on forty hosts is asked once. Every finding gets
    the dated snapshot, including one whose source was down (see ``BoardFinding.cve_detail``). What a
    snapshot already has is kept and not asked again, so ``health`` speaks for all it lacks."""
    from scribble import host
    from scribble.api_pat import _audit
    from scribble.promote import row_cves

    hook = host.cve_details_for()
    if hook is None:
        return
    lacking = _lacking_detail(findings)
    cves = list(dict.fromkeys(cve for _, missing in lacking for cve in missing))
    if not cves:
        return
    details, health = _storable(hook(cves))
    # The disclosure record: which values left, for which engagement, and how the sources answered.
    _audit(
        db, "cve_detail_lookup", subject_type="engagement", subject_id=engagement.id,
        after={"engagement_id": str(engagement.id), "cves": cves, "health": health},
    )
    for finding, _ in lacking:
        records = {**details, **((finding.cve_detail or {}).get("cves") or {})}
        finding.cve_detail = {"as_of": _today(), "health": health, "cves": {
            cve: records[cve] for cve in row_cves(finding) if isinstance(records.get(cve), dict)}}


def fill_new_parents(parents, rows) -> None:
    """Give each parent card what the lookup found for the ``rows`` under it, by the same rule: only what
    is empty. The report prints a card's text from the parent, so text on the row alone is never read.

    It asks no source, and works from the snapshots the rows hold. Pass only parents that were just made: a
    card that was there before may have been emptied on purpose."""
    for parent in parents:
        snapshots = [r.cve_detail for r in rows if r.parent_id == parent.id and r.cve_detail]
        if not snapshots:
            continue
        cves, health = {}, {}
        for snapshot in snapshots:
            cves.update(snapshot["cves"])
            health = {**health, **snapshot["health"], **failed_sources({"health": health})}
        parent.cve_detail = {"as_of": max(s["as_of"] for s in snapshots), "health": health, "cves": cves}
        _fill_empty(parent)


def _fill_empty(finding) -> None:
    """Put the looked-up text in the blocks that hold nothing, and the links in an empty reference list.
    Whatever a template or the scanner wrote stays. The finding page shows the text beside it instead."""
    from scribble.content import schema
    from scribble.metadata import REF_SOURCE_CVE_DETAIL, merge_references

    content = dict(finding.content_json or {})
    for block, text in suggested_prose(finding.cve_detail).items():
        if not schema.has_content(content.get(block)):
            content[block] = schema.doc_from_text(text)
    finding.content_json = content
    if not finding.references:
        links = [url for rec in finding.cve_detail["cves"].values() for url in rec.get("references") or []]
        finding.references = merge_references(links, sources=(REF_SOURCE_CVE_DETAIL,))


def _literal(text: str) -> str:
    """``text`` that no renderer takes for a template. The report resolves ``{{ }}`` in a block, and nobody
    on the team wrote this text: a description may well quote ``{{7*7}}``. A zero-width space after the
    brace keeps it looking the same, and it stays there through an edit, a copy and a save to the library,
    where a mark on the node would be lost."""
    return re.sub(r"\{(?=[{%#])", "{\u200b", text)


def suggested_prose(cve_detail: dict | None) -> dict[str, str]:
    """``{block: text}`` a snapshot offers. With several CVEs, each text says which one it is about."""
    cves = (cve_detail or {}).get("cves") or {}
    out = {}
    for block in DETAIL_BLOCKS:
        texts = {cve: _literal(rec[block]) for cve, rec in cves.items() if rec.get(block)}
        if texts:
            out[block] = "\n\n".join(
                f"{cve}: {text}" if len(cves) > 1 else text for cve, text in texts.items())
    return out


def failed_sources(cve_detail: dict | None) -> dict[str, str]:
    """The sources that did not answer properly, ``{name: status}``. Empty is the only good news."""
    health = (cve_detail or {}).get("health") or {}
    return {name: status for name, status in health.items() if status != "ok"}


def propose_severity(db, finding) -> EnrichmentProposal | None:
    """Propose the severity the evidence argues for: the worst CVSS band of the finding's CVEs, and at
    least High when one of them is known to be exploited (CISA KEV). Never applies it, and ``propose``
    drops anything that would not raise the finding.

    A row can come here again, when a scan finds another CVE on it. Then an open proposal makes way for the
    new one, which has all its evidence, and a reason somebody dismissed is not brought up again."""
    told = db.execute(
        select(EnrichmentProposal.reason, EnrichmentProposal.status).where(
            EnrichmentProposal.engagement_id == finding.engagement_id,
            EnrichmentProposal.finding_id == _subject_id(finding),
        )
    ).all()
    still_open = " ".join(reason for reason, status in told if status == EnrichmentStatus.pending)
    dismissed = " ".join(reason for reason, status in told if status == EnrichmentStatus.rejected)

    def settled(why: str) -> bool:
        return why in dismissed and why not in still_open

    case: list[tuple[Severity, str, str]] = []  # (severity, why, source)
    for cve, rec in ((finding.cve_detail or {}).get("cves") or {}).items():
        band = severity_from_cvss(rec.get("cvss_score"))
        why = f"{cve} has CVSS {rec['cvss_score']} ({band.value})." if band is not None else ""
        if band is not None and not settled(why):
            case.append((band, why, rec.get("source")))
    for cve, rec in ((finding.threat_intel or {}).get("cves") or {}).items():
        why = f"{cve} is exploited in the wild (CISA KEV), so at least high."
        if rec.get("kev") and not settled(why):
            case.append((Severity.high, why, "cisa-kev"))
            break
    if not case:
        return None
    worst = max(case, key=lambda c: _ORDER[c[0]])
    why = [worst] + [c for c in case if c[2] == "cisa-kev" and c is not worst]
    if is_promotion(_severity(finding), worst[0]):
        drop_pending(db, finding.engagement_id, finding=finding)
    return propose(
        db, finding_id=_subject_id(finding), engagement_id=finding.engagement_id, current=_severity(finding),
        suggested=worst[0], reason=" ".join(c[1] for c in why),
        source=", ".join(dict.fromkeys(str(c[2]) for c in why)),
    )
