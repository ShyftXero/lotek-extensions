"""Human-facing UI — one page: file a report, see your own, and (as an admin) respond to anyone's.

Plain HTML form POSTs, no JavaScript and no cookie-authed JSON API: the whole feature is a text box and
a list, and the platform already has forms. Every route resolves its authorization through
``bugreport.service`` — the same functions the PAT machine API uses.

A report the caller may not see is **404, never 403** (INV-TENANCY-01, no existence oracle).
"""

from __future__ import annotations

import logging
import uuid

from flask import Blueprint, abort, jsonify, redirect, render_template, request, url_for
from werkzeug.exceptions import HTTPException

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
from bugreport.models import MAX_ATTACHMENTS_PER_REPORT, MAX_BODY, MAX_TITLE, ReportStatus
from bugreport.render_html import body_to_doc, render_body
from bugreport.service import (
    LIST_LIMIT,
    Denied,
    Invalid,
    StorageError,
    admin_act,
    attach,
    create,
    delete_attachment,
    delete_own,
    load_attachment_by_token,
    load_attachment_visible,
    load_visible,
    share_attachment,
    unshare_attachment,
    update_own,
)
from bugreport.service import visible_reports as _visible_reports

_log = logging.getLogger(__name__)

bp = Blueprint("bugreport", __name__, template_folder="templates", static_folder="static")


def _editor_api_base(report_id) -> str:
    """The apiBase the kit editor mounts with for a report: ``/<mount>/<report_id>/api``. Derived from
    the artifact route so it tracks the mount prefix instead of hardcoding it."""
    return url_for("bugreport.upload_artifact", report_id=report_id).rsplit("/artifacts", 1)[0]


def _render_report_body(report):
    """A report's stored body -> sanitized HTML, with inline-image artifacts resolved to THIS report's
    own raw-artifact URLs (visibility-gated, same-origin)."""
    return render_body(
        report.body,
        artifact_url=lambda aid: url_for("bugreport.artifact_raw", report_id=report.id, attachment_id=aid),
    )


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
        "bugreport_max_attachment_bytes": max_attachment_bytes(),
        "bugreport_max_attachments": MAX_ATTACHMENTS_PER_REPORT,
        # Kit reporting-editor wiring for the templates.
        "bugreport_render_body": _render_report_body,
        "bugreport_body_doc": body_to_doc,
        "bugreport_editor_api_base": _editor_api_base,
    }


_FORM_ERRORS = {
    "invalid": "Check the title and body limits. Your draft is unchanged.",
    "no_file": "Select a file to attach.",
    "upload": "File exceeds the upload size or attachment count limit. Your draft is unchanged.",
}


def _wants_json():
    return request.accept_mimetypes.best == "application/json"


@bp.errorhandler(HTTPException)
def _http_error(exc):
    if _wants_json() or request.endpoint == "bugreport.upload_artifact":
        return jsonify(error=exc.description), exc.code
    return exc


def _require_write():
    if not host_can_write():
        abort(403)


def _back(*, notice: str | None = None, error: str | None = None):
    """Post/Redirect/Get back to the list. `notice`/`error` are short CODES, not free text: the template
    maps a known code to a fixed message and renders nothing for an unknown one, so a hand-crafted
    `?error=<anything>` link can't reflect attacker-chosen text into the page's banner chrome. `url_for`
    drops a None arg (a plain success carries no query string). Validation failures (`Invalid`) land here
    as an error code; an authorization refusal (`Denied`) stays a hard 403, never a banner."""
    location = url_for("bugreport.index", notice=notice, error=error)
    if _wants_json():
        if error:
            return jsonify(error=_FORM_ERRORS[error]), 400
        return jsonify(ok=True, location=location)
    return redirect(location)


def _load_or_404(db, report_id: uuid.UUID):
    report = load_visible(
        db, report_id, actor_id=current_actor_id(), is_admin=current_actor_is_admin()
    )
    if report is None:
        abort(404)
    return report


@bp.get("/")
def index():
    """Your reports; plus, for an admin, everyone's."""
    return _render_index()


def _render_index(*, draft=None, form_error=None):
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
        return render_template(
            "bugreport/list.html", mine=mine, every=every, standalone=standalone,
            draft=draft or {}, form_error=form_error,
        )


def _invalid_form(report_id=None):
    if _wants_json():
        return _back(error="invalid")
    # Render the rejected values in this response. Do not store draft text in cookies or query strings.
    draft = {
        "report_id": str(report_id) if report_id else "",
        "title": request.form.get("title", ""),
        "body": request.form.get("body", ""),
    }
    return _render_index(draft=draft, form_error=_FORM_ERRORS["invalid"]), 400


