"""Serving a file we did not write, the ONE place download responses are built.

Both routes that serve a file (authenticated owner preview, unauthenticated public GUID surface) must
come through here. Two builders would be two chances to forget a header.

Security contract (mirrors bugreport/downloads.py):
- Content-Disposition: attachment unless the type is a verified raster image (INLINE_SAFE_TYPES).
  HTML, SVG, and anything else NEVER renders inline from lotek's origin.
- X-Content-Type-Options: nosniff so a browser cannot decide our octet-stream is really HTML.
- Content-Security-Policy: default-src 'none'; sandbox, defence in depth.
- Referrer-Policy: no-referrer, the GUID is the credential; it must not leak in Referer.
- Cache-Control: private, no-store, a capability URL must not be shared by a proxy.
"""

from __future__ import annotations

import logging
from urllib.parse import quote

from flask import Response

from pastel.models import INLINE_SAFE_TYPES, PasteFile
from pastel.service import StorageError

_log = logging.getLogger(__name__)

# For every answer on a capability URL. The blueprint sets it on the whole public GUID surface.
NO_STORE = "private, max-age=0, no-store"


def _disposition(row: PasteFile) -> str:
    kind = "inline" if row.content_type in INLINE_SAFE_TYPES else "attachment"
    # Strip path components and sanitize at serve time, independent of what was stored.
    safe = row.display_name.replace("\\", "/").rsplit("/", 1)[-1] or "file"
    safe = safe[:200]
    ascii_name = safe.encode("ascii", "replace").decode("ascii").replace('"', "")
    utf8 = quote(safe, safe="")
    return f"{kind}; filename=\"{ascii_name}\"; filename*=UTF-8''{utf8}"


def send_file(row: PasteFile, blobs, *, chunk_size: int = 65536) -> Response:
    """Stream one file back with the full hardening header set.

    Opens the blob store EAGERLY (before returning) so a missing blob or unreachable store surfaces
    as a catchable exception before any headers go out, not mid-stream where a 200 is already
    committed. Row attributes are captured before returning; the ORM session closes after the view
    returns, before Flask iterates the body generator.
    """
    blob_id = row.id
    content_type = row.content_type
    size = row.size
    disposition = _disposition(row)

    try:
        cm = blobs.open(blob_id)
        body = cm.__enter__()
    except KeyError:
        raise  # bytes are gone, caller turns this into a 404
    except Exception as exc:
        _log.warning("pastel: blob open failed, storage unavailable", exc_info=True)
        raise StorageError("file storage is unavailable") from exc

    def _stream():
        while True:
            chunk = body.read(chunk_size)
            if not chunk:
                break
            yield chunk

    resp = Response(_stream(), mimetype=content_type)
    resp.call_on_close(lambda: cm.__exit__(None, None, None))
    resp.headers["Content-Disposition"] = disposition
    resp.headers["Content-Length"] = str(size)
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Cache-Control"] = NO_STORE
    return resp
