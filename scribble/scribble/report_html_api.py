"""WS7 UI routes: the live HTML report + its self-contained/zip export.

Registered onto the existing UI blueprint via :func:`register`, kept in its own module (per
plans/CONTRACTS.md ownership rules — WS7 does not edit ``blueprint.py``/``api.py``/``__init__.py``).
Whoever wires up routes (the driver, or ``scribble/__init__.py`` in a later sprint) calls::

    from scribble.report_html_api import register as register_report_html
    register_report_html(api_bp, bp)

Two routes:
- ``GET /engagements/<id>/report``          — live render, assets embedded (self-contained page).
- ``GET /engagements/<id>/report/export``   — download; ``?format=html`` (default), ``zip``, or the
  #627 structured-data exports ``json`` / ``csv``.
"""

from __future__ import annotations

import re
from collections.abc import Callable

from flask import Response, abort, request, url_for
from sqlalchemy import select

from scribble.artifacts_storage import artifact_bytes
from scribble.authz import authorize_engagement_view
from scribble.deps import host_user_setting, open_session
from scribble.models import ReportBoard, ScribbleSettings, ScribbleThemeOverride
from scribble.reporting.context import build_report_context
from scribble.reporting.exporters import EXPORTERS, ExportOptions, PdfExportError, get_exporter
from scribble.reporting.render_html import make_inline_artifact_url, render_report_html
from scribble.reporting.theme_registry import (
    freeze_resolved_theme,
    resolve_theme,
    thaw_resolved_theme,
)

# ext#106: the export formats whose deliverable actually carries the HTML Theme (palette/type/Mark).
# The FIRST such export is "delivery": it freezes ``report_theme_snapshot`` and from then on every render
# of this engagement serves that frozen branding. docx/pdf are UNTHEMED today (themed DOCX is Tier B) and
# json/csv are structured data, so none of them freezes -- freezing a Theme a format never rendered would
# make the live HTML diverge from the copy the client actually holds. ponytail: add docx/pdf here once
# they carry the Theme, so a PDF-only delivery freezes too.
_DELIVERY_FORMATS = frozenset({"html", "zip"})

# CRIT-4's tenancy predicate now lives in ``scribble/authz.py`` (it's also the primitive the
# blueprint-wide ``before_request`` gate uses — see that module's docstring for the full history).
# ``report_docx_api.py`` imports it from there directly, not from this module.


def _artifact_url_factory(
    engagement: ReportBoard, make_fn: Callable[[str | None], str] = make_inline_artifact_url
) -> Callable[[int], str]:
    """``artifact_url`` for ``build_report_context``: resolves inline-image nodes to the exporter's
    placeholder that bakes in the artifact's storage_path. ``make_fn`` is the exporter-specific
    placeholder builder (html vs docx bake different prefixes); defaults to the HTML one for the live
    report view."""
    # Key by str(id): content_json's inlineImage ``artifactId`` is authored in the browser and arrives
    # as a JSON string (a UUID string since lotek#335; historically a JSON int), while ``a.id`` is a
    # ``uuid.UUID``. A plain dict keyed by the UUID would miss the string every time, silently dropping
    # every inline image from the report. str() on both sides normalises int/str/UUID uniformly.
    by_id = {str(a.id): a.storage_path for a in engagement.artifacts if a.include_in_report}

    def _url(artifact_id: int) -> str:
        return make_fn(by_id.get(str(artifact_id)) if artifact_id is not None else None)

    return _url


def _slugify(value: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9]+", "-", value or "").strip("-").lower()
    return slug or "report"


def _engagement_loot(engagement: ReportBoard):
    """A lazy provider of the engagement's RAW job loot — every scan-tool output blob (nmap/winpeas/
    sslyze/…) core stored for this engagement's jobs — as ``(arcname, bytes)`` for the zip bundle.

    Reads through the host objects seam (``host.objects().list(kind="artifact")`` + ``.open``), which is
    tenancy-scoped to the current actor by core, so an operator only ever bundles loot they may view. The
    report's own attached evidence rides in ``artifacts/``; this is everything the tools produced, so the
    ZIP is the whole engagement. Empty (yields nothing) when no object store is mounted or the engagement
    carries no core anchor — a standalone scribble with no host has no job loot to gather."""
    def _gen():
        from scribble import host
        from scribble.deps import current_actor
        objs = host.objects()
        core_id = engagement.core_engagement_id
        if objs is None or core_id is None:
            return
        actor = current_actor()
        used: set[str] = set()
        for ref in objs.list(actor, engagement_id=core_id, kind="artifact"):
            stem = f"{ref.job_id or 'engagement'}/{ref.filename or ref.id}"
            arcname, n = stem, 1
            while arcname in used:          # two jobs can produce a same-named file; keep both
                arcname = f"{ref.job_id or 'engagement'}/{n}_{ref.filename or ref.id}"
                n += 1
            used.add(arcname)
            try:
                with objs.open(actor, ref.id) as fh:
                    data = fh.read()
            except Exception:               # noqa: BLE001 — one unreadable blob must not sink the bundle
                continue
            yield (arcname, data)
    return _gen



