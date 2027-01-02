"""File attachment tests for issue #398.

Covers: upload (POST multipart, PUT stream), download gate (password, expiry, read-count),
max_uploads cap, size cap (streamed bytes), unknown GUID → 404, no-blobs → 503,
content-type sniffing, upload-only public view, blob cleanup on delete.
"""

from __future__ import annotations

import base64
import io
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from flask import Flask
from sqlalchemy import create_engine, select, update

import pastel
from pastel.db import utcnow
from pastel.models import Paste, PasteFile
from pastel.service import Invalid, PasteGone, create, upload_file


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _mk(session_factory, **kw) -> tuple[str, uuid.UUID]:
    """Create a paste; return (guid, paste_id)."""
    kw.setdefault("author_id", uuid.uuid7())
    kw.setdefault("title", "t")
    kw.setdefault("body", "b")
    with session_factory() as db:
        p = create(db, **kw)
        return p.guid, p.id


def _basic(pw: str) -> dict:
    tok = base64.b64encode(f"x:{pw}".encode()).decode()
    return {"Authorization": f"Basic {tok}"}


def _put(client, guid, data=b"hi", name="f.txt", headers=None):
    return client.put(
        f"/pastel/p/{guid}/files?name={name}",
        data=io.BytesIO(data),
        content_type="application/octet-stream",
        headers=headers or {},
    )


def _post(client, guid, data=b"hi", name="f.txt", ctype="text/plain", headers=None):
    return client.post(
        f"/pastel/p/{guid}/files",
        data={"file": (io.BytesIO(data), name, ctype)},
        content_type="multipart/form-data",
        headers=headers or {},
    )


def _dl(client, guid, file_id, headers=None):
    return client.get(f"/pastel/p/{guid}/files/{file_id}", headers=headers or {})


def _file_rows(session_factory, paste_id) -> list[PasteFile]:
    with session_factory() as db:
        return list(db.scalars(select(PasteFile).where(PasteFile.paste_id == paste_id)).all())


def _expire(session_factory, guid):
    past = datetime.now(timezone.utc) - timedelta(minutes=1)
    with session_factory() as db:
        db.execute(update(Paste).where(Paste.guid == guid).values(expires_at=past))
        db.commit()


# ---------------------------------------------------------------------------
# no-blobs fixture
# ---------------------------------------------------------------------------

@pytest.fixture
def no_blobs_client(tmp_path, hooks):
    app = Flask("pastel_no_blobs")
    app.config["SECRET_KEY"] = "test"
    engine = create_engine(f"sqlite:///{tmp_path / 'nb.db'}", future=True)
    cfg = pastel.register(app, engine, instance_path=str(tmp_path / "nb"), base_template="pastel/base.html")
    cfg.extras["current_actor"] = lambda: hooks["actor"]
    cfg.extras["can_write"] = lambda: hooks["can_write"]
    cfg.extras["audit"] = hooks["audit"]
    # deliberately no cfg.extras["blobs"]
    return app.test_client()


# ---------------------------------------------------------------------------
# upload
# ---------------------------------------------------------------------------

def test_put_upload_creates_file_row(client, session_factory, blobs):
    guid, pid = _mk(session_factory, allow_uploads=True)
    r = _put(client, guid, data=b"hello", name="readme.txt")
    assert r.status_code == 201
    j = r.get_json()
    assert j["display_name"] == "readme.txt"
    assert j["size"] == 5
    rows = _file_rows(session_factory, pid)
    assert len(rows) == 1
    assert rows[0].id in blobs.data


def test_post_multipart_upload(client, session_factory, blobs):
    guid, pid = _mk(session_factory, allow_uploads=True)
    r = _post(client, guid, data=b"bytes", name="x.txt")
    assert r.status_code == 302  # redirects to public_view
    assert len(_file_rows(session_factory, pid)) == 1


def test_upload_requires_allow_uploads(client, session_factory):
    guid, _ = _mk(session_factory, allow_uploads=False)
    r = _put(client, guid, data=b"x")
    assert r.status_code == 404  # collapsed to same surface as not-found


# ---------------------------------------------------------------------------
# issue #457: the public GUID surface is a READ credential, not a write
# capability. A MOUNTED host with no authenticated actor (anonymous) must not
# be able to WRITE via the public upload routes, even to an allow_uploads paste.
# ---------------------------------------------------------------------------

