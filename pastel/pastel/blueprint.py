"""Human-facing UI, a markdown editor, the author's own paste list, an authed owner preview, and the
PUBLIC GUID view + ``/raw``.

Two surfaces, deliberately split by how a read is counted:

* **Owner surface** (``/``, ``/<paste_id>...``) is session-authed and keys on ``paste_id`` (the internal
  UUID PK). The owner previewing their own paste does NOT count as a read (#369: key on the unguessable
  GUID fetch, not an authed owner view).
* **Public surface** (``/p/<guid>`` + ``/p/<guid>/raw``) is UNAUTHENTICATED, the GUID *is* the
  credential, and every fetch that returns content runs the full access gate and counts as a read.
  A read-limited paste returns content only to a POST: a GET is what a link unfurler sends, so it must
  not spend a read (#458).

A paste the caller may not see is **404, never 403** (INV-TENANCY-01, no existence oracle). An expired,
over-limit, retired, or unknown GUID is an identical flat 404.
"""

from __future__ import annotations

import logging
import uuid

from flask import (
    Blueprint,
    Response,
    abort,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)

from pastel._version import __version__
from pastel.deps import (
    current_actor_id,
    current_actor_is_admin,
    get_config,
    host_audit,
    host_blobs,
    host_can_write,
    is_standalone,
)
from pastel.downloads import NO_STORE
from pastel.downloads import send_file as send_paste_file
from pastel.models import MAX_BODY, MAX_TITLE, TTL_TOKENS
from pastel.render_html import render_markdown
from pastel.service import (
    Denied,
    Invalid,
    PasteGone,
    PasswordRequired,
    ReadConfirmationRequired,
    StorageError,
    adjust_access,
    create,
    delete_paste,
    fetch_for_read,
    list_files,
    load_file,
    load_own,
    maybe_purge,
    update_own,
    upload_file,
    visible_pastes,
)

_log = logging.getLogger(__name__)

bp = Blueprint("pastel", __name__, template_folder="templates")


@bp.before_request
def _purge_hook():
    """Throttled purge for expired pastes on page loads. Also cleans file blobs for purged pastes."""
    try:
        with get_config().session_factory() as db:
            maybe_purge(db, blobs=host_blobs())
    except Exception:  # noqa: BLE001, housekeeping must never surface as a 500
        _log.warning("pastel: purge sweep failed", exc_info=True)


@bp.context_processor
def _inject_base():
    cfg = get_config()
    return {
        "pastel_base": cfg.base_template,
        "pastel_version": __version__,
        "pastel_can_write": host_can_write(),
        "pastel_max_title": MAX_TITLE,
        "pastel_max_body": MAX_BODY,
        "pastel_ttl_tokens": list(TTL_TOKENS.keys()),
    }


def _require_write():
    if not host_can_write():
        abort(403)


def _writer_is_anonymous() -> bool:
    """True when a MOUNTED host is serving this request with no authenticated actor.

    The public ``/p`` surface is read-only by contract (``lotek-extension.toml`` ``[host] public_prefix``:
    "Read-only GET"). The GUID is a READ credential, not a write capability, so the mutating upload routes
    must refuse an anonymous mounted caller (issue #457): knowing a drop-box GUID must not grant the power
    to create a ``PasteFile`` row and stream an unbounded blob into the host object store. Standalone Pastel
    injects no identity hook and its single local user is the admin, so it is never anonymous.
    """
    if is_standalone():
        return False
    return current_actor_id() is None


def _back(*, notice: str | None = None, error: str | None = None):
    return redirect(url_for("pastel.index", notice=notice, error=error))


# --------------------------------------------------------------------------- owner surface


@bp.get("/")
def index():
    actor_id, is_admin = current_actor_id(), current_actor_is_admin()
    with get_config().session_factory() as db:
        mine = visible_pastes(db, author_id=actor_id, is_admin=is_admin)
        return render_template("pastel/list.html", pastes=mine, standalone=is_standalone())


