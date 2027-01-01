"""Service-layer contract without Flask requests: create, delete authorization, listing, and the exact
edges of the read gate.

The HTTP behaviour of expiry, read limits and passwords is graded in ``test_access_controls.py``. This
file holds what those tests do not reach.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from pastel import service
from pastel.models import CAUSE_EXPIRED, MAX_BODY, MAX_TITLE, Paste
from pastel.service import (
    Denied,
    Invalid,
    PasswordRequired,
    create,
    delete_paste,
    fetch_for_read,
    visible_pastes,
)


@pytest.fixture
def db(session_factory):
    with session_factory() as session:
        yield session


def _mk(db, **kw) -> Paste:
    kw.setdefault("author_id", uuid.uuid7())
    kw.setdefault("title", "t")
    kw.setdefault("body", "hello world")
    return create(db, **kw)


# --------------------------------------------------------------------------- create


def test_create_defaults_to_an_open_paste(db):
    paste = _mk(db)
    assert len(paste.guid) >= 22  # 128 bits, url-safe base64
    assert paste.body == "hello world"
    assert paste.read_count == 0
    assert paste.password_hash is None
    assert paste.expires_at is None
    assert paste.max_reads is None
    assert paste.retired_at is None


def test_each_paste_gets_its_own_guid(db):
    assert _mk(db).guid != _mk(db).guid


@pytest.mark.parametrize("body", [None, "", " \n\t"])
def test_create_refuses_an_empty_body(db, body):
    with pytest.raises(Invalid):
        _mk(db, body=body)


def test_create_size_limits_are_inclusive(db):
    paste = _mk(db, title="t" * MAX_TITLE, body="b" * MAX_BODY)
    assert len(paste.title or "") == MAX_TITLE
    assert len(paste.body) == MAX_BODY
    with pytest.raises(Invalid):
        _mk(db, title="t" * (MAX_TITLE + 1))
    with pytest.raises(Invalid):
        _mk(db, body="b" * (MAX_BODY + 1))


@pytest.mark.parametrize("max_reads", [-1, "-1", "many", True])
def test_create_refuses_an_unusable_read_limit(db, max_reads):
    with pytest.raises(Invalid):
        _mk(db, max_reads=max_reads)


@pytest.mark.parametrize("expires", [{"expires_in": "0"}, {"expires_in": "-5"}, {"expires_at": "tomorrow"}])
def test_create_refuses_an_unusable_expiry(db, expires):
    with pytest.raises(Invalid):
        _mk(db, **expires)


# --------------------------------------------------------------------------- the read gate


def test_paste_created_already_expired_is_never_served(db):
    past = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    paste = _mk(db, expires_at=past)
    assert fetch_for_read(db, paste.guid) is None
    db.refresh(paste)
    assert paste.retired_cause == CAUSE_EXPIRED
    assert paste.read_count == 0


def test_expiry_instant_itself_is_expired(db, monkeypatch):
    """Served one microsecond before ``expires_at``, refused exactly at it."""
    edge = datetime(2030, 1, 1)
    paste = _mk(db, expires_at=edge.isoformat())
    monkeypatch.setattr(service, "_now", lambda: edge - timedelta(microseconds=1))
    assert fetch_for_read(db, paste.guid) is not None
    monkeypatch.setattr(service, "_now", lambda: edge)
    assert fetch_for_read(db, paste.guid) is None


def test_last_allowed_read_still_returns_the_body(db):
    """The read that hits the cap retires the paste but is itself served."""
    paste = _mk(db, body="once", max_reads=1)
    served = fetch_for_read(db, paste.guid)
    assert served is not None and served.body == "once"
    assert fetch_for_read(db, paste.guid) is None


@pytest.mark.parametrize("password", [None, "", "wrong"])
def test_bad_password_raises_and_right_one_serves(db, password):
    paste = _mk(db, password="pass123")
    with pytest.raises(PasswordRequired):
        fetch_for_read(db, paste.guid, password=password)
    assert fetch_for_read(db, paste.guid, password="pass123") is not None


# --------------------------------------------------------------------------- delete


@pytest.mark.parametrize("who", ["owner", "admin"])
def test_owner_and_admin_can_delete(db, who):
    paste = _mk(db)
    guid = paste.guid
    actor = paste.author_id if who == "owner" else uuid.uuid7()
    delete_paste(db, paste, author_id=actor, is_admin=who == "admin")
    assert fetch_for_read(db, guid) is None


@pytest.mark.parametrize("author_id", [uuid.uuid7(), None])
def test_non_owner_cannot_delete(db, author_id):
    """An actor with no id owns nothing, not even a paste whose author is NULL."""
    for paste in (_mk(db), _mk(db, author_id=None)):
        with pytest.raises(Denied):
            delete_paste(db, paste, author_id=author_id, is_admin=False)
        assert fetch_for_read(db, paste.guid) is not None


# --------------------------------------------------------------------------- list


def test_visible_pastes_are_the_actors_own_unless_admin(db):
    me = uuid.uuid7()
    mine = {_mk(db, author_id=me).guid, _mk(db, author_id=me).guid}
    other = {_mk(db).guid, _mk(db, author_id=None).guid}
    assert {p.guid for p in visible_pastes(db, author_id=me, is_admin=False)} == mine
    assert visible_pastes(db, author_id=None, is_admin=False) == []
    assert {p.guid for p in visible_pastes(db, author_id=me, is_admin=True)} == mine | other