def test_anonymous_put_upload_refused(client, session_factory, blobs, hooks):
    """Anonymous (no session) PUT to a drop-box is refused with a flat 404 and writes nothing."""
    guid, pid = _mk(session_factory, allow_uploads=True, upload_only=True)
    hooks["actor"] = None  # mounted host, nobody logged in
    r = _put(client, guid, data=b"attacker-bytes", name="evil.bin")
    assert r.status_code == 404  # no existence oracle on the public surface
    assert _file_rows(session_factory, pid) == []  # no PasteFile row created
    assert len(blobs.data) == 0  # no blob streamed into the host object store


def test_anonymous_post_upload_refused(client, session_factory, blobs, hooks):
    """Anonymous (no session) multipart POST to a drop-box is refused and writes nothing."""
    guid, pid = _mk(session_factory, allow_uploads=True, upload_only=True)
    hooks["actor"] = None
    r = _post(client, guid, data=b"attacker-bytes", name="evil.bin")
    assert r.status_code == 404
    assert _file_rows(session_factory, pid) == []
    assert len(blobs.data) == 0


def test_authenticated_upload_still_allowed(client, session_factory, blobs, hooks):
    """Positive control: a logged-in host actor keeps full upload access after the #457 gate."""
    assert hooks["actor"] is not None  # default client is authenticated (alice)
    guid, pid = _mk(session_factory, allow_uploads=True)
    r = _put(client, guid, data=b"ok", name="f.txt")
    assert r.status_code == 201
    assert len(_file_rows(session_factory, pid)) == 1


def test_standalone_upload_allowed(standalone_app, blobs):
    """Standalone Pastel (no host identity hook) treats its single local user as admin, so the
    fail-closed #457 gate must NOT refuse its uploads."""
    cfg = standalone_app.extensions["pastel"]
    cfg.extras["blobs"] = blobs
    client = standalone_app.test_client()
    guid, pid = _mk(cfg.session_factory, allow_uploads=True)
    r = _put(client, guid, data=b"local", name="f.txt")
    assert r.status_code == 201
    assert len(_file_rows(cfg.session_factory, pid)) == 1


# ---------------------------------------------------------------------------
# download
# ---------------------------------------------------------------------------

def test_download_serves_content(client, session_factory, blobs):
    guid, pid = _mk(session_factory, allow_uploads=True)
    _put(client, guid, data=b"payload")
    fid = _file_rows(session_factory, pid)[0].id
    r = _dl(client, guid, fid)
    assert r.status_code == 200
    assert r.data == b"payload"


def test_download_has_security_headers(client, session_factory, blobs):
    guid, pid = _mk(session_factory, allow_uploads=True)
    _put(client, guid, data=b"x")
    fid = _file_rows(session_factory, pid)[0].id
    r = _dl(client, guid, fid)
    assert r.headers.get("X-Content-Type-Options") == "nosniff"
    assert "sandbox" in r.headers.get("Content-Security-Policy", "")
    assert r.headers.get("Referrer-Policy") == "no-referrer"


def test_download_counts_as_read(client, session_factory, blobs):
    guid, pid = _mk(session_factory, allow_uploads=True, max_reads=1)
    _put(client, guid, data=b"x")
    fid = _file_rows(session_factory, pid)[0].id
    url = f"/pastel/p/{guid}/files/{fid}"
    assert client.post(url).data == b"x"
    assert client.post(url).status_code == 404  # exhausted


def test_prefetch_of_a_limited_file_spends_nothing(client, session_factory, blobs):
    """#458: a GET of a file of a read-limited paste is refused, and the read is still there."""
    guid, pid = _mk(session_factory, allow_uploads=True, max_reads=2)
    _put(client, guid, data=b"payload")
    fid = _file_rows(session_factory, pid)[0].id
    url = f"/pastel/p/{guid}/files/{fid}"
    for _ in range(3):
        refused = _dl(client, guid, fid)
        assert refused.status_code == 405 and b"payload" not in refused.data
    page = client.post(f"/pastel/p/{guid}").get_data(as_text=True)  # first read
    assert f'method="post" action="{url}"' in page and f'href="{url}"' not in page
    assert client.post(url).data == b"payload"  # second read


# ---------------------------------------------------------------------------
# access gate: password
# ---------------------------------------------------------------------------

def test_download_requires_password(client, session_factory, blobs):
    guid, pid = _mk(session_factory, allow_uploads=True, password="s3cr3t")
    _put(client, guid, data=b"x", headers=_basic("s3cr3t"))
    fid = _file_rows(session_factory, pid)[0].id
    assert _dl(client, guid, fid).status_code == 401
    assert _dl(client, guid, fid, headers=_basic("s3cr3t")).status_code == 200


