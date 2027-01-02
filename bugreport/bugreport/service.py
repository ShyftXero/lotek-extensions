"""Bugreport domain logic — the visibility rule, the write rules, validation, and the admin audit.

Kept free of Flask so it is unit-testable, and so **both** surfaces (the browser blueprint and the PAT
machine API) route through the SAME functions. INV-TENANCY-01's phrasing is the point: the decision comes
from one shared predicate rather than per-handler checks. A second copy of this rule is how it inverts.

The declared platform rule (INV-TENANCY-06, for a row that legitimately holds no engagement id):

    A report is visible to its reporter and to an admin. Nobody else, on any surface.

A caller who is not permitted gets **404, not 403** (INV-TENANCY-01: responses must be indistinguishable
for "not authorized" and "does not exist", or the surface is an existence oracle). ``load_visible``
returns ``None`` for both cases so a caller cannot accidentally tell them apart.
"""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
import threading
import time
import uuid
from datetime import UTC, timedelta

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from bugreport.db import utcnow
from bugreport.models import (
    DEFAULT_CONTENT_TYPE,
    INLINE_SAFE_TYPES,
    MAX_ATTACHMENT_BYTES,
    MAX_ATTACHMENTS_PER_REPORT,
    MAX_BODY,
    MAX_PENDING_PER_PERSON,
    MAX_TITLE,
    PENDING_TTL,
    SHARE_TTL_DAYS,
    Attachment,
    PendingUpload,
    Report,
    ReportStatus,
)
from bugreport.render_html import artifact_id, inline_image_ids

_log = logging.getLogger(__name__)

#: Newest-N ceiling on every list surface. A report body is up to MAX_BODY, filing is unrated-limited, and
#: an admin's list is unscoped — so without a cap one user can make the admin page (and `GET /reports`)
#: materialise an unbounded response. ponytail: fixed cap, add cursor pagination if anyone hits it.
LIST_LIMIT = 500

#: Bound the admin note copied into the core audit row — the note itself is free text, the audit is not
#: the place for 20k of it.
_AUDIT_NOTE_CHARS = 200

# `SHARE_TTL_DAYS` was defined HERE, carrying a `ponytail:` note offering to promote it to a
# `[[settings]]` knob "if an operator actually needs to tune it" — which is what happened. It now lives
# in `bugreport.models` beside the other operator-retunable bound and is imported above, so
# `service.SHARE_TTL_DAYS` still resolves for existing callers and tests. This module stays Flask-free
# and never reads the setting itself: the resolved value arrives as `share_attachment(..., ttl_days=...)`,
# and the constant is the DEFAULT a standalone caller gets.


class Denied(PermissionError):
    """The caller is authenticated but not permitted (admin-only verb, or not the owner on a write)."""


class StorageError(Exception):
    """The object store is configured but failed to service the request (unreachable, down, or erroring).
    Raised at the blobs.put() seam so both surfaces can return 503 without importing botocore."""


class Invalid(ValueError):
    """Input this module rejected, carrying a message that is SAFE to show the caller.

    A distinct type, rather than a bare ``ValueError``, because both surfaces echo the message into a
    response body. ``except ValueError`` is a wide net: `uuid.UUID()`, `int()`, SQLAlchemy and the JSON
    decoder all raise it, and those messages describe internals, not the caller's mistake. CodeQL
    flagged exactly that (information exposure through an exception, api_pat.py:55/59). Only messages
    raised deliberately HERE are quotable; anything else gets a generic 400."""


def _owns(report: Report, actor_id: uuid.UUID | None, standalone: bool = False) -> bool:
    # `actor_id is None` short-circuits BEFORE the comparison: an anonymous MOUNTED caller must never match
    # a row whose reporter_id is also NULL. Standalone is the single-local-user case and is the ONLY thing
    # that makes a NULL-owner row ownable — which is why it is an explicit argument, not a None check.
    if standalone:
        return True
    return actor_id is not None and report.reporter_id == actor_id


