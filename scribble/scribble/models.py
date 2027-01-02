"""Scribble data model (SQLAlchemy 2.0 declarative).

See PLAN.md §4. Field shapes align with Lotek's ``Client`` / ``Finding`` / ``Asset`` / ``Tag`` so the
package can mount into Lotek and reconcile at the port checkpoint. This module is a FROZEN CONTRACT for
Sprint 0 — feature workstreams build against these tables; schema changes go through the driver.

Content-bearing columns (``content_json``) hold ProseMirror/TipTap JSON keyed by block name
(see ``scribble.content.schema``); ``content_html`` caches the sanitized rendered HTML.
"""

from __future__ import annotations

import uuid
from datetime import date

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    Enum,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from scribble.db import Base, ScribbleUuid, SoftHostId, TimestampMixin
from scribble.enums import (
    ArtifactKind,
    ArtifactPlacement,
    ChainQuality,
    ChecklistKind,
    Confidence,
    FindingStatus,
    OrderMode,
    ReportFormat,
    RetestOutcome,
    Severity,
    VariableScope,
    VariableType,
)

# The partial-unique index that makes "one scan finding pours into a report board at most once" a
# DATABASE rule instead of a Python one (ext#257). Named once, here, because two other places must spell
# it identically: ``BoardFinding.__table_args__`` below (which is what a fresh database actually gets --
# see the comment there) and ``promote.is_promote_dedup_conflict``, which recognises the violation by
# name to decide whether a lost race is retryable. The alembic revision that retrofits it onto an
# existing database (``a1b7c3e05d94``) deliberately repeats the literal rather than importing this: a
# migration is pinned to the schema as it was, and must not shift when a model constant is renamed.
PROMOTE_DEDUP_INDEX = "uq_scribble_findings_engagement_source"

# The sibling partial-unique index for the lotek#656 coverage note (ext#258). The note descends from no
# scan finding, so its ``source_finding_id`` is NULL and ``PROMOTE_DEDUP_INDEX`` above (partial on
# non-null ``source_finding_id``) deliberately does not see it -- which left the note's own dedup a bare
# read-then-write that two concurrent acknowledged promotions could both pass, doubling the note in the
# deliverable. The durable identity is ``(engagement_id, source_job_id)``: the note's TITLE is a rendered
# string, not an identity, and an operator may legitimately author two findings with the same title. Same
# three-places rule as above (``__table_args__``, ``coverage.is_coverage_note_dedup_conflict``, and the
# alembic revision ``f3b8c1e07a92`` that repeats the literal).
COVERAGE_NOTE_DEDUP_INDEX = "uq_scribble_findings_engagement_job"

# --------------------------------------------------------------------------- clients & engagements


class Client(Base, TimestampMixin):
    """A customer org. Aligns with Lotek's minimal ``Client`` (id, name).

    Used as the DEFAULT client model standalone (see ``scribble.deps.client_model``); when mounted with
    a host ``client_model`` injected (e.g. Lotek's own ``Client``), new engagements are created against
    the host's table instead and this table stays empty (docs/LOTEK_ADOPTION.md §3.1). No ``engagements``
    back-reference: ``ReportBoard.client_id`` is a soft reference resolved at read time, not a static FK
    (see ``ReportBoard.resolve_client``), because a fixed relationship can't join to "whichever client
    model is mounted right now".
    """

    __tablename__ = "scribble_clients"

    id: Mapped[uuid.UUID] = mapped_column(ScribbleUuid, primary_key=True, default=uuid.uuid7)
    name: Mapped[str] = mapped_column(String(255), unique=True)


