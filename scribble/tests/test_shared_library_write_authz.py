"""Mutating JSON routes with no engagement id in their URL refuse a caller without write capability.

``authz._gate`` skips these routes, so each one calls ``authz.deny_without_write`` itself. The sweep walks
the URL map: a new mutating route that forgets the call turns it red without anybody listing the route.
"""
from __future__ import annotations

import io
import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

import scribble.models as fm
from scribble.authz import _CHILD_RESOLVERS, _DIRECT_KEYS
from scribble.enums import ChecklistKind

API = "/scribble/api"
CLIENT = uuid.uuid7()

# Gated by a rule of their own, not by write capability. Everything else must refuse a viewer.
_OTHER_RULE = {
    "scribble_api.create_theme_override",  # admin only: tests/test_theme_override_crud.py
    "scribble_api.update_theme_override",
    "scribble_api.delete_theme_override",
    "scribble_api.set_default_theme",
    "scribble_api.templating_preview",  # a read in a POST: renders text, stores nothing
}

_LIBRARY_ENDPOINTS = {
    "create_template", "update_template", "duplicate_template", "delete_template", "save_template_block",
    "create_assessment_type", "update_assessment_type", "delete_assessment_type",
    "create_checklist_template", "edit_checklist_template", "hide_checklist_template",
    "reset_checklist_template", "duplicate_checklist_template",
}


def _login(stub_host, *, role: str) -> None:
    stub_host.current_user = SimpleNamespace(
        id=7, username=role,
        role=SimpleNamespace(name=role, is_admin=lambda: False, can_write=lambda: role != "viewer"))
    stub_host.can_write_value = role != "viewer"
    stub_host.viewable_client_ids = {CLIENT}


@pytest.fixture
def rows(session_factory):
    with session_factory() as db:
        board = fm.ReportBoard(name="E", client_id=CLIENT)
        template = fm.VulnerabilityTemplate(name="Keep", content_json={}, content_html={})
        kind = fm.AssessmentType(name="Keep type", slug="keep-type", default_order=0, active=True)
        checklist = fm.ChecklistTemplate(slug="keep-list", name="Keep list", kind=ChecklistKind.coverage,
                                         builtin=False, customized=False, hidden=False, active=True)
        db.add_all([board, template, kind, checklist])
        db.commit()
        return SimpleNamespace(board=board.id, template=template.id, type=kind.id, checklist=checklist.id)


def _library_writes(rows):
    """Every shared-library write with a body that succeeds for a writer, and the status it then gives."""
    doc = {"type": "doc", "content": []}
    return {
        "create_template": ("/templates", {"name": "New"}, 201),
        "update_template": (f"/templates/{rows.template}", {"name": "Changed"}, 200),
        "save_template_block": (f"/templates/{rows.template}/blocks/description", doc, 200),
        "duplicate_template": (f"/templates/{rows.template}/duplicate", {}, 201),
        "delete_template": (f"/templates/{rows.template}/delete", {}, 200),
        "create_assessment_type": ("/assessment-types", {"name": "New type"}, 201),
        "update_assessment_type": (f"/assessment-types/{rows.type}", {"name": "Changed type"}, 200),
        "delete_assessment_type": (f"/assessment-types/{rows.type}/delete", {}, 200),
        "create_checklist_template": ("/checklists/templates", {"markdown": "# L\n- [ ] one"}, 201),
        "edit_checklist_template": (f"/checklists/templates/{rows.checklist}", {"name": "Changed"}, 200),
        "hide_checklist_template": (f"/checklists/templates/{rows.checklist}/hide", {}, 200),
        "duplicate_checklist_template": (f"/checklists/templates/{rows.checklist}/duplicate", {}, 201),
        # Not a builtin, so a writer gets the route's own 400: past the gate, which is what counts here.
        "reset_checklist_template": (f"/checklists/templates/{rows.checklist}/reset", {}, 400),
    }


def _state(session_factory):
    with session_factory() as db:
        return [
            sorted((str(t.id), t.name, t.active, str(t.content_json))
                   for t in db.scalars(select(fm.VulnerabilityTemplate)).unique()),
            sorted((str(t.id), t.name, t.active) for t in db.scalars(select(fm.AssessmentType))),
            sorted((str(t.id), t.name, t.hidden) for t in db.scalars(select(fm.ChecklistTemplate))),
        ]


def test_viewer_cannot_write_the_shared_libraries(client, stub_host, session_factory, rows):
    _login(stub_host, role="viewer")
    before = _state(session_factory)
    writes = _library_writes(rows)
    assert set(writes) == _LIBRARY_ENDPOINTS

    answers = {name: client.post(API + url, json=body) for name, (url, body, _) in writes.items()}

    assert {n: r.status_code for n, r in answers.items()} == dict.fromkeys(writes, 403)
    assert all(r.get_json() == {"ok": False, "error": "you have read-only access"} for r in answers.values())
    assert _state(session_factory) == before


@pytest.mark.parametrize("name", sorted(_LIBRARY_ENDPOINTS))
def test_non_admin_operator_still_writes_the_shared_libraries(client, stub_host, rows, name):
    _login(stub_host, role="operator")
    url, body, expected = _library_writes(rows)[name]
    assert client.post(API + url, json=body).status_code == expected


def test_every_unscoped_mutating_api_route_refuses_a_viewer(app, client, stub_host):
    _login(stub_host, role="viewer")
    scoped_keys = set(_DIRECT_KEYS) | set(_CHILD_RESOLVERS)
    swept, allowed = set(), []
    for rule in app.url_map.iter_rules():
        methods = (rule.methods or set()) - {"GET", "HEAD", "OPTIONS"}
        if not rule.endpoint.startswith("scribble_api.") or set(rule.arguments) & scoped_keys:
            continue
        if rule.endpoint in _OTHER_RULE:
            continue
        url = app.url_map.bind("localhost").build(
            rule.endpoint, {a: "description" if a == "block" else uuid.uuid7() for a in rule.arguments},
            method=next(iter(methods), "GET"))
        for method in methods:
            swept.add(rule.endpoint.split(".")[1])
            status = client.open(url, method=method, json={}).status_code
            if status != 403:
                allowed.append((rule.endpoint, method, status))
    assert allowed == []
    assert swept >= _LIBRARY_ENDPOINTS | {"create_artifact"}


def _upload(client, rows):
    return client.post(f"{API}/artifacts", data={
        "engagement_id": str(rows.board), "file": (io.BytesIO(b"proof"), "proof.txt"),
    }, content_type="multipart/form-data")


def test_viewer_cannot_upload_an_artifact(client, stub_host, session_factory, rows, monkeypatch):
    """The viewer may see this engagement, and the store would take the bytes: only the gate refuses."""
    def _must_not_store(**_kwargs):
        raise AssertionError("bytes reached the store")

    _login(stub_host, role="viewer")
    monkeypatch.setattr("scribble.artifacts_api.persist_bytes", _must_not_store)
    assert _upload(client, rows).status_code == 403
    with session_factory() as db:
        assert db.scalar(select(func.count(fm.Artifact.id))) == 0


def test_operator_still_uploads_an_artifact(client, stub_host, session_factory, rows):
    _login(stub_host, role="operator")
    assert _upload(client, rows).status_code == 201
    with session_factory() as db:
        assert db.scalar(select(func.count(fm.Artifact.id))) == 1