def visible_reports(db: Session, *, actor_id: uuid.UUID | None, is_admin: bool) -> list[Report]:
    """The newest :data:`LIST_LIMIT` reports the caller may READ. Admin -> all; otherwise the caller's own
    only. An anonymous caller (``actor_id is None``, not admin) sees nothing — the filter is applied in
    SQL, so no out-of-scope row is ever loaded into the process."""
    stmt = select(Report).order_by(Report.created_at.desc()).limit(LIST_LIMIT)
    if not is_admin:
        if actor_id is None:
            return []
        stmt = stmt.where(Report.reporter_id == actor_id)
    return list(db.scalars(stmt).all())


def load_visible(
    db: Session, report_id: uuid.UUID, *, actor_id: uuid.UUID | None, is_admin: bool
) -> Report | None:
    """One report the caller may READ, or ``None`` — which the caller renders as **404** whether the row
    is missing or merely out of scope (no existence oracle)."""
    report = db.get(Report, report_id)
    if report is None:
        return None
    if is_admin or _owns(report, actor_id):
        return report
    return None


def _text(value: object, field: str) -> str:
    """A JSON body is arbitrary — ``{"title": 123}`` and ``{"title": {"a": 1}}`` are both well-formed
    JSON, and the pydantic schemas on the machine routes only STAMP the model for the host's OpenAPI
    generator, they do not validate. Coercing with ``str()`` would silently store ``"{'a': 1}"``;
    calling ``.strip()`` on it raises AttributeError and the route 500s. Refuse it as a 400."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise Invalid(f"{field} must be text")
    return value.strip()


def _clean(title: object, body: object) -> tuple[str, str]:
    title = _text(title, "title")
    body = _text(body, "body")
    if not title:
        raise Invalid("title is required")
    if len(title) > MAX_TITLE:
        raise Invalid(f"title is longer than {MAX_TITLE} characters")
    if len(body) > MAX_BODY:
        raise Invalid(f"body is longer than {MAX_BODY} characters")
    return title, body


def _new_report(
    *, reporter_id: uuid.UUID | None, reporter_name: str | None, title: object, body: object,
    standalone: bool,
) -> Report:
    """A validated report, attributed to ``reporter_id`` and not saved yet.

    Mounted, an unresolvable reporter is REFUSED rather than written unattributable — an ownerless row
    would be invisible to every non-admin forever, and unattributable in the admin's queue."""
    if reporter_id is None and not standalone:
        raise Denied("a report must be attributable to a signed-in user")
    title, body = _clean(title, body)
    return Report(
        reporter_id=reporter_id,
        reporter_name=(reporter_name or None),
        title=title,
        body=body,
        status=ReportStatus.open,
    )


def create(
    db: Session,
    *,
    reporter_id: uuid.UUID | None,
    reporter_name: str | None,
    title: object,
    body: object,
    standalone: bool = False,
) -> Report:
    """File a report as text. The browser form uses :func:`submit`, which also attaches its images."""
    report = _new_report(
        reporter_id=reporter_id, reporter_name=reporter_name, title=title, body=body, standalone=standalone
    )
    db.add(report)
    db.commit()
    return report


def _submission_key(report: Report, submission: str) -> str:
    """One key per person, opened form and content.

    The content is part of it on purpose. A person who goes back to a filed form, changes the text and
    files again means a second report, and must not have it swallowed as a repeat of the first."""
    parts = [str(report.reporter_id), submission, report.title, report.body]
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


def submit(
    db: Session,
    *,
    reporter_id: uuid.UUID | None,
    reporter_name: str | None,
    title: object,
    body: object,
    submission: str | None,
    standalone: bool = False,
) -> tuple[Report, bool]:
    """File a report from the browser form and attach the pending images its body shows.

    Returns the report, and whether an image in the body could NOT be attached (unknown, expired, or not
    this person's: the caller does not learn which). The report, its attachments and the removal of the
    pending rows are ONE transaction, so a failure leaves the images pending for the next attempt.

    ``submission`` names one opening of the form. Sending the same content from it again returns the
    report that is already there."""
    report = _new_report(
        reporter_id=reporter_id, reporter_name=reporter_name, title=title, body=body, standalone=standalone
    )
    images = inline_image_ids(report.body)
    if len(images) > MAX_ATTACHMENTS_PER_REPORT:
        raise Invalid(f"a report may carry at most {MAX_ATTACHMENTS_PER_REPORT} attachments")
    key = report.submission_key = _submission_key(report, submission) if submission else None
    try:
        db.add(report)
        # First of all: a twin of this submission waits here for the other one to finish, then fails.
        db.flush()
        _attach_pending(db, report, images)
        db.commit()
    except IntegrityError:
        db.rollback()
        first = db.scalar(select(Report).where(Report.submission_key == key)) if key else None
        if first is None:
            raise
        report = first
    except Exception:
        db.rollback()
        raise
    return report, not images <= {str(a.id) for a in report.attachments}


