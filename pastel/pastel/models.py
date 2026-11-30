"""PASTEL data model — one table, ``pastel_pastes``.

A paste is markdown behind an unguessable GUID. The GUID (not the UUIDv7 PK) is what a reader's URL
carries; the PK is internal and never published. Three optional access gates hang off the same row —
expiry, a read-count limit, and a password — and they compose: a paste can be all three at once, and any
one failing fails the fetch CLOSED (see ``service.fetch_for_read``).
"""

from __future__ import annotations

import secrets
import uuid
from datetime import datetime

from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, Integer, String, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from pastel.db import Base, TimestampMixin, UuidPk, utcnow

MAX_TITLE = 200
MAX_BODY = 512 * 1024  # 512 KiB of markdown source; a paste is text, not a file dump.
GUID_BYTES = 16        # secrets.token_urlsafe(16) -> a 128-bit, URL-safe, unguessable id.

# Relative-TTL tokens accepted at create time (editor + machine API), -> seconds.
TTL_TOKENS: dict[str, int] = {
    "1h": 3600,
    "6h": 6 * 3600,
    "1d": 86400,
    "7d": 7 * 86400,
    "30d": 30 * 86400,
}

# Retirement causes recorded on a retired row (the cause only — never content).
CAUSE_EXPIRED = "expired"
CAUSE_READ_LIMIT = "read_limit"
CAUSE_DELETED = "deleted"


def new_guid() -> str:
    return secrets.token_urlsafe(GUID_BYTES)


class Paste(UuidPk, TimestampMixin, Base):
    __tablename__ = "pastel_pastes"

    # The published, unguessable capability carried in the URL. Separate from the PK so the PK stays a
    # monotonic UUIDv7 while the thing a reader sees reveals no ordering or count.
    guid: Mapped[str] = mapped_column(String(64), unique=True, index=True, default=new_guid)
    title: Mapped[str | None] = mapped_column(String(MAX_TITLE), nullable=True)
    body: Mapped[str] = mapped_column(Text, default="")
    # Soft ref to a core User (UUIDv7). Same INV-INTEGRITY-03 rule as bugreport.reporter_id: a core id is
    # Uuid, never Integer/String. NULL = authored standalone / anonymously.
    author_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True, index=True)

    # --- access controls (#369); all optional, all compose, all fail closed ---
    # Stored naive-UTC (see service._now); compared naive-to-naive to avoid aware/naive TypeErrors.
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    max_reads: Mapped[int | None] = mapped_column(Integer, nullable=True)
    read_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # A werkzeug password hash (salted, constant-time verified). NULL = no password.
    password_hash: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # Retirement is terminal: a retired paste is 404 forever, exactly like an unknown GUID (no existence
    # oracle). ``retired_cause`` is for the audit trail only, never leaked to a fetcher.
    retired_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    retired_cause: Mapped[str | None] = mapped_column(String(32), nullable=True)

    # --- file attachments (#398) — additive columns, all with safe defaults for existing rows ---
    allow_uploads: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    upload_only: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    max_uploads: Mapped[int | None] = mapped_column(Integer, nullable=True)
    upload_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)


# --------------------------------------------------------------------------- file constants

#: Per-file upload ceiling: 100 MiB (the current ExtensionBlobs.MAX_EXT_BLOB_BYTES ceiling).
#: ponytail: raise in step with core once lotek#398-core raises MAX_EXT_BLOB_BYTES.
MAX_FILE_BYTES = 100 * 1024 * 1024

#: Content types served INLINE — raster images only, no SVG (SVG is script-capable).
INLINE_SAFE_TYPES: dict[str, tuple[bytes, ...]] = {
    "image/png": (b"\x89PNG\r\n\x1a\n",),
    "image/jpeg": (b"\xff\xd8\xff",),
    "image/gif": (b"GIF87a", b"GIF89a"),
    "image/webp": (b"RIFF",),  # plus "WEBP" fourcc at offset 8 — checked in service._sniff
}

#: Everything else becomes this, served as attachment.
DEFAULT_CONTENT_TYPE = "application/octet-stream"


class PasteFile(UuidPk, Base):
    """One uploaded file attached to a paste.

    The object key in the blob store is derived from this row's UUID PK — never from the user-supplied
    display_name. `display_name` goes only into Content-Disposition.
    """

    __tablename__ = "pastel_files"

    paste_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("pastel_pastes.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # object_key is what ExtensionBlobs.key(id) returned at upload time — stored for reference.
    object_key: Mapped[str] = mapped_column(String(200), default="")
    # display_name is ONLY for Content-Disposition. Never a path component.
    display_name: Mapped[str] = mapped_column(String(255), default="file")
    # BigInteger so a >2 GB file stores its true byte count (Integer is 32-bit, caps at ~2.1 GB).
    size: Mapped[int] = mapped_column(BigInteger, default=0)
    sha256: Mapped[str] = mapped_column(String(64), default="")
    content_type: Mapped[str] = mapped_column(String(160), default=DEFAULT_CONTENT_TYPE)
    uploaded_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
