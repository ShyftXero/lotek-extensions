"""Human-facing UI — one page: file a report, see your own, and (as an admin) respond to anyone's.

Plain HTML form POSTs that work without JavaScript. With it, the page sends the same forms by ``fetch``
and the editor uploads pasted images, so those routes also answer in JSON. Every route resolves its
authorization through ``bugreport.service``: the same functions the PAT machine API uses.

A report the caller may not see is **404, never 403** (INV-TENANCY-01, no existence oracle).
"""

from __future__ import annotations

import logging
import uuid

from flask import Blueprint, abort, jsonify, redirect, render_template, request, url_for
from markupsafe import Markup

from bugreport._version import __version__
from bugreport.deps import (
    current_actor_id,
    current_actor_is_admin,
    current_actor_username,
    get_config,
    host_audit,
    host_blobs,
    host_can_write,
    is_standalone,
    max_attachment_bytes,
    share_ttl_days,
)
from bugreport.downloads import send_attachment
from bugreport.models import MAX_BODY, MAX_TITLE, ReportStatus
from bugreport.render_html import body_to_doc, render_body
from bugreport.service import (
    LIST_LIMIT,
    Denied,
    Invalid,
    StorageError,
    add_pending,
    admin_act,
    attach,
    delete_attachment,
    delete_own,
    load_attachment_by_token,
    load_attachment_visible,
    load_pending,
    load_visible,
    maybe_purge_pending,
    share_attachment,
    submit,
    unshare_attachment,
    update_own,
)
from bugreport.service import visible_reports as _visible_reports

_log = logging.getLogger(__name__)

bp = Blueprint("bugreport", __name__, template_folder="templates")


def _editor_api_base(report_id=None) -> str:
    """The apiBase the kit editor mounts with: ``/<mount>/<report_id>/api`` for a report, and
    ``/<mount>/pending`` for one that is not filed yet. Derived from the upload routes so it tracks the
    mount prefix instead of hardcoding it."""
    upload_url = (
        url_for("bugreport.upload_pending") if report_id is None
        else url_for("bugreport.upload_artifact", report_id=report_id)
    )
    return upload_url.rsplit("/artifacts", 1)[0]


def _render_report_body(report):
    """A report's stored body -> sanitized HTML, with inline-image artifacts resolved to THIS report's
    own raw-artifact URLs (visibility-gated, same-origin).

    The reporter controls the document's shape, and a list page renders many reports. So a body that
    cannot be rendered costs only itself: the reader gets a fixed text, and the log names the report."""
    try:
        rendered = render_body(
            report.body,
            artifact_url=lambda aid: url_for(
                "bugreport.artifact_raw", report_id=report.id, attachment_id=aid
            ),
        )
        rendered.encode("utf-8")  # a lone surrogate would otherwise fail later, with the whole response
    except Exception:
        _log.warning("bugreport: the body of report %s cannot be rendered", report.id, exc_info=True)
        return Markup("<p>This body cannot be shown.</p>")
    return rendered


@bp.context_processor
def _inject_base():
    cfg = get_config()
    return {
        "bugreport_base": cfg.base_template,
        "bugreport_version": __version__,
        "bugreport_can_write": host_can_write(),
        "bugreport_is_admin": current_actor_is_admin(),
        "bugreport_statuses": [s.value for s in ReportStatus],
        "bugreport_max_title": MAX_TITLE,
        "bugreport_max_body": MAX_BODY,
        "bugreport_list_limit": LIST_LIMIT,
        "bugreport_max_attachment_mb": max_attachment_bytes() // 1024**2,
        # Kit reporting-editor wiring for the templates.
        "bugreport_render_body": _render_report_body,
        "bugreport_body_doc": body_to_doc,
        "bugreport_editor_api_base": _editor_api_base,
        # Names one opening of the create form, so that a double submit files one report.
        "bugreport_new_submission": lambda: uuid.uuid4().hex,
    }


def _require_write():
    if not host_can_write():
        abort(403)


def _back(*, notice: str | None = None, error: str | None = None, detail: str | None = None):
    """Post/Redirect/Get back to the list. `notice`/`error` are short CODES, not free text: the template
    maps a known code to a fixed message and renders nothing for an unknown one, so a hand-crafted
    `?error=<anything>` link can't reflect attacker-chosen text into the page's banner chrome. `url_for`
    drops a None arg (a plain success carries no query string). Validation failures (`Invalid`) land here
    as an error code; an authorization refusal (`Denied`) stays a hard 403, never a banner.

    The page's own script asks for JSON, so that a refused form stays on the screen with its draft. It
    gets the address to go to, or a 400 with `detail`, which must be text this extension wrote."""
    location = url_for("bugreport.index", notice=notice, error=error)
    if request.accept_mimetypes.best != "application/json":
        return redirect(location)
    if error is not None and notice is None:
        return jsonify(error=detail or "something in that form could not be saved"), 400
    return jsonify(location=location)