class ReportBoard(Base, TimestampMixin):
    """One assessment container. Many per client, concurrent (incl. same client)."""

    __tablename__ = "scribble_report_boards"
    # A report board is 1:1 with a CORE engagement (lotek#914): two "TeamsPlus" boards on one core
    # engagement is the prod outage this prevents. ``api_pat.scribble_create_engagement``'s
    # resolve-or-create leans on it, and a machine caller racing the UI's create path is exactly the
    # defect -- a Python check cannot close that window, only the database can, so the rule lives here.
    #
    # PARTIAL, on non-null ``core_engagement_id`` only: a standalone board carries NULL there and many
    # share a database, so a total unique index would refuse them. (Both backends treat NULL keys as
    # distinct in a UNIQUE index anyway -- the WHERE is about index size and stating the rule out loud.)
    #
    # Declared on the MODEL, not only in the alembic revision that builds it on existing databases
    # (d1e2f3a4b5c6): ``db.run_migrations`` builds a FRESH database with ``Base.metadata.create_all``
    # and stamps head WITHOUT replaying the chain, so a migration-only index is missing from every new
    # deployment and every unit test (ext#259). Same reasoning as ``BoardFinding.__table_args__``.
    __table_args__ = (
        Index(
            "uq_scribble_report_board_core_engagement",
            "core_engagement_id",
            unique=True,
            postgresql_where=text("core_engagement_id IS NOT NULL"),
            sqlite_where=text("core_engagement_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(ScribbleUuid, primary_key=True, default=uuid.uuid7)
    # Soft reference, NOT a foreign key (docs/LOTEK_ADOPTION.md §3.1): may point at ``scribble_clients``
    # (standalone) or the host's own client table (mounted, e.g. Lotek's ``clients``) -- a static FK/
    # relationship can only target one table, so resolution goes through ``scribble.deps.client_model``
    # at read/write time instead (see ``resolve_client`` below). Same pattern as
    # ``BoardFinding.asset_id`` below.
    #
    # Schema-history note: ``scribble.db.create_all`` is additive-only (``Base.metadata.create_all``) --
    # it does not retrofit a table that already exists on disk. A ``scribble_report_boards`` table created
    # by a PRE-existing checkout (which had ``client_id`` as a real FK to ``scribble_clients.id``) keeps
    # that FK constraint physically in its SQLite schema until the table is rebuilt; only a freshly
    # created database picks up the new (FK-less) column. There is no migration framework in this repo
    # (no alembic, no ``scribble/migrations.py``) to retrofit an existing file automatically -- drop/
    # recreate the local dev DB (e.g. ``instance/scribble.db``) if you hit a stale constraint.
    #
    # ``SoftHostId`` (scribble.db), not a plain ``Integer``: the host id this points at may be a sequential
    # int (standalone/legacy) or a ``uuid.UUID`` (Lotek v2's UUIDv7 PKs) -- see SoftHostId's docstring for
    # the round-trip + Postgres-retrofit caveat.
    client_id: Mapped[int | uuid.UUID | None] = mapped_column(SoftHostId)
    name: Mapped[str] = mapped_column(String(255))
    scope_type: Mapped[str] = mapped_column(String(64), default="external")
    company_name: Mapped[str | None] = mapped_column(String(255))  # {{COMPANY_NAME}} default
    # Operator override for the report's Assessor line. Empty -> the renderer derives the name(s) of the
    # source-scan owners ({{ASSESSOR}}, "Assessment Team" when several); set -> this wins, so the operator
    # controls what the client sees and freezes it against later job changes. Mirrors company_name.
    assessor: Mapped[str | None] = mapped_column(String(255))
    start_date: Mapped[date | None] = mapped_column(Date)
    end_date: Mapped[date | None] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(32), default="in_progress")
    guid: Mapped[str | None] = mapped_column(String(64), unique=True)
    # Soft ref (#49) to the CORE engagement id core handed back from ``POST /api/v1/engagements``
    # (a UUIDv7 in Lotek v2, a sequential int on older/standalone hosts) -- lets a PAT caller that only
    # holds the core id address this scribble engagement without first discovering its own integer PK.
    # No FK (same soft-ref pattern as ``client_id``/``owner_id`` above): the host may not even be Lotek.
    # ``index=True`` here is the plain lookup index; the 1:1 UNIQUE rule is the partial
    # ``uq_scribble_report_board_core_engagement`` in ``__table_args__`` above (ext#259). On a
    # PRE-existing table, ``scribble.db.create_all``'s additive path can retrofit the plain index but
    # not the UNIQUE one -- the alembic revision d1e2f3a4b5c6 does that for existing deployments.
    core_engagement_id: Mapped[int | uuid.UUID | None] = mapped_column(SoftHostId, nullable=True, index=True)
    distribution_list: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[str | None] = mapped_column(String(128))
    # Ownership attribution: the host user id who created this engagement (SOFT ref to the host's users
    # table — no FK; None standalone). Tracked for admin oversight/attribution ONLY — engagements stay
    # team-shared (every operator can view/edit/collaborate), so this is NOT an access gate. See
    # docs/LOTEK_ADOPTION.md §4. ``SoftHostId``, not ``Integer`` -- same int-or-UUID host id shape as
    # ``client_id`` above.
    owner_id: Mapped[int | uuid.UUID | None] = mapped_column(SoftHostId, nullable=True, index=True)
    # lotek#620: manual override of the report's COMPUTED overall risk band. NULL = no override (the
    # computed ``risk_rating`` ladder stands). When set it is an AUTHORED judgement layered on top of the
    # computed band — the renderers show it AS the headline with an "assessor-adjusted" marker plus the
    # original computed band, never a silent replacement. ``risk_override_rationale`` is required non-empty
    # whenever ``risk_override`` is set (enforced at the write seam, api_pat.py); both clear together.
    risk_override: Mapped[Severity | None] = mapped_column(Enum(Severity), nullable=True)
    risk_override_rationale: Mapped[str | None] = mapped_column(Text)
    # lotek#623: AUTHORED strategic (longer-horizon) recommendations — an ordered JSON list of plain-text
    # items, each rendered as one entry in the report's Strategic Recommendations section. NULL/[] => no
    # section (byte-identical to before this field existed). Unlike a finding these are engagement-level
    # prose with NO per-item report-disposition; the whole list IS the deliverable. Nullable so the
    # additive migration needs no cross-DB server_default — every read coerces None via
    # ``normalize_strategic_recommendations``.
    strategic_recommendations: Mapped[list | None] = mapped_column(JSON, nullable=True, default=list)
    # lotek#642: per-engagement egress consent for threat_intel (KEV/EPSS) lookups. Default OFF — a
    # finding's CVEs never leave the box to a third-party feed unless this is EXPLICITLY enabled for the
    # engagement, and it is FORCED OFF for internal engagements (INV-EGRESS-02). Read ONLY through
    # ``scribble.enrichment.egress_consented`` (the single consent predicate), never inline. Additive:
    # the alembic migration backfills existing rows ``false`` via server_default; the create_all path
    # adds a plain column (existing rows NULL, read as OFF).
    threat_intel_egress_consent: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # Per-report SECTION ORDER + on/off: an ordered JSON list ``[{"key": <block>, "enabled": bool}, ...]``
    # whose keys are ``reporting.layouts.BLOCK_KEYS``. NULL => the default composition (every section,
    # standard order, all enabled except the opt-in ``activity_log``) — byte-identical to before this field
    # existed. This is the ONE persisted home for report section composition; the ephemeral ``?layout=``
    # preset only seeds/previews it. Resolved for BOTH renderers via ``layouts.resolve_section_order``
    # (unknown keys dropped, any missing block appended disabled, dups collapsed), so the HTML preview and
    # the DOCX/PDF deliverable render the SAME order. Additive + nullable: the migration adds a plain
    # column, create_all adds it too, and every read coerces None to the default.
    section_order: Mapped[list | None] = mapped_column(JSON, nullable=True, default=None)
    # Cover LOGO: which library logo (ScribbleReportLogo) this report's cover shows. NULL = the stock lotek
    # mark (report_templates/lotek_mark.png). One library + per-report pick (#Q3); an operator picks among
    # the logos of the clients they may see. ON DELETE SET NULL so removing a library logo falls reports
    # back to the default rather than dangling.
    cover_logo_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("scribble_report_logos.id", ondelete="SET NULL"), nullable=True
    )
    # Editable STANDING PROSE overrides (#Q4). NULL = the generated standing text — the methodology phases,
    # and the standing scope-and-limitations statement; a value REPLACES it for THIS report only. Operators
    # edit these from the engagement page (Reset-to-standard clears the column; Rephrase-with-AI is offered
    # only when the host provides an AI hook). Free operator text, escaped at render.
    methodology_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    scope_limitations_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    # #470 no-findings report mode: two more editable standing-prose overrides, same posture as the pair
    # above. ``goals_text`` NULL = the generated standing Goals default (always rendered when the ``goals``
    # block is enabled); a value replaces it. ``strengths_text`` NULL = NO Identified Strengths section at
    # all (the block omits when empty, like Strategic Recommendations) — the renderer cannot invent a
    # strength, and the issue says to omit the section when scope was too limited to praise. Both only
    # render inside the ``no-findings`` Layout (OFF by default everywhere else), so every other report is
    # byte-identical to before these columns existed. Free operator text, escaped at render.
    goals_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    strengths_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    # ext#106: this engagement's chosen report Theme NAME. NULL = inherit the install default
    # (``ScribbleSettings.default_report_theme``) -- which is why it sits exactly where that default does
    # in ``report_html_api._selected_theme``'s precedence, overriding it per-engagement. The picker UI is
    # Tier B; the COLUMN lands now because the sibling snapshot below cannot be retrofitted. Additive +
    # nullable: create_all adds a plain column, every read coerces None to "inherit".
    report_theme: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # ext#106: the resolved Theme payload FROZEN at first delivery (the first themed export -- html/zip).
    # A self-contained JSON snapshot of the Tokens, Marks and stamp actually rendered, referencing no
    # external Theme, so a delivered report re-renders identically after the install default / override
    # row / reader preference / ``?theme=`` changes underneath it, AND still renders if the Theme it came
    # from is later uninstalled (it falls closed to this payload). Written once and then WINS over every
    # mutable input for this engagement -- a signed deliverable's branding must not drift from the copy in
    # the client's hands. Immutable here; re-snapshot-with-audit is Tier B. Serialized/read through
    # ``reporting.theme_registry.freeze_resolved_theme`` / ``thaw_resolved_theme``; ``build_theme_assets``
    # re-validates the thawed tokens + re-vets the Mark at the render boundary, so a tampered row still
    # degrades rather than injecting. Additive + nullable: create_all adds a plain column, None reads as
    # "not yet delivered" (resolve live).
    report_theme_snapshot: Mapped[dict | None] = mapped_column(JSON, nullable=True, default=None)

    groups: Mapped[list[FindingGroup]] = relationship(
        back_populates="engagement", cascade="all, delete-orphan", order_by="FindingGroup.order_index"
    )
    findings: Mapped[list[BoardFinding]] = relationship(
        back_populates="engagement", cascade="all, delete-orphan"
    )
    artifacts: Mapped[list[Artifact]] = relationship(
        back_populates="engagement", cascade="all, delete-orphan"
    )
    variable_values: Mapped[list[VariableValue]] = relationship(
        back_populates="engagement", cascade="all, delete-orphan"
    )
    checklists: Mapped[list[EngagementChecklist]] = relationship(
        back_populates="engagement", cascade="all, delete-orphan"
    )
    diagrams: Mapped[list[EngagementDiagram]] = relationship(
        back_populates="engagement",
        cascade="all, delete-orphan",
        order_by="EngagementDiagram.order_index",
    )
    chains: Mapped[list[AttackChain]] = relationship(
        back_populates="engagement",
        cascade="all, delete-orphan",
        order_by="AttackChain.order_index",
    )

    def resolve_client(self, session):
        """Load this engagement's client through the currently-mounted client model, or ``None``.

        Replaces the old ``ReportBoard.client`` relationship, which required a static FK to a single
        table. ``client_id`` is a soft reference that may point at ``scribble_clients`` (standalone) or
        the host's client table (mounted) -- which one is live is only known via
        ``scribble.deps.client_model()`` at call time, so this does a plain ``session.get`` against
        whatever that resolves to instead of a relationship traversal.
        """
        if self.client_id is None:
            return None
        from scribble.deps import client_model  # local import: avoids a models.py <-> deps.py cycle

        return session.get(client_model(), self.client_id)


def normalize_strategic_recommendations(value) -> list[str]:
    """Coerce a raw ``strategic_recommendations`` value (a stored JSON column, a PATCH body list, or the
    None of a legacy row) into a clean ``list[str]``: whitespace-stripped, blanks and non-strings dropped,
    order preserved. The SINGLE home for this rule (lotek#623) — every write seam (``api_pat``,
    ``engagement_ui``) stores through it and every read seam (``reporting.context``) reads through it, so
    the stored shape and the rendered shape can never drift. Idempotent."""
    if not isinstance(value, list):
        return []
    out: list[str] = []
    for item in value:
        if isinstance(item, str) and item.strip():
            out.append(item.strip())
    return out


# --------------------------------------------------------------------------- grouping (report sections)


class AssessmentType(Base, TimestampMixin):
    """User-managed lookup (Internal / External / Web App / Device-Mobile / your own). NOT hardcoded."""

    __tablename__ = "scribble_assessment_types"

    id: Mapped[uuid.UUID] = mapped_column(ScribbleUuid, primary_key=True, default=uuid.uuid7)
    name: Mapped[str] = mapped_column(String(128), unique=True)
    slug: Mapped[str] = mapped_column(String(128), unique=True)
    color: Mapped[str | None] = mapped_column(String(16))
    default_order: Mapped[int] = mapped_column(Integer, default=0)
    active: Mapped[bool] = mapped_column(Boolean, default=True)


class FindingGroup(Base, TimestampMixin):
    """A report section within an engagement (one per assessment type present). Drag-orderable;
    carries its child findings when reordered."""

    __tablename__ = "scribble_finding_groups"

    id: Mapped[uuid.UUID] = mapped_column(ScribbleUuid, primary_key=True, default=uuid.uuid7)
    engagement_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("scribble_report_boards.id"))
    assessment_type_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("scribble_assessment_types.id"))
    name: Mapped[str] = mapped_column(String(128))
    order_index: Mapped[int] = mapped_column(Integer, default=0)
    order_mode: Mapped[OrderMode] = mapped_column(Enum(OrderMode), default=OrderMode.auto_severity)
    include_in_report: Mapped[bool] = mapped_column(Boolean, default=True)
    # True when the ADOPT path created this section (``findings_service._find_or_create_section``), i.e.
    # nobody chose it: it is the External/Internal bucket `auto_section_job_findings` pours a job into.
    #
    # It exists for exactly one decision (ext#402): a destructive un-adopt may remove a section THAT this
    # adopt created once the delete leaves it EMPTY -- otherwise every such destroy leaves a stale empty
    # "External" card on the board -- and must never remove a section a person authored, nor one that
    # still holds findings. Nothing else reads it; it is provenance, not policy. Same shape as
    # ``VulnerabilityTemplate.machine_authored`` above, and the same distinction: no existing column
    # separates the two cases (a human's "Report section type" select sets ``assessment_type_id`` as
    # well), so provenance has to be RECORDED, not inferred from the name or the assessment type.
    # Deliberately NOT set by the UI's create-group route or by the PAT API's: both name a section
    # a caller asked for, and "do not delete a manually authored section silently" covers them.
    # It is CLEARED (ext#402, Plague r2) by both `update_group` surfaces -- a person renaming this
    # section, or deciding whether it renders in the client report, has authored it, so the destroy
    # must leave it alone. Any human edit clears it; the "is this still the machine's" signal cannot
    # be derived from a field value (`place_finding` flips `order_mode` to manual for machine
    # placements too), which is why the clearing lives in the routes, not in a predicate here.
    machine_authored: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # #470: what was tried in THIS section and why nothing was found. Renders under "No findings in this
    # section." only while the section has no report-visible finding. NULL = that sentence alone.
    no_findings_text: Mapped[str | None] = mapped_column(Text, nullable=True)

    engagement: Mapped[ReportBoard] = relationship(back_populates="groups")
    assessment_type: Mapped[AssessmentType | None] = relationship()
    findings: Mapped[list[BoardFinding]] = relationship(
        back_populates="group", order_by="BoardFinding.order_index"
    )


# --------------------------------------------------------------------------- vulnerability library


