"""scribble/coverage.py — the scan-coverage gate on the way into a client deliverable (lotek#656).

The 2026-09-04 AD-demo post-mortem: six jobs ran against a lab that was never up (``vboxnet0`` DOWN,
both VMs aborted) and every one of them reported ``completed / findings=0``. Nothing distinguished
*we looked and found nothing* from *we never looked*, so absence of evidence was promoted into a
client report as evidence of absence. The operator found out mid-demo.

Core now answers the question instead of collapsing it (``host_contract.JobDTO``, lotek PR #927):

    ``assessed is True``   some module produced tool evidence — the scan genuinely ran
    ``assessed is False``  every module was measured and produced none — nothing was actually tested
    ``assessed is None``   coverage was never measured (a job predating ``job_module_runs.evidence_bytes``)

Core deliberately stops there: ``make_mark_job_promoted`` does not read the verdict, because core
never interprets a promotion. Interpreting it is the extension's job, and this module is where the
extension does it — ONE chokepoint every promote surface goes through, so the rule cannot drift
between the machine API and any browser surface added later (``tests/test_promote_coverage_guard.py``
pins that there is no second, unguarded path).

Two rules, both deliberate:

1. **Only ``True`` promotes.** ``None`` refuses exactly as loudly as ``False``. ``None`` means *we do
   not know*, and "we do not know" is the state that produced the incident — a report that cannot say
   whether it tested anything is the defect, not a lesser version of it. Treating ``None`` as
   promotable would reintroduce the whole class.

2. **The refusal is overridable, but only on purpose.** An operator who knows the coverage is
   inconclusive and wants the findings anyway sends ``acknowledge_inconclusive: true``. It is never a
   default and never inferred. And an acknowledged promotion is not a silent one: it writes a
   coverage note INTO the engagement naming the modules that produced nothing, so the deliverable
   states its own limits rather than keeping them between the operator and the log.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.exc import IntegrityError

from scribble.enums import Confidence, Severity
from scribble.models import COVERAGE_NOTE_DEDUP_INDEX, BoardFinding

# The title of the note an acknowledged promotion writes. ``{job_id}`` is interpolated, so one engagement
# fed by three partially-assessed jobs carries three distinct notes and a reader can tell which scan each
# one is about. It is NOT the dedup key, though it long read like one: the durable key is the
# ``source_job_id`` column, enforced by ``uq_scribble_findings_engagement_job`` (ext#258) -- a rendered
# title is not an identity, and an operator may legitimately author two findings sharing a title.
COVERAGE_NOTE_TITLE = "Scan coverage limitation — job {job_id}"


def is_coverage_note_dedup_conflict(exc: BaseException) -> bool:
    """Is ``exc`` the ``(engagement_id, source_job_id)`` partial-unique index refusing a second note?

    The twin of ``promote.is_promote_dedup_conflict`` for the coverage note (ext#258), and matched the
    same way because the two backends name the violation differently and neither is structured: Postgres
    quotes the INDEX, SQLite names the COLUMNS. Match both, and NOTHING else -- re-reading is only the
    right answer for the one conflict we know how to resolve, and swallowing an unrelated ``IntegrityError``
    would hide a real defect behind a silent refresh.
    """
    text = f"{getattr(exc, 'orig', None) or exc}"
    return COVERAGE_NOTE_DEDUP_INDEX in text or (
        "UNIQUE constraint failed" in text and "scribble_findings.source_job_id" in text
    )

# Wire/`error` code for the refusal. 409 Conflict, not 400: the request is well-formed and the caller
# is authorized; the JOB is in a state that may not cross into a deliverable. A 400 would read as
# "you typed it wrong" and invite a retry with the same job.
REFUSAL_CODE = "job_not_assessed"
REFUSAL_STATUS = 409


class CoverageRefused(Exception):
    """A promote path refused an unassessed job, raised where the DECISION is made so the ANSWER can be
    the caller's.

    ``engagement_ui._adopt_job_onto_board`` is the one body behind two routes that must answer
    differently: ``adopt_job`` replies to `board.js` with a JSON ``error`` code it branches on, while
    ``adopt_job_by_core`` is a form POST whose operator gets a confirmation page. Raising instead of
    ``abort``-ing keeps the rule in one place and leaves only the wording to each route. Carries the job
    and id so either can rebuild its own body via ``refusal_body``/``refusal_message``.

    Mirrors ``promote.CrossEngagementPromote``, the refusal idiom this file's callers already handle.
    """

    def __init__(self, job: Any, job_id: str) -> None:
        self.job = job
        self.job_id = job_id
        super().__init__(refusal_message(job, job_id))


# The override's accepted vocabulary. Deliberately the SAME words `api_pat._include_in_report_or_400`
# accepts, because both flags answer the same kind of question (does this reach the client?) and an
# operator should not have to remember two dialects. Kept here rather than imported from `api_pat` so
# the browser surface does not have to import the machine blueprint to agree with it.
_TRUE_WORDS = frozenset({"1", "true", "yes", "on"})
_FALSE_WORDS = frozenset({"0", "false", "no", "off"})


def parse_acknowledgement(raw: Any) -> tuple[bool, bool]:
    """``(acknowledged, well_formed)`` for the override flag. Absent/empty is a well-formed NO.

    Strict, and shared by every promote surface. ``bool(raw)`` is the wrong parse twice over: it reads
    the string ``"false"`` as True, and it would accept ``"maybe"`` as consent. This flag is the only
    thing standing between an unassessed scan and a client report, so anything not recognisably a yes
    or a no comes back ``well_formed=False`` for the caller to refuse -- never a guess. An operator
    overriding a coverage refusal has to have actually said so.
    """
    if raw is None or raw == "":
        return False, True
    if isinstance(raw, bool):
        return raw, True
    if isinstance(raw, str):
        word = raw.strip().lower()
        if word in _TRUE_WORDS:
            return True, True
        if word in _FALSE_WORDS:
            return False, True
    return False, False


def job_assessed(job: Any) -> bool | None:
    """``JobDTO.assessed`` for ``job`` — ``None`` when the host cannot answer at all.

    ``getattr`` with a ``None`` default, NOT ``job.assessed``, and the default is load-bearing: a host
    pinned to a core that predates PR #927 has no such attribute, and that host knows even less about
    its coverage than one answering ``None``. Reading it as missing-therefore-fine would hand exactly
    those deployments the pre-#656 behaviour while the tests here stayed green. Missing collapses into
    ``None`` — *we do not know* — and refuses.
    """
    return getattr(job, "assessed", None)


def unassessed_modules(job: Any) -> tuple[str, ...]:
    """``JobDTO.unassessed_modules`` — every module whose own verdict is not ``True``, pipeline order.

    Empty is a legitimate answer with real meaning, and it is the shape a ``None`` verdict takes: a job
    whose coverage was never measured has no per-module verdicts to list either. So callers must render
    "which modules" and "whether we know" as two separate facts -- see ``coverage_note_body``.
    """
    return tuple(getattr(job, "unassessed_modules", ()) or ())


def may_promote(job: Any) -> bool:
    """Whether ``job`` may cross into a client deliverable un-acknowledged.

    ``is True``, not truthiness: the whole point is that ``None`` and ``False`` are treated alike, and
    ``if job.assessed`` would already do that -- but it would ALSO accept any non-bool truthy value a
    future host might put there (a string ``"partial"``, a count). Identity against ``True`` accepts
    exactly the one verdict that means "a module produced evidence" and nothing that merely resembles it.
    """
    return job_assessed(job) is True


def refusal_body(job: Any, job_id: str) -> dict[str, Any]:
    """The 409 payload. Says WHICH state refused and names the modules, so the caller can act.

    A bare "refused" would push the operator straight to the override, which is the one response this
    guard exists to make deliberate. Handing back the verdict and the module list means the honest next
    step (go fix the scan) is as available as the acknowledged one.
    """
    assessed = job_assessed(job)
    modules = unassessed_modules(job)
    detail = (
        "this job produced no tool evidence — every module ran and measured nothing"
        if assessed is False
        else "this job's scan coverage was never measured, so whether anything was tested is unknown"
    )
    return {
        "error": REFUSAL_CODE,
        "detail": (
            f"refusing to promote job {job_id} into a client deliverable: {detail}. "
            "Re-send with acknowledge_inconclusive=true to promote anyway; the engagement will "
            "record a coverage note naming the unassessed modules."
        ),
        "assessed": assessed,
        "unassessed_modules": list(modules),
    }


def refusal_reason(job: Any) -> str:
    """Why ``job`` was refused, as a clause. One home for the browser wording of the two verdicts."""
    if job_assessed(job) is False:
        return "it produced no tool evidence: every module ran and measured nothing"
    return "its scan coverage was never measured, so whether anything was tested is unknown"


def refusal_message(job: Any, job_id: str) -> str:
    """The same refusal as prose, for ``promote_job_ui``'s ``abort(409, ...)``.

    The by-core routes that a core job page posts to render ``coverage_refusal.html`` instead, which
    offers the override as a button. It names the modules for the same reason
    ``refusal_body`` does: the useful next step is fixing the scan, not overriding the guard.
    """
    modules = unassessed_modules(job)
    listed = f" Modules with no evidence: {', '.join(modules)}." if modules else ""
    return (
        f"Refusing to promote scan job {job_id} into this engagement: {refusal_reason(job)}.{listed} "
        "Re-submit with 'acknowledge inconclusive coverage' to promote anyway — the engagement will "
        "record a coverage note naming the unassessed modules."
    )


def coverage_note_body(job: Any, job_id: str) -> str:
    """The prose the note carries. Names the modules when the host knows them, and says so when not."""
    assessed = job_assessed(job)
    modules = unassessed_modules(job)
    if assessed is False:
        opening = (
            f"Scan job {job_id} was promoted into this engagement after an operator acknowledged that "
            "it produced no tool evidence. Every module in the pipeline ran and was measured; none "
            "returned output to assess."
        )
    else:
        opening = (
            f"Scan job {job_id} was promoted into this engagement after an operator acknowledged that "
            "its scan coverage was never measured. Whether any module actually examined the targets is "
            "unknown for this job."
        )
    if modules:
        listed = ", ".join(modules)
        body = f"Modules that produced no evidence, in pipeline order: {listed}."
    else:
        # Not a formatting fallback -- an unmeasured job HAS no per-module verdicts, so saying "none"
        # here would read as "every module was fine", the exact inversion this whole issue is about.
        body = (
            "No per-module coverage verdicts are available for this job, so the specific modules "
            "cannot be listed."
        )
    closing = (
        "Findings below are therefore not evidence that the in-scope systems are free of the issues "
        "these modules would have detected."
    )
    return f"{opening}\n\n{body}\n\n{closing}"


def write_coverage_note(
    db: Any, *, engagement: Any, job: Any, job_id: str, actor_username: str | None
) -> BoardFinding:
    """Record the acknowledged coverage gap on ``engagement``, returning the row.

    Shaped as a ``BoardFinding`` at ``Severity.info`` rather than as a new engagement-level
    column or a ``VariableValue``, for one reason: it has to be LOUD BY DEFAULT. A column needs a
    template that reads it and a variable needs a template that references ``{{TOKEN}}`` -- under both,
    a deployment whose report template predates this change renders a deliverable that says nothing
    about its own coverage, which is precisely the silence #656 is about. Findings render in every
    shipped template, so the note cannot be lost by not opting in.

    ``Severity.info`` marks it as a disclosure rather than a vulnerability. ``status`` is left at the
    model's default instead of being set here, for two reasons that agree: the obvious candidate,
    ``accepted_risk``, would be a lie -- it means a client weighed this and accepted it, and nobody has
    -- and picking any status here would be a second derivation of what a status MEANS, which
    ``tests/test_report_disposition_single_source.py`` sweeps for and (correctly) flagged when this
    function first tried it. The default leaves the note in the LIVE disposition, so ``report_visible``
    keeps it in the deliverable, which is the whole point of writing it.

    Flat (``group_id=None``, ``parent_id`` unset) and ``source_finding_id=None`` -- it descends from no
    scan finding. Idempotent on (engagement, job): re-acknowledging refreshes the row in place, since
    ``promote_job`` itself is idempotent and a note that stacked would make one retried call look like
    a worsening coverage picture.

    Idempotent under CONCURRENCY now, not merely under sequential retry (ext#258). The identity it keys on
    is ``source_job_id``, a real column, backed by ``uq_scribble_findings_engagement_job`` -- a
    partial-unique index on ``(engagement_id, source_job_id)`` that the DATABASE enforces. The insert runs
    inside a SAVEPOINT; if a concurrent acknowledged promotion committed its note first, this one's flush
    is refused by the index, the savepoint rolls back (touching nothing the caller wrote before calling
    in), ``engagement`` is re-read, and this refreshes the winner's note in place -- exactly what the
    sequential path does. So two colliding acknowledgements leave ONE note, not two.

    This replaces the old title-keyed read-then-write, which ext#257 could only narrow, not close: that
    guard's ``uq_scribble_findings_engagement_source`` is partial on ``source_finding_id``, and the note
    carries NULL there (it descends from no scan finding), so the database never saw the note's duplicate.
    The title was never an identity either -- it is a rendered string, and an operator may legitimately
    author two findings with the same title in one engagement -- which is why the fix is a column, not a
    tighter title match.
    """
    job_id = str(job_id)
    title = COVERAGE_NOTE_TITLE.format(job_id=job_id)
    from scribble.content.schema import doc_from_text  # local: avoids a content <-> models import cycle

    content = {"description": doc_from_text(coverage_note_body(job, job_id))}

    def _existing() -> BoardFinding | None:
        # Keyed on the durable column, not the title: the title is a rendered string, and after the
        # migration backfills it even legacy notes carry ``source_job_id``.
        return next(
            (f for f in engagement.findings if f.source_job_id == job_id and f.group_id is None), None
        )

    existing = _existing()
    if existing is not None:
        existing.content_json = content
        return existing

    note = BoardFinding(
        engagement_id=engagement.id,
        group_id=None,
        title=title,
        source_job_id=job_id,
        category="Scan coverage",
        severity=Severity.info,
        confidence=Confidence.high,  # we are certain about the GAP, whatever we lack about the scan
        content_json=content,
        created_by=actor_username,
        order_index=len([f for f in engagement.findings if f.group_id is None]),
    )
    savepoint = db.begin_nested()
    db.add(note)
    try:
        db.flush()  # surfaces the uq_scribble_findings_engagement_job conflict HERE, inside the savepoint
    except IntegrityError as exc:
        savepoint.rollback()
        if not is_coverage_note_dedup_conflict(exc):
            raise
        # A concurrent acknowledged promotion wrote the note first. Re-read and refresh ITS row -- the
        # same answer the sequential path gives -- rather than letting the conflict 500 the loser.
        db.expire(engagement)
        winner = _existing()
        if winner is None:  # pragma: no cover -- the index fired, so the winning row must be readable
            raise
        winner.content_json = content
        return winner
    savepoint.commit()
    return note