def _load_or_404(db, report_id: uuid.UUID):
    report = load_visible(
        db, report_id, actor_id=current_actor_id(), is_admin=current_actor_is_admin()
    )
    if report is None:
        abort(404)
    return report


def _purge_expired_images():
    """Core has no scheduled job for an extension, so opening the page is what triggers the cleanup."""
    blobs = host_blobs()
    if blobs is None:
        return
    try:
        with get_config().session_factory() as db:
            maybe_purge_pending(db, blobs)
    except Exception:  # noqa: BLE001 - housekeeping must never break the page it runs on
        _log.warning("bugreport: the sweep of pending images failed", exc_info=True)


@bp.get("/")
def index():
    """Your reports; plus, for an admin, everyone's."""
    _purge_expired_images()
    actor_id, is_admin = current_actor_id(), current_actor_is_admin()
    standalone = is_standalone()
    with get_config().session_factory() as db:
        # An admin's OWN list is still their own rows — the "all" table is the extra, not a replacement.
        # Standalone is the exception: one local user owns everything, so there is nothing to split.
        mine = (
            _visible_reports(db, actor_id=actor_id, is_admin=standalone)
            if (actor_id is not None or standalone)
            else []
        )
        show_all = is_admin and not standalone
        every = _visible_reports(db, actor_id=actor_id, is_admin=True) if show_all else []
        return render_template("bugreport/list.html", mine=mine, every=every, standalone=standalone)


@bp.post("/")
def file_report():
    _require_write()
    with get_config().session_factory() as db:
        try:
            _report, image_missing = submit(
                db,
                reporter_id=current_actor_id(),
                reporter_name=current_actor_username(),
                title=request.form.get("title"),
                body=request.form.get("body"),
                submission=request.form.get("submission"),
                standalone=is_standalone(),
            )
        except Denied as exc:
            abort(403, str(exc))
        except Invalid as exc:
            return _back(error="invalid", detail=str(exc))
        except ValueError:
            # Not ours: a uuid/int parse, SQLAlchemy, the JSON decoder. The message describes
            # internals, so it is logged and never rendered (CodeQL: information exposure).
            _log.warning("bugreport: unexpected ValueError on %s", request.path, exc_info=True)
            return _back(error="invalid")
    return _back(notice="filed", error="image_missing" if image_missing else None)


@bp.post("/<uuid:report_id>/update")
def update(report_id: uuid.UUID):
    """The reporter edits their own report's text."""
    _require_write()
    with get_config().session_factory() as db:
        report = _load_or_404(db, report_id)
        try:
            update_own(
                db,
                report,
                actor_id=current_actor_id(),
                title=request.form.get("title"),
                body=request.form.get("body"),
                standalone=is_standalone(),
            )
        except Denied as exc:
            abort(403, str(exc))
        except Invalid as exc:
            return _back(error="invalid", detail=str(exc))
        except ValueError:
            # Not ours: a uuid/int parse, SQLAlchemy, the JSON decoder. The message describes
            # internals, so it is logged and never rendered (CodeQL: information exposure).
            _log.warning("bugreport: unexpected ValueError on %s", request.path, exc_info=True)
            return _back(error="invalid")
    return _back(notice="updated")


@bp.post("/<uuid:report_id>/delete")
def delete(report_id: uuid.UUID):
    """The reporter deletes their own report (a real delete)."""
    _require_write()
    with get_config().session_factory() as db:
        report = _load_or_404(db, report_id)
        try:
            delete_own(db, report, actor_id=current_actor_id(), standalone=is_standalone())
        except Denied as exc:
            abort(403, str(exc))
    return _back(notice="deleted")


@bp.post("/<uuid:report_id>/respond")
def respond(report_id: uuid.UUID):
    """Admin: set the status and leave the note the reporter reads. ``status=deleted`` tombstones."""
    _require_write()
    with get_config().session_factory() as db:
        report = _load_or_404(db, report_id)
        try:
            admin_act(
                db,
                report,
                is_admin=current_actor_is_admin(),
                status=request.form.get("status"),
                note=request.form.get("note"),
                host_audit=host_audit(),
            )
        except Denied as exc:
            abort(403, str(exc))
        except Invalid:
            return _back(error="invalid")
        except ValueError:
            # Not ours: a uuid/int parse, SQLAlchemy, the JSON decoder. The message describes
            # internals, so it is logged and never rendered (CodeQL: information exposure).
            _log.warning("bugreport: unexpected ValueError on %s", request.path, exc_info=True)
            return _back(error="invalid")
    return _back(notice="responded")