class VulnerabilityTemplate(Base, TimestampMixin):
    """Reusable finding write-up (FACTION ``DefaultVulnerability``). Content carries {{VARIABLES}}."""

    __tablename__ = "scribble_vuln_templates"

    id: Mapped[uuid.UUID] = mapped_column(ScribbleUuid, primary_key=True, default=uuid.uuid7)
    name: Mapped[str] = mapped_column(String(512))
    category: Mapped[str | None] = mapped_column(String(255))
    default_severity: Mapped[Severity] = mapped_column(Enum(Severity), default=Severity.medium)
    cvss_score: Mapped[float | None] = mapped_column(Float)
    cvss_vector: Mapped[str | None] = mapped_column(String(255))
    content_json: Mapped[dict] = mapped_column(JSON, default=dict)  # {block_name: prosemirror_doc}
    content_html: Mapped[dict] = mapped_column(JSON, default=dict)  # {block_name: cached_html}
    references: Mapped[list] = mapped_column(JSON, default=list)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    # True when the row was authored over the PAT/machine API rather than by a human in the library UI.
    #
    # The template library is a SINGLE, SHARED, tenant-free table, and `BoardFinding.from_template`
    # copies `content_json` VERBATIM into a client-facing finding. `promote.py` instantiates templates
    # AUTOMATICALLY whenever a `ScribbleVulnMap` rule matches — no human chooses that. Since a
    # write-scoped PAT can already install a global vuln-map rule, letting an agent also author the
    # CONTENT would mean agent-written prose could land in ANOTHER tenant's deliverable with nobody ever
    # reading it. That is the outward-effect class this platform keeps human-gated (INV-EXT-02).
    #
    # So machine-authored templates are excluded from AUTOMATIC resolution (`resolve_vuln_template`),
    # while remaining explicitly instantiable by id — an act performed by a caller who already holds
    # access to the destination engagement, against a template they named. Authoring stays available to
    # agents; silent cross-tenant adoption does not.
    machine_authored: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # The CVEs this write-up is about (``CVE-YYYY-NNNN``, normalized). Promotion matches a finding's CVE
    # here BEFORE it consults ``ScribbleVulnMap`` -- see ``promote._matched_template``. Nullable: a row
    # from before this column reads NULL, so every read uses ``template.cve_ids or []``.
    cve_ids: Mapped[list] = mapped_column(JSON, default=list, nullable=True)

    tags: Mapped[list[Tag]] = relationship(secondary="scribble_template_tags")


class ScribbleVulnMap(Base, TimestampMixin):
    """Maps a promoted lotek scan finding's (source, title, dedupe_key) signature to a library
    ``VulnerabilityTemplate`` so the promote step auto-selects the right write-up instead of bridging
    the raw finding verbatim.

    Formerly lotek core's ``VulnMap`` (``vuln_template_map``, a soft/no-FK reference because Scribble
    was an optional extension that might not be mounted). Now that promotion is entirely Scribble's own
    concern -- the host only ever hands over neutral ``FindingDTO``s (see ``src/app/host_contract.py``)
    -- this table lives here instead, with a REAL foreign key: Scribble always has its own
    ``scribble_vuln_templates`` table by definition. Resolution is most-specific-first: ``dedupe_prefix``
    (prefix of the lotek finding's ``dedupe_key``) beats ``source`` + ``title_pattern`` (glob on the
    finding's ``title``) beats ``tag`` (one of the finding's ``facts['tags']``, e.g. nuclei's own
    ``sqli``/``lfi``/``xss`` classification) beats ``cwe_id`` (the finding's ``facts['cwe']``) beats
    ``source`` alone -- see ``scribble/promote.py::resolve_vuln_template``. ``tag``/``cwe_id`` exist
    because a per-``dedupe_prefix`` row per nuclei template would be thousands of brittle rows; the
    tag IS the tool's classification, so ~15 tag rows cover ~5000 nuclei templates and a NEW template
    inherits its tag's mapping with no edit here.
    """

    __tablename__ = "scribble_vuln_map"

    id: Mapped[uuid.UUID] = mapped_column(ScribbleUuid, primary_key=True, default=uuid.uuid7)
    source: Mapped[str | None] = mapped_column(String(40), nullable=True, index=True)
    title_pattern: Mapped[str | None] = mapped_column(String(255), nullable=True)
    dedupe_prefix: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    # A finding fact classification: ``tag`` matches ONE of ``facts['tags']`` (nuclei tags), ``cwe_id``
    # matches ``facts['cwe']`` (e.g. "CWE-89"). Both are coarser than dedupe_prefix/title and sit below
    # them in precedence; see ``resolve_vuln_template``.
    tag: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    cwe_id: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    template_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("scribble_vuln_templates.id"), nullable=False)
    created_by: Mapped[str | None] = mapped_column(String(80), nullable=True)