@bp.post("/")
def file_report():
    _require_write()
    with get_config().session_factory() as db:
        try:
            create(
                db,
                reporter_id=current_actor_id(),
                reporter_name=current_actor_username(),
                title=request.form.get("title"),
                body=request.form.get("body"),
                standalone=is_standalone(),
            )
        except Denied as exc:
            abort(403, str(exc))
        except Invalid:
            return _invalid_form()
        except ValueError:
            # Not ours: a uuid/int parse, SQLAlchemy, the JSON decoder. The message describes
            # internals, so it is logged and never rendered (CodeQL: information exposure).
            _log.warning("bugreport: unexpected ValueError on %s", request.path, exc_info=True)
            return _invalid_form()
    return _back(notice="filed")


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
        except Invalid:
            return _invalid_form(report_id)
        except ValueError:
            # Not ours: a uuid/int parse, SQLAlchemy, the JSON decoder. The message describes
            # internals, so it is logged and never rendered (CodeQL: information exposure).
            _log.warning("bugreport: unexpected ValueError on %s", request.path, exc_info=True)
            return _invalid_form(report_id)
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


def _upload_id():
    raw = request.form.get("upload_id")
    if not raw:
        return None
    try:
        value = uuid.UUID(raw)
    except ValueError:
        abort(400, "invalid upload identifier")
    if value.version != 7:
        abort(400, "invalid upload identifier")
    return value


@bp.post("/<uuid:report_id>/attachments")
def upload_attachment(report_id: uuid.UUID):
    """Attach a file to a report the caller may see."""
    _require_write()
    with get_config().session_factory() as db:
        _load_or_404(db, report_id)
        blobs = _blobs_or_503()
        upload = request.files.get("file")
        if upload is None or not upload.filename:
            return _back(error="no_file")
        try:
            attach(
                db, blobs, report_id,
                actor_id=current_actor_id(), is_admin=current_actor_is_admin(),
                filename=upload.filename, claimed_type=upload.mimetype, stream=upload.stream,
                max_bytes=max_attachment_bytes(), attachment_id=_upload_id(),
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
# `apiBase + "/artifacts/<id>/raw"`. bugreport mounts the editor with apiBase = "/<report_id>/api", so
# these two routes ARE the editor's artifact sink + source — thin wrappers over the SAME hardened
# attachment store (`service.attach` / `send_attachment`) the manual upload uses, differing only in
# that the POST returns JSON the editor consumes instead of redirecting. An inline image therefore IS a
# normal report attachment: same 25 MiB cap, same magic-byte sniff, same reporter+admin visibility.
# Mounted in lotek the host wraps `fetch` to attach X-CSRFToken, so the editor's POST clears CSRF.


@bp.post("/<uuid:report_id>/api/artifacts")
def upload_artifact(report_id: uuid.UUID):
    """The editor's inline-image sink: attach the pasted file to the report and return {id, url}."""
    _require_write()
    with get_config().session_factory() as db:
        _load_or_404(db, report_id)
        blobs = _blobs_or_503()
        upload = request.files.get("file")
        if upload is None or not upload.filename:
            abort(400, "Select a PNG, JPEG, GIF, or WebP image.")
        try:
            row = attach(
                db, blobs, report_id,
                actor_id=current_actor_id(), is_admin=current_actor_is_admin(),
                filename=upload.filename, claimed_type=upload.mimetype, stream=upload.stream,
                max_bytes=max_attachment_bytes(), inline_only=True, attachment_id=_upload_id(),
            )
        except Denied as exc:
            abort(403, str(exc))
        except StorageError:
            abort(503, "file storage is unavailable")
        except Invalid as exc:
            abort(400, str(exc))
        except ValueError:
            _log.warning("bugreport: unexpected ValueError on %s", request.path, exc_info=True)
            abort(400, "invalid")
        artifact_id = str(row.id)
    return jsonify({
        "id": artifact_id,
        "url": url_for("bugreport.artifact_raw", report_id=report_id, attachment_id=artifact_id),
    })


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
        if row is None or row.report_id != report_id:
            abort(404)
        try:
            return send_attachment(row, blobs)
        except KeyError:
            _log.warning("bugreport: artifact %s has no stored bytes", attachment_id)
            abort(404)
        except StorageError:
            _log.warning("bugreport: storage unavailable reading artifact %s", attachment_id, exc_info=True)
            abort(503, "file storage is unavailable")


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
