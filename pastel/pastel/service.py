"""Service layer: create, load, edit, delete, file attachments, and the access-control READ gate.

Flask-free except for werkzeug's password hashing (a vendored dependency of Flask, not Flask itself), so
the whole access-control contract is unit-testable without a request.

The read gate (:func:`fetch_for_read`) is the security-critical part (#369). A PUBLIC GUID fetch runs,
in order:

  1. load by guid; unknown OR already retired -> None (caller renders 404)
  2. expiry: past ``expires_at`` -> retire(expired), None
  3. password: if set, the fetcher must present the right one -> else PasswordRequired
  4. read-count: a read-limited paste needs ``confirmed=True`` -> else ReadConfirmationRequired;
     then atomic conditional increment; cap already hit -> retire(read_limit), None

Steps 2-4 fail CLOSED and are indistinguishable to the fetcher (a flat 404, no existence oracle), with
TWO exceptions: a password-protected paste answers 401 so a legitimate reader can authenticate, and a
read-limited paste asks for an explicit action so a link prefetch cannot spend a read (#458). ORDER
matters: a wrong password must NOT consume a read, so the password gate precedes the counting update.

File attachments (#398): one upload service function, three callers (browser POST, curl PUT, stdin
stream). Files inherit the paste's password + expiry gate; downloads count against read_count; uploads
count against upload_count. Blob cleanup is threaded through delete/retire/purge paths.
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import and_, delete, func, or_, select, update
from werkzeug.security import check_password_hash, generate_password_hash

from pastel.db import utcnow
from pastel.models import (
    CAUSE_EXPIRED,
    CAUSE_READ_LIMIT,
    DEFAULT_CONTENT_TYPE,
    INLINE_SAFE_TYPES,
    MAX_BODY,
    MAX_FILE_BYTES,
    MAX_TITLE,
    TTL_TOKENS,
    Paste,
    PasteFile,
    new_guid,
)

_log = logging.getLogger(__name__)

LIST_LIMIT = 200

# Max files per paste, prevents per-file cap bypass via volume.
MAX_FILES_PER_PASTE = 100


class Denied(Exception):
    """Authorization refusal (an owner-only action attempted by a non-owner)."""


class Invalid(Exception):
    """A caller-supplied value is unusable; the message is written by this extension and safe to show."""


class PasswordRequired(Exception):
    """The paste is password-protected and the fetcher did not present the right password."""


class ReadConfirmationRequired(Exception):
    """The paste is read-limited and the fetcher did not explicitly ask to spend a read (#458)."""


class StorageError(Exception):
    """The object store is configured but failed to service the request."""


class PasteGone(Exception):
    """The paste GUID is unknown, retired, or expired on an upload request, opaque 404, same as text reads."""


# --------------------------------------------------------------------------- time helpers


def _naive_utc(dt: datetime) -> datetime:
    return dt.astimezone(UTC).replace(tzinfo=None) if dt.tzinfo is not None else dt


def _now() -> datetime:
    return _naive_utc(utcnow())


# --------------------------------------------------------------------------- input cleaning


def resolve_ttl(expires_in, expires_at) -> datetime | None:
    """Turn an ``expires_in`` token (1h/6h/1d/7d/30d or integer seconds) OR an absolute ``expires_at``
    ISO-8601 string into a stored naive-UTC datetime, or None for 'never'. Raises Invalid otherwise.
    ``expires_at`` wins when both are given."""
    if expires_at not in (None, ""):
        try:
            dt = datetime.fromisoformat(str(expires_at))
        except (TypeError, ValueError) as exc:
            raise Invalid("expires_at must be an ISO-8601 timestamp") from exc
        return _naive_utc(dt)
    if expires_in in (None, "", "never"):
        return None
    token = str(expires_in).strip()
    if token in TTL_TOKENS:
        secs = TTL_TOKENS[token]
    else:
        try:
            secs = int(token)
        except (TypeError, ValueError) as exc:
            raise Invalid(f"expires_in must be one of {sorted(TTL_TOKENS)} or integer seconds") from exc
        if secs <= 0:
            raise Invalid("expires_in must be a positive number of seconds")
    return _now() + timedelta(seconds=secs)


def _clean_title(title) -> str | None:
    title = (title or "").strip()
    if len(title) > MAX_TITLE:
        raise Invalid("title too long")
    return title or None


def _clean_body(body) -> str:
    body = body if isinstance(body, str) else ("" if body is None else str(body))
    if len(body) > MAX_BODY:
        raise Invalid("paste body too large")
    if not body.strip():
        raise Invalid("paste body is empty")
    return body


def _clean_max_reads(max_reads) -> int | None:
    if max_reads in (None, "", 0, "0"):
        return None
    if isinstance(max_reads, bool):
        raise Invalid("max_reads must be a positive integer")
    try:
        n = int(max_reads)
    except (TypeError, ValueError) as exc:
        raise Invalid("max_reads must be a positive integer") from exc
    if n <= 0:
        raise Invalid("max_reads must be a positive integer")
    return n


def _clean_password(password) -> str | None:
    if password in (None, ""):
        return None
    return generate_password_hash(str(password))


def _clean_display_name(raw: object) -> str:
    """A display name for Content-Disposition. NEVER a path component.

    The object key is derived from the row UUID, so a hostile filename has nowhere to go, this only
    has to be safe to put in a header value.
    """
    name = str(raw or "").strip().replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(ch for ch in name if ch.isprintable() and ch not in '"\r\n')
    return name[:255] or "file"


# --------------------------------------------------------------------------- file helpers


def _sniff(head: bytes, claimed: object) -> str:
    """The content type we will SERVE this file as, never the uploader's claim.

    A claimed type is honoured only if it is in INLINE_SAFE_TYPES AND the file's magic bytes agree.
    Everything else becomes application/octet-stream. This stops evil.html labelled image/png from
    being rendered inline from lotek's own origin.
    """
    for mime, prefixes in INLINE_SAFE_TYPES.items():
        if not any(head.startswith(p) for p in prefixes):
            continue
        if mime == "image/webp" and not (len(head) >= 12 and head[8:12] == b"WEBP"):
            continue
        return mime
    return DEFAULT_CONTENT_TYPE


class _CappedHeadReader:
    """Streams ``fp`` enforcing ``limit`` as bytes go past, after replaying an already-read head.

    The cap is applied to what is actually READ, never to Content-Length.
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
            raise Invalid(f"file exceeds the {self._limit}-byte limit")
        return chunk


def _delete_file_blobs(db, paste_id: uuid.UUID, blobs) -> None:
    """Best-effort blob cleanup for all files attached to a paste. Logs failures, never raises."""
    rows = db.scalars(select(PasteFile).where(PasteFile.paste_id == paste_id)).all()
    for row in rows:
        try:
            blobs.delete(row.id)
        except Exception:  # noqa: BLE001
            _log.warning("pastel: could not remove blob for file %s", row.id, exc_info=True)


# --------------------------------------------------------------------------- CRUD


def create(
    db,
    *,
    author_id,
    title,
    body,
    password=None,
    expires_in=None,
    expires_at=None,
    max_reads=None,
    allow_uploads=False,
    upload_only=False,
    max_uploads=None,
    host_audit=None,
) -> Paste:
    """Create a paste. Raises Invalid on a bad body/title/ttl/max_reads."""
    paste = Paste(
        guid=new_guid(),
        title=_clean_title(title),
        body=_clean_body(body),
        author_id=author_id,
        expires_at=resolve_ttl(expires_in, expires_at),
        max_reads=_clean_max_reads(max_reads),
        password_hash=_clean_password(password),
        allow_uploads=bool(allow_uploads),
        upload_only=bool(upload_only),
        max_uploads=(_clean_max_reads(max_uploads) if max_uploads else None),
    )
    db.add(paste)
    db.flush()
    if host_audit is not None:
        host_audit(
            db, "ext:pastel:create", subject_type="pastel_paste",
            subject_id=str(paste.id), before=None, after={"guid": paste.guid},
        )
    db.commit()
    db.refresh(paste)
    return paste


def load_own(db, paste_id: uuid.UUID, *, author_id, is_admin) -> Paste | None:
    paste = db.get(Paste, paste_id)
    if paste is None:
        return None
    if is_admin:
        return paste
    if author_id is not None and paste.author_id == author_id:
        return paste
    return None


def visible_pastes(db, *, author_id, is_admin) -> list[Paste]:
    stmt = select(Paste).order_by(Paste.created_at.desc()).limit(LIST_LIMIT)
    if not is_admin:
        if author_id is None:
            return []
        stmt = stmt.where(Paste.author_id == author_id)
    return list(db.scalars(stmt))


def update_own(db, paste: Paste, *, author_id, is_admin, title=..., body=...) -> Paste:
    if not (is_admin or (author_id is not None and paste.author_id == author_id)):
        raise Denied("not your paste")
    if title is not ...:
        paste.title = _clean_title(title)
    if body is not ...:
        paste.body = _clean_body(body)
    db.commit()
    db.refresh(paste)
    return paste


def adjust_access(
    db, paste: Paste, *, author_id, is_admin,
    add_reads=None, extend_days=None, new_password=None, clear_password=False, host_audit=None,
) -> Paste:
    if not (is_admin or (author_id is not None and paste.author_id == author_id)):
        raise Denied("not your paste")
    # Retirement is terminal: purge_expired hard-deletes retired rows within ~60 s.
    if paste.retired_at is not None:
        raise Denied("paste is retired")
    changed: dict = {}

    if add_reads is not None:
        if add_reads <= 0:
            raise Invalid("add_reads must be a positive integer")
        if paste.max_reads is None:
            raise Invalid("cannot add reads to an unlimited paste")
        paste.max_reads = paste.max_reads + add_reads
        changed["add_reads"] = add_reads

    if extend_days is not None:
        if extend_days <= 0:
            raise Invalid("extend_days must be a positive integer")
        cur = _naive_utc(paste.expires_at) if paste.expires_at is not None else None
        base = cur if (cur is not None and cur > _now()) else _now()
        paste.expires_at = base + timedelta(days=extend_days)
        changed["extend_days"] = extend_days

    if clear_password:
        if paste.password_hash is not None:
            paste.password_hash = None
            changed["password"] = "cleared"
    elif new_password:
        paste.password_hash = generate_password_hash(str(new_password))
        changed["password"] = "set"

    if not changed:
        raise Invalid("nothing to change")
    if host_audit is not None:
        host_audit(
            db, "ext:pastel:adjust_access", subject_type="pastel_paste",
            subject_id=str(paste.id), before=None, after=changed,
        )
    db.commit()
    db.refresh(paste)
    return paste


def delete_paste(db, paste: Paste, *, author_id, is_admin, host_audit=None, blobs=None) -> None:
    """Explicit owner/admin delete. Cleans up file blobs before deleting the row."""
    if not (is_admin or (author_id is not None and paste.author_id == author_id)):
        raise Denied("not your paste")
    if host_audit is not None:
        host_audit(
            db, "ext:pastel:delete", subject_type="pastel_paste", subject_id=str(paste.id),
            before={"guid": paste.guid}, after=None,
        )
    # Clean blobs before deleting rows, after commit the ids are gone.
    if blobs is not None:
        _delete_file_blobs(db, paste.id, blobs)
    db.delete(paste)
    db.commit()


# --------------------------------------------------------------------------- retirement + the read gate


def _retire(db, paste: Paste, cause: str, *, host_audit=None, blobs=None) -> None:
    """Mark a paste as retired. Retirement is terminal: purge_expired hard-deletes retired rows
    (and their file blobs) within PURGE_INTERVAL_SECONDS. adjust_access refuses retired pastes."""
    if paste.retired_at is not None:
        return
    paste.retired_at = _now()
    paste.retired_cause = cause
    if blobs is not None:
        _delete_file_blobs(db, paste.id, blobs)
    if host_audit is not None:
        host_audit(
            db, "ext:pastel:retire", subject_type="pastel_paste", subject_id=str(paste.id),
            before=None, after={"cause": cause},
        )
    db.commit()


# ── automatic purge (no core reaper) ──────────────────────────────────────────────────────────────
PURGE_INTERVAL_SECONDS = 60.0
_last_purge_at = 0.0
_purge_lock = threading.Lock()


def purge_expired(db, *, now: datetime | None = None, blobs=None) -> int:
    """Hard-DELETE expired and retired pastes. Cleans file blobs first when blobs is provided."""
    now = now or _now()
    expired_cond = and_(Paste.expires_at.is_not(None), Paste.expires_at < now)
    retired_cond = Paste.retired_at.is_not(None)
    if blobs is not None:
        file_ids = db.scalars(
            select(PasteFile.id).join(Paste).where(or_(expired_cond, retired_cond))
        ).all()
        for fid in file_ids:
            try:
                blobs.delete(fid)
            except Exception:  # noqa: BLE001
                _log.warning("pastel: could not remove blob %s on purge", fid, exc_info=True)
    n = db.execute(delete(Paste).where(expired_cond)).rowcount or 0
    n += db.execute(delete(Paste).where(retired_cond)).rowcount or 0
    db.commit()
    return n


def maybe_purge(db, *, interval: float = PURGE_INTERVAL_SECONDS, blobs=None) -> int | None:
    global _last_purge_at
    tick = time.monotonic()
    with _purge_lock:
        if tick - _last_purge_at < interval:
            return None
        _last_purge_at = tick
    return purge_expired(db, blobs=blobs)


def fetch_for_read(
    db, guid: str, *, password=None, host_audit=None, blobs=None, body_ok: bool = True,
    confirmed: bool = False,
) -> Paste | None:
    """Resolve a PUBLIC GUID fetch to a servable paste, applying every access gate, or raise
    PasswordRequired / ReadConfirmationRequired, or return None (caller -> 404). This is the ONLY path
    that counts a read.

    ``confirmed`` says the fetcher explicitly asked to spend a read (a POST). Link unfurlers and
    prefetchers only send GET/HEAD, so without it a read-limited paste is neither served nor counted."""
    paste = db.scalar(select(Paste).where(Paste.guid == guid))
    if paste is None or paste.retired_at is not None:
        return None

    # 1. expiry
    if paste.expires_at is not None and _now() >= _naive_utc(paste.expires_at):
        _retire(db, paste, CAUSE_EXPIRED, host_audit=host_audit, blobs=blobs)
        return None

    # 2. password, BEFORE counting, so a wrong/absent password never consumes a read.
    if paste.password_hash is not None:
        if not password or not check_password_hash(paste.password_hash, password):
            raise PasswordRequired()

    # 2b. body gate, upload-only pastes refuse body/file reads before counting.
    if not body_ok and paste.upload_only:
        return None

    # 3. read-count, atomic conditional increment.
    if paste.max_reads is not None:
        if not confirmed and paste.read_count < paste.max_reads:
            raise ReadConfirmationRequired()
        res = db.execute(
            update(Paste)
            .where(
                Paste.id == paste.id,
                Paste.retired_at.is_(None),
                Paste.read_count < Paste.max_reads,
            )
            .values(read_count=Paste.read_count + 1)
        )
        if res.rowcount != 1:
            _retire(db, paste, CAUSE_READ_LIMIT, host_audit=host_audit, blobs=blobs)
            return None
        db.commit()
        db.refresh(paste)
        if paste.read_count >= paste.max_reads:
            _retire(db, paste, CAUSE_READ_LIMIT, host_audit=host_audit, blobs=blobs)
    else:
        db.execute(
            update(Paste)
            .where(Paste.id == paste.id, Paste.retired_at.is_(None))
            .values(read_count=Paste.read_count + 1)
        )
        db.commit()
        db.refresh(paste)

    return paste


def sweep_expired(db, *, host_audit=None) -> int:
    """Retire every live paste whose expiry has passed. ponytail: O(n) scan, add index if large."""
    now = _now()
    rows = db.scalars(
        select(Paste).where(
            Paste.retired_at.is_(None),
            Paste.expires_at.is_not(None),
            Paste.expires_at <= now,
        )
    ).all()
    for paste in rows:
        _retire(db, paste, CAUSE_EXPIRED, host_audit=host_audit)
    return len(rows)


# --------------------------------------------------------------------------- file service


def upload_file(
    db,
    blobs,
    paste_guid: str,
    *,
    stream,
    display_name: object,
    claimed_type: object,
    password: str | None = None,
    max_bytes: int = MAX_FILE_BYTES,
    host_audit=None,
) -> PasteFile:
    """Store one uploaded file against a paste identified by its public GUID.

    Runs the same password + expiry gate as a text fetch (but does NOT count a read). Enforces
    max_uploads. The cap is applied while streaming, never against Content-Length.
    """
    paste = db.scalar(select(Paste).where(Paste.guid == paste_guid))
    if paste is None or paste.retired_at is not None:
        raise PasteGone()

    if paste.expires_at is not None and _now() >= _naive_utc(paste.expires_at):
        raise PasteGone()  # expired, same 404 surface as a text fetch

    if paste.password_hash is not None:
        if not password or not check_password_hash(paste.password_hash, password):
            raise PasswordRequired()

    if not paste.allow_uploads:
        raise Invalid("this paste does not accept file uploads")

    # Upload count gate, atomic increment to prevent races.
    if paste.max_uploads is not None:
        res = db.execute(
            update(Paste)
            .where(
                Paste.id == paste.id,
                Paste.retired_at.is_(None),
                Paste.upload_count < Paste.max_uploads,
            )
            .values(upload_count=Paste.upload_count + 1)
        )
        if res.rowcount != 1:
            raise Invalid("upload limit reached for this paste")
    else:
        db.execute(
            update(Paste)
            .where(Paste.id == paste.id, Paste.retired_at.is_(None))
            .values(upload_count=Paste.upload_count + 1)
        )

    # Per-paste file count cap (belt + suspenders: upload_count covers it, but be explicit).
    existing = db.scalar(
        select(func.count()).select_from(PasteFile).where(PasteFile.paste_id == paste.id)
    )
    if (existing or 0) >= MAX_FILES_PER_PASTE:
        raise Invalid(f"a paste may carry at most {MAX_FILES_PER_PASTE} files")

    head = stream.read(16) or b""
    serve_as = _sniff(head, claimed_type)
    name = _clean_display_name(display_name)

    row = PasteFile(paste_id=paste.id, display_name=name, content_type=serve_as)
    db.add(row)
    db.flush()  # assign PK before computing the object key

    try:
        ref = blobs.put(row.id, _CappedHeadReader(head, stream, max_bytes), content_type=serve_as)
    except Invalid:
        raise
    except Exception as exc:
        _log.warning("pastel: blob put failed", exc_info=True)
        raise StorageError("file storage is unavailable") from exc

    row.size = ref.size
    row.sha256 = ref.sha256
    row.object_key = str(blobs.key(row.id)) if hasattr(blobs, "key") else str(row.id)

    if host_audit is not None:
        host_audit(
            db, "ext:pastel:upload", subject_type="pastel_file",
            subject_id=str(row.id),
            before=None,
            after={"paste_id": str(paste.id), "display_name": name, "size": ref.size},
        )

    try:
        db.commit()
    except Exception:
        _log.warning("pastel: file row failed to commit; removing its blob", exc_info=True)
        try:
            blobs.delete(row.id)
        except Exception:  # noqa: BLE001
            _log.warning("pastel: could not remove orphaned blob %s", row.id, exc_info=True)
        raise

    db.refresh(row)
    return row


def list_files(db, paste_id: uuid.UUID) -> list[PasteFile]:
    """All files on a paste ordered by upload time."""
    return list(
        db.scalars(
            select(PasteFile)
            .where(PasteFile.paste_id == paste_id)
            .order_by(PasteFile.uploaded_at)
            .limit(MAX_FILES_PER_PASTE)
        )
    )


def load_file(db, file_id: uuid.UUID, paste_id: uuid.UUID) -> PasteFile | None:
    """One file row, confirmed to belong to `paste_id`. None -> caller renders 404."""
    row = db.get(PasteFile, file_id)
    if row is None or row.paste_id != paste_id:
        return None
    return row


# --------------------------------------------------------------------------- serialization


def to_dict(paste: Paste, *, url: str | None = None, raw_url: str | None = None) -> dict:
    return {
        "id": str(paste.id),
        "guid": paste.guid,
        "title": paste.title,
        "url": url,
        "raw_url": raw_url,
        "created_at": paste.created_at.isoformat() if paste.created_at else None,
        "expires_at": paste.expires_at.isoformat() if paste.expires_at else None,
        "max_reads": paste.max_reads,
        "read_count": paste.read_count,
        "password_protected": paste.password_hash is not None,
        "retired": paste.retired_at is not None,
        "retired_cause": paste.retired_cause,
        "allow_uploads": paste.allow_uploads,
        "upload_only": paste.upload_only,
        "max_uploads": paste.max_uploads,
        "upload_count": paste.upload_count,
    }