class BoardFinding(Base, TimestampMixin):
    """A finding instance in an engagement (FACTION ``Vulnerability``). Editable copy of a template;
    keeps a nullable link back to the template it came from. Field names mirror Lotek's ``Finding``."""

    __tablename__ = "scribble_findings"
    # ONE scan finding pours into a report board AT MOST ONCE (ext#257). ``promote.promote_job`` dedups
    # by reading ``engagement.findings`` into a Python set and then inserting, which two CONCURRENT
    # promotions of the same job -- a double-clicked "Add to report", a client retry, the browser and the
    # machine API at once -- both pass before either commits, doubling every finding in the deliverable.
    # A Python check cannot close that window; only the database can, so the rule lives here.
    #
    # PARTIAL, on non-null ``source_finding_id`` only. Author-written findings, synthesized parent
    # write-ups and the #656 coverage note all legitimately carry NULL there and many share an
    # engagement, so a total unique index would refuse them. (Both backends already treat NULL keys as
    # distinct in a UNIQUE index, so the WHERE clause is about index SIZE and stating the rule out loud,
    # not about correctness -- but say it anyway: a reader should not have to know that NULL rule to see
    # that authored findings are exempt.)
    #
    # Declared on the MODEL, not only in the alembic revision that builds it on existing databases
    # (a1b7c3e05d94): ``db.run_migrations`` builds a FRESH database with ``Base.metadata.create_all`` and
    # stamps head WITHOUT replaying the chain, so a migration-only index would be missing from every new
    # deployment and every unit test. Its sibling ``uq_scribble_report_board_core_engagement`` is
    # declared the same way on ``ReportBoard.__table_args__`` for exactly that reason (ext#259).
    __table_args__ = (
        Index(
            PROMOTE_DEDUP_INDEX,
            "engagement_id",
            "source_finding_id",
            unique=True,
            postgresql_where=text("source_finding_id IS NOT NULL"),
            sqlite_where=text("source_finding_id IS NOT NULL"),
        ),
        # The coverage note's durable dedup, partial on non-null ``source_job_id`` for the SAME reason the
        # sibling above is partial on ``source_finding_id``: only the #656 coverage note carries a job id,
        # every other row (authored, promoted, parent write-up) has NULL here and many share an engagement.
        Index(
            COVERAGE_NOTE_DEDUP_INDEX,
            "engagement_id",
            "source_job_id",
            unique=True,
            postgresql_where=text("source_job_id IS NOT NULL"),
            sqlite_where=text("source_job_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(ScribbleUuid, primary_key=True, default=uuid.uuid7)
    engagement_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("scribble_report_boards.id"))
    group_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("scribble_finding_groups.id"))
    template_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("scribble_vuln_templates.id"))
    # Soft reference (NOT a foreign key -- mirrors ``asset_id`` below) to a host Lotek ``Finding.id``,
    # set by ``from_lotek_finding`` when promoting a scan finding. Lets the promote flow dedup (has this
    # Lotek finding already been promoted into this engagement?) without a cross-table FK, since a
    # standalone Scribble has no Lotek ``Finding`` table to reference at all.
    # ``SoftHostId``, NOT ``Integer``: a host ``Finding.id`` is a sequential int on a legacy/standalone
    # host but a ``uuid.UUID`` on Lotek v2 (UUIDv7 PKs). Declared ``Integer``, promoting a v2 finding
    # raises `(psycopg.errors.CannotCoerce) cannot cast type uuid to integer` on INSERT — the exact
    # red-path INV-INTEGRITY-03 describes. It went unnoticed because SQLite accepts the value silently;
    # only real Postgres refuses it. Any column holding a CORE id must use SoftHostId (see its docstring).
    source_finding_id: Mapped[int | uuid.UUID | None] = mapped_column(
        SoftHostId, nullable=True, index=True
    )
    # The host job id this row is the #656 coverage note FOR (ext#258). The durable dedup key for the
    # note, which has no ``source_finding_id`` to key on. Plain ``String``, NOT ``SoftHostId`` like the
    # host-id columns around it: this is only ever compared against the raw job_id string the promote
    # route carries in its URL path, and ``SoftHostId`` would round-trip a digit id back as an ``int``,
    # so ``finding.source_job_id == job_id`` (str) would silently stop matching. NULL on every row that is
    # not a coverage note -- the partial unique index above is partial precisely so those stay legal.
    source_job_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Self-referential nesting: a PARENT finding groups instances of the same vuln TYPE (the resolved
    # vuln-DB template, else a source/title signature) as CHILDREN. Set by promotion aggregation;
    # adjustable by drag-to-nest on the board. Children are queried WHERE parent_id = id (no ORM
    # relationship, to keep the self-ref config trivial and robust).
    parent_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("scribble_findings.id"), nullable=True)

    # TEXT, not VARCHAR(512): the operator types this on the finding-detail form and nothing bounds it
    # there. (Core's Finding.title is String(255), so the promotion path could not overflow 512 on its
    # own; the surface that can is the form.) A title is evidence, so widening beats clipping it.
    title: Mapped[str] = mapped_column(Text)
    category: Mapped[str | None] = mapped_column(String(255))
    severity: Mapped[Severity] = mapped_column(Enum(Severity), default=Severity.medium)
    confidence: Mapped[Confidence] = mapped_column(Enum(Confidence), default=Confidence.medium)
    cvss_score: Mapped[float | None] = mapped_column(Float)
    cvss_vector: Mapped[str | None] = mapped_column(String(255))
    status: Mapped[FindingStatus] = mapped_column(Enum(FindingStatus), default=FindingStatus.new)

    content_json: Mapped[dict] = mapped_column(JSON, default=dict)
    content_html: Mapped[dict] = mapped_column(JSON, default=dict)

    order_index: Mapped[int] = mapped_column(Integer, default=0)  # within its group
    include_in_report: Mapped[bool] = mapped_column(Boolean, default=True)

    # Per-finding target context that feeds {{TARGET_*}} variables.
    target_host: Mapped[str | None] = mapped_column(String(255))
    target_port: Mapped[str | None] = mapped_column(String(16))
    # TEXT, not VARCHAR(1024): a promoted finding's URL is evidence, and a tool can report one that
    # exceeds 1024 chars (dalfox emits a comma-joined pair from a crawl). Postgres rejected the UPDATE with
    # StringDataRightTruncation and the whole adopt returned 500 (lotek-extensions#402); SQLite hid it.
    target_url: Mapped[str | None] = mapped_column(Text)
    # Optional link to a host ``Asset`` when mounted — ``SoftHostId`` for the SAME reason as
    # ``source_finding_id`` above: a v2 host Asset id is a UUID, and an Integer column cannot hold it.
    asset_id: Mapped[int | uuid.UUID | None] = mapped_column(SoftHostId, nullable=True)

    analyst_notes: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[str | None] = mapped_column(String(128))

    # Report-variable overlay for THIS finding: {"AFFECTED": "…", "DOMAIN": "…", …}. Filled by the
    # promote step from the host's FindingDTO.facts (scribble/facts.py) and by deterministic group-fact
    # synthesis for a PARENT; applied at render as build_full_context(extra=…) so {{TOKENS}} in the
    # vuln-DB write-up resolve. The token VOCABULARY lives here, in the reporter — the host only ever
    # emits neutral facts. Additive column (``scribble.db.create_all`` retrofits it with ``ALTER TABLE
    # ADD COLUMN`` on an existing DB), so a row created before this column existed reads NULL -- every
    # read site uses ``finding.variables or {}``, never this column bare.
    variables: Mapped[dict] = mapped_column(JSON, default=dict, nullable=True)

    # The FULL source scan ``FindingDTO`` (``host_contract.FindingDTO``) captured VERBATIM at promote
    # time -- what makes ``BoardFinding`` a LOSSLESS SUPERSET of the scan finding (map #616 / #617).
    # Every DTO field is representable here even when it has no typed column, and it preserves the source
    # finding's own title/severity/prose on the TEMPLATE-MATCH path (where ``from_template`` builds the
    # row from the library template and would otherwise discard them). Written by ``promote.py`` via
    # ``scribble.dispositions.snapshot_source_facts``; the per-field contract (typed column vs
    # snapshot-only vs reasoned drop, plus the origin/operator axes) lives in ``scribble/dispositions.py``
    # and is pinned by ``tests/test_finding_dto_disposition_drift.py``. Refreshed on re-promote (source
    # truth); typed columns are fill-NULL-only and never clobber an operator edit (#617 Q5). Additive,
    # nullable (``scribble.db`` alembic revision f4c9a1b2e370): a row promoted before this column existed
    # reads NULL -- every read uses ``finding.source_facts or {}``, never this column bare.
    source_facts: Mapped[dict] = mapped_column(JSON, default=dict, nullable=True)

    # Every scan finding this row stands for, ``[{"title": …, "cves": ["CVE-…"]}]``, the one that made it
    # first. Two findings on one host that resolve to one template share a row, and ``source_facts`` keeps
    # only the last of them: without this, a repeat scan whose template has changed since could not find the
    # row. Written by ``promote.py`` alone. NULL on a row from before the column: read it through
    # ``promote.observations``, never bare.
    observed_as: Mapped[list | None] = mapped_column(JSON, nullable=True)

    # Structured references (#624): a JSON list of ``{label, url, source, suppressed}`` VALUE OBJECTS (not
    # a child entity -- references have no lifecycle/evidence of their own). Promote UNIONS the matched
    # library template's ``references`` + the scan ``DTO.references``, deduped by normalized url,
    # source-tagged (``template``/``scan``/``author``); an operator may add/edit/suppress per reference
    # (origin ``author``). The renderer shows non-suppressed refs as labeled links, omit-when-empty;
    # ``source`` is stored but hidden by default. Additive + nullable (``scribble.db`` alembic revision
    # a7d2c4e6f810 / create_all retrofit): a row promoted before this column existed reads NULL, and every
    # read uses ``finding.references or []``. Fill-NULL-only re-promote (#617 Q5) never clobbers an edit.
    references: Mapped[list] = mapped_column(JSON, default=list, nullable=True)

    # Per-section report suppression (report composition control): a JSON list of SECTION KEYS the
    # operator chose to OMIT from the rendered deliverable for THIS finding, even though the content
    # exists. Vocabulary: content blocks (``description``/``remediation``/``details``/``reproduction``)
    # + the derived/structural sections (``affected_assets``/``evidence``/``references``). Honored in ONE
    # place — ``build_report_context`` makes a suppressed section's data ABSENT — so every renderer
    # (html/docx/csv/json) skips it by the same "best-effort fill, skip what isn't there" path it already
    # uses for an empty field; no renderer branches on this column. Distinct from ``include_in_report``
    # (the whole-finding veto) and per-host suppression (a CHILD row's own ``include_in_report``).
    # Additive + nullable (alembic revision b2e4f6a8c1d3 / create_all retrofit): a row created before this
    # column reads NULL, and every read uses ``finding.suppressed_sections or []``.
    suppressed_sections: Mapped[list] = mapped_column(JSON, default=list, nullable=True)

    # Structured finding metadata (#625). All additive + defaulted so an UNENRICHED render is
    # byte-identical to today (omit-when-empty everywhere). ``category`` above is a free-text human label
    # and is untouched -- these are the STRUCTURED classification, added ALONGSIDE it, never repurposing it.
    #
    # Tier A -- intrinsic classification, typed id lists (empty-default). Promote seeds ``cve_ids`` from
    # the scalar ``DTO.cve`` (a list, since a finding routinely maps to >=1 CVE and it is the join key for
    # threat-intel) and ``cwe_ids`` from ``DTO.facts["cwe"]`` (no DTO widening -- ``facts`` is part of the
    # frozen #617 boundary); ``owasp_categories`` is DERIVED from ``cwe_ids`` via a static offline
    # CWE->OWASP-Top-10-2021 map (``scribble.metadata``). All normalized + deduped; author-editable.
    cve_ids: Mapped[list] = mapped_column(JSON, default=list, nullable=True)
    cwe_ids: Mapped[list] = mapped_column(JSON, default=list, nullable=True)
    owasp_categories: Mapped[list] = mapped_column(JSON, default=list, nullable=True)

    # Tier B -- threat intelligence as ONE DATED SNAPSHOT, never bare ``kev``/``epss`` columns. KEV/EPSS
    # are a point-in-time lookup on the finding's CVEs (they CHANGE), their source is the OPTIONAL
    # exploiteer extension, and standalone scribble may run with no exploiteer at all -- so a stored
    # ``kev=true`` with no ``as_of`` is a lie the moment the catalog moves (#495 / standing-prose honesty).
    # Shape: ``{"as_of": <iso>, "source": "exploiteer|cisa-kev|first-epss", "cves": {"CVE-…": {"kev":
    # bool | null, "kev_date_added": …, "epss": 0.0-1.0, "epss_percentile": …}}}``. A null ``kev`` means that
    # the KEV feed did not answer, never "not in KEV". Built by the enrichment seam
    # (``scribble.metadata.build_threat_intel``) from exploiteer's verdict feed when mounted; degrades to
    # NULL when absent. Nullable; every read uses ``finding.threat_intel`` guarded.
    threat_intel: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    # What the host's CVE-detail sources said about this finding's CVEs, as ONE DATED SNAPSHOT like
    # ``threat_intel`` above: ``{"as_of": <iso date>, "health": {source: status}, "cves": {"CVE-…":
    # {description, remediation, references, fixed_versions, cvss_score, source, retrieved_at}}}``.
    # Present whenever a lookup was MADE, even one that found nothing: ``health`` is how the finding page
    # tells "no source knows this CVE" from "the source was down". NULL means nobody looked.
    cve_detail: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    engagement: Mapped[ReportBoard] = relationship(back_populates="findings")
    group: Mapped[FindingGroup | None] = relationship(back_populates="findings")
    template: Mapped[VulnerabilityTemplate | None] = relationship()
    artifacts: Mapped[list[Artifact]] = relationship(
        back_populates="finding", order_by="Artifact.order_index"
    )
    # Retest rounds recorded against this finding (lotek#621), oldest-first — the order the deliverable's
    # remediation history reads. ``delete-orphan``: a retest is the finding's own state and dies with it,
    # which is ALSO its delete disposition in ``findings_service`` (``_FINDING_FK_HANDLED_ELSEWHERE`` —
    # this ORM cascade is what clears the FK, so deleting a finding, or the engagement above it, never
    # 500s on a dangling ``scribble_retests.finding_id``).
    retests: Mapped[list[Retest]] = relationship(
        back_populates="finding", cascade="all, delete-orphan", order_by="Retest.created_at"
    )
    tags: Mapped[list[Tag]] = relationship(secondary="scribble_finding_tags")

    @classmethod
    def from_template(cls, template: VulnerabilityTemplate, **overrides) -> BoardFinding:
        """Instantiate a finding from a library template (copies content; keeps the link)."""
        from scribble.metadata import REF_SOURCE_TEMPLATE, merge_references  # local: avoid import cycle

        data = dict(
            template_id=template.id,
            title=template.name,
            category=template.category,
            severity=template.default_severity,
            cvss_score=template.cvss_score,
            cvss_vector=template.cvss_vector,
            content_json=dict(template.content_json or {}),
            content_html=dict(template.content_html or {}),
            # #624: carry the template's references onto the finding as structured value objects
            # (source=template). Promote's overrides replace this with the template-UNION-scan merge for a
            # promoted row; a PARENT / manual instantiation (no override) keeps the template refs.
            references=merge_references(template.references or [], sources=(REF_SOURCE_TEMPLATE,)),
        )
        data.update(overrides)
        return cls(**data)

    @classmethod
    def from_lotek_finding(cls, finding, **overrides) -> BoardFinding:
        """Adapter: promote a host scan finding (a ``host_contract.FindingDTO``, or anything
        duck-shaped like one) into an engagement finding. Bridges the two models without overloading
        the host's tool-derived table (see PLAN.md §4, §16).

        Constructs the severity via ``scribble.deps.severity_enum()`` so a mounted host's own
        ``Severity`` is used when injected (docs/LOTEK_ADOPTION.md §3.2) -- falls back to Scribble's own
        ``scribble.enums.Severity`` standalone; the two vocabularies are value-identical, so this is
        purely "one severity object when mounted", never a change in which strings are accepted.

        Severity normalization (CONTRACT C11): ``FindingDTO.severity`` is a plain ``str`` (e.g.
        ``"high"``), NOT an enum -- ``getattr(getattr(finding, "severity", None), "value", "medium")``
        would silently downgrade EVERY promoted severity to ``"medium"`` because a plain string has no
        ``.value`` attribute. Read the raw attribute first, then unwrap ``.value`` ONLY if present (still
        accepts an enum-shaped ``severity``, e.g. the old lotek ORM ``Finding.severity``, for callers that
        haven't moved to the DTO), falling back to the raw value itself.
        """
        from scribble.content.schema import code_block_doc, doc_from_text
        from scribble.deps import severity_enum  # local import: avoids a models.py <-> deps.py cycle
        from scribble.facts import reproduction_from_facts  # local import: avoids a models <-> facts cycle

        SeverityEnum = severity_enum()
        raw_severity = getattr(finding, "severity", None)
        severity_value = getattr(raw_severity, "value", raw_severity) or "medium"
        # Map the lotek finding's prose into content blocks so a promoted, un-templated finding renders
        # REAL content instead of "No content." (content_json was left at its empty default). A
        # VulnMap-resolved template still wins via from_template when one matches. Raw evidence becomes a
        # 'details' block ONLY as a last resort (no prose) and NEVER a raw JSON record (the config
        # parsers store evidence as json.dumps(record) -- a blob that just duplicates the description).
        content_json: dict = {}
        if getattr(finding, "description", None):
            content_json["description"] = doc_from_text(str(finding.description))
        if getattr(finding, "remediation", None):
            content_json["remediation"] = doc_from_text(str(finding.remediation))
        # ``FindingDTO.evidence`` (was ``Finding.evidence_refs`` on the old ORM row the host used to hand
        # over directly -- CONTRACT C11).
        ev = getattr(finding, "evidence", None)
        if ev and not content_json:
            ev = str(ev).strip()
            if ev and ev[0] not in "{[":
                content_json["details"] = doc_from_text(ev)
        # Copy-pastable reproduction from the scanner's OWN PoC (nuclei curl / dalfox request), if the
        # promoted finding's facts carry one. Added AFTER the details fallback so it never suppresses it
        # (that branch keys off ``not content_json``). No PoC -> no block -> the report omits it.
        repro_text = reproduction_from_facts(getattr(finding, "facts", None))
        if repro_text:
            content_json["reproduction"] = code_block_doc(repro_text)
        data = dict(
            title=getattr(finding, "title", "Untitled"),
            category=getattr(finding, "category", None),
            severity=SeverityEnum(severity_value),
            cvss_score=getattr(finding, "cvss_score", None),
            content_json=content_json,
            analyst_notes=getattr(finding, "analyst_notes", None),
            source_finding_id=getattr(finding, "id", None),
        )
        data.update(overrides)
        return cls(**data)