@bp.post("/")
def create_paste():
    _require_write()
    with get_config().session_factory() as db:
        try:
            paste = create(
                db,
                author_id=current_actor_id(),
                title=request.form.get("title"),
                body=request.form.get("body"),
                password=request.form.get("password") or None,
                expires_in=request.form.get("expires_in"),
                max_reads=request.form.get("max_reads"),
                allow_uploads=bool(request.form.get("allow_uploads")),
                upload_only=bool(request.form.get("upload_only")),
                max_uploads=request.form.get("max_uploads") or None,
                host_audit=host_audit(),
            )
        except Invalid:
            return _back(error="invalid")
        except ValueError:
            _log.warning("pastel: unexpected ValueError on %s", request.path, exc_info=True)
            return _back(error="invalid")
        paste_id = paste.id
    return redirect(url_for("pastel.owner_view", paste_id=paste_id, notice="created"))


def _load_own_or_404(db, paste_id: uuid.UUID):
    paste = load_own(
        db, paste_id, author_id=current_actor_id(), is_admin=current_actor_is_admin()
    )
    if paste is None:
        abort(404)
    return paste


@bp.get("/<uuid:paste_id>")
def owner_view(paste_id: uuid.UUID):
    """The author's own preview, rendered, with the shareable GUID link. Does NOT count as a read."""
    with get_config().session_factory() as db:
        paste = _load_own_or_404(db, paste_id)
        files = list_files(db, paste.id)
        ctx = {
            "paste": paste,
            "body_html": render_markdown(paste.body),
            "share_url": url_for("pastel.public_view", guid=paste.guid),
            "raw_url": url_for("pastel.public_raw", guid=paste.guid),
            "owner": True,
            "files": files,
            "show_body": True,
            "show_upload": paste.allow_uploads,
            "upload_url": url_for("pastel.public_file_upload_post", guid=paste.guid),
        }
        return render_template("pastel/view.html", **ctx)


@bp.post("/<uuid:paste_id>/update")
def update(paste_id: uuid.UUID):
    _require_write()
    with get_config().session_factory() as db:
        paste = _load_own_or_404(db, paste_id)
        try:
            update_own(
                db, paste,
                author_id=current_actor_id(), is_admin=current_actor_is_admin(),
                title=request.form.get("title"), body=request.form.get("body"),
            )
        except Denied as exc:
            abort(403, str(exc))
        except Invalid:
            return _back(error="invalid")
        except ValueError:
            _log.warning("pastel: unexpected ValueError on %s", request.path, exc_info=True)
            return _back(error="invalid")
    return redirect(url_for("pastel.owner_view", paste_id=paste_id, notice="updated"))


@bp.post("/<uuid:paste_id>/access")
def adjust_paste_access(paste_id: uuid.UUID):
    _require_write()

    def _pos_int(name):
        raw = (request.form.get(name) or "").strip()
        if not raw:
            return None
        try:
            v = int(raw)
        except (TypeError, ValueError):
            return None
        return v if v > 0 else None

    with get_config().session_factory() as db:
        paste = _load_own_or_404(db, paste_id)
        try:
            adjust_access(
                db, paste,
                author_id=current_actor_id(), is_admin=current_actor_is_admin(),
                add_reads=_pos_int("add_reads"), extend_days=_pos_int("extend_days"),
                new_password=((request.form.get("new_password") or "").strip() or None),
                clear_password=bool(request.form.get("clear_password")),
                host_audit=host_audit(),
            )
        except Denied as exc:
            abort(403, str(exc))
        except Invalid:
            return _back(error="invalid")
    return redirect(url_for("pastel.owner_view", paste_id=paste_id, notice="updated"))


@bp.post("/<uuid:paste_id>/delete")
def delete(paste_id: uuid.UUID):
    _require_write()
    blobs = host_blobs()
    with get_config().session_factory() as db:
        paste = _load_own_or_404(db, paste_id)
        try:
            delete_paste(
                db, paste,
                author_id=current_actor_id(), is_admin=current_actor_is_admin(),
                host_audit=host_audit(), blobs=blobs,
            )
        except Denied as exc:
            abort(403, str(exc))
    return _back(notice="deleted")


