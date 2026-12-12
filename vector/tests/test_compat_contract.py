"""Selected RC contract: one normalization home, two input forms, one output form."""
from __future__ import annotations

import copy
import json
import uuid
from typing import Any

import pytest
from conftest import FakeUser, login
from lotek_kit import attackpath

from vector.schema import normalize


def pipeline(alias=False) -> dict[str, Any]:
    doc = {
        "meta": {"title": "Authored pipeline", "mode": "dataflow"},
        "zones": [{"id": "z", "title": "Stage"}],
        "nodes": [{"id": str(i), "zone": "z", "row": i, "dataType": kind,
                   "role": "attacker", "states": [{"at": 7, "state": "owned"}],
                   "activateAt": 8, "reIp": {"at": 9, "ip": "new"}}
                  for i, kind in enumerate(["source", "process", "store", "consumer"])],
        "edges": [{"id": str(i), "from": str(i), "to": str(i + 1), "kind": kind,
                   "at": 999, "label": kind}
                  for i, kind in enumerate(["data", "batch", "sensitive"])],
        "phases": [{"n": 0, "intro": True}, {"n": 7, "title": "Authored phase"}],
    }
    if alias:
        doc["meta"]["diagramType"] = doc["meta"].pop("mode")
        for node in doc["nodes"]:
            node["type"] = node.pop("dataType")
    return doc


@pytest.mark.parametrize("alias", [False, True])
def test_both_forms_have_one_canonical_roundtrip(alias):
    raw = pipeline(alias)
    snapshot = copy.deepcopy(raw)
    doc = normalize(raw)
    assert raw == snapshot
    assert doc == normalize(pipeline())
    assert doc["meta"]["mode"] == "dataflow"
    assert "diagramType" not in doc["meta"]
    assert [n["dataType"] for n in doc["nodes"]] == ["source", "process", "store", "consumer"]
    assert all("type" not in n for n in doc["nodes"])
    assert normalize(json.loads(json.dumps(doc))) == doc
    shared = attackpath.normalize(raw)
    assert shared.pop("schema") == "attackpath/v1"
    canonical = copy.deepcopy(doc)
    assert canonical.pop("schema") == "vector.attackpath/v1"
    assert shared == canonical
    assert doc["edges"][2]["at"] == 999
    assert doc["nodes"][0]["role"] == "attacker"
    assert doc["nodes"][0]["states"][0]["at"] == 7
    assert doc["nodes"][0]["reIp"]["at"] == 9
    assert doc["nodes"][0]["activateAt"] == 8


@pytest.mark.parametrize("meta", [
    {"mode": "tour", "diagramType": "dataflow"},
    {"mode": "attack", "diagramType": "dataflow"},
    {"mode": "dataflow", "diagramType": "attackpath"},
])
def test_conflicting_modes_fail_clearly(meta):
    for normalizer in [normalize, attackpath.normalize]:
        with pytest.raises(ValueError, match=r"meta.mode.*meta.diagramType"):
            normalizer({"meta": meta})


@pytest.mark.parametrize("normalizer", [normalize, attackpath.normalize])
def test_conflicting_node_types_fail_clearly(normalizer):
    with pytest.raises(ValueError, match=r"nodes\[0\].dataType.*nodes\[0\].type"):
        normalizer({"nodes": [{"id": "a", "dataType": "source", "type": "store"}]})


def test_equivalent_fields_are_accepted_and_unknown_aliases_are_not_mapped():
    raw = pipeline()
    raw["meta"]["diagramType"] = "dataflow"
    raw["nodes"][0]["type"] = "source"
    assert normalize(raw) == normalize(pipeline())
    for value in [None, "attackpath", "unknown", {}, []]:
        assert "mode" not in normalize({"meta": {"diagramType": value}})["meta"]
        assert "dataType" not in normalize({"nodes": [{"type": value}]})["nodes"][0]