# --------------------------------------------------------------------------- artifacts (evidence)


class Artifact(Base, TimestampMixin):
    """Evidence: screenshot / text / arbitrary file. The include/exclude + caption + order system
    FACTION never had. Bytes live on disk (storage_path); rows are metadata."""

    __tablename__ = "scribble_artifacts"

    id: Mapped[uuid.UUID] = mapped_column(ScribbleUuid, primary_key=True, default=uuid.uuid7)
    engagement_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("scribble_report_boards.id"))
    finding_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("scribble_findings.id"))
    # Which retest round this evidence belongs to (lotek#621), or NULL for original-assessment evidence.
    # A SOFT reference (``ScribbleUuid``, no ``ForeignKey``) — deliberately, like ``EngagementChecklist.
    # template_id``: a retest dies with its finding (``BoardFinding.retests`` cascade), and a hard FK
    # here would make that cascade an FK-ordering hazard in the shared finding/engagement delete paths
    # (``findings_service``) for a retest-only artifact. Retest evidence is finding-scoped anyway — it
    # carries ``finding_id`` and is removed by ``delete_finding`` with the rest of the finding's evidence
    # — so ``retest_id`` is a provenance link, and a dangling one after the round is deleted is harmless
    # (read as "no round", same tolerance as ``template_id``'s soft ref).
    retest_id: Mapped[uuid.UUID | None] = mapped_column(ScribbleUuid, nullable=True, index=True)

    kind: Mapped[ArtifactKind] = mapped_column(Enum(ArtifactKind), default=ArtifactKind.screenshot)
    placement: Mapped[ArtifactPlacement] = mapped_column(
        Enum(ArtifactPlacement), default=ArtifactPlacement.attached
    )
    filename: Mapped[str] = mapped_column(String(512))
    content_type: Mapped[str | None] = mapped_column(String(128))
    # WHERE THE BYTES ARE — one column, one answer, and deliberately NOT two.
    #
    # Either an `obj:<uuid>` reference into the CORE object store (SeaweedFS, reached through the host
    # contract) or a path relative to `artifact_root`. A first cut carried a second `object_id` column
    # beside this one, and then every reader had to know which of the two was authoritative for a
    # given row — five call sites free to disagree, and two of them did. A pre-cutover row's existing
    # value is already a valid reference of the disk kind, so one column also means no backfill and no
    # migration.
    #
    # `artifacts_storage.object_id_of()` is the only thing that parses it. Scribble never sees the
    # bucket or the S3 key — `HostObjects` returns a ref without one, which keeps the store
    # dashboard-only.
    storage_path: Mapped[str] = mapped_column(String(1024))
    byte_size: Mapped[int | None] = mapped_column(Integer)
    sha256: Mapped[str | None] = mapped_column(String(64))
    caption: Mapped[str | None] = mapped_column(Text)
    order_index: Mapped[int] = mapped_column(Integer, default=0)
    include_in_report: Mapped[bool] = mapped_column(Boolean, default=True)
    created_by: Mapped[str | None] = mapped_column(String(128))
    # Client-supplied dedup token for retried uploads (the offline upload-outbox story, PLAN.md §19).
    # Nullable (additive-migration-safe) and unindexed-unique-on-purpose: uniqueness is enforced by a
    # query-based lookup on (engagement_id, idempotency_key) in artifacts_api.create_artifact, not a DB
    # constraint, because the additive migration in scribble/db.py can only retrofit plain indexes onto
    # an existing table, never a composite UNIQUE constraint.
    #
    # TEXT, not a bounded VARCHAR: the client derives this key from the engagement id, finding id and file
    # basename (lotek's attach-evidence.sh emits `ev-<eng>-<finding>-<name>-<sha>`). Once #372 migrated
    # engagement/finding PKs to 36-char UUIDs a routine key runs ~120 chars, overflowing the old
    # VARCHAR(80) — Postgres raises StringDataRightTruncation (a 500 on every evidence upload) while SQLite
    # silently stored it. The basename alone is a String(512), so no bounded length is safe here.
    idempotency_key: Mapped[str | None] = mapped_column(Text, nullable=True, index=True)

    engagement: Mapped[ReportBoard] = relationship(back_populates="artifacts")
    finding: Mapped[BoardFinding | None] = relationship(back_populates="artifacts")


# --------------------------------------------------------------------------- retests (verify-the-fix)


class Retest(Base, TimestampMixin):
    """One retest round recorded against a finding after remediation — the verify-the-fix pass a
    deliverable reports (lotek#621). ``outcome`` (a :class:`RetestOutcome`) is the verdict;
    ``findings_service.record_retest`` is the ONE writer that both the UI (#622) and the machine API call,
    so appending a round and transitioning ``BoardFinding.status`` happen together in a single place.

    Finding-owned: a retest of a finding is meaningless without it, so it dies with the finding via
    ``BoardFinding.retests``'s ``delete-orphan`` cascade (also its delete disposition in
    ``findings_service._FINDING_FK_HANDLED_ELSEWHERE``). ``finding_id`` is a REAL FK (an intra-scribble
    reference to a table that always exists); there is no ``engagement_id`` column — a retest reaches its
    engagement through its finding, so denormalising it would be a second copy of that link to keep true.
    """

    __tablename__ = "scribble_retests"

    id: Mapped[uuid.UUID] = mapped_column(ScribbleUuid, primary_key=True, default=uuid.uuid7)
    finding_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("scribble_findings.id"), index=True)
    outcome: Mapped[RetestOutcome] = mapped_column(Enum(RetestOutcome))
    tested_on: Mapped[date | None] = mapped_column(Date)  # when the retest was performed (author-supplied)
    notes: Mapped[str | None] = mapped_column(Text)
    tested_by: Mapped[str | None] = mapped_column(String(128))  # soft attribution, like created_by elsewhere

    finding: Mapped[BoardFinding] = relationship(back_populates="retests")


# --------------------------------------------------------------------------- attack-path diagrams


