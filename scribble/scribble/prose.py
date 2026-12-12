"""Standing-prose defaults + override dedup (ext#346 item 3) — the ONE home for the Methodology and
Scope/limitations editable overrides on ``ReportBoard``.

Two jobs, one module so they can't drift:

1. **Defaults** — the generated standing text the editor is PREFILLED with, so an operator overrides from
   the real baseline instead of an empty box. Sourced from the same renderer constants the report uses
   (``reporting.render_html``), so the prefilled text and the rendered standing text are the same words.
2. **Dedup** — a value is stored ONLY on a SUBSTANTIAL diff from that default. We normalize whitespace
   first, so a single trailing space (or the operator saving the prefilled default untouched) never writes
   a duplicate override row that just echoes the standing text. NULL means "use the generated default".
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from urllib.parse import urlsplit

from scribble.content import schema
from scribble.content.render_html import render_block


def _normalize_prose(text: str | None) -> str:
    """Collapse all runs of whitespace to one space and strip the ends — the canonical form two prose
    values are compared in, so cosmetic whitespace can't make them 'differ'."""
    return re.sub(r"\s+", " ", text or "").strip()


def prose_differs_substantially(submitted: str | None, default: str) -> bool:
    """True when ``submitted`` is a real edit of ``default`` rather than the same text modulo whitespace."""
    return _normalize_prose(submitted) != _normalize_prose(default)


# Text columns retain legacy plain prose. Rich prose uses a serialized ProseMirror document.
_MAX_PROSE_BYTES = 256 * 1024
_NODES = {
    "doc", "paragraph", "heading", "text", "hardBreak", "bulletList", "orderedList",
    "listItem", "blockquote", "codeBlock", "inlineImage", "figure", "variable",
}
_MARKS = {"bold", "italic", "code", "strike", "underline", "link"}


def prose_document(value: str | None) -> dict:
    """Read legacy text or a rich document. Reject unsupported rich content before save."""
    value = (value or "").strip()
    if len(value.encode("utf-8")) > _MAX_PROSE_BYTES:
        raise ValueError("Report prose exceeds 256 KiB.")
    if value.startswith('{'):
        try:
            doc = json.loads(value)
        except (ValueError, RecursionError) as exc:
            raise ValueError("Report prose contains invalid JSON.") from exc
        if not schema.is_doc(doc):
            raise ValueError("Report prose must contain a document.")
        return _clean_node(doc)
    paragraphs = []
    for para in value.replace("\r\n", "\n").split("\n\n"):
        if not para.strip():
            continue
        content = []
        for i, line in enumerate(para.strip().split("\n")):
            if i:
                content.append({"type": "hardBreak"})
            if line:
                content.append({"type": "text", "text": line})
        paragraphs.append({"type": "paragraph", "content": content})
    return {"type": "doc", "content": paragraphs}


def _clean_node(node: object, depth: int = 0) -> dict:
    if (depth > 64 or not isinstance(node, dict)
            or not isinstance(node.get("type"), str) or node.get("type") not in _NODES):
        raise ValueError("Report prose contains an unsupported node or excessive nesting.")
    kind = node["type"]
    clean = {"type": kind}
    attrs = node.get("attrs") or {}
    if not isinstance(attrs, dict):
        raise ValueError("Report prose contains invalid attributes.")
    if kind == "text":
        if not isinstance(node.get("text"), str):
            raise ValueError("Report prose contains invalid text.")
        clean["text"] = node["text"]
        marks = []
        raw_marks = node.get("marks") or []
        if not isinstance(raw_marks, list):
            raise ValueError("Report prose contains invalid text formats.")
        for mark in raw_marks:
            if (not isinstance(mark, dict) or not isinstance(mark.get("type"), str)
                    or mark.get("type") not in _MARKS):
                raise ValueError("Report prose contains an unsupported text format.")
            if mark["type"] == "link":
                link_attrs = mark.get("attrs") or {}
                if not isinstance(link_attrs, dict):
                    raise ValueError("Report prose contains invalid link attributes.")
                href = link_attrs.get("href", "")
                if (not isinstance(href, str)
                        or urlsplit(href).scheme.lower() not in {"http", "https", "mailto"}):
                    raise ValueError("Report prose contains an unsafe link.")
                marks.append({"type": "link", "attrs": {"href": href}})
            else:
                marks.append({"type": mark["type"]})
        if marks:
            clean["marks"] = marks
    elif kind == "heading":
        try:
            clean["attrs"] = {"level": min(6, max(1, int(attrs.get("level", 2))))}
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("Report prose contains an invalid heading.") from exc
    elif kind == "inlineImage":
        aid = attrs.get("artifactId")
        if not isinstance(aid, (str, int)) or not str(aid):
            raise ValueError("Use an uploaded report image with an artifact ID.")
        clean["attrs"] = {"artifactId": str(aid), "alt": str(attrs.get("alt") or "")}
    elif kind in {"figure", "variable"}:
        key = "caption" if kind == "figure" else "key"
        clean["attrs"] = {key: str(attrs.get(key) or "")}
    if kind not in {"text", "hardBreak", "inlineImage", "variable"}:
        children = node.get("content") or []
        if not isinstance(children, list):
            raise ValueError("Report prose contains invalid content.")
        clean["content"] = [_clean_node(child, depth + 1) for child in children]
    return clean


