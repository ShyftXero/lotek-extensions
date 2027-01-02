"""A cover logo belongs to a client, and only people who may see that client may see or pick it (#462)."""
from __future__ import annotations

import importlib.util
import io
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import inspect, text

import scribble.models as fm
from scribble.reporting import build_report_context

UI = "/scribble"
ACME, GLOBEX = uuid.uuid7(), uuid.uuid7()
_PNG = bytes.fromhex(  # a real 1x1 PNG
    "89504e470d0a1a0a0000000d49484452000000010000000108020000009077"
    "53de0000000c4944415478da6360606000000005000166ff0f0e0000000049454e44ae426082"
)


@pytest.fixture
def operator(stub_host):
    """A writing non-admin who may see ACME only (the stub host shows an admin every client)."""
    role = SimpleNamespace(name="operator", is_admin=lambda: False, can_write=lambda: True)
    stub_host.current_user = SimpleNamespace(id=7, username="op", role=role)
    stub_host.viewable_client_ids = {ACME}
    return stub_host


def _logo(session_factory, client_id, label="brand"):
    with session_factory() as db:
        logo = fm.ScribbleReportLogo(label=label, client_id=client_id, content_type="image/png", data=_PNG)
        db.add(logo)
        db.commit()
        return logo.id


def _board(session_factory, client_id=ACME, logo_id=None):
    with session_factory() as db:
        board = fm.ReportBoard(name="E", client_id=client_id, cover_logo_id=logo_id)
        db.add(board)
        db.commit()
        return board.id


def _pick_of(session_factory, board_id):
    with session_factory() as db:
        return db.get(fm.ReportBoard, board_id).cover_logo_id


def test_raw_serves_only_logos_of_visible_clients(client, operator, session_factory):
    own = client.get(f"{UI}/report/logos/{_logo(session_factory, ACME)}/raw")
    assert own.status_code == 200 and own.data == _PNG
    assert own.cache_control.private and not own.cache_control.public
    for hidden in (_logo(session_factory, GLOBEX), _logo(session_factory, None), uuid.uuid7()):
        assert client.get(f"{UI}/report/logos/{hidden}/raw").status_code == 404


def test_picker_lists_only_logos_of_visible_clients(client, operator, session_factory):
    _logo(session_factory, ACME, "Acme brand")
    _logo(session_factory, GLOBEX, "Globex brand")
    _logo(session_factory, None, "Orphan brand")
    html = client.get(f"{UI}/engagements/{_board(session_factory)}").get_data(as_text=True)
    assert "Acme brand" in html
    assert "Globex brand" not in html and "Orphan brand" not in html
    assert "Current logo" not in html


def test_hidden_current_pick_is_named_neutrally_and_survives_a_save(client, operator, session_factory):
    hidden = _logo(session_factory, GLOBEX, "Globex brand")
    board = _board(session_factory, logo_id=hidden)
    html = client.get(f"{UI}/engagements/{board}").get_data(as_text=True)
    assert "Current logo" in html
    assert "Globex brand" not in html and f"/report/logos/{hidden}/raw" not in html

    save = client.post(f"{UI}/engagements/{board}/report/logo", data={"logo_id": str(hidden)})
    assert save.status_code == 302
    assert _pick_of(session_factory, board) == hidden


def test_cannot_pick_a_logo_of_a_hidden_client(client, operator, session_factory):
    board = _board(session_factory)
    for hidden in (_logo(session_factory, GLOBEX), _logo(session_factory, None)):
        resp = client.post(f"{UI}/engagements/{board}/report/logo", data={"logo_id": str(hidden)})
        assert resp.status_code == 404
    assert _pick_of(session_factory, board) is None

    own = _logo(session_factory, ACME)
    assert client.post(f"{UI}/engagements/{board}/report/logo", data={"logo_id": str(own)}).status_code == 302
    assert _pick_of(session_factory, board) == own


def test_upload_records_the_client_of_its_report(client, operator, session_factory):
    board = _board(session_factory)
    resp = client.post(f"{UI}/report/logos", data={
        "engagement_id": str(board), "file": (io.BytesIO(_PNG), "a.png")})
    assert resp.status_code == 302
    with session_factory() as db:
        assert db.query(fm.ScribbleReportLogo).one().client_id == ACME


@pytest.mark.parametrize("engagement_id", ["", "not-a-uuid"])
def test_upload_without_a_report_is_refused(client, operator, session_factory, engagement_id):
    resp = client.post(f"{UI}/report/logos", data={
        "engagement_id": engagement_id, "file": (io.BytesIO(_PNG), "a.png")})
    assert resp.status_code == 400
    with session_factory() as db:
        assert db.query(fm.ScribbleReportLogo).count() == 0


def _run_migration(engine, step):
    path = (Path(__file__).resolve().parents[1]
            / "scribble/migrations/versions/b9d3e7f1a5c2_report_logo_client.py")
    spec = importlib.util.spec_from_file_location("ext462_migration", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    with engine.begin() as conn:
        mod.op = Operations(MigrationContext.configure(conn))
        getattr(mod, step)()


@pytest.mark.parametrize("column_exists", [False, True])
def test_migration_gives_old_logos_the_one_client_that_uses_them(app, session_factory, column_exists):
    """Both ways in: the plain upgrade, and adoption, where the column is there already and all NULL."""
    one, several, unused = (_logo(session_factory, None, n) for n in ("one", "several", "unused"))
    _board(session_factory, ACME, one)
    board = _board(session_factory, ACME, one)
    _board(session_factory, ACME, several)
    _board(session_factory, GLOBEX, several)
    with session_factory() as db:
        engine = db.get_bind()
    if not column_exists:
        _run_migration(engine, "downgrade")
        assert "client_id" not in {c["name"] for c in inspect(engine).get_columns("scribble_report_logos")}

    _run_migration(engine, "upgrade")
    _run_migration(engine, "upgrade")

    with session_factory() as db:
        clients = {row.id: row.client_id for row in db.query(fm.ScribbleReportLogo)}
        assert clients == {one: ACME, several: None, unused: None}
        assert build_report_context(db.get(fm.ReportBoard, board)).cover_logo == _PNG
        assert db.execute(text("SELECT COUNT(*) FROM scribble_report_logos")).scalar_one() == 3