class EngagementDiagram(Base, TimestampMixin):
    """A linked vector attack-path diagram, embedded in the report as a self-contained HTML SNAPSHOT
    (ext#48). Scribble is a separate extension from vector and has no seam to reach it at render time
    (no host hook exposes vector), so this table stores vector's already-self-contained
    ``export.html`` verbatim rather than fetching it live — a caller GETs
    ``/vector/machine/diagrams/<id>/export.html`` and POSTs the result here (see
    ``scribble_link_attack_path`` in ``api_pat.py``). ``diagram_ref`` is a soft reference (the vector
    diagram's UUID, stored as text) kept for provenance/dedup only; nothing here re-fetches through it.

    ``engagement_id`` is a real FK to ``scribble_report_boards.id`` — UUIDv7 since ext#36/lotek#335
    migrated every Scribble PK off sequential integers. This table was authored on the int-PK branch
    and rebased onto the UUID one, exactly the "trivial rebase" the earlier note here predicted.
    """

    __tablename__ = "scribble_engagement_diagram"

    id: Mapped[uuid.UUID] = mapped_column(ScribbleUuid, primary_key=True, default=uuid.uuid7)
    engagement_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("scribble_report_boards.id"), index=True)
    diagram_ref: Mapped[str | None] = mapped_column(String(64), nullable=True)
    caption: Mapped[str | None] = mapped_column(String(255), nullable=True)
    embed_html: Mapped[str | None] = mapped_column(Text, nullable=True)
    order_index: Mapped[int] = mapped_column(Integer, default=0)
    include_in_report: Mapped[bool] = mapped_column(Boolean, default=True)

    engagement: Mapped[ReportBoard] = relationship(back_populates="diagrams")


# --------------------------------------------------------------------------- attack-chain narratives


class AttackChain(Base, TimestampMixin):
    """An attack-chain NARRATIVE (#628): the authored story of how discovered findings chain into a
    broader compromise, ordered ``steps`` under a ``title`` + ``summary``.

    Distinct from ``EngagementDiagram`` (which stores a vector *picture* of a path): this is the prose
    an operator writes to walk a reader through the same path. A chain MAY additionally carry its own
    self-contained ``embed_html`` snapshot (same shape as ``EngagementDiagram`` — vector's ``export.html``
    stored verbatim, ``diagram_ref`` kept for provenance only), so the HTML report can embed the visual
    beside the narrative via the shared ``render_html._render_diagram_item``. It is OPTIONAL: a chain with
    no embed renders as pure narrative, byte-identically in both deliverables.

    ReportBoard-owned, dies with the engagement (``ReportBoard.chains`` ``delete-orphan``). ``engagement_id``
    is a real intra-scribble FK (UUIDv7 PK, like every scribble surrogate key since ext#36/lotek#335)."""

    __tablename__ = "scribble_attack_chains"

    id: Mapped[uuid.UUID] = mapped_column(ScribbleUuid, primary_key=True, default=uuid.uuid7)
    engagement_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("scribble_report_boards.id"), index=True)
    title: Mapped[str] = mapped_column(String(255))
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    # OPTIONAL visual, mirroring EngagementDiagram's soft-snapshot fields (see the class docstring).
    diagram_ref: Mapped[str | None] = mapped_column(String(64), nullable=True)
    embed_html: Mapped[str | None] = mapped_column(Text, nullable=True)
    order_index: Mapped[int] = mapped_column(Integer, default=0)
    include_in_report: Mapped[bool] = mapped_column(Boolean, default=True)
    # CHAIN QUALITY FOR THIS INSTANCE (ext#248): an imported exploiteer chain is a CANDIDATE; this records
    # what an operator found when they actually tried it (``enums.ChainQuality``: untested / valid / worked
    # / partially_worked / failed). A ``String(32)`` like ``ReportBoard.status`` — not an ``Enum`` column —
    # so the additive migration adds a plain nullable VARCHAR with no CHECK on a populated table; validated
    # at the API boundary. NULL (a legacy chain) is read as ``untested``. ``failed`` is kept, not dropped:
    # a chain that did not work is still evidence a reviewer wants.
    status: Mapped[str | None] = mapped_column(String(32), default=ChainQuality.untested, nullable=True)
    # COPY-PASTEABLE COMMAND APPENDIX (ext#248): exploiteer's numbered, copy-pastable reproduction block
    # (one block per hop), stored BYTE-FOR-BYTE so the report can render a clean monospace appendix beside
    # the narrative steps. Distinct from the prose ``steps``: this is the raw commands, not a walk-through.
    # NULL / empty -> no appendix rendered (a legacy or prose-only chain is byte-identical to before).
    commands: Mapped[str | None] = mapped_column(Text, nullable=True)
    # PROVENANCE (LOT-69): evidence-first - a chain cites the deterministic sources it was minted from, so a
    # reader can trace the narrative back to the findings/rules that produced it. Soft reference lists (JSON,
    # no FK): the ids are exploiteer/scan output, not necessarily rows in THIS scribble db, so a FK would
    # refuse a legitimate cross-source citation. ``source_finding_ids`` are the finding ids this chain draws
    # on; ``rule_ids`` are the heterogeneous rule identifiers behind them (Nuclei template id, MSF module,
    # CVE/KEV id). Both NULLABLE and additive (migration ``b2c4e6f8a1d3``) - a legacy chain reads back NULL.
    source_finding_ids: Mapped[list | None] = mapped_column(JSON, nullable=True, default=None)
    rule_ids: Mapped[list | None] = mapped_column(JSON, nullable=True, default=None)

    engagement: Mapped[ReportBoard] = relationship(back_populates="chains")
    steps: Mapped[list[AttackChainStep]] = relationship(
        back_populates="chain",
        cascade="all, delete-orphan",
        order_by="AttackChainStep.order_index",
    )


class AttackChainStep(Base, TimestampMixin):
    """One ordered stage of an :class:`AttackChain` — a ``title`` (e.g. "Initial access via reflected
    XSS") and optional ``description`` prose. Chain-owned; dies with its chain. No ``finding_id`` link:
    a step names its evidence in prose, the same soft convention the diagram walkthrough uses."""

    __tablename__ = "scribble_attack_chain_steps"

    id: Mapped[uuid.UUID] = mapped_column(ScribbleUuid, primary_key=True, default=uuid.uuid7)
    chain_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("scribble_attack_chains.id"), index=True)
    order_index: Mapped[int] = mapped_column(Integer, default=0)
    title: Mapped[str] = mapped_column(String(255))
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    # PER-STEP PROVENANCE (LOT-69), the step-granular twin of ``AttackChain.source_finding_ids`` /
    # ``rule_ids``: the one finding + rule a single hop is evidenced by. Both NULLABLE and additive
    # (migration ``b2c4e6f8a1d3``); staged for a per-step citing caller. ``finding_id`` is a scribble
    # finding id (soft ref, no FK - same reason as the chain-level lists); ``rule_id`` is a heterogeneous
    # rule identifier string. This route (``scribble_link_attack_chain``) does not populate them - its step
    # body is title/description/order_index - so they read back NULL until a caller supplies them.
    finding_id: Mapped[uuid.UUID | None] = mapped_column(ScribbleUuid, nullable=True)
    rule_id: Mapped[str | None] = mapped_column(String(255), nullable=True)

    chain: Mapped[AttackChain] = relationship(back_populates="steps")


# --------------------------------------------------------------------------- template variables


class TemplateVariable(Base, TimestampMixin):
    """A variable definition (FACTION ``CustomType``). builtin=True for the seeded core set."""

    __tablename__ = "scribble_variables"

    id: Mapped[uuid.UUID] = mapped_column(ScribbleUuid, primary_key=True, default=uuid.uuid7)
    key: Mapped[str] = mapped_column(String(128), unique=True)  # referenced as {{key}}
    label: Mapped[str] = mapped_column(String(255))
    scope: Mapped[VariableScope] = mapped_column(Enum(VariableScope), default=VariableScope.engagement)
    value_type: Mapped[VariableType] = mapped_column(Enum(VariableType), default=VariableType.str_)
    default_value: Mapped[str | None] = mapped_column(Text)
    options: Mapped[list] = mapped_column(JSON, default=list)
    builtin: Mapped[bool] = mapped_column(Boolean, default=False)

    # DECLARATIVE mapping from the host's neutral FACTS to this variable's value. An ORDERED list of
    # candidate rules; the FIRST one that resolves non-empty wins. This is DATA, deliberately: the host
    # declares what a TOOL emits (Module.parser_config["facts"]), and this declares what the REPORT does
    # with it -- so a new tool needs no Python on either side of the boundary.
    #
    #   [{"fact": "accounts", "shape": "list"},
    #    {"fact": "accounts_extracted", "shape": "count", "template": "{value} domain accounts"},
    #    {"field": "target_host", "shape": "host"}]
    #
    # ``fact`` = a key of FindingDTO.facts · ``field`` = an allowlisted FindingDTO attribute ·
    # ``shape`` = how to render it AND how to combine children into a parent (scribble/facts.py's ONE
    # rule table) · ``template`` = optional "{value}" wrapper. [] / NULL = never derived from facts (the
    # seeded TARGET_* builtins are computed structurally by resolver.build_context).
    from_facts: Mapped[list] = mapped_column(JSON, default=list, nullable=True)
    # OPTIONAL: also write the resolved value onto this BoardFinding column, so a token that is
    # ALREADY a structural builtin (TARGET_URL <- resolver.build_context reads finding.target_url) gets
    # populated by the same declaration instead of by promote-time Python. Allowlisted to
    # {"target_host", "target_port", "target_url"}; anything else is ignored.
    target_column: Mapped[str | None] = mapped_column(String(32), nullable=True)


class VariableValue(Base, TimestampMixin):
    """A variable value bound to an engagement or a finding (FACTION ``CustomField``)."""

    __tablename__ = "scribble_variable_values"
    __table_args__ = (UniqueConstraint("variable_id", "engagement_id", "finding_id"),)

    id: Mapped[uuid.UUID] = mapped_column(ScribbleUuid, primary_key=True, default=uuid.uuid7)
    variable_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("scribble_variables.id"))
    engagement_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("scribble_report_boards.id"))
    finding_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("scribble_findings.id"))
    value: Mapped[str | None] = mapped_column(Text)

    variable: Mapped[TemplateVariable] = relationship()
    engagement: Mapped[ReportBoard | None] = relationship(back_populates="variable_values")


