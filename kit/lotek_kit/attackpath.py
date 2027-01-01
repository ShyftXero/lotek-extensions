"""The shared ``attackpath/v1`` model : validation + normalization.

One function matters: :func:`normalize`. It takes an arbitrary (possibly hostile, possibly
browser-authored) dict and returns a clean, canonical document : coercing types, capping lengths,
dropping malformed entries, and filling defaults. It **never raises**: a bad field degrades to a default
rather than breaking the store/render (the same "degrade gracefully" contract lotek's parser DSL uses),
because this runs server-side on user-influenceable input and its output is embedded verbatim into an
exported HTML deliverable.

Normalization raises only for contradictory semantic fields. It is not an authorization gate.

The visual *style* catalogs (edge kinds, node states, roles, tactic kinds) live in the JS runtime
(``static/vector-viewer.js``), which merges ``model.style`` over its baked-in defaults. Here we only
sanity-check ``style`` is an object and pass it through : the renderer owns the vocabulary.
"""

from __future__ import annotations

import re
from typing import Any

SCHEMA_ID = "attackpath/v1"
LEGACY_SCHEMA_IDS = ("vector.attackpath/v1",)
SUPPORTED_SCHEMA_IDS = (SCHEMA_ID, *LEGACY_SCHEMA_IDS)


class DiagramConflictError(ValueError):
    """Two authored semantic fields disagree. Do not silently choose one."""


def is_supported_schema_id(value: Any) -> bool:
    return isinstance(value, str) and value in SUPPORTED_SCHEMA_IDS


# Bounds : keep an exported deliverable finite and a browser-authored doc from ballooning.
MAX_ZONES = 40
MAX_NODES = 600
MAX_EDGES = 1500
MAX_PHASES = 200
MAX_STATES_PER_NODE = 60
MAX_TARGETS_PER_PHASE = 80
MAX_TACTICS_PER_PHASE = 12
MAX_RAIL_LABELS = 24

_SHORT = 120  # ids, accents, kinds, routes
_MED = 400  # labels, titles, ips, domains, mitre
_LONG = 4000  # descriptions, queries, notes, findings
_ACCENTS = {"red", "orange", "cyan", "amber", "green", "violet", "slate"}
_ROUTES = {"flow", "arcTop", "arcBot", "intra"}
_DATA_TYPES = {"source", "process", "store", "consumer"}
# Tour steps may carry an image + links. Both end up as src/href in the viewer, so only same-origin
# targets survive: no scheme (javascript:, http:), no protocol-relative //host, no backslash, and no
# whitespace/control chars a browser strips before it parses the scheme ("java\tscript:").
_TOUR_MAX_LINKS = 8
_TOUR_MAX_IMAGE = 262144  # a data: URI screenshot is inline bytes; bound it like everything else
_TOUR_OFFSITE = re.compile(r"^//|\\|[\s\x00-\x1f\x7f]|^[^/?#]*:")
_TOUR_DATA_IMAGE = re.compile(r"data:image/(?:png|jpeg|gif|webp);base64,[A-Za-z0-9+/]*={0,2}")  # never svg
_TOUR_DOCS_PATH = re.compile(r"/docs(?:[/#?]|$)")


def _s(v: Any, cap: int = _MED, default: str = "") -> str:
    """Coerce to a length-capped string; None/non-scalar -> default."""
    if v is None:
        return default
    if isinstance(v, bool):  # bool is an int subclass : never want "True"/"False" text here
        return default
    if not isinstance(v, (str, int, float)):
        return default
    return str(v)[:cap]


def _i(v: Any, default: int = 0, lo: int | None = None, hi: int | None = None) -> int:
    """Coerce to an int; non-numeric -> default; clamp to [lo, hi] when given."""
    try:
        if isinstance(v, bool):
            return default
        n = int(v)
    except (TypeError, ValueError):
        return default
    if lo is not None and n < lo:
        n = lo
    if hi is not None and n > hi:
        n = hi
    return n


def _b(v: Any) -> bool:
    if isinstance(v, bool):
        return v
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "on")
    return bool(v)


def _list(v: Any) -> list:
    return v if isinstance(v, list) else []


def _dict(v: Any) -> dict:
    return v if isinstance(v, dict) else {}