def test_upload_requires_password(client, session_factory, blobs):
    guid, _ = _mk(session_factory, allow_uploads=True, password="pass")
    assert _put(client, guid, data=b"x").status_code == 401
    assert _put(client, guid, data=b"x", headers=_basic("pass")).status_code == 201


# ---------------------------------------------------------------------------
# access gate: expiry
# ---------------------------------------------------------------------------

def test_download_expired_is_404(client, session_factory, blobs):
    guid, pid = _mk(session_factory, allow_uploads=True)
    _put(client, guid, data=b"x")
    fid = _file_rows(session_factory, pid)[0].id
    _expire(session_factory, guid)
    assert _dl(client, guid, fid).status_code == 404


def test_upload_to_expired_paste_is_404(client, session_factory, blobs):
    guid, _ = _mk(session_factory, allow_uploads=True)
    _expire(session_factory, guid)
    assert _put(client, guid, data=b"x").status_code == 404


# ---------------------------------------------------------------------------
# max_uploads (drop-box)
# ---------------------------------------------------------------------------

def test_max_uploads_enforced(client, session_factory, blobs):
    guid, pid = _mk(session_factory, allow_uploads=True, upload_only=True, max_uploads=2)
    assert _put(client, guid, data=b"a", name="a.txt").status_code == 201
    assert _put(client, guid, data=b"b", name="b.txt").status_code == 201
    assert _put(client, guid, data=b"c", name="c.txt").status_code == 404  # limit reached → same surface as not-found
    assert len(_file_rows(session_factory, pid)) == 2


# ---------------------------------------------------------------------------
# size cap (service layer, no need to send 100 MiB over HTTP)
# ---------------------------------------------------------------------------

def test_size_cap_raises_invalid(session_factory, blobs):
    guid, _ = _mk(session_factory, allow_uploads=True)
    with session_factory() as db:
        with pytest.raises(Invalid, match="limit"):
            upload_file(db, blobs, guid, stream=io.BytesIO(b"X" * 200),
                        display_name="big.txt", claimed_type="text/plain", max_bytes=100)


def test_size_cap_leaves_no_orphan(session_factory, blobs):
    guid, pid = _mk(session_factory, allow_uploads=True)
    with session_factory() as db:
        try:
            upload_file(db, blobs, guid, stream=io.BytesIO(b"X" * 200),
                        display_name="big.txt", claimed_type="text/plain", max_bytes=100)
        except Exception:
            db.rollback()
    assert _file_rows(session_factory, pid) == []
    assert len(blobs.data) == 0


# ---------------------------------------------------------------------------
# unknown GUID / mismatched file
# ---------------------------------------------------------------------------

def test_unknown_guid_download_is_flat_404(client):
    r = client.get("/pastel/p/no-such-guid/files/00000000-0000-0000-0000-000000000000")
    assert r.status_code == 404


def test_mismatched_file_id_is_404(client, session_factory, blobs):
    guid, _ = _mk(session_factory, allow_uploads=True)
    _put(client, guid, data=b"x")
    r = _dl(client, guid, uuid.uuid7())
    assert r.status_code == 404


# ---------------------------------------------------------------------------
# no object store → 503
# ---------------------------------------------------------------------------

def test_put_no_blobs_is_503(no_blobs_client):
    r = no_blobs_client.put("/pastel/p/any-guid/files?name=x", data=b"x")
    assert r.status_code == 503


def test_post_no_blobs_is_503(no_blobs_client):
    r = no_blobs_client.post(
        "/pastel/p/any-guid/files",
        data={"file": (io.BytesIO(b"x"), "f.txt", "text/plain")},
        content_type="multipart/form-data",
    )
    assert r.status_code == 503


# ---------------------------------------------------------------------------
# content-type sniffing
# ---------------------------------------------------------------------------

def test_html_served_as_octet_stream_with_attachment(client, session_factory, blobs):
    guid, pid = _mk(session_factory, allow_uploads=True)
    evil = b"<html><script>alert(1)</script></html>"
    _put(client, guid, data=evil, name="evil.html")
    fid = _file_rows(session_factory, pid)[0].id
    r = _dl(client, guid, fid)
    assert r.headers["Content-Type"].startswith("application/octet-stream")
    assert r.headers.get("Content-Disposition", "").startswith("attachment")


def test_png_served_inline(client, session_factory, blobs):
    guid, pid = _mk(session_factory, allow_uploads=True)
    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
    _put(client, guid, data=png, name="img.png")
    fid = _file_rows(session_factory, pid)[0].id
    r = _dl(client, guid, fid)
    assert r.headers["Content-Type"].startswith("image/png")
    assert r.headers.get("Content-Disposition", "").startswith("inline")