# --------------------------------------------------------------------------- attachments


def _blobs_or_503():
    blobs = host_blobs()
    if blobs is None:
        # Standalone, or a host with no object store. Say so rather than accepting an upload that
        # goes nowhere — a silent no-op here would look exactly like success.
        abort(503, "file storage is unavailable")
    return blobs


@bp.post("/<uuid:report_id>/attachments")
def upload_attachment(report_id: uuid.UUID):
    """Attach a file to a report the caller may see."""
    _require_write()
    blobs = _blobs_or_503()
    upload = request.files.get("file")
    if upload is None or not upload.filename:
        return _back(error="no_file")
    with get_config().session_factory() as db:
        try:
            attach(
                db, blobs, report_id,
                actor_id=current_actor_id(), is_admin=current_actor_is_admin(),
                filename=upload.filename, claimed_type=upload.mimetype, stream=upload.stream,
                max_bytes=max_attachment_bytes(),
            )
        except Denied as exc:
            abort(403, str(exc))
        except StorageError:
            abort(503, "file storage is unavailable")
        except Invalid:
            return _back(error="upload")
        except ValueError:
            _log.warning("bugreport: unexpected ValueError on %s", request.path, exc_info=True)
            return _back(error="invalid")
    return _back(notice="attached")


@bp.get("/attachments/<uuid:attachment_id>/download")
def download_attachment(attachment_id: uuid.UUID):
    """The AUTHENTICATED path: identity decides, exactly like the report it hangs off."""
    blobs = _blobs_or_503()
    with get_config().session_factory() as db:
        row = load_attachment_visible(
            db, attachment_id, actor_id=current_actor_id(), is_admin=current_actor_is_admin()
        )
        if row is None:
            abort(404)
        try:
            return send_attachment(row, blobs)
        except KeyError:
            # The row survived its bytes. Not a 500: nothing is wrong with the request.
            _log.warning("bugreport: attachment %s has no stored bytes", attachment_id)
            abort(404)
        except StorageError:
            # The object store is configured but unreachable — the read-path twin of the upload 503.
            _log.warning("bugreport: storage unavailable reading attachment %s", attachment_id, exc_info=True)
            abort(503, "file storage is unavailable")


# --------------------------------------------------------------------------- editor inline artifacts
#
# The kit reporting editor pastes/drops images to `apiBase + "/artifacts"` and renders them from
# `apiBase + "/artifacts/<id>/raw"`. `_editor_api_base` picks one of two such pairs, and both are thin
# wrappers over the SAME hardened store the manual upload uses (one size cap, one magic-byte sniff, one
# `send_attachment`), differing in that the POST answers in JSON:
#
# * "/<report_id>/api" on a saved report. The image IS a normal report attachment from the start.
# * "/pending" on the create form. The image waits, visible to its uploader only, until `service.submit`
#   turns it into an attachment of the new report or the sweep deletes it.
#
# Mounted in lotek the host wraps `fetch` to attach X-CSRFToken, so the editor's POST clears CSRF.


def _store_editor_image(store, url_of):
    """Run one editor upload and answer ``{id, url}``, or ``{error}`` with a reason the editor shows.

    ``store(db, blobs, **upload)`` saves the file and returns its row. ``url_of(id)`` is its raw URL."""
    _require_write()
    blobs = _blobs_or_503()
    upload = request.files.get("file")
    if upload is None or not upload.filename:
        return jsonify(error="no file was supplied"), 400
    with get_config().session_factory() as db:
        try:
            row = store(
                db, blobs, actor_id=current_actor_id(), filename=upload.filename,
                claimed_type=upload.mimetype, stream=upload.stream, max_bytes=max_attachment_bytes(),
            )
        except Denied as exc:
            return jsonify(error=str(exc)), 403
        except StorageError:
            return jsonify(error="file storage is unavailable"), 503
        except Invalid as exc:
            return jsonify(error=str(exc)), 400
        except ValueError:
            _log.warning("bugreport: unexpected ValueError on %s", request.path, exc_info=True)
            return jsonify(error="the image could not be read"), 400
        artifact_id = str(row.id)
    return jsonify(id=artifact_id, url=url_of(artifact_id))


def _send_editor_image(row, blobs):
    """Serve one image to the editor or the read view. ``row`` is ``None`` when the caller may not see it."""
    if row is None:
        abort(404)
    try:
        return send_attachment(row, blobs)
    except KeyError:
        _log.warning("bugreport: image %s has no stored bytes", row.id)
        abort(404)
    except StorageError:
        _log.warning("bugreport: storage unavailable reading image %s", row.id, exc_info=True)
        abort(503, "file storage is unavailable")


