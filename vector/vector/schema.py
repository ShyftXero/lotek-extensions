"""Vector schema facade over the neutral shared contract.

Kit owns normalization. Vector retains its existing output schema identifier.
Neither kit nor Vector imports core or another extension.
"""
from __future__ import annotations

from typing import Any

from lotek_kit import attackpath
from lotek_kit.attackpath import _LONG as _LONG
from lotek_kit.attackpath import _MED as _MED
from lotek_kit.attackpath import _SHORT as _SHORT
from lotek_kit.attackpath import MAX_EDGES as MAX_EDGES
from lotek_kit.attackpath import MAX_NODES as MAX_NODES
from lotek_kit.attackpath import MAX_PHASES as MAX_PHASES
from lotek_kit.attackpath import MAX_RAIL_LABELS as MAX_RAIL_LABELS
from lotek_kit.attackpath import MAX_STATES_PER_NODE as MAX_STATES_PER_NODE
from lotek_kit.attackpath import MAX_TACTICS_PER_PHASE as MAX_TACTICS_PER_PHASE
from lotek_kit.attackpath import MAX_TARGETS_PER_PHASE as MAX_TARGETS_PER_PHASE
from lotek_kit.attackpath import MAX_ZONES as MAX_ZONES
from lotek_kit.attackpath import DiagramConflictError as DiagramConflictError

SCHEMA_ID = "vector.attackpath/v1"


def normalize(model: Any) -> dict:
    """Normalize once in kit, then stamp the legacy Vector schema id."""
    doc = attackpath.normalize(model)
    doc["schema"] = SCHEMA_ID
    return doc


def blank_model(title: str = "Untitled attack path", *, mode: str = "") -> dict:
    doc = attackpath.blank_model(title, mode=mode)
    doc["schema"] = SCHEMA_ID
    return doc