def _slug(v: Any, fallback: str) -> str:
    """A safe id: printable, capped, no whitespace collapse issues. Empty -> fallback."""
    s = _s(v, _SHORT).strip()
    return s or fallback


def _accent(v: Any) -> str:
    s = _s(v, _SHORT).strip().lower()
    return s if s in _ACCENTS else "slate"


def _route(v: Any) -> str:
    s = _s(v, _SHORT).strip()
    return s if s in _ROUTES else "flow"


def _tour_same_origin(tour_ref: str) -> bool:
    """True for a relative reference that cannot leave the current origin."""
    return bool(tour_ref) and not _TOUR_OFFSITE.search(tour_ref)


def _tour_image(v: Any) -> str:
    """A step image: a same-origin path or a raster ``data:image/...;base64,`` URI. Anything else -> ""."""
    tour_image = _s(v, _TOUR_MAX_IMAGE).strip()
    tour_ok = _TOUR_DATA_IMAGE.fullmatch(tour_image) or _tour_same_origin(tour_image)
    return tour_image if tour_ok else ""


def _tour_href(v: Any) -> str:
    """A step link: a relative reference, or an absolute path under ``/docs``. Anything else -> ""."""
    tour_href = _s(v, _MED).strip()
    tour_abs = tour_href.startswith("/")  # an absolute path may point only into the host's docs
    tour_ok = _tour_same_origin(tour_href) and (not tour_abs or _TOUR_DOCS_PATH.match(tour_href))
    return tour_href if tour_ok else ""


def _tour_links(v: Any) -> list[dict]:
    tour_links = [(_dict(x), _tour_href(_dict(x).get("href"))) for x in _list(v)[:_TOUR_MAX_LINKS]]
    return [{"label": _s(d.get("label"), _MED).strip() or tour_href, "href": tour_href}
            for d, tour_href in tour_links if tour_href]


def _diagram_mode(v: Any) -> dict:
    """Record tour or dataflow mode. Omit the default attack mode for legacy compatibility."""
    mode = _s(v, _SHORT).strip().lower()
    return {"mode": mode} if mode in {"tour", "dataflow"} else {}


def _norm_state(raw: Any) -> dict | None:
    d = _dict(raw)
    if not d:
        return None
    at = _i(d.get("at"), default=-1, lo=0)
    if at < 0:
        return None  # a state with no valid phase index is meaningless : drop it
    out: dict[str, Any] = {"at": at}
    state = _s(d.get("state"), _SHORT).strip()
    if state:
        out["state"] = state
    label = _s(d.get("label"), _MED).strip()
    if label:
        out["label"] = label
    return out


def _norm_reip(raw: Any) -> dict | None:
    d = _dict(raw)
    if not d:
        return None
    return {
        "at": _i(d.get("at"), default=0, lo=0),
        "ip": _s(d.get("ip"), _MED),
        "domain": _s(d.get("domain"), _MED),
    }


def _norm_zone(raw: Any, idx: int) -> dict:
    d = _dict(raw)
    return {
        "id": _slug(d.get("id"), f"zone{idx}"),
        "title": _s(d.get("title"), _MED, default=f"Zone {idx + 1}"),
        "subtitle": _s(d.get("subtitle"), _MED),
        "accent": _accent(d.get("accent")),
        "order": _i(d.get("order"), default=idx, lo=0, hi=MAX_ZONES),
    }


def _norm_boundary(raw: Any) -> dict | None:
    d = _dict(raw)
    if not d:
        return None
    out: dict[str, Any] = {"top": _s(d.get("top"), _MED), "bottom": _s(d.get("bottom"), _MED)}
    after = _s(d.get("afterZone"), _SHORT).strip()
    if after:
        out["afterZone"] = after
    if "x" in d:
        out["x"] = _i(d.get("x"), default=0)
    if not out.get("afterZone") and "x" not in out and not out["top"] and not out["bottom"]:
        return None
    return out


