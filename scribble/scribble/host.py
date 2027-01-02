"""Access to the mounting HOST's injected capabilities — resolved LATE, per request.

Two hard constraints force the indirection:
  * ``scribble.register()`` returns its config and the host fills ``cfg.extras`` AFTERWARDS, so a hook
    is not available while routes are being wired.
  * route wiring is a PROCESS singleton (``scribble._wire_feature_routes``) while ``cfg.extras`` is
    PER-APP, so a hook captured at wiring time would be the wrong app's in a multi-app process (tests).

Everything here therefore reads ``scribble.deps.get_config().extras`` at call time and FAILS CLOSED
(503) when the host injected nothing: standalone Scribble has no PAT scheme, so a machine route with no
host gate must refuse, never run unauthenticated.
"""

from __future__ import annotations

import functools
from typing import Any

from flask import jsonify

from scribble.deps import get_config

# Cross-cutting HOST convention (documented in app/api_schemas.py): the host's OpenAPI generator treats a
# route as a PAT-drivable machine endpoint iff its registered view carries this attribute, and reads the
# required scope from it. `require_scope` stamps it. Spelled as a literal because an extension must not
# import a host module.
SCOPE_ATTR = "__lotek_scope__"


def host_hook(name: str) -> Any | None:
    """One injected host capability by name, or None. Never raises (no app ctx / no host -> None)."""
    try:
        cfg = get_config()
    except RuntimeError:
        return None
    return (cfg.extras or {}).get(name)


def _no_host():
    return jsonify({
        "error": "unavailable",
        "detail": "this machine API requires a mounting host that provides PAT authentication",
    }), 503


def authenticate():
    """Blueprint ``before_request`` hook: delegate to the host's PAT authenticator. Fail closed."""
    hook = host_hook("pat_authenticate")
    if hook is None:
        return _no_host()
    return hook()