def update_own(
    db: Session, report: Report, *, actor_id: uuid.UUID | None, title: object, body: object,
    standalone: bool = False,
) -> Report:
    """The reporter edits their OWN report's text. Admin is deliberately NOT allowed here: an admin
    silently rewriting somebody else's words is not "admin CRUD", it is a forgery surface. An admin
    responds through :func:`admin_act`."""
    if not _owns(report, actor_id, standalone):
        raise Denied("only the reporter may edit a report")
    if report.status is ReportStatus.deleted:
        raise Denied("this report was deleted by an admin and can no longer be edited")
    report.title, report.body = _clean(title, body)
    db.commit()
    return report


def delete_own(
    db: Session, report: Report, *, actor_id: uuid.UUID | None, standalone: bool = False
) -> None:
    """The reporter deletes their OWN report — a real row delete. There is nobody left to give feedback
    to, which is exactly why an ADMIN delete is a tombstone instead (see :func:`admin_act`)."""
    if not _owns(report, actor_id, standalone):
        raise Denied("only the reporter may delete their own report")
    db.delete(report)
    db.commit()


def admin_act(
    db: Session,
    report: Report,
    *,
    is_admin: bool,
    status: object,
    note: object,
    host_audit=None,
) -> Report:
    """The admin's whole write surface: set the status and leave a note the reporter reads.

    ``status='deleted'`` is a TOMBSTONE — the row stays so the reporter learns their report was deleted
    (#112). Audited through the host seam in the SAME transaction as the change (INV-AUDIT-03); an audit
    failure is not swallowed, it aborts the action."""
    if not is_admin:
        raise Denied("admin only")
    if note is not None:
        note = _text(note, "note")
        if len(note) > MAX_BODY:
            raise Invalid(f"note is longer than {MAX_BODY} characters")

    before = {"status": report.status.value, "admin_note": (report.admin_note or "")[:_AUDIT_NOTE_CHARS]}
    if status is not None:
        # `ReportStatus(...)` IS the validator: an unknown status raises ValueError, which every caller
        # already maps to 400. A second allow-list next to it would be a copy to keep in sync, and the
        # red-then-green pass proved it dead — deleting it changed no test. `_text` first because an
        # UNHASHABLE JSON value (a dict or a list) raises TypeError out of the enum lookup, not
        # ValueError, and a TypeError is a 500.
        report.status = ReportStatus(_text(status, "status"))
    # `note is None` means "the caller did not send one" -> KEEP the existing note. Only an explicitly
    # empty string clears it. Blanking it on a status-only PATCH would silently destroy the reporter's
    # feedback, which is the one thing this extension exists to deliver.
    if note is not None:
        report.admin_note = note or None
    after = {"status": report.status.value, "admin_note": (report.admin_note or "")[:_AUDIT_NOTE_CHARS]}

    if host_audit is not None:
        # Actor + source are resolved host-side FROM THE REQUEST, never passed in (INV-AUDIT-03).
        host_audit(
            db,
            "ext:bugreport:admin_update",
            subject_type="bugreport_report",
            subject_id=report.id,
            before=before,
            after=after,
        )
    db.commit()
    return report