def _norm_node(raw: Any, idx: int, zone_ids: set[str]) -> dict | None:
    d = _dict(raw)
    node_id = _slug(d.get("id"), f"node{idx}")
    zone = _s(d.get("zone"), _SHORT).strip()
    out: dict[str, Any] = {
        "id": node_id,
        "label": _s(d.get("label"), _MED, default=node_id),
        "ip": _s(d.get("ip"), _MED),
        "domain": _s(d.get("domain"), _MED),
        "zone": zone if zone in zone_ids else (next(iter(zone_ids)) if zone_ids else zone),
        "row": _i(d.get("row"), default=0, lo=0, hi=200),
        "context": _b(d.get("context")),
    }
    canonical_type = _s(d.get("dataType"), _SHORT).strip().lower()
    alias_type = _s(d.get("type"), _SHORT).strip().lower()
    if "dataType" in d and "type" in d and canonical_type != alias_type:
        raise DiagramConflictError(f"nodes[{idx}].dataType conflicts with nodes[{idx}].type")
    data_type = canonical_type if "dataType" in d else alias_type
    if data_type in _DATA_TYPES:
        out["dataType"] = data_type
    role = _s(d.get("role"), _SHORT).strip()
    if role:
        out["role"] = role
    dual = _s(d.get("dualIp"), _MED).strip()
    if dual:
        out["dualIp"] = dual
    reip = _norm_reip(d.get("reIp"))
    if reip is not None:
        out["reIp"] = reip
    if _i(d.get("activateAt"), default=-1) >= 0:  # the phase a role node wakes at (read by the viewer)
        out["activateAt"] = _i(d.get("activateAt"))
    states = []
    for s_raw in _list(d.get("states"))[:MAX_STATES_PER_NODE]:
        st = _norm_state(s_raw)
        if st is not None:
            states.append(st)
    states.sort(key=lambda s: s["at"])
    out["states"] = states
    return out


def _norm_edge(raw: Any, idx: int, node_ids: set[str], *, default_kind: str = "attack") -> dict | None:
    d = _dict(raw)
    frm = _s(d.get("from"), _SHORT).strip()
    to = _s(d.get("to"), _SHORT).strip()
    # An edge whose endpoints aren't real nodes can't be drawn : drop it rather than render a dangling
    # line (defensive: import from a hand-edited or partial doc).
    if frm not in node_ids or to not in node_ids:
        return None
    out: dict[str, Any] = {
        "id": _slug(d.get("id"), f"edge{idx}"),
        "from": frm,
        "to": to,
        "kind": _slug(d.get("kind"), default_kind),
        "at": _i(d.get("at"), default=1, lo=0),
        "route": _route(d.get("route")),
    }
    label = _s(d.get("label"), _MED).strip()
    if label:
        out["label"] = label
    if "offset" in d:
        out["offset"] = _i(d.get("offset"), default=0, lo=-400, hi=400)
    if "lane" in d:
        out["lane"] = _i(d.get("lane"), default=0, lo=-400, hi=1200)
    return out


def _norm_tactic(raw: Any) -> dict | None:
    d = _dict(raw)
    label = _s(d.get("label"), _MED).strip()
    if not label:
        return None
    return {"label": label, "kind": _slug(d.get("kind"), "attack")}


def _norm_blue(raw: Any) -> dict | None:
    d = _dict(raw)
    if not d:
        return None
    return {
        "tool": _s(d.get("tool"), _MED),
        "finding": _s(d.get("finding"), _LONG),
        "query": _s(d.get("query"), _LONG),
        "seen": _s(d.get("seen"), _LONG),
        "note": _s(d.get("note"), _LONG),
        "gap": _b(d.get("gap")),
    }


def _norm_phase(raw: Any, idx: int, node_ids: set[str]) -> dict:
    d = _dict(raw)
    is_intro = _b(d.get("intro"))
    # Non-intro phases must use n >= 1; n=0 is the intro slide's slot.
    # Any saved n=0 on a non-intro phase is clamped to 1 on next normalize (repairs bad data).
    lo = 0 if is_intro else 1
    default_n = idx if is_intro else max(idx, 1)
    out: dict[str, Any] = {"n": _i(d.get("n"), default=default_n, lo=lo)}
    if is_intro:
        out["intro"] = True
    out["title"] = _s(d.get("title"), _MED)
    tactics = []
    for t_raw in _list(d.get("tactics"))[:MAX_TACTICS_PER_PHASE]:
        t = _norm_tactic(t_raw)
        if t is not None:
            tactics.append(t)
    out["tactics"] = tactics
    out["mitre"] = _s(d.get("mitre"), _MED)
    out["desc"] = _s(d.get("desc"), _LONG)
    out["targets"] = [
        t for t in (_s(x, _SHORT).strip() for x in _list(d.get("targets"))[:MAX_TARGETS_PER_PHASE])
        if t and t in node_ids
    ]
    out["watch"] = _s(d.get("watch"), _LONG)
    note = _s(d.get("note"), _LONG).strip()
    if note:
        out["note"] = note
    blue = _norm_blue(d.get("blue"))
    if blue is not None:
        out["blue"] = blue
    if tour_image := _tour_image(d.get("image")):
        out["image"] = tour_image
    if tour_links := _tour_links(d.get("links")):
        out["links"] = tour_links
    return out