def _override_theme_sources(db):
    """``(lookup, names, install_default)`` for this install's Theme configuration.

    ``reporting/`` never touches a session -- the renderers are pure functions over a frozen
    ``ReportContext``, which is what lets the whole report suite run with no database. So an override
    Theme reaches the renderer the same way evidence bytes do: as an injected callable plus the list of
    names the switcher should offer. A caller with no database (a test, a standalone render) passes
    neither and gets bundled + installed Themes only.

    Names are CASE-FOLDED on the way out. `theme_registry.resolve_theme` lower-cases the requested
    name and the switcher renders the folded name as its `<option value>`, so a row stored as `Acme`
    would be offered as `acme` and then fail to look up -- silently falling back to `auto`, which is a
    Theme that appears in the list and does nothing when picked. Folding here fixes existing rows;
    `themes_api` also folds at write time so new ones are canonical.
    """
    # NAMES ONLY for the switcher, and the payload fetched LAZILY for the one Theme actually selected.
    # Loading every override Theme's full `source_toml` on every report render and every export -- to
    # use at most one of them -- grew the per-render cost with the number of Themes an install had
    # accumulated, for no benefit. The switcher needs names; the renderer needs one payload.
    names = tuple(
        sorted(
            (n or "").strip().lower()
            for n in db.scalars(select(ScribbleThemeOverride.name))
        )
    )

    def lookup(name: str) -> str | None:
        """Fetch one override Theme's TOML. Closes over the request's session, which is still open:
        the renderer is called inside the same `with open_session()` block."""
        folded = (name or "").strip().lower()
        if folded not in names:
            return None  # spares a query for the overwhelmingly common bundled/installed case
        return db.scalar(
            select(ScribbleThemeOverride.source_toml).where(ScribbleThemeOverride.name == folded)
        )

    settings = db.scalar(select(ScribbleSettings).where(ScribbleSettings.slot == "default"))
    install_default = (settings.default_report_theme if settings else None) or None
    return lookup, names, install_default


def _selected_theme(install_default: str | None, engagement_theme: str | None = None) -> str | None:
    """The Theme name to render with: an explicit `?theme=` wins, then the READER'S OWN preference,
    then this ENGAGEMENT's own Theme (ext#106), then this install's default.

    ``engagement_theme`` (``ReportBoard.report_theme``, NULL = inherit) sits directly above the install
    default because that is exactly what it is: a per-engagement replacement for it. A reader's personal
    preference still outranks it -- a preference is about how one operator likes to READ, the frozen
    snapshot is what governs a delivered copy -- and ``?theme=`` outranks everything here so the switcher
    and a shared link keep working. (This precedence only matters BEFORE delivery; once a snapshot is
    frozen it is rendered verbatim and none of these rungs is consulted.)

    Without this the per-install default was settable, validated and audited but had NO READER -- an
    admin could pick the Theme every report inherits and nothing inherited it. An explicit query value
    still wins, so the switcher keeps working and a shared report URL keeps meaning what it says.

    The middle rung is the per-user preference (`[[user_settings]]`, `deps.host_user_setting`), and its
    position is the whole design:

    * BELOW `?theme=`, so a URL someone was sent renders the Theme that URL names, not the recipient's
      taste -- a shared link has to mean the same thing to everybody who opens it.
    * ABOVE the install default, so choosing a Theme actually takes effect for the person who chose it.
    * Invisible on a SHARE or PAT path by construction, not by a check here: the host's reader resolves
      the session user and answers `default` when there isn't one, so an unauthenticated share link
      falls through to the install default. A client opening a report never sees an operator's
      preference, and no code here has to remember that.

    An unknown/removed Theme name degrades the same way an untrusted `?theme=` does -- the caller
    resolves it and falls back -- which is why the preference is stored as free text rather than a
    `choice`: the valid set is bundled Themes plus this install's `scribble_theme_overrides` rows, so it
    is not knowable when the manifest is written.
    """
    requested = (request.args.get("theme") or "").strip()
    if requested:
        return requested
    preferred = str(host_user_setting("preferred_report_theme", "") or "").strip()
    return preferred or (engagement_theme or None) or install_default