# ---------------------------------------------------------------------------
# upload-only: file list hidden from public
# ---------------------------------------------------------------------------

def test_upload_only_public_view_hides_files(client, session_factory, blobs):
    guid, pid = _mk(session_factory, allow_uploads=True, upload_only=True)
    _put(client, guid, data=b"secret")
    fid = _file_rows(session_factory, pid)[0].id
    r = client.get(f"/pastel/p/{guid}")
    assert r.status_code == 200
    assert str(fid) not in r.data.decode()  # download link absent in public HTML


# ---------------------------------------------------------------------------
# blob cleanup on delete
# ---------------------------------------------------------------------------

def test_delete_paste_removes_blobs(client, session_factory, blobs, hooks):
    guid, pid = _mk(session_factory, allow_uploads=True, author_id=hooks["actor"].id)
    _put(client, guid, data=b"x")
    fid = _file_rows(session_factory, pid)[0].id
    assert fid in blobs.data
    with session_factory() as db:
        paste = db.scalar(select(Paste).where(Paste.guid == guid))
        pid_int = paste.id
    client.post(f"/pastel/{pid_int}/delete")
    assert fid not in blobs.data


# ---------------------------------------------------------------------------
# BLOCKING 1: upload_only gates /raw and /files/<id> at the route level
# ---------------------------------------------------------------------------

def test_upload_only_raw_is_404(client, session_factory, blobs):
    """GET /raw on an upload_only paste returns 404, real gate, not just template hiding."""
    guid, _ = _mk(session_factory, allow_uploads=True, upload_only=True)
    r = client.get(f"/pastel/p/{guid}/raw")
    assert r.status_code == 404


def test_upload_only_file_download_is_404(client, session_factory, blobs):
    """GET /files/<id> on upload_only paste returns 404, file not served to anonymous."""
    guid, pid = _mk(session_factory, allow_uploads=True, upload_only=True)
    _put(client, guid, data=b"secret")
    fid = _file_rows(session_factory, pid)[0].id
    r = _dl(client, guid, fid)
    assert r.status_code == 404


def test_upload_only_still_accepts_uploads(client, session_factory, blobs):
    """upload_only blocks reads but must still accept uploads (the whole point of a drop box)."""
    guid, pid = _mk(session_factory, allow_uploads=True, upload_only=True)
    r = _put(client, guid, data=b"drop")
    assert r.status_code == 201
    assert len(_file_rows(session_factory, pid)) == 1


# ---------------------------------------------------------------------------
# BLOCKING 2: retiring a paste cleans blobs; purge_expired sweeps retired blobs
# ---------------------------------------------------------------------------

def test_read_limit_retire_cleans_blobs(client, session_factory, blobs):
    """When a max_reads=1 paste exhausts its read count, its file blobs are removed."""
    guid, pid = _mk(session_factory, allow_uploads=True, max_reads=1)
    _put(client, guid, data=b"x")
    fid = _file_rows(session_factory, pid)[0].id
    assert fid in blobs.data
    # First read retires the paste (read count hit).
    client.post(f"/pastel/p/{guid}")
    assert fid not in blobs.data


def test_purge_expired_sweeps_retired_blobs(session_factory, blobs):
    """purge_expired cleans file blobs for retired-at rows that slipped through without blob cleanup."""
    from pastel.service import purge_expired

    guid, pid = _mk(session_factory, allow_uploads=True)
    # Upload without blobs (simulating the streaming-race path: no blobs passed to fetch_for_read).
    with session_factory() as db:
        from pastel.service import upload_file
        upload_file(db, blobs, guid, stream=__import__("io").BytesIO(b"y"),
                    display_name="f.txt", claimed_type="text/plain")
    fid = _file_rows(session_factory, pid)[0].id
    assert fid in blobs.data
    # Manually retire the paste without blob cleanup (mimics the streaming download race path).
    with session_factory() as db:
        from sqlalchemy import update
        from datetime import datetime, timezone
        db.execute(update(Paste).where(Paste.guid == guid).values(
            retired_at=datetime.now(timezone.utc).replace(tzinfo=None)
        ))
        db.commit()
    # Blob still present (simulated orphan).
    assert fid in blobs.data
    # purge_expired should sweep it.
    with session_factory() as db:
        purge_expired(db, blobs=blobs)
    assert fid not in blobs.data