# --------------------------------------------------------------------------- tags (aligns w/ Lotek)


class Tag(Base, TimestampMixin):
    __tablename__ = "scribble_tags"

    id: Mapped[uuid.UUID] = mapped_column(ScribbleUuid, primary_key=True, default=uuid.uuid7)
    name: Mapped[str] = mapped_column(String(128), unique=True)
    color: Mapped[str | None] = mapped_column(String(16))


class FindingTag(Base):
    __tablename__ = "scribble_finding_tags"

    finding_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("scribble_findings.id"), primary_key=True)
    tag_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("scribble_tags.id"), primary_key=True)


class TemplateTag(Base):
    __tablename__ = "scribble_template_tags"

    template_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("scribble_vuln_templates.id"), primary_key=True)
    tag_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("scribble_tags.id"), primary_key=True)


# --------------------------------------------------------------------------- report templates & renders


class ReportTemplate(Base, TimestampMixin):
    __tablename__ = "scribble_report_templates"

    id: Mapped[uuid.UUID] = mapped_column(ScribbleUuid, primary_key=True, default=uuid.uuid7)
    name: Mapped[str] = mapped_column(String(255))
    engagement_type: Mapped[str | None] = mapped_column(String(64))
    docx_path: Mapped[str | None] = mapped_column(String(1024))
    html_template_name: Mapped[str | None] = mapped_column(String(255))
    is_default: Mapped[bool] = mapped_column(Boolean, default=False)


class ReportRender(Base, TimestampMixin):
    __tablename__ = "scribble_report_renders"

    id: Mapped[uuid.UUID] = mapped_column(ScribbleUuid, primary_key=True, default=uuid.uuid7)
    engagement_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("scribble_report_boards.id"))
    format: Mapped[ReportFormat] = mapped_column(Enum(ReportFormat))
    path: Mapped[str] = mapped_column(String(1024))
    context_hash: Mapped[str | None] = mapped_column(String(64))
    created_by: Mapped[str | None] = mapped_column(String(128))


# --------------------------------------------------------------------------- report themes (override
# provenance + the per-install default) — ext#113/#105.
#
# See ``scribble/CONTEXT.md``'s **Provenance** entry: a Theme is **bundled** (ships inside
# ``reporting/theme_files.py``'s ``report_themes/`` package), **installed** (a separate Python package
# Scribble discovers — not implemented yet, see ``75159ed``'s cut of ``theme_discovery.py``), or
# **override** (data an operator supplied at runtime). ``ScribbleThemeOverride`` is the "override" half:
# every row in this table IS an override Theme, so — unlike ``reporting.marks.PROVENANCES`` — no
# ``provenance`` COLUMN exists here; provenance is a property of which table a Theme's row lives in, not
# a value stored alongside it.
#
# An install-wide default Theme (`ScribbleSettings`) is a SEPARATE, second table rather than a column on
# this one: #105 originally proposed folding both into one row, but a default Theme need not be an
# override at all (the common case is a bundled ``light``/``dark`` default), so it cannot be a column
# on a table whose every row IS an override.


class ScribbleThemeOverride(Base, TimestampMixin):
    """One operator-supplied report Theme (CONTEXT.md Provenance: **override**) — ext#113.

    ``source_toml`` is the operator's ORIGINAL TOML text, stored verbatim — not the parsed
    :class:`~scribble.reporting.theme_files.ThemeFile` dataclass. Two reasons this must be text, not a
    parsed blob: (1) it is the operator's own artifact and has to round-trip byte-for-byte back into an
    edit form, and (2) ``reporting.theme_files._parse_theme_toml`` is already the ONE validator every
    other Theme (bundled, and eventually installed) is checked against — a second, JSON-shaped schema
    for override Themes would be a second grammar to keep in sync with the first, exactly the
    write-path/render-path duplication ``reporting.marks.resolve_mark``'s docstring warns against. Every
    read of an override Theme's payload re-runs ``_parse_theme_toml`` on this column, so a Theme that
    validated at upload time and would now fail (e.g. ``reporting.tokens.ALLOWED_TOKENS`` shrank in a
    later release) is caught at RENDER time too, never silently trusted because it was accepted once.

    ``name`` is both this row's lookup key AND required to equal the stored TOML's own
    ``[identity].name`` — the same rule a bundled Theme's FILENAME is held to (see
    ``theme_files._parse_theme_toml``'s "does not match the filename" check, reused verbatim here since
    an override Theme has no filename to anchor to instead). ``scribble.themes_api`` refuses to store a
    ``name`` that collides with a BUNDLED Theme (``reporting.theme_files.list_theme_files()``) — bundled
    wins, so an operator cannot shadow ``light``/``dark`` with their own data. The column is UNIQUE so two
    override Themes can never collide with EACH OTHER either.

    🔴 Raster-only Marks, and this schema deliberately does NOT stop an operator writing a ``[marks]``
    table into ``source_toml``. ``theme_files._parse_theme_toml`` validates ``[marks]`` as a table and
    reads ``[marks].logo_svg`` as bounded SOURCE TEXT — it does not sanitize it, on purpose, so that
    there is exactly one opinion about what an acceptable Mark is. That opinion is
    ``reporting.marks.resolve_mark``, whose ``_SVG_ALLOWED_PROVENANCES`` is closed over
    ``{"bundled", "installed"}`` ONLY, deliberately excluding ``"override"`` — so an operator-uploaded
    Theme's SVG is refused at render time no matter what this table holds. Storing it unsanitized and
    gating at render is the safer arrangement of the two: it keeps the stored artifact identical to
    what the operator submitted (so it round-trips for editing and can be re-vetted if the gate
    tightens) while making the gate impossible to bypass by writing to the DB directly. Whatever
    ``resolve_mark`` is wired to read out of an override row's
    ``[marks]`` table MUST still go through that same gate, never a shortcut that trusts this table's
    data because it already passed ``_parse_theme_toml``. Passing the closed token/font grammar is not
    the same claim as "safe to render as SVG".
    """

    __tablename__ = "scribble_theme_overrides"

    id: Mapped[uuid.UUID] = mapped_column(ScribbleUuid, primary_key=True, default=uuid.uuid7)
    # The Theme's selectable name (matches `[identity].name` in `source_toml`) — see the class
    # docstring for why this must be kept in lockstep with the stored TOML rather than trusted blind.
    name: Mapped[str] = mapped_column(String(64), unique=True)
    label: Mapped[str] = mapped_column(String(255))
    # The operator's ORIGINAL TOML text, byte-for-byte — never a parsed/normalized re-serialization.
    # No length cap at the schema layer (Text is unbounded); `scribble.themes_api` enforces a sane
    # request-body ceiling before this ever reaches a session, the same "reject before you touch the
    # DB" shape `reporting.theme_files.MAX_EMBEDDED_FONT_BYTES` uses for font payloads.
    source_toml: Mapped[str] = mapped_column(Text)
    created_by: Mapped[str | None] = mapped_column(String(128))
    updated_by: Mapped[str | None] = mapped_column(String(128))


class ScribbleSettings(Base, TimestampMixin):
    """Install-wide Scribble configuration — a singleton row, one per Scribble install (ext#105).

    ``slot`` is unique and always ``"default"``, the same pattern as CREAM's ``Brand``
    (``cream/cream/models.py``) and Vector's own per-install knobs: a setting that applies to every
    engagement belongs in the database (edited from the UI; a UNIQUE constraint is what makes
    "exactly one row" enforceable, where a config file can't stop a second deploy writing a second one).

    **Why this is a Scribble-owned table, not the host's generic ``[[settings]]`` seam** (see Vector's
    ``lotek-extension.toml`` for that seam's shape, and ``vector/vector/deps.py::host_setting``): this
    checkout's own ``scribble/deps.py`` carries no ``host_setting``/``extras["extension_setting"]``
    accessor and ``scribble/lotek-extension.toml`` declares no ``[[settings]]`` table — the seam Vector
    already uses simply does not exist in Scribble yet, and neither file is this ticket's to create
    (``lotek-extension.toml``/``deps.py`` are the orchestrator's integration points, not
    ``models.py``/``themes_api.py``). ext#100/#105/#106's own investigation record (commit ``75159ed``)
    anticipated this might not be needed "if the host seam exists" — it does not, HERE, so this table is
    the minimal singleton the same note prescribed as the fallback. If ``scribble/deps.py`` later grows
    ``host_setting`` the way Vector's has it, migrating ``default_report_theme`` there and dropping this
    table is a natural follow-up; nothing about the shape below blocks that.

    **Why not fold this into ``TemplateVariable``?** ``TemplateVariable`` rows are ``{{VARIABLES}}``
    interpolated into report BODY TEXT — an entirely different axis from "which Theme does an install
    default to". Storing the default Theme name as a ``TemplateVariable`` would re-collapse the exact
    vocabulary this whole effort exists to untangle (see ``scribble/CONTEXT.md``): Layout, Theme, and
    Token would once again share one bucket with report prose.

    Kept deliberately small: ``default_report_theme`` is the only knob #105 asks for. A later ticket
    earns its own column the same way this one did — do not pre-add speculative settings nobody asked
    for.
    """

    __tablename__ = "scribble_theme_settings"

    id: Mapped[uuid.UUID] = mapped_column(ScribbleUuid, primary_key=True, default=uuid.uuid7)
    slot: Mapped[str] = mapped_column(String(16), unique=True, default="default")

    # The per-install default Theme NAME (`scribble.reporting.themes.ReportTheme.name`, a bundled Theme
    # name today; an override or installed Theme name once selection is wired to consult them), used
    # whenever an ReportBoard's own Theme choice is unset. No FK/no Enum — same reasoning as the cut
    # `ReportBoard.report_theme` column this recovers from (`75159ed`): the set of valid names is a
    # Python-level registry (plus, after this ticket, `ScribbleThemeOverride.name`) that can grow
    # without a schema change, so this column only stores the chosen name; resolving it safely (falling
    # back for an unknown/removed name) is the reader's job, same as an untrusted `?theme=` query value.
    # NULL is a legal, meaningful value: "no install override; fall back to
    # `reporting.themes.DEFAULT_THEME`" — not merely "not configured yet".
    default_report_theme: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # Per-install report FONTS (reporting.fonts). The operator's chosen body + code faces, applied at
    # render (remap_fonts) so the docx/PDF bakes them in. NULL = the template's baked default (Inter /
    # JetBrains Mono). A value must name a face the lotek-gotenberg image has (validated by
    # reporting.fonts.valid_*). Additive + nullable (alembic revision c3f8b1a4d206 / create_all retrofit).
    report_body_font: Mapped[str | None] = mapped_column(String(64), nullable=True)
    report_code_font: Mapped[str | None] = mapped_column(String(64), nullable=True)