def to_dict(report: Report) -> dict:
    """JSON projection. Text only — there is nothing else to project."""
    return {
        "id": str(report.id),
        "reporter_id": str(report.reporter_id) if report.reporter_id else None,
        "reporter_name": report.reporter_name,
        "title": report.title,
        "body": report.body,
        "status": report.status.value,
        "admin_note": report.admin_note,
        "created_at": report.created_at.isoformat(),
        "updated_at": report.updated_at.isoformat(),
    }


# --------------------------------------------------------------------------- attachments
#
# Visibility is INHERITED from the report, resolved by calling `load_visible` and adding nothing. There
# is deliberately no second ownership predicate for attachments: a copy is what drifts out of step, and
# this extension already keeps `db.get(Report, ...)` to exactly one call site for that reason.


def _sniff(head: bytes, claimed: object) -> str:
    """The content type we will SERVE this file as — never the uploader's claim.

    A claimed type is honoured only if it is in `INLINE_SAFE_TYPES` **and** the file's magic bytes
    agree. Everything else becomes `application/octet-stream` and is served as an attachment. This is
    what stops `evil.html` (or an SVG) arriving labelled `image/png` and then being rendered inline
    from lotek's own origin, where its JavaScript would run with the viewer's session.
    """
    want = str(claimed or "").split(";")[0].strip().lower()
    prefixes = INLINE_SAFE_TYPES.get(want)
    if not prefixes or not any(head.startswith(p) for p in prefixes):
        return DEFAULT_CONTENT_TYPE
    if want == "image/webp" and not (len(head) >= 12 and head[8:12] == b"WEBP"):
        # RIFF is a container fourcc, not a format.
        return DEFAULT_CONTENT_TYPE
    return want


class _CappedHeadReader:
    """Streams `fp`, enforcing `limit` as the bytes go past, after replaying an already-read head.

    The cap is applied to what is actually READ, never to `Content-Length` — that header is supplied by
    the same client supplying the body, so trusting it would make the limit advisory.
    """

    def __init__(self, head: bytes, fp, limit: int) -> None:
        self._head = head
        self._fp = fp
        self._limit = limit
        self._seen = len(head)

    def read(self, size: int = -1) -> bytes:
        if self._head:
            chunk, self._head = self._head, b""
            if size is not None and size >= 0 and len(chunk) > size:
                chunk, self._head = chunk[:size], chunk[size:]
            return chunk
        chunk = self._fp.read(size)
        self._seen += len(chunk)
        if self._seen > self._limit:
            raise Invalid(f"the file is larger than {self._limit / 1024**2:g} MB, so use a smaller one")
        return chunk


def _clean_filename(raw: object) -> str:
    """A display name for `Content-Disposition`. NEVER a path component.

    The stored object key is derived from this row's UUID primary key, so a hostile filename has
    nowhere to go — this only has to be safe to put in a header, so separators and control characters
    go and the length is bounded.
    """
    name = str(raw or "").strip().replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(ch for ch in name if ch.isprintable() and ch not in '"\r\n')
    return name[:255] or "file"


def _put(blobs, blob_id: uuid.UUID, head: bytes, stream, *, content_type: str, max_bytes: int):
    """Stream one upload into the object store, with the size cap applied as the bytes go past."""
    try:
        return blobs.put(blob_id, _CappedHeadReader(head, stream, max_bytes), content_type=content_type)
    except (Denied, Invalid):
        raise  # our own semantic exceptions: let them surface as-is
    except Exception as exc:
        # ponytail: broad catch narrowed by site, blobs.put() only fails with botocore errors
        _log.warning("bugreport: blob put failed, treating storage as unavailable", exc_info=True)
        raise StorageError("file storage is unavailable") from exc