def require_scope(scope: str):
    """Per-route decorator: delegate to the host's ``require_pat_scope(scope)`` at REQUEST time, and stamp
    the scope on the wrapper for the host's OpenAPI generator."""

    def decorator(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            gate = host_hook("require_pat_scope")
            if gate is None:
                return _no_host()
            return gate(scope)(fn)(*args, **kwargs)

        setattr(wrapper, SCOPE_ATTR, scope)
        return wrapper

    return decorator


def actor():
    """The host's authenticated PAT principal (``PatActor``-shaped: ``.id``/``.username``/``.role``/
    ``.scopes``), or None."""
    hook = host_hook("pat_actor")
    return hook() if hook is not None else None


def objects():
    """The host's actor-gated object surface (``put``/``open``/``stat``), or None when unmounted or
    when this deployment has no object store.

    None is a first-class answer: evidence then falls back to local disk, which is where it lived
    before the store existed. Callers must NOT treat None as an error — an operator running without
    SeaweedFS is a supported deployment, not a broken one.
    """
    return host_hook("objects")


def create_engagement(client_id, name):
    """Create the CORE engagement an evidence blob is anchored to, and return its id.

    ``objects.engagement_id`` is NOT NULL for every blob (INV-OBJSTORE-01 makes tenancy a database
    fact via composite FKs), so a scribble engagement with no core engagement behind it has nowhere in
    the bucket to put a file. That is why this exists: not bookkeeping, the anchor.

    MANAGER-OR-ADMIN only in the host — establishing engagement tenancy is privileged there, and the
    seam delegates to the very same code core's own API uses rather than restating the rule. Raises
    ``PermissionError`` when refused and ``ValueError`` when the name is taken for that client;
    neither is a lotek type, so nothing here imports one.

    None when unmounted — but note that persisting evidence then fails outright: standalone Scribble
    is a testbed and its shell must supply a mock host (``scribble.testing.wire_mock_host``).
    """
    hook = host_hook("create_engagement")
    return hook(client_id, name) if hook is not None else None


def can_operate_on(engagement_id) -> bool:
    """Does the current principal hold an operator capability on this CORE engagement?

    The check for a caller that supplies its OWN ``core_engagement_id`` instead of having one created:
    creating an engagement is manager-only, but pointing at one you already operate is not, and
    refusing that would lock every plain operator out of filing evidence.
    """
    hook = host_hook("can_operate_on")
    return bool(hook(engagement_id)) if hook is not None else False


def engagement_summaries() -> list:
    """Summaries ``{id, name, client_id, client_name}`` of the current principal's visible CORE
    engagements. The Report Boards list proxies these instead of keeping a parallel engagement list.
    Empty when unmounted -- standalone Scribble has no core engagements to proxy."""
    hook = host_hook("engagement_summaries")
    return list(hook()) if hook is not None else []


def adoptable_jobs(core_engagement_id, query: str = "", limit: int = 50) -> list:
    """Scan jobs ``{id, name, targets, status, created_at}`` the current principal may adopt for the
    CLIENT that owns ``core_engagement_id`` -- the board's searchable adopt picker (#234), so an operator
    picks a job by name/target instead of pasting a UUID. Scoped host-side through ``scope_jobs_query``.
    Empty when unmounted -- standalone Scribble has no host scan jobs."""
    hook = host_hook("adoptable_jobs")
    return list(hook(core_engagement_id, query, limit)) if hook is not None else []


def job_owners(job_ids) -> dict:
    """``{job_id: owner_id}`` for the given scan jobs. ATTRIBUTION ONLY -- ``owner_id`` is not an
    authorization key (see host_contract.JobDTO), so this is a cosmetic lookup used to render WHO ran the
    source scans on a report. ``{}`` when unmounted (standalone scribble has no core jobs)."""
    hook = host_hook("job_owners")
    return dict(hook(list(job_ids))) if hook is not None else {}


def display_identity(user_id):
    """Resolve a core ``user_id`` to its ``DisplayIdentity`` (``.name``/``.label``), or None. Cosmetic;
    delegates to core's single ``resolve_display_identity`` resolver. None when unmounted / bad id."""
    hook = host_hook("display_identity")
    return hook(user_id) if hook is not None else None


def group_findings(rows: list, *, by: str) -> list:
    """Bucket finding rows through core's ONE shared bucketer (``app.finding_grouping``), reached via the
    host seam so the scribble board and the core per-job report can never drift (Phase 1b, lotek #829).

    ``rows`` are plain dicts from :func:`scribble.finding_grouping_adapter.board_finding_to_group_row`;
    ``by`` is ``"kind"`` (by vulnerability) or ``"host"``. Returns the core ``Bucket`` objects the board
    template renders. Empty when unmounted — standalone scribble has no core bucketer, so the board's
    by-vulnerability / by-host tabs hide and the assessment-group view stands alone."""
    hook = host_hook("group_findings")
    return list(hook(rows, by=by)) if hook is not None else []


def findings():
    """The host's read-only findings namespace (``get_job``/``list_findings``/``get_finding``), or
    None when unmounted. Callers treat None like an empty host (no scan data reachable)."""
    return host_hook("findings")


def verdicts_for_cves():
    """The host's threat_intel (KEV/EPSS) verdict hook (lotek#642): ``(cves: list[str]) -> (feed,
    health)``, or None when exploiteer / the seam is unmounted.

    None is a first-class answer: the enrichment driver then DEGRADES (no lookup, no snapshot) — an
    unenriched finding renders byte-identically. See ``app.host_contract.make_verdicts_for_cves`` for
    the contract; the core hook is currently a no-egress STUB.
    """
    return host_hook("verdicts_for_cves")


def cve_details_for():
    """The host's CVE-DETAIL hook: ``(cves: list[str]) -> (details, health)``, or None when this host has
    none. ``details`` holds ``{CVE: {description, remediation, references, fixed_versions, cvss_score,
    source, retrieved_at}}`` for the CVEs a source answered, and ``health`` names how each source did.
    See ``app.host_contract.make_cve_details_for``."""
    return host_hook("cve_details_for")


def mark_job_promoted(job_id, actor_obj, *, extension: str, ref_id: int) -> bool:
    hook = host_hook("mark_job_promoted")
    if hook is None:
        return False
    return bool(hook(job_id, actor_obj, extension=extension, ref_id=ref_id))


def mark_finding_promoted(finding_id, actor_obj, *, extension: str, ref_id) -> bool:
    """Per-finding promotion stamp (core #1323): the finding-level twin of ``mark_job_promoted``.
    View-gated on the finding's owning job + refuse-on-conflict, host-side. ``False`` when unmounted (an
    older core that predates the seam) — the promote still succeeds, the badge just won't light until a
    core new enough to carry the stamp is mounted."""
    hook = host_hook("mark_finding_promoted")
    if hook is None:
        return False
    return bool(hook(finding_id, actor_obj, extension=extension, ref_id=ref_id))


def finding_promoted_refs(job_id, actor_obj) -> dict:
    """Core #1323 badge read: ``{finding_id_str: ref}`` for a job's promoted findings the actor may view.
    ``{}`` when unmounted."""
    hook = host_hook("finding_promoted_refs")
    if hook is None:
        return {}
    return dict(hook(job_id, actor_obj))


def backfill_finding_promotions(pairs) -> int:
    """Core #1323 one-time backfill seam: hand core ``(finding_id, ext, ref)`` pairs it should stamp
    fill-NULL-only on its own findings. ``0`` when unmounted. See ``arm_promotion_backfill``."""
    hook = host_hook("backfill_finding_promotions")
    if hook is None:
        return 0
    return int(hook(pairs))


#: app.config flag guarding the one-shot #1323 backfill below (app-scoped, so a multi-app test process
#: runs it once per app, not once per request).
_BACKFILL_FLAG = "_scribble_promotion_backfill_done"


def arm_promotion_backfill(app, session_factory) -> None:
    """Arrange the one-time #1323 promotion backfill to run once, AFTER the host injects its bundle into
    ``cfg.extras`` (``register()`` runs before that, so the hook is absent then — exactly the
    ``arm_core_verdict_provider`` timing).

    It reads scribble's OWN ``scribble_findings.source_finding_id`` and hands core the
    ``(core_finding_id, "scribble", board_finding_id)`` pairs through the host
    ``backfill_finding_promotions`` seam — so pre-existing promotions light the findings-tab badge
    without a re-promote. THROUGH THE HOST SEAM, no cross-schema SQL join: scribble reads its table, core
    stamps its own rows fill-NULL-only. Standalone / an older core (no hook) simply never runs — there is
    no core column to backfill."""

    @app.before_request
    def _run_promotion_backfill_once():  # noqa: ANN202 — Flask before_request hook
        if app.config.get(_BACKFILL_FLAG):
            return
        hook = host_hook("backfill_finding_promotions")
        if hook is None:
            return  # extras not injected yet (retry on a later request), or standalone / old core
        try:
            from sqlalchemy import select

            from scribble.models import BoardFinding

            with session_factory() as db:
                rows = db.execute(
                    select(BoardFinding.source_finding_id, BoardFinding.id)
                    .where(BoardFinding.source_finding_id.isnot(None))
                ).all()
            hook([(sfid, "scribble", bid) for sfid, bid in rows])
        except Exception:  # noqa: BLE001 — a backfill must never take down a request
            app.logger.exception("scribble: promotion backfill failed (non-fatal)")
        # Latch after one ATTEMPT with the hook present (success or handled error): a re-promote still
        # stamps via mark_finding_promoted, so there is no need to retry a failed backfill every request.
        # ponytail: runs once PER WORKER PROCESS (app.config is per-process), so N gevent workers each run
        # it once — harmless because the core seam is fill-NULL-only (the first worker stamps, the rest
        # find every row already stamped and write nothing). A once-per-deployment latch isn't worth a
        # shared-state dependency for a cheap idempotent read.
        app.config[_BACKFILL_FLAG] = True


def list_jobs(engagement, actor_obj) -> list:
    """Reverse of ``mark_job_promoted``: the host scan jobs promoted INTO this engagement, each carrying
    ``.id`` (the job ref) and ``.promoted_at``. The host applies its own ``user_can_view_job`` to
    ``actor_obj``. Empty list when unmounted -- standalone Scribble has no jobs to reverse-index."""
    hook = host_hook("list_jobs")
    if hook is None:
        return []
    return list(hook(actor_obj, extension="scribble", ref_id=engagement.id))


def remove_job_adoption(job_id, actor_obj) -> bool:
    """Un-adopt LINK-ONLY (core #632): clear a job's promotion columns so it no longer feeds any
    engagement's Source-jobs panel. The reverse of ``mark_job_promoted``, and the LINK only -- the host
    contract touches no findings, so no promoted data is ever lost here (a destructive un-adopt deletes
    findings on the SCRIBBLE side first, then calls this to drop the link). Idempotent: clearing an
    already-unlinked job is a no-op ``True``. ``False`` when unmounted."""
    hook = host_hook("remove_job_adoption")
    if hook is None:
        return False
    return bool(hook(job_id, actor_obj))
