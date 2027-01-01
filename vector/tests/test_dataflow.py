"""Data-flow documents use the same storage and host gates as attack paths."""

from __future__ import annotations

import json
import uuid

import pytest
from conftest import FakeUser, login

from vector.schema import blank_model, normalize
from vector.seed import _model

DATAFLOW = {
    "meta": {"title": "Analytics", "mode": "dataflow"},
    "zones": [{"id": "source", "title": "Sources"}, {"id": "store", "title": "Store", "order": 1}],
    "nodes": [
        {"id": "app", "label": "App", "zone": "source", "dataType": "source"},
        {"id": "db", "label": "Warehouse", "zone": "store", "dataType": "store"},
    ],
    "edges": [{"id": "events", "from": "app", "to": "db", "label": "Events", "kind": "data", "at": 9}],
    "phases": [{"n": 0, "intro": True}, {"n": 9, "title": "Preserved phase"}],
}


def test_dataflow_normalization_is_idempotent():
    doc = normalize(DATAFLOW)
    assert doc["meta"]["mode"] == "dataflow"
    assert [n["dataType"] for n in doc["nodes"]] == ["source", "store"]
    assert normalize(doc) == doc


@pytest.mark.parametrize("mode", [None, "attack", "unknown", {}, []])
def test_unknown_mode_keeps_legacy_attack_shape(mode):
    legacy = normalize(_model())
    raw = _model()
    raw.setdefault("meta", {})["mode"] = mode
    assert normalize(raw) == legacy


def test_mode_switch_preserves_attack_fields():
    attack = normalize(_model())
    dataflow = normalize({**attack, "meta": {**attack["meta"], "mode": "dataflow"}})
    assert {k: v for k, v in dataflow.items() if k != "meta"} == {
        k: v for k, v in attack.items() if k != "meta"
    }
    dataflow["meta"].pop("mode")
    assert normalize(dataflow) == attack


@pytest.mark.parametrize("data_type", [None, "invalid", {}, [], "<svg onload=alert(1)>"])
def test_invalid_node_type_is_omitted(data_type):
    doc = normalize({"nodes": [{"id": "n", "dataType": data_type}]})
    assert "dataType" not in doc["nodes"][0]


def test_new_dataflow_is_opt_in(client):
    html = client.get("/vector/new?mode=dataflow").get_data(as_text=True)
    assert 'id="ved-mode"' in html
    assert '"mode":"dataflow"' in html
    assert '"mode":"dataflow"' not in client.get("/vector/new").get_data(as_text=True)
    assert "mode" not in blank_model()["meta"]


def test_dataflow_import_save_duplicate_export(app, client):
    login(app, FakeUser(uuid.UUID(int=1), "owner"))
    doc = normalize(DATAFLOW)
    result = client.post("/vector/api/import", json={"name": "Analytics", "model": doc})
    assert result.status_code == 201
    did = result.get_json()["id"]
    assert client.get(f"/vector/api/diagrams/{did}").get_json()["model"] == doc
    doc["nodes"][1]["dataType"] = "consumer"
    assert client.put(f"/vector/api/diagrams/{did}", json={"model": doc}).status_code == 200
    exported = client.get(f"/vector/diagrams/{did}/export.json")
    assert exported.status_code == 200
    assert exported.headers["Content-Disposition"].startswith("attachment;")
    assert json.loads(exported.data) == doc
    copy = client.post(f"/vector/api/diagrams/{did}/duplicate").get_json()["id"]
    assert client.get(f"/vector/api/diagrams/{copy}").get_json()["model"] == doc
    for res in (
        client.get(f"/vector/diagrams/{did}/export.html"),
        client.post("/vector/api/export.html", json={"model": doc}),
    ):
        assert res.status_code == 200
        assert '"mode":"dataflow"' in res.get_data(as_text=True)
        assert b"dataNodesSvg" in res.data
        assert b"<link" not in res.data
        assert res.headers["Content-Disposition"].startswith("attachment;")


def test_machine_dataflow_roundtrip(pat_client):
    doc = normalize(DATAFLOW)
    result = pat_client.post("/vector/machine/diagrams", json={"name": "Analytics", "model": doc})
    assert result.status_code == 201
    did = result.get_json()["id"]
    assert pat_client.get(f"/vector/machine/diagrams/{did}").get_json()["model"] == doc
    doc["edges"][0]["kind"] = "sensitive"
    assert pat_client.put(f"/vector/machine/diagrams/{did}", json={"model": doc}).status_code == 200
    assert pat_client.get(f"/vector/machine/diagrams/{did}").get_json()["model"] == doc
    html = pat_client.get(f"/vector/machine/diagrams/{did}/export.html")
    assert html.status_code == 200
    assert '"mode":"dataflow"' in html.get_data(as_text=True)


def test_dataflow_does_not_widen_tenant_access(app, client):
    owner = FakeUser(uuid.UUID(int=1), "owner")
    other = FakeUser(uuid.UUID(int=2), "other")
    login(app, owner)
    eid = uuid.UUID(int=10)
    app.eng_view.add(eid)
    app.eng_op.add(eid)
    result = client.post("/vector/api/diagrams", json={"model": DATAFLOW, "engagement_id": str(eid)})
    assert result.status_code == 201
    did = result.get_json()["id"]
    app.eng_view.clear()
    app.eng_op.clear()
    login(app, other)
    assert client.get(f"/vector/api/diagrams/{did}").status_code == 404
    assert client.get(f"/vector/diagrams/{did}/export.html").status_code == 404
    assert client.put(f"/vector/api/diagrams/{did}", json={"model": DATAFLOW}).status_code == 404
    login(app, owner)
    assert client.get(f"/vector/api/diagrams/{did}").status_code == 404


def test_missing_flow_kind_defaults_to_data_only_in_dataflow():
    doc = normalize({**DATAFLOW, "edges": [{"from": "app", "to": "db"}]})
    assert doc["edges"][0]["kind"] == "data"
    doc = normalize({**DATAFLOW, "meta": {}, "edges": [{"from": "app", "to": "db"}]})
    assert doc["edges"][0]["kind"] == "attack"