def prose_plain_text(doc: dict) -> str:
    """Extract readable prose for deduplication and legacy document templates."""
    kind = doc.get("type")
    if kind == "text":
        return doc.get("text", "")
    if kind == "hardBreak":
        return "\n"
    if kind == "inlineImage":
        return "[image: " + doc.get("attrs", {}).get("alt", "image") + "]"
    if kind == "variable":
        return "{{" + doc.get("attrs", {}).get("key", "") + "}}"
    sep = "\n\n" if kind in {"doc", "bulletList", "orderedList"} else ""
    return sep.join(prose_plain_text(child) for child in doc.get("content", []))


def override_for_storage(submitted: str | None, default: str) -> str | None:
    """Store meaningful prose. Empty prose and unformatted default copies reset the override."""
    submitted = (submitted or "").strip()
    doc = prose_document(submitted)
    nodes = list(schema.iter_nodes(doc))
    meaningful = any(n.get("type") in {"inlineImage", "variable"} for n in nodes)
    text = prose_plain_text(doc)
    if not text.strip() and not meaningful:
        return None
    formatted = any(n.get("marks") or n["type"] not in {"doc", "paragraph", "text", "hardBreak"}
                    for n in nodes)
    if not formatted and not prose_differs_substantially(text, default):
        return None
    return json.dumps(doc, ensure_ascii=False) if submitted.startswith('{') else submitted


def resolve_override(value: str | None, default: str) -> str:
    """Resolve persisted overrides. Keep old unsupported content visible as escaped text."""
    try:
        return override_for_storage(value, default) or ""
    except ValueError:
        return value or ""


def render_prose(value: str | None, *, artifact_url: Callable | None = None) -> str:
    """Render supported prose safely. Unavailable images retain a visible placeholder."""
    try:
        doc = prose_document(value)
    except ValueError:
        # Preserve old unsupported content as escaped text. Never interpret it as HTML.
        doc = schema.doc_from_text(value or "")

    def image_url(aid):
        return artifact_url(aid) if artifact_url else ""

    def visible_images(node):
        if node["type"] == "inlineImage" and not image_url(node["attrs"]["artifactId"]):
            return {"type": "text", "text": "[image unavailable: " + node["attrs"]["alt"] + "]"}
        if "content" in node:
            node = node | {"content": [visible_images(c) for c in node["content"]]}
        return node

    return render_block(visible_images(doc), artifact_url=image_url)


def methodology_default_text() -> str:
    """The generated standing Methodology prose as plain text: the lead paragraph plus one paragraph per
    phase. Matches the report's standing render (``reporting.render_html``), minus the per-section-type
    framing the renderer adds from the engagement's groups (an override replaces the generated prose, so
    the framing is dropped there too)."""
    from scribble.reporting.render_html import _METHODOLOGY_LEAD, _METHODOLOGY_PHASES

    paras = [_METHODOLOGY_LEAD]
    paras += [f"{name}. {text}" for name, text in _METHODOLOGY_PHASES]
    return "\n\n".join(paras)


def scope_limitations_default_text() -> str:
    """The generated standing Scope-and-limitations statement as plain text — the same sentences the report
    renders, one per paragraph."""
    from scribble.reporting.render_html import _LIMITATIONS

    return "\n\n".join(_LIMITATIONS)