@bp.post("/bulk-delete")
def bulk_delete():
    _require_write()
    author_id, is_admin = current_actor_id(), current_actor_is_admin()
    blobs = host_blobs()
    with get_config().session_factory() as db:
        for raw in request.form.getlist("ids"):
            try:
                pid = uuid.UUID(raw)
            except (ValueError, TypeError, AttributeError):
                continue
            paste = load_own(db, pid, author_id=author_id, is_admin=is_admin)
            if paste is None:
                continue
            try:
                delete_paste(
                    db, paste,
                    author_id=author_id, is_admin=is_admin, host_audit=host_audit(),
                    blobs=blobs,
                )
            except Denied:
                continue
    return _back(notice="deleted")


# --------------------------------------------------------------------------- public surface (GUID)


@bp.after_request
def _no_store_public(resp: Response) -> Response:
    """No cache may hold any answer of the GUID surface: content, challenge, or 404."""
    if "guid" in (request.view_args or {}):
        resp.headers["Cache-Control"] = NO_STORE
    return resp


def _read_confirmed() -> bool:
    """Only a POST spends a read of a read-limited paste. GET and HEAD are what prefetchers send."""
    return request.method == "POST"


def _post_to_read(guid: str) -> Response:
    """Refuse a GET for the source or a file of a read-limited paste, and say how to read it.

    A 405, not a 200 page, so a script fails loudly instead of saving this text as the content. The
    empty Basic user in the curl line marks a caller without cookies, which a host may exempt from CSRF.
    """
    view_url = url_for("pastel.public_view", guid=guid, _external=True)
    return Response(
        "This paste is read-limited. A GET does not open it, so a link preview cannot use up a read.\n"
        f"In a browser, open {view_url}\n"
        f"In a shell, run: curl -X POST -u ':<password, if any>' '{request.base_url}'\n",
        status=405,
        headers={"Allow": "POST", "X-Content-Type-Options": "nosniff"},
        mimetype="text/plain",
    )


def _challenge() -> Response:
    return Response(
        "password required\n",
        status=401,
        headers={"WWW-Authenticate": 'Basic realm="pastel", charset="UTF-8"'},
        mimetype="text/plain",
    )


def _basic_password() -> str | None:
    auth = request.authorization
    if auth is not None and (auth.type or "").lower() == "basic":
        return auth.password
    return None


@bp.route("/p/<guid>", methods=["GET", "POST"])
def public_view(guid: str):
    """Rendered public view. Runs the full access gate and COUNTS as a read.

    A GET of a read-limited paste renders a page with a button instead. It counts nothing and shows
    nothing of the paste, not even the title."""
    with get_config().session_factory() as db:
        try:
            paste = fetch_for_read(
                db, guid, password=_basic_password(), host_audit=host_audit(),
                blobs=host_blobs(), confirmed=_read_confirmed(),
            )
        except PasswordRequired:
            return _challenge()
        except ReadConfirmationRequired:
            return render_template("pastel/confirm.html", guid=guid)
        if paste is None:
            abort(404)

        # upload_only: hide paste body and file list from anonymous public viewers
        is_upload_only = bool(paste.upload_only)
        show_body = not is_upload_only
        files = list_files(db, paste.id) if not is_upload_only else []

        ctx = {
            "paste": paste,
            "body_html": render_markdown(paste.body) if show_body else "",
            "raw_url": url_for("pastel.public_raw", guid=guid),
            "owner": False,
            "files": files,
            "show_body": show_body,
            "show_upload": bool(paste.allow_uploads),
            "upload_url": url_for("pastel.public_file_upload_post", guid=guid),
        }
        return render_template("pastel/view.html", **ctx)