def register(api_bp, bp) -> None:
    """Attach the report routes to the UI blueprint ``bp``.

    ``api_bp`` is accepted to match the WS7 route-registration contract; the report is served as
    HTML/binary (not JSON), so no routes are added to the JSON API blueprint today.
    """

    @bp.get("/engagements/<uuid:engagement_id>/report")
    def engagement_report(engagement_id: int):
        with open_session() as db:
            engagement = db.get(ReportBoard, engagement_id)
            if engagement is None:
                abort(404)
            authorize_engagement_view(engagement)
            _override_lookup, _override_names, _install_default = _override_theme_sources(db)
            ctx = build_report_context(engagement, artifact_url=_artifact_url_factory(engagement))
            # ext#106: once delivered, the frozen snapshot wins over every mutable input (install
            # default / override row / reader preference / ?theme=), so re-opening a delivered report
            # shows the branding the client's copy has. The live view only READS it -- delivery (the
            # freeze) happens on export, never on a mere page view.
            _snap = engagement.report_theme_snapshot
            _frozen = thaw_resolved_theme(_snap) if _snap else None
            html_doc = render_report_html(
                ctx,
                inline_assets=True,
                artifact_bytes=artifact_bytes,
                engagement_url=url_for("scribble.engagement_board", engagement_id=engagement_id),
                dashboard_url=url_for("scribble.dashboard"),
                export_url=url_for("scribble.engagement_report_export", engagement_id=engagement_id),
                layout=request.args.get("layout"),
                theme=_selected_theme(_install_default, engagement.report_theme),
                template=request.args.get("template"),
                override_lookup=_override_lookup,
                override_theme_names=_override_names,
                resolved_theme=_frozen,
            )
        return Response(html_doc, mimetype="text/html")

    @bp.get("/engagements/<uuid:engagement_id>/report/export")
    def engagement_report_export(engagement_id: int):
        # One registry lookup replaces the per-format ladder: html · docx · pdf · json · csv · zip all
        # dispatch the same way, and a new format is a registration, not another branch here. Unknown
        # ``?format=`` degrades to html (the historic fallthrough).
        fmt = (request.args.get("format") or "html").strip().lower()
        exporter = get_exporter(fmt) or EXPORTERS["html"]
        with open_session() as db:
            engagement = db.get(ReportBoard, engagement_id)
            if engagement is None:
                abort(404)
            authorize_engagement_view(engagement)
            override_lookup, override_names, install_default = _override_theme_sources(db)
            # ext#106: a delivered engagement renders its FROZEN Theme; an undelivered one resolves live
            # and, if THIS export is the first themed deliverable, that resolution is frozen now -- the
            # first export is "delivery". Written once (immutable): an existing snapshot is never
            # recomputed, so re-exporting after the install default changes still serves the delivered
            # branding.
            if engagement.report_theme_snapshot:
                resolved_theme = thaw_resolved_theme(engagement.report_theme_snapshot)
            else:
                resolved_theme = resolve_theme(
                    _selected_theme(install_default, engagement.report_theme),
                    override_lookup=override_lookup,
                )
                if fmt in _DELIVERY_FORMATS:
                    engagement.report_theme_snapshot = freeze_resolved_theme(resolved_theme)
                    db.commit()
            # The inline-image placeholder is renderer-specific, so build the ctx with THIS exporter's
            # factory; structured-data exporters (csv/json) embed no bytes and need none.
            ctx = build_report_context(
                engagement,
                artifact_url=(
                    _artifact_url_factory(engagement, exporter.inline_url) if exporter.inline_url else None
                ),
            )
            slug = _slugify(engagement.name)
            opts = ExportOptions(
                artifact_bytes=artifact_bytes,
                engagement_url=url_for("scribble.engagement_board", engagement_id=engagement_id),
                dashboard_url=url_for("scribble.dashboard"),
                layout=request.args.get("layout"),
                theme=_selected_theme(install_default, engagement.report_theme),
                template=request.args.get("template"),
                override_lookup=override_lookup,
                override_theme_names=override_names,
                resolved_theme=resolved_theme,
                # The zip bundle includes the whole engagement's raw job loot by default; `?loot=0` opts
                # out for a lighter report-only archive. Only the zip exporter calls this.
                loot=None if request.args.get("loot") == "0" else _engagement_loot(engagement),
            )
            try:
                payload = exporter.render(ctx, opts)
            except PdfExportError as exc:
                abort(503, description=str(exc))

        return Response(
            payload,
            mimetype=exporter.media_type,
            headers={"Content-Disposition": f'attachment; filename="{slug}-report.{exporter.extension}"'},
        )