def attach(
    db: Session, blobs, report_id: uuid.UUID, *, actor_id: uuid.UUID | None, is_admin: bool,
    filename: object, claimed_type: object, stream, max_bytes: int = MAX_ATTACHMENT_BYTES,
) -> Attachment:
    """Store one uploaded file against a report the caller may see.

    ``max_bytes`` is the per-file ceiling. It is a PARAMETER rather than a module read because this
    module is deliberately Flask-free (see the module docstring): a mounted caller passes
    ``deps.max_attachment_bytes()``, which resolves the `max_attachment_mb` `[[settings]]` knob and
    clamps it; standalone and every existing test get :data:`~bugreport.models.MAX_ATTACHMENT_BYTES`.
    Whatever the value, it is enforced while STREAMING — never against `Content-Length`.
    """
    report = load_visible(db, report_id, actor_id=actor_id, is_admin=is_admin)
    if report is None:
        raise Denied("no such report")
    if report.status is ReportStatus.deleted:
        raise Denied("this report was deleted by an admin and can no longer be changed")
    existing = db.scalar(
        select(func.count()).select_from(Attachment).where(Attachment.report_id == report.id)
    )
    if (existing or 0) >= MAX_ATTACHMENTS_PER_REPORT:
        raise Invalid(f"a report may carry at most {MAX_ATTACHMENTS_PER_REPORT} attachments")

    head = stream.read(16) or b""
    serve_as = _sniff(head, claimed_type)
    row = Attachment(
        report_id=report.id,
        uploader_id=actor_id,
        filename=_clean_filename(filename),
        content_type=serve_as,
    )
    db.add(row)
    db.flush()  # assign the PK; the object key is derived from it
    ref = _put(blobs, row.id, head, stream, content_type=serve_as, max_bytes=max_bytes)
    row.size = ref.size
    row.sha256 = ref.sha256
    try:
        db.commit()
    except Exception:
        # The bytes are already in the store but the row is not. Core writes no `objects` row for
        # extension blobs, so nothing in core can ever find an orphan like this — the only party that
        # knows the key is us, right here. Clean it up before the id is lost.
        _log.warning("bugreport: attachment row failed to commit; removing its blob", exc_info=True)
        try:
            blobs.delete(row.id)
        except Exception:  # noqa: BLE001 — best effort; the original failure is what matters
            _log.warning("bugreport: could not remove orphaned blob %s", row.id, exc_info=True)
        raise
    return row


def attachments_for(db: Session, report: Report) -> list[Attachment]:
    """Every attachment on a report the caller has ALREADY been cleared to see."""
    return list(
        db.scalars(
            select(Attachment)
            .where(Attachment.report_id == report.id)
            .order_by(Attachment.created_at.asc())
            .limit(MAX_ATTACHMENTS_PER_REPORT)
        )
    )


def load_attachment_visible(
    db: Session, attachment_id: uuid.UUID, *, actor_id: uuid.UUID | None, is_admin: bool
) -> Attachment | None:
    """One attachment the caller may READ, or ``None`` -> rendered as 404 either way (no oracle)."""
    row = db.get(Attachment, attachment_id)
    if row is None:
        return None
    if load_visible(db, row.report_id, actor_id=actor_id, is_admin=is_admin) is None:
        return None
    return row


def load_attachment_by_token(db: Session, token: object) -> Attachment | None:
    """The ANONYMOUS path: exactly one attachment, addressed by its bearer capability.

    Strictly single-object on purpose. INV-TENANCY-06 permits an extension row with no engagement id
    only behind an explicit declared platform rule, and forbids a list/count/queue surface disclosing
    rows outside the caller's scope. A share link is neither a list nor a query — it is a 256-bit
    capability naming one row — so this takes a full token and returns one row or nothing. There is no
    anonymous listing, counting, searching or enumeration anywhere in this extension.

    A tombstoned report's attachments stop resolving: an admin who removes a report should not leave
    its evidence reachable by an old link.
    """
    tok = str(token or "")
    if len(tok) < 32:  # a real token is 43 chars; refuse obvious probes without a query
        return None
    row = db.scalar(select(Attachment).where(Attachment.share_token == tok))
    if row is None:
        return None
    if _share_expired(row.share_expires_at):
        return None  # the capability lapsed — same "nothing here" answer as a bad/rotated token
    report = db.get(Report, row.report_id)
    if report is None or report.status is ReportStatus.deleted:
        return None
    return row


