"""Run this regression inside the core test harness with the candidate Scribble wheel.

Copy this file to core/tests/test_scribble_prose_parity_mounted.py.
Core supplies real PostgreSQL, object storage, CSRF, and membership fixtures.
"""
from __future__ import annotations

import base64
import io
import json
import os
import re
import subprocess
import zipfile
from xml.etree import ElementTree as ET

from sqlalchemy import select

CONFIG = """
[app]
secret_key = "fixture-secret"
host = "127.0.0.1"
port = 5000
debug = false
request_log = false
log_dir = "logs"
log_level = "WARNING"
[storage]
db_path = "app.db"
runs_dir = "runs"
[autorecon]
binary = "autorecon"
default_tags = "default"
[manager]
[auth]
default_username = "admin"
default_password = "admin-pass"
[extensions]
scribble = true
"""
PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108020000009077"
    "53de0000000c4944415478da6360606000000005000166ff0f0e0000000049454e44ae426082"
)


def test_saved_report_prose_through_real_mount(tmp_path, own_object_store, monkeypatch):
    from app import create_app
    from app.models import Client, Engagement, EngagementMembership, MembershipCapability, User

    from scribble.content import schema
    from scribble.enums import Severity
    from scribble.models import BoardFinding, FindingGroup, ReportBoard
    from scribble.reporting import exporters
    from tests.conftest import config_with_object_store

    config = tmp_path / "config.toml"
    config.write_text(config_with_object_store(CONFIG, own_object_store))
    app = create_app(str(config), start_services=False)
    assert "scribble" in app.extensions
    client = app.test_client()
    login = client.get("/login").get_data(as_text=True)
    token = re.search(r'name="csrf_token" value="([^"]+)"', login).group(1)
    response = client.post("/login", data={
        "username": "admin", "password": "admin-pass", "csrf_token": token})
    assert response.status_code in {302, 303}
    with app.SessionFactory() as db:
        owner = db.scalar(select(User).where(User.username == "admin"))
        account = Client(name="Fixture Client")
        db.add(account)
        db.flush()
        core = Engagement(name="ALPHA_CORE", client_id=account.id)
        db.add(core)
        db.flush()
        db.add(EngagementMembership(user_id=owner.id, engagement_id=core.id,
                                   capability=MembershipCapability.operator, granted_by=owner.id))
        db.commit()
        account_id, core_id = account.id, core.id
    cfg = app.extensions["scribble"]
    with cfg.session_factory() as db:
        board = ReportBoard(name="ALPHA_MOUNTED", client_id=account_id, core_engagement_id=core_id,
                            strategic_recommendations=["REPORT_ALPHA_RECOMMENDATION"])
        group = FindingGroup(engagement=board, name="ALPHA_GROUP", order_index=0)
        BoardFinding(engagement=board, group=group, title="REPORT_ALPHA_FINDING", severity=Severity.high,
                     target_host="192.0.2.11", content_json={
                         "description": schema.doc_from_text("REPORT_ALPHA_DESCRIPTION"),
                         "remediation": schema.doc_from_text("REPORT_ALPHA_REMEDIATION")})
        db.add(board)
        db.commit()
        board_id = board.id
    html = client.get(f"/scribble/engagements/{board_id}").get_data(as_text=True)
    csrf = re.search(r'name="csrf-token" content="([^"]+)"', html).group(1)
    upload = client.post("/scribble/api/artifacts", data={
        "engagement_id": str(board_id), "file": (io.BytesIO(PNG), "alpha.png"),
        "caption": "REPORT_ALPHA_IMAGE", "csrf_token": csrf,
    }, content_type="multipart/form-data")
    assert upload.status_code == 201, upload.get_data(as_text=True)
    aid = upload.get_json()["id"]
    method = {"type": "doc", "content": [{"type": "paragraph", "content": [
        {"type": "text", "text": "REPORT_ALPHA_METHOD", "marks": [{"type": "bold"}]},
        {"type": "inlineImage", "attrs": {"artifactId": aid, "alt": "ALPHA_INLINE"}},
    ]}]}
    save = client.post(f"/scribble/engagements/{board_id}/report/prose", data={
        "methodology_text": json.dumps(method), "scope_limitations_text": "REPORT_ALPHA_SCOPE",
        "csrf_token": csrf,
    })
    assert save.status_code == 302, save.get_data(as_text=True)
    with cfg.session_factory() as db:
        reloaded = db.get(ReportBoard, board_id)
        assert json.loads(reloaded.methodology_text) == method
        assert reloaded.scope_limitations_text == "REPORT_ALPHA_SCOPE"
    pdf_url = os.environ["SCRIBBLE_TEST_PDF_URL"]
    monkeypatch.setattr(exporters, "_gotenberg_url", pdf_url)
    monkeypatch.setattr(exporters, "_gotenberg_token", None)
    payloads = {}
    for fmt in ("html", "docx", "pdf"):
        response = client.get(f"/scribble/engagements/{board_id}/report/export?format={fmt}")
        assert response.status_code == 200, response.get_data(as_text=True)[:400]
        payloads[fmt] = response.data
    live = client.get(f"/scribble/engagements/{board_id}/report").get_data(as_text=True)
    texts = {
        "html": live,
        "docx": " ".join(ET.fromstring(zipfile.ZipFile(io.BytesIO(payloads["docx"])).read(
            "word/document.xml")).itertext()),
        "pdf": subprocess.check_output(["pdftotext", "-layout", "-", "-"], input=payloads["pdf"]).decode(),
    }
    for fmt, text in texts.items():
        text = re.sub(r"\s+", " ", text)
        for sentinel in ("REPORT_ALPHA_METHOD", "REPORT_ALPHA_SCOPE", "REPORT_ALPHA_DESCRIPTION",
                         "REPORT_ALPHA_REMEDIATION", "REPORT_ALPHA_RECOMMENDATION", "REPORT_ALPHA_IMAGE"):
            assert sentinel in text, (fmt, sentinel)
        assert "phases below" not in text and "not proof that none exists" not in text
    assert base64.b64encode(PNG).decode() in live
    media = zipfile.ZipFile(io.BytesIO(payloads["docx"]))
    assert any(media.read(n) == PNG for n in media.namelist() if n.startswith("word/media/"))
    images = subprocess.check_output(["pdfimages", "-list", "-"], input=payloads["pdf"]).decode()
    assert re.search(r"\n\s*\d+\s+\d+\s+image", images)
    # A report under a client with no membership remains unreadable through all render paths.
    with app.SessionFactory() as db:
        foreign_client = Client(name="Other Fixture Client")
        db.add(foreign_client)
        db.flush()
        foreign_core = Engagement(name="OTHER_CORE", client_id=foreign_client.id)
        db.add(foreign_core)
        db.commit()
        foreign_client_id, foreign_core_id = foreign_client.id, foreign_core.id
    with cfg.session_factory() as db:
        foreign = ReportBoard(name="OTHER_REPORT", client_id=foreign_client_id,
                              core_engagement_id=foreign_core_id)
        db.add(foreign)
        db.commit()
        foreign_id = foreign.id
    for path in ("report", "report.docx", "report/export?format=pdf"):
        assert client.get(f"/scribble/engagements/{foreign_id}/{path}").status_code == 404