class ScribbleReportLogo(Base, TimestampMixin):
    """A cover logo: upload once, pick per report (ReportBoard.cover_logo_id).

    It belongs to the client of the report it was uploaded for (``client_id``), and only people who may see
    that client see it (``authz.can_view_client_id``). ``client_id`` NULL = an old logo whose client is not
    known: the host refuses it like a client-less Report Board. Reports that use it still render it.

    Small brand images only; the bytes live INLINE here rather than in the object store, because a logo is
    not engagement-scoped (INV-OBJSTORE-01 requires a core_engagement_id for object-store blobs), unlike
    finding evidence. NULL ``ReportBoard.cover_logo_id`` => the stock lotek mark, not a row here."""

    __tablename__ = "scribble_report_logos"

    id: Mapped[uuid.UUID] = mapped_column(ScribbleUuid, primary_key=True, default=uuid.uuid7)
    label: Mapped[str] = mapped_column(String(120))
    client_id: Mapped[int | uuid.UUID | None] = mapped_column(SoftHostId)
    content_type: Mapped[str] = mapped_column(String(80), default="image/png")
    data: Mapped[bytes] = mapped_column(LargeBinary)
    created_by: Mapped[str | None] = mapped_column(String(120), nullable=True)


class ScribbleSectionPreset(Base, TimestampMixin):
    """An operator-saved report SECTION arrangement (order + on/off) in the ORG-WIDE library — offered in the
    composer's preset combobox alongside the built-in Standard / Compliance-first layouts (#Q10).

    ``fingerprint`` is a canonical hash of the ordered (key, enabled) sequence (reporting.layouts.
    section_fingerprint) and is UNIQUE: two operators cannot save the identical order AND visibility twice —
    a duplicate save is refused and points at the existing preset. ``specs`` is the stored arrangement,
    ``[{"key","enabled"}, ...]``."""

    __tablename__ = "scribble_section_presets"

    id: Mapped[uuid.UUID] = mapped_column(ScribbleUuid, primary_key=True, default=uuid.uuid7)
    name: Mapped[str] = mapped_column(String(120))
    specs: Mapped[list] = mapped_column(JSON)
    fingerprint: Mapped[str] = mapped_column(String(64), unique=True)
    created_by: Mapped[str | None] = mapped_column(String(120), nullable=True)


# --------------------------------------------------------------------------- collaboration (Phase B)


class CollabDoc(Base, TimestampMixin):
    """Persisted Yjs CRDT state for a finding content block (Phase B). Defined now to freeze schema."""

    __tablename__ = "scribble_collab_docs"
    __table_args__ = (UniqueConstraint("finding_id", "block"),)

    id: Mapped[uuid.UUID] = mapped_column(ScribbleUuid, primary_key=True, default=uuid.uuid7)
    finding_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("scribble_findings.id"))
    block: Mapped[str] = mapped_column(String(64))
    ydoc_state: Mapped[bytes | None] = mapped_column()
    updated_at_ms: Mapped[int | None] = mapped_column(Integer)


# --------------------------------------------------------------------------- checklists

# NOTE: Integer PKs match the rest of Scribble's model (Client/ReportBoard/Finding). Checklists are
# NON-BLOCKING visual reminders: no state here gates an operation or withholds a report. See
# plans/SCRIBBLE_CHECKLISTS.md (in lotek) for the full design.


class ChecklistTemplate(Base, TimestampMixin):
    """A reusable checklist definition (the library entry). ``builtin`` rows are seeded and editable in
    place; ``customized`` flips once one is edited (drives a "modified from default" hint + Reset);
    ``hidden`` drops it from the picker without deleting it."""

    __tablename__ = "scribble_checklist_templates"

    id: Mapped[uuid.UUID] = mapped_column(ScribbleUuid, primary_key=True, default=uuid.uuid7)
    slug: Mapped[str] = mapped_column(String(128), unique=True)
    name: Mapped[str] = mapped_column(String(255))
    description: Mapped[str | None] = mapped_column(Text)
    kind: Mapped[ChecklistKind] = mapped_column(Enum(ChecklistKind), default=ChecklistKind.coverage)
    category: Mapped[str | None] = mapped_column(String(255))  # suggest-by-assessment-type hint
    builtin: Mapped[bool] = mapped_column(Boolean, default=False)
    customized: Mapped[bool] = mapped_column(Boolean, default=False, nullable=True)
    hidden: Mapped[bool] = mapped_column(Boolean, default=False, nullable=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True)

    items: Mapped[list[ChecklistTemplateItem]] = relationship(
        back_populates="template",
        cascade="all, delete-orphan",
        order_by="ChecklistTemplateItem.order_index",
    )


class ChecklistTemplateItem(Base, TimestampMixin):
    """One item in a template. ``framework``/``control_ref`` (free text) power the compliance
    attestation appendix. ``guidance`` is the how-to-test prose."""

    __tablename__ = "scribble_checklist_template_items"

    id: Mapped[uuid.UUID] = mapped_column(ScribbleUuid, primary_key=True, default=uuid.uuid7)
    template_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("scribble_checklist_templates.id"))
    order_index: Mapped[int] = mapped_column(Integer, default=0)
    section: Mapped[str | None] = mapped_column(String(255))
    text: Mapped[str] = mapped_column(String(512))
    guidance: Mapped[str | None] = mapped_column(Text)
    framework: Mapped[str | None] = mapped_column(String(128))
    control_ref: Mapped[str | None] = mapped_column(String(128))
    default_status: Mapped[str | None] = mapped_column(String(64))

    template: Mapped[ChecklistTemplate] = relationship(back_populates="items")


class EngagementChecklist(Base, TimestampMixin):
    """A checklist ASSIGNED to an engagement (the 0..N join). A SNAPSHOT: items are copied from the
    template on assign, so a later template edit never rewrites a delivered engagement. ``template_id``
    is a soft reference (provenance only), not an FK, so deleting a library template never touches an
    assigned copy."""

    __tablename__ = "scribble_engagement_checklists"

    id: Mapped[uuid.UUID] = mapped_column(ScribbleUuid, primary_key=True, default=uuid.uuid7)
    engagement_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("scribble_report_boards.id"))
    # Soft ref (provenance) to `scribble_checklist_templates.id` — an INTRA-Scribble reference that never
    # declared its ForeignKey, which is why the UUID migration's FK sweep does not see it and why it has
    # to be typed by hand. It points at a Scribble PK, so it follows them to UUIDv7 (lotek#335).
    template_id: Mapped[uuid.UUID | None] = mapped_column(ScribbleUuid, nullable=True)
    name: Mapped[str] = mapped_column(String(255))
    kind: Mapped[ChecklistKind] = mapped_column(Enum(ChecklistKind), default=ChecklistKind.coverage)
    include_in_report: Mapped[bool] = mapped_column(Boolean, default=True)
    order_index: Mapped[int] = mapped_column(Integer, default=0)
    assigned_by: Mapped[str | None] = mapped_column(String(128))

    engagement: Mapped[ReportBoard] = relationship(back_populates="checklists")
    items: Mapped[list[EngagementChecklistItem]] = relationship(
        back_populates="checklist",
        cascade="all, delete-orphan",
        order_by="EngagementChecklistItem.order_index",
    )


class EngagementChecklistItem(Base, TimestampMixin):
    """Per-assignment item state (copied from the template on assign). ``status`` is FREE TEXT (the UI
    offers the kind's recommended values as a dropdown but accepts a custom label); rollup buckets it.
    ``finding_id`` links a failed coverage item to the finding that documents it."""

    __tablename__ = "scribble_engagement_checklist_items"

    id: Mapped[uuid.UUID] = mapped_column(ScribbleUuid, primary_key=True, default=uuid.uuid7)
    engagement_checklist_id: Mapped[int] = mapped_column(
        ForeignKey("scribble_engagement_checklists.id")
    )
    order_index: Mapped[int] = mapped_column(Integer, default=0)
    section: Mapped[str | None] = mapped_column(String(255))
    text: Mapped[str] = mapped_column(String(512))
    guidance: Mapped[str | None] = mapped_column(Text)
    framework: Mapped[str | None] = mapped_column(String(128))
    control_ref: Mapped[str | None] = mapped_column(String(128))
    status: Mapped[str] = mapped_column(String(64), default="pending")
    note: Mapped[str | None] = mapped_column(Text)
    finding_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("scribble_findings.id"), nullable=True)
    updated_by: Mapped[str | None] = mapped_column(String(128))

    checklist: Mapped[EngagementChecklist] = relationship(back_populates="items")


__all__ = [
    "Client",
    "ReportBoard",
    "AssessmentType",
    "FindingGroup",
    "VulnerabilityTemplate",
    "ScribbleVulnMap",
    "BoardFinding",
    "Artifact",
    "Retest",
    "EngagementDiagram",
    "TemplateVariable",
    "VariableValue",
    "Tag",
    "FindingTag",
    "TemplateTag",
    "ReportTemplate",
    "ReportRender",
    "ScribbleThemeOverride",
    "ScribbleSettings",
    "CollabDoc",
    "ChecklistTemplate",
    "ChecklistTemplateItem",
    "EngagementChecklist",
    "EngagementChecklistItem",
]

# Register the v2-native enrichment table (scribble_enrichment_proposals) on Scribble's Base — imported
# for its side effect so create_all() (which imports scribble.models) creates it. See scribble/enrichment.py.
from scribble import enrichment  # noqa: E402, F401  (side-effect registration)