def _share_expired(expires_at) -> bool:
    """Whether a share link's expiry has passed. NULL = a legacy link minted before expiry existed (it
    was unbounded when issued; re-sharing stamps one) — treated as not-expired. Normalizes a naive value
    to UTC first: a ``DateTime`` column round-trips tz-naive on Postgres (and on SQLite depending on the
    driver), while ``utcnow()`` is tz-aware, and comparing the two raises."""
    if expires_at is None:
        return False
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    return expires_at < utcnow()


def _attachment_for_write(
    db: Session, attachment_id: uuid.UUID, *, actor_id: uuid.UUID | None, is_admin: bool,
    admin_may_act: bool = True,
) -> Attachment:
    """One attachment the caller may WRITE, or ``Denied``.

    ``admin_may_act=False`` narrows the verb to the OWNER ONLY, even for an admin. That distinction is
    the declared policy, not a nicety: an admin may **revoke** anyone's public link (a link that leaked
    is an incident, and waiting for the owner is the wrong failure mode) but may **not mint one on
    someone else's file**. Publishing another person's upload is not a moderation action, and an admin
    who needs it can say so out loud rather than having the code do it silently.
    """
    row = load_attachment_visible(db, attachment_id, actor_id=actor_id, is_admin=is_admin)
    if row is None:
        raise Denied("no such attachment")
    report = db.get(Report, row.report_id)
    # Defence in depth: `load_attachment_visible` already decided, and an attachment whose report
    # vanished between the two reads is refused rather than treated as ownerless.
    if report is None:
        raise Denied("no such attachment")
    if _owns(report, actor_id):
        return row
    if is_admin and admin_may_act:
        return row
    raise Denied("only the reporter may share their own attachments")


def share_attachment(
    db: Session, attachment_id: uuid.UUID, *, actor_id: uuid.UUID | None, is_admin: bool,
    host_audit=None, ttl_days: int = SHARE_TTL_DAYS,
) -> str:
    """Mint (or ROTATE) the bearer capability for one attachment and return it.

    Rotating is the revocation story for a link that leaked: every previously-issued URL stops working
    the moment this is called again.

    AUDITED, and that is not optional decoration: this is the one verb in the extension that hands an
    UNAUTHENTICATED stranger a way to read a file. An outward capability grant with no trail is exactly
    what INV-AUDIT-03's vocabulary exists to make readable afterwards. The token itself is NEVER written
    to the audit row — a durable log is the last place a live credential should sit (INV-SECRET-04);
    the row records THAT sharing happened, not the secret.
    """
    # admin_may_act=False: minting is the OWNER's verb. See _attachment_for_write.
    row = _attachment_for_write(
        db, attachment_id, actor_id=actor_id, is_admin=is_admin, admin_may_act=False
    )
    was_shared = row.share_token is not None
    token = secrets.token_urlsafe(32)
    row.share_token = token
    # The link now EXPIRES (lotek#585): an unauthenticated bearer capability that lives forever is a
    # standing leak. Rotating (re-sharing) restarts the clock, which is also the revoke-a-leak story.
    # `ttl_days` is passed by the caller (a mounted one passes `deps.share_ttl_days()`, which resolves
    # the admin knob and clamps it) so this module stays Flask-free. Retuning the setting does NOT
    # re-date links already minted — each carries the expiry it was issued with, and re-sharing is what
    # moves it.
    row.share_expires_at = utcnow() + timedelta(days=ttl_days)
    if host_audit is not None:
        host_audit(
            db,
            "ext:bugreport:share_file",
            subject_type="bugreport_attachment",
            subject_id=row.id,
            before={"shared": was_shared},
            # "rotated" distinguishes revoking-a-leak from first publication, which is the question a
            # human reads this row to answer.
            after={"shared": True, "rotated": was_shared},
        )
    db.commit()
    return token


def unshare_attachment(
    db: Session, attachment_id: uuid.UUID, *, actor_id: uuid.UUID | None, is_admin: bool,
    host_audit=None,
) -> bool:
    """Revoke the capability. Idempotent, and audited for the same reason minting is."""
    row = _attachment_for_write(db, attachment_id, actor_id=actor_id, is_admin=is_admin)
    was_shared = row.share_token is not None
    row.share_token = None
    if host_audit is not None:
        host_audit(
            db,
            "ext:bugreport:unshare_file",
            subject_type="bugreport_attachment",
            subject_id=row.id,
            before={"shared": was_shared},
            after={"shared": False},
        )
    db.commit()
    return True


