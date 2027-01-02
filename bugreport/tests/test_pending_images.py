"""Images pasted into a report that is not filed yet: who may use them, filing, limits and cleanup.

The browser side of the same feature is in ``test_create_form_browser.py``.
"""

from __future__ import annotations

import io
import json
import re
import threading
import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
from conftest import FakeUser
from sqlalchemy import select, update

from bugreport import service
from bugreport.db import utcnow
from bugreport.models import (
    MAX_ATTACHMENTS_PER_REPORT,
    MAX_PENDING_PER_PERSON,
    Attachment,
    PendingUpload,
    Report,
)

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
JSON = {"Accept": "application/json"}


@pytest.fixture(autouse=True)
def _sweep_is_due(monkeypatch):
    """The throttle is per process, so without this only the first test to open the page would sweep."""
    monkeypatch.setattr(service, "_last_purge_at", float("-inf"))


def paste(client, data=PNG, name="shot.png", ctype="image/png"):
    return client.post(
        "/bugreport/pending/artifacts", data={"file": (io.BytesIO(data), name, ctype)},
        content_type="multipart/form-data",
    )


def pasted(client, **kw) -> dict:
    resp = paste(client, **kw)
    assert resp.status_code == 200, resp.data
    return resp.get_json()


def body_with(*ids) -> str:
    images = [{"type": "inlineImage", "attrs": {"artifactId": i, "alt": "shot"}} for i in ids]
    return json.dumps({"type": "doc", "content": [{"type": "paragraph", "content": images}]})


def file_it(client, body, *, title="it broke", submission="form-1", headers=JSON):
    return client.post(
        "/bugreport/", data={"title": title, "body": body, "submission": submission}, headers=headers
    )


def rows(session_factory, model) -> list:
    with session_factory() as db:
        return list(db.scalars(select(model).order_by(model.created_at)))


def expire(session_factory, pending_id=None):
    with session_factory() as db:
        stmt = update(PendingUpload).values(expires_at=utcnow() - timedelta(seconds=1))
        db.execute(stmt if pending_id is None else stmt.where(PendingUpload.id == uuid.UUID(pending_id)))
        db.commit()


# ------------------------------------------------------------------------------- upload and filing


def test_a_pasted_image_is_readable_before_filing_and_becomes_an_attachment(client, session_factory, blobs):
    image = pasted(client, name="../../etc/shot.png")
    raw = client.get(image["url"])
    assert raw.status_code == 200 and raw.data == PNG and raw.headers["Content-Type"] == "image/png"

    resp = file_it(client, body_with(image["id"]))
    assert resp.status_code == 200 and resp.get_json() == {"location": "/bugreport/?notice=filed"}

    [attachment] = rows(session_factory, Attachment)
    assert (str(attachment.id), attachment.filename, attachment.size) == (image["id"], "shot.png", len(PNG))
    assert attachment.share_token is None
    assert rows(session_factory, PendingUpload) == []
    assert list(blobs.data) == [attachment.id]  # the key is the server's id, and no bytes moved

    html = client.get("/bugreport/").get_data(as_text=True)
    src = f"/bugreport/{attachment.report_id}/api/artifacts/{attachment.id}/raw"
    assert f'src="{src}"' in html and "Files (1)" in html
    assert client.get(src).data == PNG
    assert client.get(image["url"]).status_code == 404  # no longer pending


def test_only_images_the_body_shows_are_attached(client, session_factory):
    kept, dropped = pasted(client)["id"], pasted(client)["id"]
    file_it(client, body_with(kept, kept))  # the same image twice is one attachment
    assert [str(a.id) for a in rows(session_factory, Attachment)] == [kept]
    assert [str(p.id) for p in rows(session_factory, PendingUpload)] == [dropped]


def test_a_plain_form_post_without_images_still_redirects(client, session_factory):
    resp = client.post("/bugreport/", data={"title": "t", "body": "plain text"})
    assert resp.status_code == 302 and resp.headers["Location"] == "/bugreport/?notice=filed"
    assert rows(session_factory, Report)[0].submission_key is None


# ------------------------------------------------------------------------------- access