@bp.route("/p/<guid>/raw", methods=["GET", "POST"])
def public_raw(guid: str):
    """Raw markdown source. Runs the full access gate and COUNTS as a read. Read-limited: POST only."""
    with get_config().session_factory() as db:
        try:
            paste = fetch_for_read(
                db, guid, password=_basic_password(), host_audit=host_audit(),
                blobs=host_blobs(), body_ok=False, confirmed=_read_confirmed(),
            )
        except PasswordRequired:
            return _challenge()
        except ReadConfirmationRequired:
            return _post_to_read(guid)
        if paste is None:
            abort(404)
        return Response(
            paste.body, mimetype="text/plain; charset=utf-8",
            headers={"X-Content-Type-Options": "nosniff"},
        )


# --------------------------------------------------------------------------- file upload routes


@bp.post("/p/<guid>/files")
def public_file_upload_post(guid: str):
    """Browser multipart file upload. Redirects on success."""
    if _writer_is_anonymous():
        abort(404)  # anonymous writes are not part of the public GUID surface; flat 404, no existence oracle
    blobs = host_blobs()
    if blobs is None:
        abort(503)
    file = request.files.get("file")
    if file is None:
        abort(400)
    with get_config().session_factory() as db:
        try:
            upload_file(
                db, blobs, guid,
                stream=file.stream,
                display_name=file.filename,
                claimed_type=file.content_type,
                password=_basic_password(),
                host_audit=host_audit(),
            )
        except PasteGone:
            abort(404)
        except PasswordRequired:
            return _challenge()
        except Invalid:
            abort(404)
        except StorageError:
            abort(503)
    return redirect(url_for("pastel.public_view", guid=guid, notice="uploaded"))


@bp.route("/p/<guid>/files", methods=["PUT"])
def public_file_upload_put(guid: str):
    """curl -T / stdin stream upload. Returns JSON.

    ``?name=filename`` sets the display name. The request body is streamed directly, nothing is
    buffered to disk.
    """
    if _writer_is_anonymous():
        # anonymous writes are not part of the public GUID surface; flat 404, no existence oracle
        return jsonify({"error": "not found"}), 404
    blobs = host_blobs()
    if blobs is None:
        return jsonify({"error": "storage unavailable"}), 503
    display_name = (
        request.args.get("name")
        or request.headers.get("X-File-Name")
        or "file"
    )
    claimed_type = (request.content_type or "application/octet-stream").split(";")[0].strip()
    with get_config().session_factory() as db:
        try:
            row = upload_file(
                db, blobs, guid,
                stream=request.stream,
                display_name=display_name,
                claimed_type=claimed_type,
                password=_basic_password(),
                host_audit=host_audit(),
            )
        except PasteGone:
            return jsonify({"error": "not found"}), 404
        except PasswordRequired:
            return _challenge()
        except Invalid:
            return jsonify({"error": "not found"}), 404
        except StorageError:
            return jsonify({"error": "storage unavailable"}), 503
        return jsonify({
            "id": str(row.id),
            "display_name": row.display_name,
            "content_type": row.content_type,
            "size": row.size,
            "sha256": row.sha256,
        }), 201


# --------------------------------------------------------------------------- file download route


@bp.route("/p/<guid>/files/<uuid:file_id>", methods=["GET", "POST"])
def public_file_download(guid: str, file_id: uuid.UUID):
    """Stream one file. Runs the full paste access gate and COUNTS as a read. Read-limited: POST only.

    Note: blobs are NOT passed to fetch_for_read to avoid deleting a blob mid-stream on the
    final read (the content is served first; cleanup happens via delete_paste / purge_expired).
    """
    blobs = host_blobs()
    if blobs is None:
        abort(503)
    with get_config().session_factory() as db:
        try:
            paste = fetch_for_read(
                db, guid, password=_basic_password(), host_audit=host_audit(),
                body_ok=False, confirmed=_read_confirmed(),
            )
        except PasswordRequired:
            return _challenge()
        except ReadConfirmationRequired:
            return _post_to_read(guid)
        if paste is None:
            abort(404)
        row = load_file(db, file_id, paste.id)
        if row is None:
            abort(404)
        try:
            return send_paste_file(row, blobs)
        except KeyError:
            abort(404)
        except StorageError:
            abort(503)
