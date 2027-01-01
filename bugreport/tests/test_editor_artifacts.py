"""The kit editor's inline-image artifact endpoints: POST ``/<rid>/api/artifacts`` + GET ``…/raw``.

They are thin wrappers over the SAME attachment store the manual upload uses, so the access + content
defences proven in ``test_attachments.py`` apply unchanged. Here we pin the editor-facing CONTRACT
(JSON ``{id, url}``, the raw route serves the stored bytes, the ``report_id`` in the raw path must own
the attachment) and confirm the magic-byte defence still holds on this path.
"""

from __future__ import annotations

import io
import uuid

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
HTML = b"<html><script>alert(1)</script></html>"


def _report(client, session_factory):
    client.post("/bugreport/", data={"title": "t", "body": "b"})
    from bugreport.models import Report

    with session_factory() as db:
        return db.query(Report).one().id


def _post_artifact(client, rid, data, name, ctype):
    return client.post(
        f"/bugreport/{rid}/api/artifacts",
        data={"file": (io.BytesIO(data), name, ctype)},
        content_type="multipart/form-data",
    )


def test_upload_artifact_returns_id_url_and_raw_serves_the_bytes(client, session_factory, blobs):
    rid = _report(client, session_factory)
    resp = _post_artifact(client, rid, PNG, "shot.png", "image/png")
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["id"]
    assert body["url"].endswith(f"/api/artifacts/{body['id']}/raw")
    raw = client.get(body["url"])
    assert raw.status_code == 200
    assert raw.headers["Content-Type"].startswith("image/png")
    assert raw.get_data() == PNG


def test_raw_url_report_id_must_own_the_attachment(client, session_factory, blobs):
    rid = _report(client, session_factory)
    aid = _post_artifact(client, rid, PNG, "s.png", "image/png").get_json()["id"]
    # a different report id in the path -> 404 (no existence oracle), even though the attachment exists
    assert client.get(f"/bugreport/{uuid.uuid4()}/api/artifacts/{aid}/raw").status_code == 404
    # the owning report id -> 200
    assert client.get(f"/bugreport/{rid}/api/artifacts/{aid}/raw").status_code == 200


def test_missing_file_is_a_400(client, session_factory, blobs):
    rid = _report(client, session_factory)
    resp = client.post(
        f"/bugreport/{rid}/api/artifacts", data={}, content_type="multipart/form-data"
    )
    assert resp.status_code == 400


def test_html_as_png_is_rejected_before_creating_an_inline_attachment(client, session_factory, blobs):
    from bugreport.models import Attachment

    rid = _report(client, session_factory)
    response = _post_artifact(client, rid, HTML, "evil.png", "image/png")
    assert response.status_code == 400
    assert "matching file content" in response.get_json()["error"]
    with session_factory() as db:
        assert db.query(Attachment).count() == 0
    assert blobs.data == {}


def test_upload_retry_uses_one_attachment_and_rejects_cross_report_reuse(client, session_factory, blobs):
    from bugreport.models import Attachment

    rid = _report(client, session_factory)
    upload_id = str(uuid.uuid7())
    responses = []
    for _ in range(2):
        responses.append(client.post(
            f"/bugreport/{rid}/api/artifacts",
            data={"file": (io.BytesIO(PNG), "shot.png", "image/png"), "upload_id": upload_id},
        ))
    assert [r.status_code for r in responses] == [200, 200]
    assert responses[0].get_json() == responses[1].get_json()
    assert responses[0].get_json()["id"] == upload_id
    with session_factory() as db:
        assert db.query(Attachment).count() == 1
    assert len(blobs.data) == 1
    client.post("/bugreport/", data={"title": "another", "body": "b"})
    from bugreport.models import Report

    with session_factory() as db:
        other = db.query(Report).filter(Report.id != rid).one().id
    response = client.post(
        f"/bugreport/{other}/api/artifacts",
        data={"file": (io.BytesIO(PNG), "shot.png", "image/png"), "upload_id": upload_id},
    )
    assert response.status_code == 403
    assert client.get(f"/bugreport/{other}/api/artifacts/{upload_id}/raw").status_code == 404
    assert len(blobs.data) == 1


def test_invalid_upload_identifier_is_rejected_without_storage_writes(client, session_factory, blobs):
    rid = _report(client, session_factory)
    for upload_id in ("invalid", str(uuid.uuid4())):
        response = client.post(
            f"/bugreport/{rid}/api/artifacts",
            data={"file": (io.BytesIO(PNG), "shot.png", "image/png"), "upload_id": upload_id},
        )
        assert response.status_code == 400
    assert blobs.data == {}
