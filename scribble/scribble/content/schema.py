"""ProseMirror/TipTap document schema for Scribble content blocks.

A content block is a ProseMirror ``doc`` node (dict). Standard nodes come from TipTap StarterKit; three
custom nodes are Scribble-specific:

- ``variable``      — an inline ``{{KEY}}`` reference (attrs: ``{"key": "COMPANY_NAME"}``), rendered as a
                      chip in the editor and resolved to a value at render time.
- ``inlineImage``   — an inline image referencing an ``Artifact`` (attrs: ``{"artifactId": str (UUID),
                      "alt": str, "caption": str}``).
- ``figure``        — a block figure: an image + ``figcaption`` (for figure numbering in reports).

Everything downstream (HTML render, docx render, variable resolution, Yjs later) treats this JSON as
canonical. This module is a FROZEN CONTRACT (see plans/CONTRACTS.md).
"""

from __future__ import annotations

from typing import Any

# Node type names.
DOC = "doc"
PARAGRAPH = "paragraph"
TEXT = "text"
HEADING = "heading"
BULLET_LIST = "bulletList"
ORDERED_LIST = "orderedList"
LIST_ITEM = "listItem"
BLOCKQUOTE = "blockquote"
CODE_BLOCK = "codeBlock"
HARD_BREAK = "hardBreak"
IMAGE = "image"
TABLE = "table"

# Custom nodes.
VARIABLE = "variable"
INLINE_IMAGE = "inlineImage"
FIGURE = "figure"

CUSTOM_NODES = (VARIABLE, INLINE_IMAGE, FIGURE)

# Inline marks. Standard StarterKit marks (bold/italic/...) are handled structurally by the renderers;
# this is the one Scribble-specific mark:
# - ``unresolvedVar`` — a ``{{KEY}}`` that resolution left unpopulated (unknown variable, or a known one
#                       with no value). The resolver stamps it at render time so the HTML/DOCX renderers
#                       can highlight the gap in yellow (LOT-63) instead of shipping it silently.
MARK_UNRESOLVED = "unresolvedVar"

# The default set of named blocks a finding/template carries. ``reproduction`` (copy-pastable repro
# steps, auto-filled from a scan finding's curl PoC on promotion) is offered on every finding/template
# but, like the others, is omitted from the rendered report when empty.
DEFAULT_BLOCKS = ("description", "remediation", "details", "reproduction")


def empty_doc() -> dict[str, Any]:
    """An empty ProseMirror document."""
    return {"type": DOC, "content": []}


def paragraph(*text: str) -> dict[str, Any]:
    """A single paragraph node from plain text (convenience for seeds/tests)."""
    content = [{"type": TEXT, "text": t} for t in text if t]
    return {"type": PARAGRAPH, "content": content}


def doc_from_text(text: str) -> dict[str, Any]:
    """Wrap plain text (splitting on blank lines into paragraphs) into a doc."""
    blocks = [b.strip() for b in text.replace("\r\n", "\n").split("\n\n")]
    return {"type": DOC, "content": [paragraph(b) for b in blocks if b]}


def code_block_doc(text: str) -> dict[str, Any]:
    """Wrap plain text as ONE copy-pastable code block — verbatim, newlines preserved, no paragraph
    splitting — so pasted curl/commands round-trip exactly. Used for the ``reproduction`` block
    (auto-filled from a scan finding's curl PoC, or authored via the plain-text convenience field).
    Empty text yields an empty doc, which the report omits."""
    text = text.strip("\n")
    if not text:
        return empty_doc()
    return {"type": DOC, "content": [{"type": CODE_BLOCK, "content": [{"type": TEXT, "text": text}]}]}


def iter_nodes(node: dict[str, Any] | None):
    """Depth-first iteration over a node and its descendants."""
    if not node:
        return
    yield node
    for child in node.get("content", []) or []:
        yield from iter_nodes(child)


def plain_text(doc: dict[str, Any] | None) -> str:
    """Extract concatenated text (text nodes + variable keys) for previews/search."""
    out: list[str] = []
    for n in iter_nodes(doc):
        if n.get("type") == TEXT:
            out.append(n.get("text", ""))
        elif n.get("type") == VARIABLE:
            out.append("{{" + str(n.get("attrs", {}).get("key", "")) + "}}")
    return "".join(out)


def has_content(doc: dict[str, Any] | None) -> bool:
    """Does this block hold anything a reader would see? An image counts, blank paragraphs do not."""
    images = (INLINE_IMAGE, FIGURE, IMAGE)
    return bool(plain_text(doc).strip()) or any(n.get("type") in images for n in iter_nodes(doc))


def is_doc(value: Any) -> bool:
    return isinstance(value, dict) and value.get("type") == DOC