def _norm_meta(raw: Any) -> dict:
    d = _dict(raw)
    intro = _dict(d.get("intro"))
    canonical_mode = _diagram_mode(d.get("mode"))
    # #444 emits only diagramType="dataflow". Other values keep its legacy default.
    alias_mode = {"mode": "dataflow"} if d.get("diagramType") == "dataflow" else {}
    if "mode" in d and "diagramType" in d and canonical_mode != alias_mode:
        raise DiagramConflictError("meta.mode conflicts with meta.diagramType")
    mode = canonical_mode if "mode" in d else alias_mode
    out_intro = {
        "eyebrow": _s(intro.get("eyebrow"), _MED),
        "objective": _s(intro.get("objective"), _LONG),
        "readingNotes": _s(intro.get("readingNotes"), _LONG),
        "note": _s(intro.get("note"), _LONG),
    }
    return {
        "title": _s(d.get("title"), _MED, default=(
            "Untitled data flow" if mode.get("mode") == "dataflow"
            else "Untitled attack path"
        )),
        "subtitle": _s(d.get("subtitle"), _MED),
        "badge": _s(d.get("badge"), _MED),
        "railLabels": [_s(x, _MED) for x in _list(d.get("railLabels"))[:MAX_RAIL_LABELS]],
        "intro": out_intro,
        **mode,
    }


def normalize(model: Any) -> dict:
    """Return a canonical document. Raise DiagramConflictError for contradictory fields."""
    m = _dict(model)
    meta = _norm_meta(m.get("meta"))
    default_edge_kind = "data" if meta.get("mode") == "dataflow" else "attack"

    zones_raw = _list(m.get("zones"))[:MAX_ZONES]
    zones = [_norm_zone(z, i) for i, z in enumerate(zones_raw)]
    zones.sort(key=lambda z: z["order"])
    zone_ids = {z["id"] for z in zones}

    boundaries = [b for b in (_norm_boundary(x) for x in _list(m.get("boundaries"))) if b is not None]

    nodes_raw = _list(m.get("nodes"))[:MAX_NODES]
    nodes: list[dict] = []
    seen_nodes: set[str] = set()
    for i, n in enumerate(nodes_raw):
        node = _norm_node(n, i, zone_ids)
        if node is None:
            continue
        if node["id"] in seen_nodes:  # de-dupe id collisions deterministically (first wins)
            continue
        seen_nodes.add(node["id"])
        nodes.append(node)
    node_ids = set(seen_nodes)

    edges: list[dict] = []
    seen_edges: set[str] = set()
    for i, e in enumerate(_list(m.get("edges"))[:MAX_EDGES]):
        edge = _norm_edge(e, i, node_ids, default_kind=default_edge_kind)
        if edge is None:
            continue
        if edge["id"] in seen_edges:
            edge["id"] = f"{edge['id']}_{i}"
        seen_edges.add(edge["id"])
        edges.append(edge)

    phases = [_norm_phase(p, i, node_ids) for i, p in enumerate(_list(m.get("phases"))[:MAX_PHASES])]

    out: dict[str, Any] = {
        "schema": SCHEMA_ID,
        "meta": meta,
        "zones": zones,
        "boundaries": boundaries,
        "nodes": nodes,
        "edges": edges,
        "phases": phases,
    }
    style = _dict(m.get("style"))
    if style:
        out["style"] = style  # passthrough; the runtime owns the vocabulary + merges over its defaults
    return out


def blank_model(title: str = "Untitled attack path", *, mode: str = "") -> dict:
    """A minimal valid empty diagram (one intro phase, no zones/nodes yet)."""
    return normalize(
        {
            "meta": {"title": title, "mode": mode},
            "zones": [],
            "nodes": [],
            "edges": [],
            "phases": [{"n": 0, "intro": True}],
        }
    )