@pytest.mark.parametrize("role", ["operator", "admin"])
def test_nobody_else_can_read_or_attach_a_pending_image(client, hooks, session_factory, role):
    image = pasted(client)
    owner, hooks["actor"] = hooks["actor"], FakeUser("mallory", role)

    refused = client.get(image["url"])
    unknown = client.get(f"/bugreport/pending/artifacts/{uuid.uuid7()}/raw")
    assert refused.status_code == unknown.status_code == 404 and refused.data == unknown.data

    resp = file_it(client, body_with(image["id"]))
    assert "error=image_missing" in resp.get_json()["location"]
    [report] = rows(session_factory, Report)
    assert rows(session_factory, Attachment) == []
    assert client.get(f"/bugreport/{report.id}/api/artifacts/{image['id']}/raw").status_code == 404
    hooks["actor"] = owner
    assert client.get(image["url"]).status_code == 200  # untouched


def test_an_anonymous_or_read_only_person_cannot_upload(client, hooks, session_factory):
    hooks["can_write"] = False
    assert paste(client).status_code == 403
    hooks.update(can_write=True, actor=None)
    assert paste(client).status_code == 403
    assert rows(session_factory, PendingUpload) == []


def test_a_pending_image_has_no_public_link(client, session_factory):
    image = pasted(client)
    assert client.post(f"/bugreport/attachments/{image['id']}/share").status_code == 403
    assert client.get(f"/bugreport/s/{image['id']}").status_code == 404


@pytest.mark.parametrize("image_id", ["unknown", "../../admin", None, "expired"])
def test_an_image_that_cannot_be_attached_is_reported_and_the_report_kept(client, session_factory, image_id):
    if image_id == "unknown":
        image_id = str(uuid.uuid7())
    elif image_id == "expired":
        image_id = pasted(client)["id"]
        expire(session_factory)
    resp = file_it(client, body_with(image_id))
    html = client.get(resp.get_json()["location"]).get_data(as_text=True)
    assert "An image in that report could not be attached" in html and "Report filed." in html
    assert len(rows(session_factory, Report)) == 1 and rows(session_factory, Attachment) == []


# ------------------------------------------------------------------------------- limits


@pytest.mark.parametrize("data,ctype", [
    (b"<html></html>", "image/png"), (b"<svg/>", "image/svg+xml"), (PNG, "image/jpeg"), (b"", "image/png"),
    (b"RIFF\x00\x00\x00\x00WAVE", "image/webp"),
])
def test_only_the_four_image_types_are_accepted(client, session_factory, data, ctype):
    resp = paste(client, data=data, ctype=ctype)
    assert resp.status_code == 400 and "PNG, JPEG, GIF or WebP" in resp.get_json()["error"]
    assert rows(session_factory, PendingUpload) == []


def test_the_size_limit_is_the_setting_and_is_exact(client, app, session_factory, blobs):
    app.extensions["bugreport"].extras["extension_setting"] = (
        lambda key, default: 1 if key == "max_attachment_mb" else default
    )
    exact = PNG + b"\x00" * (1024**2 - len(PNG))
    pasted(client, data=exact)
    resp = paste(client, data=exact + b"\x00")
    assert resp.status_code == 400 and "larger than 1 MB" in resp.get_json()["error"]
    assert len(blobs.data) == 1


def test_the_pending_limit_is_per_person_and_a_failed_upload_does_not_count(
    client, hooks, session_factory, blobs, monkeypatch
):
    def down(*_a, **_k):
        raise ConnectionError("down")

    with monkeypatch.context() as broken:
        broken.setattr(blobs, "put", down)
        assert paste(client).status_code == 503
    first = pasted(client)["id"]
    for _ in range(MAX_PENDING_PER_PERSON - 1):
        pasted(client)
    resp = paste(client)
    assert resp.status_code == 400 and "20 images waiting" in resp.get_json()["error"]
    assert len(blobs.data) == MAX_PENDING_PER_PERSON

    owner, hooks["actor"] = hooks["actor"], FakeUser("bob")
    pasted(client)  # somebody else has room
    hooks["actor"] = owner
    file_it(client, body_with(first))
    pasted(client)  # filing made room