@pytest.mark.parametrize("alias", [False, True])
def test_mode_defaults_and_legacy_parity(alias):
    raw = pipeline(alias)
    raw["edges"] = [{"from": "0", "to": "1"}]
    assert attackpath.normalize(raw)["edges"][0]["kind"] == "data"
    for mode in [None, "tour", "attack"]:
        raw["meta"] = {"mode": mode}
        shared = attackpath.normalize(raw)
        local = normalize(raw)
        shared.pop("schema"), local.pop("schema")
        assert shared == local
        assert local["edges"][0]["kind"] == "attack"
    assert attackpath.normalize({"phases": [{"n": 0}]})["phases"][0]["n"] == 1
    assert attackpath.normalize({"phases": [{"n": 0, "intro": True}]})["phases"][0]["n"] == 0


@pytest.mark.parametrize("alias", [False, True])
def test_input_forms_save_load_import_export(app, client, alias):
    login(app, FakeUser(uuid.UUID(int=1), "owner"))
    doc = normalize(pipeline())
    created = client.post("/vector/api/import", json={"model": pipeline(alias)})
    assert created.status_code == 201
    did = created.get_json()["id"]
    assert client.get(f"/vector/api/diagrams/{did}").get_json()["model"] == doc
    assert client.put(f"/vector/api/diagrams/{did}", json={"model": pipeline(alias)}).status_code == 200
    assert json.loads(client.get(f"/vector/diagrams/{did}/export.json").data) == doc
    assert client.post("/vector/api/export.html", json={"model": pipeline(alias)}).status_code == 200


@pytest.mark.parametrize("route", ["/vector/api/import", "/vector/api/diagrams", "/vector/api/export.html"])
def test_conflicting_request_is_400(client, route):
    result = client.post(route, json={"model": {"meta": {"mode": "tour", "diagramType": "dataflow"}}})
    assert result.status_code == 400
    assert "meta.mode" in result.get_data(as_text=True)


@pytest.mark.parametrize("alias", [False, True])
def test_machine_input_forms_and_conflict_rollback(pat_client, alias):
    created = pat_client.post("/vector/machine/diagrams", json={"model": pipeline(alias)})
    assert created.status_code == 201
    did = created.get_json()["id"]
    before = pat_client.get(f"/vector/machine/diagrams/{did}").get_json()["model"]
    assert before == normalize(pipeline())
    conflict = {"meta": {"mode": "tour", "diagramType": "dataflow"}}
    result = pat_client.put(f"/vector/machine/diagrams/{did}", json={"model": conflict})
    assert result.status_code == 400
    assert result.get_json()["error"] == "conflicting_document"
    assert pat_client.get(f"/vector/machine/diagrams/{did}").get_json()["model"] == before
    assert pat_client.get(f"/vector/machine/diagrams/{did}/export.html").status_code == 200


def test_browser_conflict_rollback_and_authz_precedence(app, client):
    login(app, FakeUser(uuid.UUID(int=1), "owner"))
    created = client.post("/vector/api/diagrams", json={"name": "Original", "model": pipeline(True)})
    did = created.get_json()["id"]
    before = client.get(f"/vector/api/diagrams/{did}").get_json()
    conflict = {"nodes": [{"dataType": "source", "type": "consumer"}]}
    result = client.put(f"/vector/api/diagrams/{did}", json={"name": "Changed", "model": conflict})
    assert result.status_code == 400
    assert "nodes[0].dataType" in result.get_json()["detail"]
    assert client.get(f"/vector/api/diagrams/{did}").get_json() == before
    login(app, FakeUser(uuid.UUID(int=2), "other"))
    assert client.put(f"/vector/api/diagrams/{did}", json={"model": conflict}).status_code == 404
    login(app, FakeUser(uuid.UUID(int=1), "viewer", role="viewer"))
    assert client.post("/vector/api/import", json={"model": conflict}).status_code == 403


@pytest.mark.parametrize("alias", [False, True])
def test_document_forms_do_not_bypass_csrf(tmp_path, alias):
    from vector.standalone import create_app

    app = create_app(instance_path=tmp_path, testing=False, seed=False)
    client = app.test_client()
    for route in ["/vector/api/import", "/vector/api/diagrams", "/vector/api/export.html"]:
        response = client.post(route, json={"model": pipeline(alias)})
        assert response.status_code == 400
        assert "CSRF" in response.get_data(as_text=True)