def delete_attachment(
    db: Session, blobs, attachment_id: uuid.UUID, *, actor_id: uuid.UUID | None, is_admin: bool
) -> bool:
    """Remove the row and its bytes."""
    row = _attachment_for_write(db, attachment_id, actor_id=actor_id, is_admin=is_admin)
    blob_id = row.id
    db.delete(row)
    db.commit()
    try:
        blobs.delete(blob_id)
    except Exception:  # noqa: BLE001 — the row is gone; an orphaned blob is a cleanup task, not a 500
        _log.warning("bugreport: attachment %s row deleted but its blob was not", blob_id, exc_info=True)
    return True


def attachment_to_dict(row: Attachment) -> dict:
    """Metadata only. The share token is included because only someone already cleared to see the
    attachment ever reaches this, and it is what they need in order to share it."""
    return {
        "id": str(row.id),
        "report_id": str(row.report_id),
        "filename": row.filename,
        "content_type": row.content_type,
        "size": row.size,
        "sha256": row.sha256,
        "shared": row.share_token is not None,
        "share_token": row.share_token,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


# --------------------------------------------------------------------------- pending images


def _usable_by(actor_id: uuid.UUID | None) -> tuple:
    """The ONE rule for a pending image: its uploader may read and attach it, until it expires. Nobody
    else may, an admin included. ``None`` matches no row, because ``uploader_id`` is never NULL."""
    return (
        PendingUpload.uploader_id == actor_id,
        PendingUpload.stored.is_(True),
        PendingUpload.expires_at > utcnow(),
    )


def add_pending(
    db: Session, blobs, *, actor_id: uuid.UUID | None, filename: object, claimed_type: object, stream,
    max_bytes: int = MAX_ATTACHMENT_BYTES,
) -> PendingUpload:
    """Store one image for a report that is not filed yet.

    The row is committed BEFORE the bytes are sent. Whatever goes wrong after that, a killed process
    included, leaves a row that :func:`purge_pending` finds, so the bytes cannot leak."""
    if actor_id is None:
        raise Denied("sign in to add an image")
    head = stream.read(16) or b""
    serve_as = _sniff(head, claimed_type)
    if serve_as not in INLINE_SAFE_TYPES:
        raise Invalid("this is not a PNG, JPEG, GIF or WebP image, so convert it to one of these")

    pending_id = uuid.uuid7()
    row = PendingUpload(
        id=pending_id, uploader_id=actor_id, filename=_clean_filename(filename), content_type=serve_as
    )
    db.add(row)
    db.commit()
    try:
        # Counted with this row already in, so that uploads at the same moment cannot pass the limit.
        waiting = db.scalar(
            select(func.count()).select_from(PendingUpload).where(
                PendingUpload.uploader_id == actor_id, PendingUpload.expires_at > utcnow()
            )
        )
        if (waiting or 0) > MAX_PENDING_PER_PERSON:
            raise Invalid(
                f"you already have {MAX_PENDING_PER_PERSON} images waiting in reports you have not filed. "
                f"File the report, or wait: unused images are deleted after "
                f"{PENDING_TTL // timedelta(hours=1)} hours"
            )
        ref = _put(blobs, pending_id, head, stream, content_type=serve_as, max_bytes=max_bytes)
        row.size, row.sha256, row.stored = ref.size, ref.sha256, True
        db.commit()
    except Exception:
        # Expired at once: it stops counting towards the limit, and the next sweep removes it.
        db.rollback()
        db.execute(
            update(PendingUpload).where(PendingUpload.id == pending_id)
            .values(stored=False, expires_at=utcnow())
            .execution_options(synchronize_session=False)
        )
        db.commit()
        raise
    return row


def load_pending(
    db: Session, pending_id: uuid.UUID, *, actor_id: uuid.UUID | None
) -> PendingUpload | None:
    """One pending image the caller may read, or ``None`` -> 404 for every reason (no oracle)."""
    return db.scalar(select(PendingUpload).where(PendingUpload.id == pending_id, *_usable_by(actor_id)))


def _attach_pending(db: Session, report: Report, images: set[str]) -> None:
    """Turn the reporter's pending images named in ``images`` into attachments of ``report``.

    The DELETE is the claim. Of two filings, or a filing and the sweep, only one gets the row. It is not
    committed here, so the caller's rollback makes the images pending again."""
    ids = [uuid.UUID(i) for i in images if artifact_id(i)]
    claimed = db.execute(
        delete(PendingUpload)
        .where(PendingUpload.id.in_(ids), *_usable_by(report.reporter_id))
        .returning(
            PendingUpload.id, PendingUpload.uploader_id, PendingUpload.filename,
            PendingUpload.content_type, PendingUpload.size, PendingUpload.sha256, PendingUpload.created_at,
        )
        .execution_options(synchronize_session=False)
    )
    for row in claimed.all():
        report.attachments.append(Attachment(
            id=row.id, uploader_id=row.uploader_id, filename=row.filename, content_type=row.content_type,
            size=row.size, sha256=row.sha256, created_at=row.created_at,
        ))


#: How often one process looks for expired pending images, and how many it removes at a time. The sweep
#: runs inside somebody's page load, so one run has to stay short.
PURGE_INTERVAL_SECONDS = 600.0
PURGE_BATCH = 100
_last_purge_at = float("-inf")
_purge_lock = threading.Lock()


def purge_pending(db: Session, blobs) -> int:
    """Delete expired pending images, bytes first and then the row. Returns how many are gone."""
    now = utcnow()
    expired = db.scalars(
        select(PendingUpload.id).where(PendingUpload.expires_at <= now)
        .order_by(PendingUpload.expires_at).limit(PURGE_BATCH)
    ).all()
    gone = 0
    for pending_id in expired:
        # Claim the row before touching its bytes. If a filing took it a moment ago, this matches
        # nothing. If this commits first, the filing finds `stored` false and attaches nothing.
        claimed = db.scalar(
            update(PendingUpload).where(PendingUpload.id == pending_id).values(stored=False)
            .returning(PendingUpload.id).execution_options(synchronize_session=False)
        )
        db.commit()
        if claimed is None:
            continue
        try:
            blobs.delete(pending_id)
        except Exception:  # noqa: BLE001 - the row stays, so a later run tries again
            # Stop here: the store is down, and each further try could hold up this page load.
            _log.warning("bugreport: could not delete pending image %s", pending_id, exc_info=True)
            break
        db.execute(
            delete(PendingUpload).where(PendingUpload.id == pending_id)
            .execution_options(synchronize_session=False)
        )
        db.commit()
        gone += 1
    return gone


def maybe_purge_pending(db: Session, blobs) -> int | None:
    """:func:`purge_pending`, at most once per interval in each process. ``None`` when it did not run."""
    global _last_purge_at
    tick = time.monotonic()
    with _purge_lock:
        if tick - _last_purge_at < PURGE_INTERVAL_SECONDS:
            return None
        _last_purge_at = tick
    return purge_pending(db, blobs)


def claimed_blob_ids(db: Session, ids: set) -> set:
    """Which of ``ids`` this extension still has an ``Attachment`` or ``PendingUpload`` row for.

    Declared as `[host] blob_claims` in the manifest, for a host that deletes the bytes of anything we do
    NOT return. Core does not read that key today, so nothing relies on this. It stays correct so that a
    core sweep, once there is one, does not delete live files.

    Two deliberate properties, because the caller turns the answer into deletions:

    * It answers ONLY about the ids it was asked about. It never volunteers a broader set, so a bug here
      cannot widen what the host considers claimed.
    * It queries rows, not the store. If the row exists, the blob is claimed — no heuristics, no
      "probably still needed". The host applies its own age floor before it ever asks.
    """
    if not ids:
        return set()
    return {
        found for model in (Attachment, PendingUpload)
        for found in db.scalars(select(model.id).where(model.id.in_(ids)))
    }