def test_a_report_cannot_be_filed_with_more_images_than_it_may_carry(client, session_factory):
    ids = [str(uuid.uuid7()) for _ in range(MAX_ATTACHMENTS_PER_REPORT + 1)]
    resp = file_it(client, body_with(*ids))
    assert resp.status_code == 400 and "at most 20 attachments" in resp.get_json()["error"]
    assert rows(session_factory, Report) == []
    assert file_it(client, body_with(*ids[:-1])).status_code == 200


def test_attached_images_count_towards_the_limit_of_the_report(client, session_factory):
    file_it(client, body_with(*[pasted(client)["id"] for _ in range(MAX_ATTACHMENTS_PER_REPORT)]))
    [report] = rows(session_factory, Report)
    resp = client.post(
        f"/bugreport/{report.id}/api/artifacts", data={"file": (io.BytesIO(PNG), "x.png", "image/png")},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 400 and "at most 20 attachments" in resp.get_json()["error"]


# ------------------------------------------------------------------------------- filing safely


def test_a_refused_form_attaches_nothing_and_can_be_sent_again(client, session_factory):
    body = body_with(pasted(client)["id"])
    resp = file_it(client, body, title="  ")
    assert resp.status_code == 400 and resp.get_json() == {"error": "title is required"}
    assert rows(session_factory, Report) == [] and len(rows(session_factory, PendingUpload)) == 1
    assert file_it(client, body).status_code == 200
    assert len(rows(session_factory, Attachment)) == 1


def test_a_database_failure_while_filing_leaves_the_image_pending(client, session_factory, monkeypatch):
    body = body_with(pasted(client)["id"])
    real = service._attach_pending

    def claims_then_fails(*args):
        real(*args)
        raise RuntimeError("the database went away")

    with monkeypatch.context() as broken:
        broken.setattr(service, "_attach_pending", claims_then_fails)
        assert file_it(client, body).status_code == 500
    assert rows(session_factory, Report) == [] == rows(session_factory, Attachment)
    assert file_it(client, body).get_json() == {"location": "/bugreport/?notice=filed"}
    assert len(rows(session_factory, Attachment)) == 1


def test_the_same_submission_twice_files_one_report(client, session_factory):
    body = body_with(pasted(client)["id"])
    answers = [file_it(client, body).get_json() for _ in range(2)]
    assert answers == [{"location": "/bugreport/?notice=filed"}] * 2
    assert len(rows(session_factory, Report)) == len(rows(session_factory, Attachment)) == 1


def test_the_same_submission_at_once_files_one_report(app, session_factory, client):
    body = body_with(pasted(client)["id"])
    start, answers = threading.Barrier(4), []

    def send():
        twin = app.test_client()
        start.wait()
        answers.append(file_it(twin, body).get_json())

    threads = [threading.Thread(target=send) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert answers == [{"location": "/bugreport/?notice=filed"}] * 4
    assert len(rows(session_factory, Report)) == len(rows(session_factory, Attachment)) == 1


def test_a_changed_draft_or_another_person_is_not_a_repeat(client, hooks, session_factory):
    file_it(client, "one")
    file_it(client, "two")  # back to the same form, changed, filed again
    hooks["actor"] = FakeUser("bob")
    file_it(client, "one")
    assert len(rows(session_factory, Report)) == 3


def test_each_opened_form_is_its_own_submission(client):
    pages = [client.get("/bugreport/").get_data(as_text=True) for _ in range(2)]
    first, second = (re.findall(r'name="submission" value="(\w+)"', page) for page in pages)
    assert len(first) == len(second) == 1 and first != second


def test_the_submission_key_reaches_a_database_that_predates_it(tmp_path):
    """``create_all`` has to add the column AND its unique index, or a double submit files twice."""
    from sqlalchemy import create_engine, inspect, text

    from bugreport.db import create_all

    engine = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    create_all(engine)
    with engine.begin() as conn:
        conn.execute(text("DROP INDEX ix_bugreport_reports_submission_key"))
        conn.execute(text("ALTER TABLE bugreport_reports DROP COLUMN submission_key"))
        conn.execute(text("DROP TABLE bugreport_pending_uploads"))
    create_all(engine)
    indexes = inspect(engine).get_indexes("bugreport_reports")
    assert [i["unique"] for i in indexes if i["column_names"] == ["submission_key"]] == [1]
    assert inspect(engine).has_table("bugreport_pending_uploads")


# ------------------------------------------------------------------------------- cleanup


def test_opening_the_page_deletes_expired_images_only(client, session_factory, blobs):
    old, fresh, filed = (pasted(client)["id"] for _ in range(3))
    file_it(client, body_with(filed))
    expire(session_factory, old)
    client.get("/bugreport/")
    assert [str(p.id) for p in rows(session_factory, PendingUpload)] == [fresh]
    assert {str(b) for b in blobs.data} == {fresh, filed}


def test_an_image_waits_24_hours(client, session_factory):
    pasted(client)
    [row] = rows(session_factory, PendingUpload)
    assert abs(row.expires_at - row.created_at - timedelta(hours=24)) < timedelta(seconds=5)


def test_the_sweep_is_throttled(session_factory, blobs):
    with session_factory() as db:
        assert service.maybe_purge_pending(db, blobs) == 0
        assert service.maybe_purge_pending(db, blobs) is None


def test_a_failed_delete_is_tried_again_by_a_later_sweep(client, session_factory, blobs, monkeypatch):
    image = pasted(client)
    expire(session_factory)

    def down(_id):
        raise ConnectionError("down")

    with monkeypatch.context() as broken:
        broken.setattr(blobs, "delete", down)
        assert client.get("/bugreport/").status_code == 200
    assert len(rows(session_factory, PendingUpload)) == 1 and len(blobs.data) == 1
    assert client.get(image["url"]).status_code == 404
    with session_factory() as db:
        assert service.purge_pending(db, blobs) == 1
    assert rows(session_factory, PendingUpload) == [] and blobs.data == {}


def test_a_sweep_never_deletes_an_image_that_a_filing_just_took(client, session_factory, blobs, monkeypatch):
    """The filing commits after the sweep has listed the row and before the sweep claims it."""
    image = pasted(client)
    with session_factory() as db:
        real_scalars = db.scalars

        def list_then_lose_the_race(_stmt):
            listed = real_scalars(select(PendingUpload.id)).all()
            db.rollback()
            assert file_it(client, body_with(image["id"])).status_code == 200
            return SimpleNamespace(all=lambda: listed)

        monkeypatch.setattr(db, "scalars", list_then_lose_the_race)
        assert service.purge_pending(db, blobs) == 0
    assert len(rows(session_factory, Attachment)) == 1 and len(blobs.data) == 1


def test_an_image_the_sweep_has_claimed_cannot_be_attached(client, session_factory, blobs, monkeypatch):
    """The other order: the sweep is deleting the bytes when the filing arrives."""
    image = pasted(client)
    expire(session_factory)
    real_delete, seen = blobs.delete, []

    def file_meanwhile(blob_id):
        # As if this filing's clock were behind, so that only the sweep's claim stands in its way.
        with session_factory() as db:
            db.execute(update(PendingUpload).values(expires_at=utcnow() + timedelta(hours=1)))
            db.commit()
        seen.append(file_it(client, body_with(image["id"])).get_json()["location"])
        return real_delete(blob_id)

    monkeypatch.setattr(blobs, "delete", file_meanwhile)
    with session_factory() as db:
        assert service.purge_pending(db, blobs) == 1
    assert "error=image_missing" in seen[0]
    assert rows(session_factory, Attachment) == [] and blobs.data == {}


def test_a_killed_upload_leaves_a_row_for_the_sweep(client, session_factory, blobs, monkeypatch):
    class Killed(BaseException):
        pass

    real_put = blobs.put

    def dies_after_storing(*args, **kw):
        real_put(*args, **kw)
        raise Killed

    monkeypatch.setattr(blobs, "put", dies_after_storing)
    with pytest.raises(Killed):
        paste(client)
    [row] = rows(session_factory, PendingUpload)
    assert list(blobs.data) == [row.id] and not row.stored


def test_a_pending_image_counts_as_claimed(client, session_factory):
    mine = uuid.UUID(pasted(client)["id"])
    with session_factory() as db:
        assert service.claimed_blob_ids(db, {mine, uuid.uuid7()}) == {mine}


def test_without_an_object_store_the_page_works_and_an_upload_says_so(standalone_app):
    client = standalone_app.test_client()
    assert client.get("/bugreport/").status_code == 200
    assert paste(client).status_code == 503
    assert file_it(client, "text").status_code == 200
