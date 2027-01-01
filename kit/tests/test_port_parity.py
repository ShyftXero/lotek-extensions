"""Compare the current Vector facade with kit, not an unrelated origin/main schema.

The baseline origin-backed test exposed an existing phase-zero drift. Kit now owns
normalization. Only the output schema identifier may differ between consumers.
"""
from __future__ import annotations

import ast
import importlib.util
from pathlib import Path

import pytest

from lotek_kit import attackpath

PATH = Path(__file__).resolve().parents[2] / "vector/vector/schema.py"


def vector_schema():
    assert PATH.is_file(), "Vector must be present for RC contract validation"
    spec = importlib.util.spec_from_file_location("_vector_schema_worktree", PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


DOCUMENTS = [
    {}, {"meta": {"title": "t"}},
    {"zones": [{"id": "z"}], "nodes": [{"id": "a", "zone": "z"}, {"id": "b", "zone": "z"}],
     "edges": [{"from": "a", "to": "b"}], "phases": [{"n": 0, "targets": ["a"]}]},
    {"nodes": [{"id": "x", "label": "L" * 5000}]},
    {"edges": [{"from": "ghost", "to": "also-ghost"}]},
    {"style": {"anything": [1, 2, 3]}}, {"boundaries": [{"from": "z1", "to": "z2"}]},
    {"zones": [{"id": f"z{i}", "order": -i} for i in range(12)]},
    {"meta": {"mode": "TOUR"}, "nodes": [{"id": "a", "activateAt": 3}],
     "phases": [{"n": 0, "intro": True}, {"n": 1, "targets": ["a"], "image": "/static/x.png",
                 "links": [{"href": "/docs#x"}, {"href": "javascript:alert(1)"}]}]},
]
for field in ["mode", "diagramType"]:
    for kind in ["source", "process", "store", "consumer"]:
        for type_field in ["dataType", "type"]:
            DOCUMENTS.append({"meta": {field: "dataflow"},
                              "nodes": [{"id": "a", type_field: kind}, {"id": "b"}],
                              "edges": [{"from": "a", "to": "b", "at": 999}],
                              "phases": [{"n": 0}, {"n": 0, "intro": True}]})


@pytest.mark.parametrize("document", DOCUMENTS)
def test_current_consumers_normalize_identically_apart_from_schema_id(document):
    ours = attackpath.normalize(document)
    theirs = vector_schema().normalize(document)
    assert ours.pop("schema") == "attackpath/v1"
    assert theirs.pop("schema") == "vector.attackpath/v1"
    assert ours == theirs


def test_vector_delegates_once_to_shared_home(monkeypatch):
    calls = []
    original = attackpath.normalize

    def observed(document):
        calls.append(document)
        return original(document)

    monkeypatch.setattr(attackpath, "normalize", observed)
    vector_schema().normalize({"meta": {"diagramType": "dataflow"}})
    assert len(calls) == 1
    tree = ast.parse(PATH.read_text())
    assert not any(isinstance(n, ast.FunctionDef) and n.name.startswith("_norm_")
                   for n in ast.walk(tree)), "Vector must not have its own normalization implementation"


def test_all_bounds_are_reexported_without_divergence():
    vector = vector_schema()
    for name in dir(attackpath):
        if name.startswith("MAX_"):
            assert getattr(vector, name) == getattr(attackpath, name)


@pytest.mark.parametrize("document", [
    {"meta": {"mode": "tour", "diagramType": "dataflow"}},
    {"nodes": [{"dataType": "source", "type": "consumer"}]},
])
def test_conflicts_have_the_same_exception_and_message(document):
    messages = []
    for normalize in [attackpath.normalize, vector_schema().normalize]:
        with pytest.raises(attackpath.DiagramConflictError) as result:
            normalize(document)
        messages.append(str(result.value))
    assert messages[0] == messages[1]


def test_existing_phase_zero_drift_is_fixed_not_waived():
    for normalize in [attackpath.normalize, vector_schema().normalize]:
        doc = normalize({"phases": [{"n": 0, "intro": True}, {"n": 0, "title": "Not intro"}]})
        assert [p["n"] for p in doc["phases"]] == [0, 1]