@bp.post("/<uuid:report_id>/api/artifacts")
def upload_artifact(report_id: uuid.UUID):
    """The editor's image sink on a saved report: the file is an attachment at once."""
    return _store_editor_image(
        lambda db, blobs, **upload: attach(
            db, blobs, report_id, is_admin=current_actor_is_admin(), **upload
        ),
        lambda aid: url_for("bugreport.artifact_raw", report_id=report_id, attachment_id=aid),
    )


@bp.get("/<uuid:report_id>/api/artifacts/<uuid:attachment_id>/raw")
def artifact_raw(report_id: uuid.UUID, attachment_id: uuid.UUID):
    """Serve one inline-image artifact for the editor / read view. Same identity gate as the download
    route (visibility inherited from the report); loaded via <img>, which renders it regardless of the
    attachment Content-Disposition. The report_id in the path must own the attachment (a 404 otherwise —
    no existence oracle, INV-TENANCY-01)."""
    blobs = _blobs_or_503()
    with get_config().session_factory() as db:
        row = load_attachment_visible(
            db, attachment_id, actor_id=current_actor_id(), is_admin=current_actor_is_admin()
        )
        return _send_editor_image(row if row and row.report_id == report_id else None, blobs)


@bp.post("/pending/artifacts")
def upload_pending():
    """The editor's image sink on the create form: the image waits until its report is filed."""
    return _store_editor_image(
        add_pending, lambda aid: url_for("bugreport.pending_raw", pending_id=aid)
    )


@bp.get("/pending/artifacts/<uuid:pending_id>/raw")
def pending_raw(pending_id: uuid.UUID):
    """Serve a pending image to the person who uploaded it. A 404 for everybody else, admins included."""
    blobs = _blobs_or_503()
    with get_config().session_factory() as db:
        return _send_editor_image(load_pending(db, pending_id, actor_id=current_actor_id()), blobs)


@bp.get("/s/<token>")
def shared_attachment(token: str):
    """The ANONYMOUS path: the URL *is* the credential.

    Reachable without a session because the manifest declares ``[host] public_prefix = "/s"``, which
    core validated to be a strict sub-path of this extension's own mount. Everything about it is
    deliberately narrow:

    * it takes a FULL 256-bit token and returns one file, so there is nothing to enumerate;
    * there is no anonymous list, count, search or metadata surface anywhere in this extension, which
      is what keeps a no-engagement row inside INV-TENANCY-06's rule;
    * a wrong token is a flat 404 with no hint whether the file exists.
    """
    # Token FIRST, store second. Checking the store first meant an anonymous prober with a junk token
    # got a 503 when the object store was misconfigured and a 404 when it was fine — a free signal about
    # our infrastructure, handed to someone who has presented no credential. A wrong token is now always
    # a flat 404.
    with get_config().session_factory() as db:
        row = load_attachment_by_token(db, token)
        if row is None:
            abort(404)
        blobs = _blobs_or_503()
        try:
            return send_attachment(row, blobs)
        except KeyError:
            abort(404)
        except StorageError:
            # The token already proved the holder may read this file — a 503 here leaks nothing a
            # wrong token would hide, and matches the authenticated download path.
            _log.warning("bugreport: storage unavailable reading shared attachment", exc_info=True)
            abort(503, "file storage is unavailable")


@bp.post("/attachments/<uuid:attachment_id>/share")
def share(attachment_id: uuid.UUID):
    """Mint or ROTATE the share link. Rotating is how a leaked link is revoked."""
    _require_write()
    with get_config().session_factory() as db:
        try:
            share_attachment(
                db, attachment_id, actor_id=current_actor_id(), is_admin=current_actor_is_admin(),
                host_audit=host_audit(), ttl_days=share_ttl_days(),
            )
        except Denied as exc:
            abort(403, str(exc))
    return _back(notice="shared")


@bp.post("/attachments/<uuid:attachment_id>/unshare")
def unshare(attachment_id: uuid.UUID):
    _require_write()
    with get_config().session_factory() as db:
        try:
            unshare_attachment(
                db, attachment_id, actor_id=current_actor_id(), is_admin=current_actor_is_admin(),
                host_audit=host_audit(),
            )
        except Denied as exc:
            abort(403, str(exc))
    return _back(notice="unshared")


@bp.post("/attachments/<uuid:attachment_id>/delete")
def remove_attachment(attachment_id: uuid.UUID):
    _require_write()
    blobs = _blobs_or_503()
    with get_config().session_factory() as db:
        try:
            delete_attachment(
                db, blobs, attachment_id,
                actor_id=current_actor_id(), is_admin=current_actor_is_admin(),
            )
        except Denied as exc:
            abort(403, str(exc))
    return _back(notice="removed")
