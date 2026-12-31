"""Self-contained HTML report renderer (WS7).

Consumes ``ReportContext`` (the FROZEN contract in ``scribble.reporting.context``) only — no DB access,
no Flask. Produces a standalone HTML document: its own inline ``<style>``/``<script>``, no external
hosts, so it is deliverable on its own and prints cleanly to PDF. Aesthetic matches Lotek's
``report.html`` (dark theme, ``--accent`` green, ``--sev-*`` ramp, collapsible sections, gradient
header) using Scribble's own token values (``scribble/static/scribble.css``).

Rendering honors board order == document order: it iterates ``ctx.groups`` and each group's
``findings`` exactly as given (already ordered + filtered by ``build_report_context``); this module
does no re-sorting or re-filtering of its own (the client-side "sort by severity" control is a
non-destructive, print-safe *view* toggle only — see the inline JS).

Asset handling
--------------
``ReportContext.groups[].findings[].artifacts`` (the evidence gallery) carries real ``storage_path``
values per attached artifact. Content blocks (``blocks_html``) may additionally contain inline
``<img class="artifact" src="...">`` tags for pasted-in-line images; those come from
``content/render_html.py``'s ``inlineImage`` node, whose ``src`` is whatever the ``artifact_url``
callback passed to ``build_report_context`` returned. To make inline images embeddable here too
(without ``ReportContext`` needing to expose inline-placement artifacts, which are intentionally out
of its frozen shape), callers should build the context with ``artifact_url=`` wired to
:func:`make_inline_artifact_url`, which bakes the artifact's ``storage_path`` straight into a
placeholder URL. That placeholder is a schemeless relative path, so it survives
``content/render_html.py``'s stricter sanitize pass (no ``data:`` allowed there — see that module's
docstring); this module then resolves the placeholder to a real ``data:`` URI (or a relative
``artifacts/...`` path for :func:`export_zip`) and re-sanitizes *only that small fragment* with nh3,
explicitly allowing the ``data:`` scheme. ``content/render_html.py`` itself is never weakened.
"""

from __future__ import annotations

import hashlib
import io
import mimetypes
import re
import zipfile
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from html import escape as _escape
from urllib.parse import quote, unquote, urlparse

import nh3

from scribble.enums import SEVERITY_ORDER as _ENUM_SEVERITY_ORDER
from scribble.metadata import cve_url, cwe_url, owasp_label
from scribble.reporting.context import (
    DIAGRAM_CAPTION_FALLBACK,
    ArtifactCtx,
    ChainCtx,
    ChainStepCtx,
    DiagramCtx,
    FindingCtx,
    GroupCtx,
    ReportContext,
    figure_anchor,
    figure_caption,
    findings_block_omitted,
)
from scribble.reporting.layouts import (
    DEFAULT_LAYOUT,
    ReportLayout,
    is_no_findings_mode,
    list_layouts,
)
from scribble.reporting.marks import ResolvedMark
from scribble.reporting.selection import resolve_selection
from scribble.reporting.theme_css import build_theme_assets
from scribble.reporting.theme_registry import (
    OverrideLookup,
    ResolvedTheme,
    list_all_themes,
    resolve_theme,
)
from scribble.templating.resolver import resolve_text

# The Theme every report rendered under before Themes were selectable: stamps nothing, so the viewer's
# prefers-color-scheme decides. Used as ``_render_document``'s default so a caller that cares only about
# structure does not have to name a Theme.
# The Theme every report rendered under before Themes were selectable: no payload, stamps nothing,
# so the viewer's prefers-color-scheme decides. Used as `_render_document`'s default so a caller
# that cares only about structure need not name a Theme.
_AUTO_THEME: ResolvedTheme = resolve_theme(None)

ArtifactBytes = Callable[[str], "bytes | None"]

SEVERITY_ORDER: tuple[str, ...] = tuple(s.value for s in _ENUM_SEVERITY_ORDER)  # worst-first

_BLOCK_LABELS = {
    "description": "Description",
    "remediation": "Remediation",
    "details": "Details",
    "reproduction": "Reproduction",
}
# ``reproduction`` renders after ``details`` (the repro comes once the vuln is described). It is
# omit-when-empty like every other block (``_render_blocks``' ``if fragment:``), so a finding without
# repro steps simply drops the section. Its body is authored as a ``codeBlock`` (auto-fill on promotion
# and the plain-text convenience arm both emit one) so it renders copy-pastable via
# ``content.render_html`` (``<pre><code>``) with no special case here.
_BLOCK_ORDER = ("description", "remediation", "details", "reproduction")

# Toolbar label per top-level block key (``reporting.layouts.BLOCK_KEYS``). A key is linked only when
# its block actually rendered its ``id="sec-<key>"`` anchor — see ``_render_document``/``_render_header``.
# ``cover`` and ``toc`` are deliberately ABSENT: both are print-only (``display: none`` on screen), so a
# toolbar link would scroll a reader to an invisible element — the same class of broken link as ext#42's
# link into an empty anchor, which is why the on-screen toolbar must not offer them at all.
_NAV_LABELS = {
    "summary": "Summary",
    "rollups": "By Vulnerability",
    "findings": "Findings",
    "diagrams": "Attack Paths",
    "chains": "Attack Chains",
    "retest": "Retest Closeout",
    "strategic": "Strategic Recommendations",
    "goals": "Goals",
    "strengths": "Identified Strengths",
    "methodology": "Methodology",
    "evidence": "Evidence",
    "activity_log": "Activity Log",
}

# Placeholder scheme baked into inline-image src by ``make_inline_artifact_url`` / resolved by
# ``_substitute_inline_placeholders``. Relative + schemeless so it survives the stricter sanitize pass
# in ``content/render_html.py`` (which only allows nh3's default url schemes).
_INLINE_PREFIX = "/__scribble_inline__/"
_INLINE_SRC_RE = re.compile(re.escape(_INLINE_PREFIX) + r"([A-Za-z0-9%_.~-]+)")

# Narrow allowlist for the small HTML fragments *this module* builds itself (evidence gallery items),
# sanitized separately from — and more permissively (data: URIs) than — content/render_html.py.
_ASSET_TAGS = {"figure", "figcaption", "a", "img", "div", "span"}
_ASSET_ATTRS = {
    "a": {"href", "download", "class", "id"},
    "img": {"src", "alt", "class", "loading"},
    "div": {"class", "id"},
    "span": {"class"},
    "figure": {"class", "id"},
    "figcaption": {"class"},
}
_ASSET_URL_SCHEMES = {"http", "https", "mailto", "data"}

# Inlining budget for ``mode="inline"`` -- the single self-contained ``report.html``.
#
# A base64 ``data:`` URI is 1.33x the file and is held whole in one Python string, so what gets embedded
# has to be bounded on BOTH axes. It was not: three 5 MiB captures attached at engagement level rendered a
# 20.0 MiB document (measured), and since the upload cap is 25 MiB PER artifact with nothing capping the
# COUNT, twenty of them would build ~660 MB in memory on every report read. Two rules bound it -- and the
# first is about disclosure at least as much as size:
#
#  * ONLY images are ever embedded. A ``.pcap``, a raw scan dump, vector's ``export.html`` is working
#    material: embedding it puts the whole file inside a CLIENT deliverable, and the document cannot even
#    render it -- it becomes a download chip. A non-image now gets the "not embedded" chip, so the report
#    still SAYS the evidence exists (which is ext#40's point) without carrying its bytes. ``export_zip``
#    keeps writing them as real files under ``artifacts/``; that is the delivery path for a non-image.
#  * A per-asset cap and a per-RENDER total. A screenshot is far under 8 MiB, and one document embeds at
#    most 48 MiB of them; anything over either bound degrades to the same "not embedded" chip rather than
#    silently ballooning the response.
_MAX_INLINE_ASSET_BYTES = 8 * 1024 * 1024
_MAX_INLINE_TOTAL_BYTES = 48 * 1024 * 1024

# Upper bound on the items the engagement Evidence appendix lists (ext#40). Belt-and-braces next to the
# byte budget above: that one bounds the BYTES, this one bounds the number of DOM nodes + nh3 passes a
# caller with a write token can force per report read. Over the bound the section says how many it is not
# listing -- a truncated evidence list that did not admit it would be the same silent omission ext#40 is.
_MAX_APPENDIX_ITEMS = 200


def make_inline_artifact_url(storage_path: str | None) -> str:
    """Build the placeholder ``src`` for an inline (``inlineImage``) content node.

    Encodes ``storage_path`` directly into the URL so this module can resolve it to a real asset later
    without a separate id -> storage_path lookup at render time. Pass this as (or wire it into) the
    ``artifact_url`` callback given to ``build_report_context`` for inline images to be embeddable by
    :func:`render_report_html` / :func:`export_zip`.
    """
    if not storage_path:
        return ""
    return _INLINE_PREFIX + quote(storage_path, safe="")


def _esc(value: str | None) -> str:
    return _escape(value or "", quote=True)


def _safe_href(url: str | None) -> str | None:
    """Only render a target URL as a clickable link if it has a safe, explicit scheme."""
    if url and url.startswith(("http://", "https://")):
        return url
    return None


def _data_uri(content_type: str | None, data: bytes) -> str:
    import base64

    mime = _escape(content_type or "application/octet-stream")
    b64 = base64.b64encode(data).decode("ascii")
    return f"data:{mime};base64,{b64}"


def _safe_name_from_path(storage_path: str) -> str:
    """A collision-resistant, path-traversal-safe basename for a ZIP ``artifacts/`` entry."""
    base = storage_path.replace("\\", "/").rsplit("/", 1)[-1]
    base = "".join(c for c in base if c.isalnum() or c in "._-") or "asset"
    digest = hashlib.sha1(storage_path.encode("utf-8")).hexdigest()[:8]
    return f"{digest}-{base}"


def _fetch_bytes(artifact_bytes: ArtifactBytes | None, storage_path: str | None) -> bytes | None:
    if not artifact_bytes or not storage_path:
        return None
    try:
        data = artifact_bytes(storage_path)
    except Exception:
        return None
    return data or None


def _is_image(content_type: str | None) -> bool:
    return (content_type or "").startswith("image/")


def _human_bytes(size: int) -> str:
    if size >= 1024 * 1024:
        return f"{size / (1024 * 1024):.1f} MiB"
    if size >= 1024:
        return f"{size / 1024:.0f} KiB"
    return f"{size} bytes"


class _AssetResolver:
    """Resolves evidence-gallery + inline-content assets to hrefs for one render pass.

    ``mode="inline"``: embed IMAGE bytes as ``data:`` URIs (self-contained report), within
                       ``_MAX_INLINE_ASSET_BYTES`` per asset and ``_MAX_INLINE_TOTAL_BYTES`` per render
                       — see those constants for why both bounds and the image-only rule exist.
    ``mode="zip"``:    point at a relative ``artifacts/<name>`` path and record it in ``manifest`` so
                       :func:`export_zip` can write the bytes alongside ``report.html``. Every artifact
                       goes out this way, images or not: a zip entry is a real file, not 1.33x of itself
                       inside the document.
    ``mode="none"``:   no bytes available/wanted — degrade gracefully (missing-asset placeholder /
                       blank pixel). Used for structure-only rendering (e.g. tests, previews).
    """

    def __init__(self, mode: str, artifact_bytes: ArtifactBytes | None):
        self.mode = mode
        self.artifact_bytes = artifact_bytes
        self.manifest: dict[str, str] = {}  # safe_name -> storage_path (zip mode)
        self.inlined_bytes = 0  # running total against _MAX_INLINE_TOTAL_BYTES, per render pass

    def _inline_uri(
        self, storage_path: str | None, content_type: str | None, *, declared_size: int | None = None
    ) -> str | None:
        """A ``data:`` URI for ``storage_path``, or None when the inlining budget refuses it.

        ``declared_size`` (``Artifact.byte_size``, via ``ArtifactCtx``) is a cheap pre-check that skips
        reading a file this render is not going to embed anyway; it is advisory, so the length of the bytes
        actually read is checked as well and is what the running total counts.
        """
        if declared_size is not None and declared_size > _MAX_INLINE_ASSET_BYTES:
            return None
        if self.inlined_bytes >= _MAX_INLINE_TOTAL_BYTES:
            return None
        data = _fetch_bytes(self.artifact_bytes, storage_path)
        if data is None:
            return None
        if len(data) > _MAX_INLINE_ASSET_BYTES:
            return None
        if self.inlined_bytes + len(data) > _MAX_INLINE_TOTAL_BYTES:
            return None
        self.inlined_bytes += len(data)
        mime = content_type or (mimetypes.guess_type(storage_path or "")[0] if storage_path else None)
        return _data_uri(mime, data)

    def resolve_gallery(self, artifact: ArtifactCtx) -> str | None:
        if self.mode == "inline":
            # Non-image evidence is never embedded — see _MAX_INLINE_ASSET_BYTES. Returning None puts
            # ``_render_gallery_item`` on its "not embedded" chip, which names the file (and its size)
            # without shipping it.
            if not _is_image(artifact.content_type):
                return None
            return self._inline_uri(
                artifact.storage_path, artifact.content_type, declared_size=artifact.byte_size
            )
        if self.mode == "zip":
            name = _safe_name_from_path(f"{artifact.id}/{artifact.filename}")
            self.manifest[name] = artifact.storage_path
            return f"artifacts/{name}"
        return None

    def resolve_inline(self, storage_path: str) -> str | None:
        """A src for this inline-content image, or ``None`` when it cannot be embedded (over budget /
        no bytes available). Returning ``None`` — rather than a silent blank pixel (issue #61) — lets
        ``_substitute_inline_placeholders`` swap in a chip that NAMES the missing file instead of
        leaving an invisible gap in the deliverable."""
        if self.mode == "inline":
            # An ``inlineImage`` node is an <img> by construction, so the image-only rule above is already
            # satisfied by the placement; the BYTE budget still applies (this is the other path that can
            # push a file's bytes into the document).
            return self._inline_uri(storage_path, None)
        if self.mode == "zip":
            name = _safe_name_from_path(storage_path)
            self.manifest[name] = storage_path
            return f"artifacts/{name}"
        return None


def _sanitize_asset_html(fragment: str) -> str:
    return nh3.clean(fragment, tags=_ASSET_TAGS, attributes=_ASSET_ATTRS, url_schemes=_ASSET_URL_SCHEMES)


# Matches a whole ``<img …>`` element (self-closing or not) so an unresolvable inline image can be
# replaced ENTIRELY by an honest "not embedded" chip (issue #61) rather than just having its ``src``
# swapped for a blank pixel -- content/render_html.py's ``inlineImage`` node always emits a single
# self-closing ``<img class="artifact" src="…" alt="…"/>`` (see that module's ``_render_node``), so a
# non-greedy ``[^>]*`` scoped to one tag is safe here (no nested ``>`` inside an attribute value nh3 has
# already produced).
_INLINE_IMG_TAG_RE = re.compile(r"<img\b[^>]*>")


def _inline_missing_chip(storage_path: str) -> str:
    """The honest "evidence not embedded" chip an unresolvable inline image degrades to (issue #61) --
    names the file so a client deliverable never has a silent, invisible gap where a pasted-in
    screenshot used to be."""
    name = storage_path.replace("\\", "/").rsplit("/", 1)[-1] or "file"
    raw = (
        f'<span class="evidence-item file missing inline-missing">\U0001f4c4 {_esc(name)} '
        f'<span class="cap">(evidence not embedded)</span></span>'
    )
    return _sanitize_asset_html(raw)


def _substitute_inline_placeholders(fragment: str, resolver: _AssetResolver) -> str:
    if _INLINE_PREFIX not in fragment:
        return fragment

    def _sub_tag(tag_match: re.Match[str]) -> str:
        tag = tag_match.group(0)
        src_match = _INLINE_SRC_RE.search(tag)
        if not src_match:
            return tag  # not one of our placeholder tags -- leave untouched
        storage_path = unquote(src_match.group(1))
        resolved = resolver.resolve_inline(storage_path)
        if resolved is None:
            return _inline_missing_chip(storage_path)
        start, end = src_match.span(1)
        return tag[:start] + resolved + tag[end:]

    return _INLINE_IMG_TAG_RE.sub(_sub_tag, fragment)


def _figure_id_attr(number: int | None) -> str:
    """``' id="fig-3"'`` — the stable cross-reference target ext#117 asks for, or nothing when the
    figure carries no number (a hand-built context that never called ``number_figures``)."""
    anchor = figure_anchor(number)
    return f' id="{anchor}"' if anchor else ""


def _render_gallery_item(artifact: ArtifactCtx, resolver: _AssetResolver) -> str:
    href = resolver.resolve_gallery(artifact)
    # ext#117: "Figure N — <caption>", numbered continuously across the whole report by
    # ``context.number_figures`` so the DOCX can print the SAME number. The ALT text stays the bare
    # caption: "Figure 3" describes the document, not the picture, and a screen reader announcing the
    # number twice (once from the caption, once from the alt) is noise.
    cap = _esc(artifact.caption or artifact.filename)
    numbered = _esc(figure_caption(artifact.figure_number, artifact.caption or artifact.filename))
    fig_id = _figure_id_attr(artifact.figure_number)
    is_image = _is_image(artifact.content_type)
    if href and is_image:
        raw = (
            f'<figure class="evidence-item"{fig_id}>'
            f'<a class="evidence-link" href="#ev-{artifact.id}">'
            f'<img src="{href}" alt="{cap}" loading="lazy"/></a>'
            f"<figcaption>{numbered}</figcaption></figure>"
            f'<a class="lightbox" id="ev-{artifact.id}" href="#_" aria-label="close">'
            f'<img src="{href}" alt="{cap}"/></a>'
        )
    elif href:
        raw = (
            f'<div class="evidence-item file"{fig_id}><a class="file-chip" href="{href}" '
            f'download="{_esc(artifact.filename)}">\U0001f4c4 {_esc(artifact.filename)}</a>'
            f'<div class="cap">{numbered}</div></div>'
        )
    else:
        # The evidence is NAMED but its bytes are not in the document: no reader available, over the
        # inlining budget, or a non-image (never embedded — see _MAX_INLINE_ASSET_BYTES). The caption and
        # the recorded size are carried here precisely because this is the branch a deliberately
        # un-embedded artifact takes, so the chip has to say what the file is, not just that it is absent.
        detail = "not embedded"
        if artifact.byte_size:
            detail += f" · {_human_bytes(artifact.byte_size)}"
        # The number AND the caption TEXT are carried even here. Whether an artifact's bytes embed
        # depends on the inlining budget and on whether a reader was supplied, so a report big enough to
        # exhaust the budget would otherwise print "Figure 12" here and "Figure 12 - screenshot.png" in
        # the .docx -- two delivered documents disagreeing about one figure, which is the defect
        # ext#117 exists to close. Same ``caption or filename`` fallback as the embedded path and as
        # ``render_docx._artifact_ctx``; it repeats the chip's filename for an uncaptioned artifact,
        # and that redundancy is the cheaper of the two costs.
        cap_only = _esc(figure_caption(artifact.figure_number, artifact.caption or artifact.filename))
        caption = f'<div class="cap">{cap_only}</div>' if cap_only else ""
        raw = (
            f'<div class="evidence-item file missing"{fig_id}>\U0001f4c4 {_esc(artifact.filename)} '
            f'<span class="cap">({detail})</span>{caption}</div>'
        )
    return _sanitize_asset_html(raw)


def _render_gallery(f: FindingCtx, resolver: _AssetResolver) -> str:
    return _render_artifact_gallery(f.artifacts, resolver)


def _render_artifact_gallery(
    artifacts: list[ArtifactCtx], resolver: _AssetResolver, *, label: str | None = "Evidence"
) -> str:
    """An evidence grid for any artifact list. ``label=None`` drops the "Evidence (n)" caption, for a
    gallery rendered somewhere that already says what it is (a child instance's table cell)."""
    if not artifacts:
        return ""
    items = "".join(_render_gallery_item(a, resolver) for a in artifacts)
    cap = f'<div class="evidence-label">{_esc(label)} ({len(artifacts)})</div>' if label else ""
    return f'<div class="evidence">{cap}<div class="evidence-grid">{items}</div></div>'


# URL schemes that ride TCP — used only to append an honest ``/tcp`` to a service label. A scheme not
# here (or no URL) yields ``host:port`` with no proto rather than a guess.
_TCP_URL_SCHEMES = {"http", "https", "ftp", "ftps", "ssh", "smtp", "smtps", "imap", "imaps",
                    "pop3", "pop3s", "ldap", "ldaps", "rdp", "telnet", "mysql", "mssql", "vnc"}


def _asset_label(inst: FindingCtx) -> str | None:
    """A single affected SERVICE label — ``host:port/proto`` — for one finding instance, from its
    ``target_host``/``target_port`` and the netloc/scheme of its ``target_url``. NEVER the URL path or
    query: an exploit URL carries the PoC payload (an XSS string, an LFI path), which belongs in the
    reproduction block, not the asset list. ``/proto`` is emitted only when the URL scheme implies TCP;
    otherwise ``host:port`` — an honest ``:port`` beats a guessed ``/proto``. None when no host is known."""
    host = (inst.target_host or "").strip()
    port = str(inst.target_port).strip() if inst.target_port else ""
    if inst.target_url:
        u = urlparse(inst.target_url)
        if not host:
            host = (u.hostname or "").strip()
        if not port and u.port:
            port = str(u.port)
    if not host:
        return None
    # ``host:port`` only — no ``/proto`` suffix. It added little and was the source of a double-count
    # (a child's ``host:443/tcp`` never deduped against the same host from the AFFECTED overlay's
    # ``host:443``), so the asset list / badge counted every host twice. One vocabulary, one count.
    return host + (f":{port}" if port else "")


def _label_from_text(text: str) -> str | None:
    """Normalize a free-text asset reference (a URL, or a bare ``host``/``host:port``) to the same
    ``host:port/proto`` label ``_asset_label`` produces. So an ``AFFECTED`` overlay that is really an
    exploit URL collapses to its service and dedups against the target-derived asset, instead of leaking
    the PoC path/payload into the asset list."""
    text = (text or "").strip()
    if not text:
        return None
    # A real service label has no whitespace or ellipsis; reject the ``_join_capped`` sentinel
    # ("host …and N more") and any other free-text junk rather than leak it in as a fake asset.
    if "\u2026" in text or any(c.isspace() for c in text):
        return None
    if "://" in text:
        u = urlparse(text)
        host = (u.hostname or "").strip()
        if not host:
            return None
        return host + (f":{u.port}" if u.port else "")  # host:port only — see _asset_label
    return text


def _natural_key(label: str) -> list:
    """Sort key that orders ``192.0.2.2`` before ``192.0.2.10`` — split into text/number chunks so the
    numeric runs compare as ints, not lexically. A plain ``sort()`` put ``.10`` before ``.2``."""
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", label)]


def _affected_labels(
    f: FindingCtx,
) -> tuple[list[str], dict[str, list], dict[str, list[str]]]:
    """For a finding + its folded per-host instances: the DISTINCT affected-service labels (sorted), the
    artifacts carried at each, and the per-host facts line(s) at each. One row per distinct service — a
    host reported by two instances of the same vuln is ONE asset (the dedup the old split "Affected
    Assets" list + "Affected hosts (N)" table got wrong: 49 rows for 26 hosts). Facts/artifacts carry
    the per-host detail a promoted instance adds (e.g. ``svc_sql`` on dc01) so collapsing loses nothing."""
    arts: dict[str, list] = {}
    facts: dict[str, list[str]] = {}
    order: list[str] = []

    def _slot(label: str) -> None:
        if label not in arts:
            arts[label] = []
            facts[label] = []
            order.append(label)

    for inst in (f, *f.children):
        label = _asset_label(inst)
        if not label:
            continue
        _slot(label)
        arts[label].extend(inst.artifacts or [])
        fl = (getattr(inst, "facts_line", "") or "").strip()
        # A URL-valued facts line is a PoC (AFFECTED is set to the exploit URL for scan findings) — it
        # belongs in Reproduction, not the asset Details. Per-host facts like "svc_sql" stay.
        if fl and "://" not in fl and fl != label and fl not in facts[label]:
            facts[label].append(fl)
    # Fold the AFFECTED overlay in ONLY for a childless finding. For a PARENT the children ARE the
    # authoritative asset set (looped above); the overlay is a comma-joined copy of the same hosts, so
    # folding it just duplicated every host (and leaked the "…and N more" cap sentinel) — Blade's 93-for-52.
    affected = f.variables.get("AFFECTED") if isinstance(f.variables, dict) else None
    if affected and not f.children:
        for piece in str(affected).replace(";", ",").split(","):
            lbl = _label_from_text(piece)
            if lbl:
                _slot(lbl)
    order.sort(key=_natural_key)
    return order, arts, facts


def _render_affected(f: FindingCtx) -> str:
    """The "Affected Assets" section per card: a deduplicated ``host:port/proto`` LIST across the card's
    own instance and every folded per-host instance (``_affected_labels`` also folds in the ``AFFECTED``
    overlay and natural-sorts). Per-host EVIDENCE (facts + screenshots) is NOT here — it renders once, in
    the compact ``<details class="children">`` table (:func:`_render_children`), the HTML mirror of the
    DOCX "Affected Hosts" body list. Keeping the two apart is what stopped child evidence rendering twice
    (once here, once in the children table) and dropping evidence for a host-less child entirely."""
    order, _arts, _facts = _affected_labels(f)
    n = len(order)
    if not order:
        return ('<div class="block affected-assets"><div class="block-label">Affected Assets</div>'
                '<div class="block-body"><span class="muted">Not specified.</span></div></div>')
    inner = f'<ul class="asset-list">{"".join(f"<li>{_esc(label)}</li>" for label in order)}</ul>'
    # Same block-label / block-body shape as every other card section (Description, Remediation,
    # Reproduction, Recommendations) — one consistent pattern for all renderable items.
    return (
        f'<div class="block affected-assets"><div class="block-label">Affected Assets ({n})</div>'
        f'<div class="block-body">{inner}</div></div>'
    )


def repro_request_urls(f: FindingCtx) -> list[str]:
    """The scanner's request URL(s) — the implicit PoC (path + payload) — for a finding with NO authored
    reproduction block, one example per distinct (path, query) across the finding + folded instances (so a
    fleet vuln shows the request once, not per host). Empty when a reproduction block is authored (that
    renders instead) or no instance has a request path. Shared by the HTML and docx renderers."""
    if (f.blocks_html or {}).get("reproduction"):
        return []
    examples: dict[tuple[str, str], str] = {}
    for inst in (f, *f.children):
        url = (inst.target_url or "").strip()
        if not url:
            continue
        p = urlparse(url)
        if not (p.path not in ("", "/") or p.query):
            continue  # a bare host/root URL is not a PoC — it is already in Affected Assets
        examples.setdefault((p.path, p.query), url)
    return list(examples.values())


def _render_derived_repro(f: FindingCtx) -> str:
    """HTML Reproduction section from ``repro_request_urls`` — the copy-pasteable request(s), NOT annotated
    with host counts (that is Affected Assets' job)."""
    urls = repro_request_urls(f)
    if not urls:
        return ""
    code = "\n".join(_esc(url) for url in urls)
    return (
        '<div class="block reproduction"><div class="block-label">Reproduction</div>'
        '<div class="block-body"><p class="muted repro-note">Request(s) observed by the scanner:</p>'
        f'<pre class="repro-req"><code>{code}</code></pre></div></div>'
    )


def _render_recommendations(f: FindingCtx, resolver: _AssetResolver) -> str:
    """Always-present per-finding "Recommendations" section, from the ``remediation`` content block
    (empty-state prompt when unauthored)."""
    fragment = f.blocks_html.get("remediation")
    if fragment:
        body = _substitute_inline_placeholders(fragment, resolver)
    else:
        body = '<span class="muted">No recommendation recorded.</span>'
    return (
        '<div class="block recommendations"><div class="block-label">Recommendations</div>'
        f'<div class="block-body">{body}</div></div>'
    )


def _render_blocks(f: FindingCtx, resolver: _AssetResolver) -> str:
    """The finding's descriptive content blocks (description, details, any custom blocks) -- NOT
    ``remediation``, which renders separately as the always-present Recommendations section."""
    parts: list[str] = []
    # ``remediation`` -> _render_recommendations. ``references`` -> the structured References block
    # (_render_references, #624), which is the ONE home. Suppress a legacy prose ``references`` content
    # block ONLY when the finding HAS structured references (so the two can't double-render); when the
    # column is empty, render the legacy block as before -- an existing finding that stored refs as a
    # prose block (pre-#624 authoring) must not silently lose them (no migration backfills the column).
    seen: set[str] = {"remediation"}
    if f.references:
        seen.add("references")
    for key in _BLOCK_ORDER:
        if key in seen:
            continue
        seen.add(key)
        fragment = f.blocks_html.get(key)
        if fragment:
            parts.append(_render_block(key, fragment, resolver))
    for key, fragment in f.blocks_html.items():
        if key in seen or not fragment:
            continue
        parts.append(_render_block(key, fragment, resolver))
    return "\n".join(parts)


def _render_block(key: str, fragment: str, resolver: _AssetResolver) -> str:
    label = _BLOCK_LABELS.get(key, key.replace("_", " ").title())
    resolved = _substitute_inline_placeholders(fragment, resolver)
    return (
        f'<div class="block"><div class="block-label">{_esc(label)}</div>'
        f'<div class="block-body">{resolved}</div></div>'
    )


def _child_host_label(c: FindingCtx) -> str:
    if c.target_host:
        return c.target_host + (f":{c.target_port}" if c.target_port else "")
    if c.target_url:
        return c.target_url
    return c.title


def _child_summary_text(c: FindingCtx) -> str:
    """The per-host evidence line for a child finding's row in the compact "Affected hosts" table --
    built from the child's OWN ``variables`` overlay (``FindingCtx.facts_line``, e.g. ``"cheddarsale.local
    — svc_sql, svc_web"``), not from its content blocks: every child promoted under the same vuln-DB
    template shares that template's ``content_json`` verbatim with its parent (see
    ``scribble.promote.promote_job``), so a per-child excerpt of ``blocks_html`` would just repeat the
    parent's write-up for every host rather than showing what's actually different about this one."""
    return c.facts_line


def _render_child_evidence_cell(c: FindingCtx, resolver: _AssetResolver) -> str:
    """The Evidence cell for one child instance: its per-host facts line AND its own attached artifacts.

    The gallery half is ext#40: ``_render_finding`` gives a top-level finding's artifacts a gallery, but a
    CHILD is only ever rendered through this table, whose Evidence column would otherwise be the facts line
    alone. A screenshot attached to a promoted per-host instance therefore produced an empty cell — and
    promoted scan findings are exactly where nesting comes from (``scribble.promote.promote_job``), so
    per-host evidence was the case most likely to be lost. An em-dash keeps a genuinely empty cell
    scannable instead of blank. The gallery numbers each child figure via ``context.number_figures`` (bare
    caption, no host prefix — the host is the row header), so the DOCX prints the SAME "Figure N"."""
    facts = _child_summary_text(c)
    gallery = _render_artifact_gallery(c.artifacts, resolver, label=None)
    if not facts and not gallery:
        return '<span class="muted">—</span>'
    facts_html = f'<div class="child-facts">{_esc(facts)}</div>' if facts else ""
    return facts_html + gallery


def _render_children(f: FindingCtx, resolver: _AssetResolver) -> str:
    """A COMPACT per-host list for a parent finding's children — rendered once, collapsed by default,
    instead of one full finding card per instance. Each child's OWN evidence renders here (ext#40); a
    ``beforeprint`` handler opens the ``<details>`` so the printed PDF's figure sequence starts at 1 like
    the ``.docx`` (ext#117). This is the HTML mirror of ``render_docx._children_html``; the deduplicated
    host:port LIST lives separately in the Affected Assets block."""
    if not f.children or "evidence" in f.suppressed:
        return ""
    rows = "".join(
        f'<tr><td class="child-host">{_esc(_child_host_label(c))}</td>'
        f'<td class="child-evidence">{_render_child_evidence_cell(c, resolver)}</td></tr>'
        for c in f.children
    )
    n = len(f.children)
    return (
        f'<details class="children"><summary>Affected hosts ({n})</summary>'
        '<table class="children-table"><thead><tr><th>Host</th><th>Evidence</th></tr></thead>'
        f"<tbody>{rows}</tbody></table></details>"
    )


def _render_metadata_chips(f: FindingCtx) -> str:
    """The structured-metadata chips (#625) that sit beside the CVSS chip in ``finding-badges``:
    CWE / CVE / OWASP classification + a KEV flag and an EPSS score. Every chip is OMIT-WHEN-EMPTY, so an
    unenriched finding adds no markup at all. A CWE/CVE chip links to MITRE/NVD; a KEV/EPSS chip carries
    the snapshot ``as_of`` in its ``title`` so it never asserts a stale fact as current (#625 Q3)."""
    chips: list[str] = []
    for cwe in f.cwe_ids:
        href = cwe_url(cwe)
        chips.append(
            f'<a class="chip cwe" href="{_esc(href)}" rel="noopener noreferrer">{_esc(cwe)}</a>'
            if href else f'<span class="chip cwe">{_esc(cwe)}</span>'
        )
    for cve in f.cve_ids:
        href = cve_url(cve)
        chips.append(
            f'<a class="chip cve" href="{_esc(href)}" rel="noopener noreferrer">{_esc(cve)}</a>'
            if href else f'<span class="chip cve">{_esc(cve)}</span>'
        )
    for cat in f.owasp_categories:
        chips.append(f'<span class="chip owasp" title="{_esc(owasp_label(cat))}">{_esc(cat)}</span>')
    ti = f.threat_intel
    if ti:
        as_of = ti.get("as_of")
        if ti.get("kev"):
            title = f' title="KEV as of {_esc(as_of)}"' if as_of else ' title="CISA KEV-listed"'
            chips.append(f'<span class="chip kev"{title}>KEV</span>')
        epss = ti.get("epss")
        if isinstance(epss, int | float):
            title = f' title="EPSS as of {_esc(as_of)}"' if as_of else ""
            chips.append(f'<span class="chip epss"{title}>EPSS {epss:.2f}</span>')
    return "".join(chips)


def _render_references(f: FindingCtx) -> str:
    """The per-finding References block (#624): non-suppressed refs as labeled links, OMITTED when there
    are none (optional supporting material, unlike the always-present Recommendations block). ``source`` is
    carried on the context but hidden by default (#624 Q4). A ref with a safe http(s) url renders as a
    link; one with none (a bare label like ``CWE-79``) renders as plain text."""
    refs = f.references  # already filtered to non-suppressed in context._finding_ctx
    if not refs:
        return ""
    lis: list[str] = []
    for r in refs:
        label = str(r.get("label") or r.get("url") or "").strip()
        if not label:
            continue
        href = _safe_href(r.get("url"))
        inner = (
            f'<a href="{_esc(href)}" rel="noopener noreferrer">{_esc(label)}</a>'
            if href else _esc(label)
        )
        lis.append(f"<li>{inner}</li>")
    if not lis:
        return ""
    return (
        '<div class="block references"><div class="block-label">References</div>'
        f'<div class="block-body"><ul class="ref-list">{"".join(lis)}</ul></div></div>'
    )


def _render_finding(f: FindingCtx, resolver: _AssetResolver) -> str:
    sev = f.severity
    rank = SEVERITY_ORDER.index(sev) if sev in SEVERITY_ORDER else len(SEVERITY_ORDER)
    badges = f'<span class="sev-badge sev-{_esc(sev)}">{_esc(sev.title())}</span>'
    # The status badge (lotek#618) renders ONLY when the label is non-empty, which is exactly when the
    # status is not `new` -- a badge on every untriaged finding is noise, and reads to a client as
    # "draft". `disposition` classes the chip so a remediated finding is visually distinct from one
    # awaiting retest without the renderer re-deriving anything.
    if f.status_label:
        badges += (
            f'<span class="status-badge st-{_esc(f.disposition)}">{_esc(f.status_label)}</span>'
        )
    if f.cvss_score is not None:
        title_attr = f' title="{_esc(f.cvss_vector)}"' if f.cvss_vector else ""
        badges += f'<span class="chip cvss"{title_attr}>CVSS {f.cvss_score:.1f}</span>'
    badges += _render_metadata_chips(f)
    # A card collapsed by vulnerability spans many services — show the fleet size up front (same
    # ``_affected_hosts`` source as the at-a-glance count and the Affected Assets section, so all three
    # agree). Only when it is more than its own asset.
    # Report composition: a suppressed derived section is skipped entirely (and the at-a-glance host chip
    # goes with the affected-assets section). Content blocks / references are already absent from the ctx.
    affected_suppressed = "affected_assets" in f.suppressed
    asset_count = 0 if affected_suppressed else len(_affected_hosts(f))
    if asset_count > 1:
        badges += f'<span class="chip hosts">{asset_count} affected assets</span>'
    body = (
        _render_blocks(f, resolver)
        + ("" if "reproduction" in f.suppressed else _render_derived_repro(f))
        + ("" if affected_suppressed else _render_affected(f))
        # Per-host child EVIDENCE (facts + screenshots) in a collapsed <details>, rendered BEFORE the
        # parent's own gallery so context.number_figures counts child figures first — the same order the
        # DOCX emits, which is what keeps the two deliverables' "Figure N" sequences identical.
        + _render_children(f, resolver)
        + _render_recommendations(f, resolver)
        + _render_references(f)
    )
    return (
        f'<article class="finding sev-{_esc(sev)}" data-sev="{_esc(sev)}" data-sevrank="{rank}" '
        f'id="finding-{f.id}">'
        f'<div class="finding-head"><h3>{_esc(f.title)}</h3>'
        f'<div class="finding-badges">{badges}</div></div>'
        # The Affected Assets table (with per-service evidence) lives INSIDE the body, before the parent's
        # own gallery, so ``context.number_figures`` counts figures upward as the reader scrolls.
        f'<div class="finding-body">{body}</div>'
        f"{_render_gallery(f, resolver)}"
        "</article>"
    )


def _group_anchor(group: GroupCtx) -> str:
    """The ``id`` a group's section carries, and therefore the TOC's link target for it (ext#43). Groups
    had ``data-group-id`` but no ``id`` — nothing to link a table of contents at — so this is the one
    piece of new markup the TOC needed. Built here and used by both sides (``_render_group`` and
    ``_toc_entries``) so a renamed anchor can never leave the contents pointing at nothing."""
    return f"group-{group.id if group.id is not None else 'ungrouped'}"


def _render_group(group: GroupCtx, resolver: _AssetResolver) -> str:
    gid = group.id if group.id is not None else "ungrouped"
    swatch = f'<span class="swatch" style="background:{_esc(group.color)}"></span>' if group.color else ""
    n = len(group.findings)
    findings_html = "".join(_render_finding(f, resolver) for f in group.findings) or (
        '<p class="empty">No findings in this section.</p>' + _prose_to_html(group.no_findings_text)
    )
    return (
        f'<section class="sec group" id="{_esc(_group_anchor(group))}" '
        f'data-group-id="{_esc(str(gid))}">'
        f'<h2 class="sec-h">{swatch}{_esc(group.name)} <span class="chev">▾</span>'
        f'<span class="count">{n} finding{"s" if n != 1 else ""}</span></h2>'
        f'<div class="sec-body"><div class="findings-list">{findings_html}</div></div>'
        "</section>"
    )


def _render_filter_bar(ctx: ReportContext) -> str:
    if not any(g.findings for g in ctx.groups):
        return ""
    chips = "".join(
        f'<span class="chip-toggle sev-{s} on" data-sev="{s}" role="button" tabindex="0">{s.title()}</span>'
        for s in SEVERITY_ORDER
    )
    return (
        '<div class="filters no-print" id="finding-filters">'
        f"{chips}"
        '<input type="search" id="finding-search" placeholder="Filter findings (title, host, text)…" '
        'aria-label="Filter findings"/>'
        '<label class="sort-toggle"><input type="checkbox" id="sort-severity"/> Sort by severity</label>'
        '<span class="filter-count" id="finding-count"></span>'
        "</div>"
    )


def _render_header(
    ctx: ReportContext,
    layout: ReportLayout,
    theme: ResolvedTheme,
    *,
    nav_keys: tuple[str, ...] = (),
    engagement_url: str | None = None,
    dashboard_url: str | None = None,
    export_url: str | None = None,
    override_theme_names: tuple[str, ...] = (),
    mark: ResolvedMark | None = None,
) -> str:
    """A sticky command bar (back-links + section jumps + layout switcher + print/expand/collapse) over
    a flat, hairline-ruled masthead. All on-screen chrome carries ``no-print`` so the PDF opens straight
    on the masthead.

    ``nav_keys`` are the block keys that actually rendered an ``id="sec-<key>"`` anchor into THIS
    document, in document order — see ``_render_document``. Section links are emitted for those and only
    those: a link to an anchor that isn't in the document reads as a broken report to the client clicking
    it (ext#42, where a checklist-less engagement kept a live "Methodology" link to an empty anchor)."""
    # Two independent switchers, because Layout and Theme are two independent axes: any Layout renders
    # under any Theme, so a single combined list would be their product (and was, until #100).
    layout_opts = "".join(
        f'<option value="{_esc(lay.name)}"{" selected" if lay.name == layout.name else ""}>'
        f"{_esc(lay.label)}</option>"
        for lay in list_layouts()
    )
    theme_opts = "".join(
        f'<option value="{_esc(th.name)}"{" selected" if th.name == theme.theme.name else ""}>'
        f"{_esc(th.label)}</option>"
        # Every Provenance, not just the three bundled ones -- an installed brand Theme that cannot
        # be SELECTED is the exact defect that got the first cut of this feature rejected.
        for th in list_all_themes(override_names=override_theme_names)
    )
    switcher = (
        '<label class="tmpl-switch" title="Report layout — which sections, in what order">'
        f'<span>Layout</span><select id="layout-select" aria-label="Report layout">{layout_opts}'
        "</select></label>"
        '<label class="tmpl-switch" title="Report theme — palette and typography">'
        f'<span>Theme</span><select id="theme-select" aria-label="Report theme">{theme_opts}'
        "</select></label>"
    )
    eyebrow = _esc(ctx.client_name or ctx.company_name or "Security Assessment")
    # Same helpers the cover page uses, so the two title blocks cannot describe the engagement differently.
    sub_bits = [f"<span>{_assessment_kind(ctx)}</span>"]
    window = _date_range(ctx)
    if window:
        sub_bits.append('<span class="dot">·</span>')
        sub_bits.append(f"<span>{window}</span>")
    assessor = ctx.variables.get("ASSESSOR", "") if ctx.variables else ""
    if assessor:
        sub_bits.append('<span class="dot">·</span>')
        sub_bits.append(f"<span>Assessor: {_esc(assessor)}</span>")

    # Back-links live in the TOOLBAR, not in the masthead (ext#45). They are navigation, and the
    # masthead is the document's own title block — client eyebrow, report title, dates, assessor,
    # Confidential — which is also what a cover page is built from. Wedging app chrome above the client's
    # name is what the client saw and complained about.
    back_links: list[str] = []
    if dashboard_url:
        back_links.append(f'<a href="{_esc(dashboard_url)}">← Dashboard</a>')
    if engagement_url:
        back_links.append(f'<a href="{_esc(engagement_url)}">← Back to engagement</a>')
    back_html = f'<nav class="report-nav no-print">{"".join(back_links)}</nav>' if back_links else ""

    section_links = "".join(
        f'<a href="#sec-{key}">{_esc(_NAV_LABELS[key])}</a>' for key in nav_keys if key in _NAV_LABELS
    )
    section_nav = f'<nav class="tb-sections">{section_links}</nav>' if section_links else ""

    # Server-side download links (gotenberg PDF + DOCX), only when the LIVE preview route supplies the
    # export base url — the exported deliverable itself passes none, so a downloaded file carries no
    # dead app links. `no-print` via the `.topbar` wrapper, so they never reach the PDF/print.
    #
    # The controlled render IS the deliverable (ext#253): the server PDF goes through docx -> Gotenberg/
    # LibreOffice, which gives real paged-media TOC page numbers and embedded report fonts that the
    # browser's print-to-PDF cannot (Chromium does not implement `target-counter`). So the ⬇ PDF button
    # is the PRIMARY call to action and the editable ⬇ DOCX its companion; browser ⎙ Print is demoted to
    # a ghost screen-convenience below, never the deliverable path.
    export_html = ""
    if export_url:
        base = _esc(export_url)
        export_html = (
            f'<a class="btn primary" data-export href="{base}?format=pdf">⬇ PDF</a>'
            f'<a class="btn" data-export href="{base}?format=docx">⬇ DOCX</a>'
        )

    topbar = (
        '<div class="topbar no-print"><div class="wrap">'
        '<div class="tb-brand"><span class="tb-mark"></span> Scribble</div>'
        f"{back_html}"
        f"{section_nav}"
        f'<div class="tb-actions">{switcher}'
        f"{export_html}"
        '<button class="btn ghost" type="button" data-action="expand-all">Expand all</button>'
        '<button class="btn ghost" type="button" data-action="collapse-all">Collapse all</button>'
        '<button class="btn ghost" type="button" data-action="print" '
        'title="Quick browser print of this page. The ⬇ PDF above is the controlled deliverable.">'
        '⎙ Print view</button>'
        "</div></div></div>"
    )
    # The Theme's Mark, if it has one and it survived `marks.resolve_mark`. Placed in the masthead
    # rather than the sticky toolbar because the toolbar is `no-print` chrome: a brand mark belongs on
    # the artifact the client keeps, not on the app furniture around it. `mark.value` is already
    # vetted -- sanitized SVG source, or a data: URI -- so it is spliced, not escaped; escaping it
    # would emit the markup as visible text. That is exactly why `resolve_mark` is the only way a
    # value reaches this line.
    mark_html = ""
    if mark is not None:
        if mark.kind == "svg":
            mark_html = f'<div class="brand-mark" aria-hidden="true">{mark.value}</div>'
        else:
            mark_html = (
                f'<div class="brand-mark"><img src="{_esc(mark.value)}" alt="" aria-hidden="true"/></div>'
            )
    masthead = (
        '<header class="masthead"><div class="wrap">'
        '<div class="row"><div>'
        f'{mark_html}'
        f'<div class="eyebrow">{eyebrow}</div><h1>{_esc(ctx.engagement_name)}</h1>'
        f'<div class="sub">{"".join(sub_bits)}</div></div>'
        '<span class="confidential">Confidential</span></div></div></header>'
    )
    return topbar + masthead


_SEV_LABELS = {"critical": "Critical", "high": "High", "medium": "Medium", "low": "Low", "info": "Info"}

# ── front matter (ext#43) ─────────────────────────────────────────────────────────────────────────────
#
# STANDING, TEMPLATE-LEVEL boilerplate — the same category as ``_METHODOLOGY_PHASES``, and for the same
# reason: there is no field anywhere in the model for an engagement overview, a scope statement or a
# handling notice, so the only honest place for this prose today is one module constant per piece. A
# per-engagement, editable prose block is a schema + editor change and is deliberately NOT half-built here
# (see plans/fix-scribble-report-render-sweep.md, "Deferred"). Everything below is true of how this
# practice works, names no tool and no host, and states no per-engagement fact: every engagement-specific
# sentence on the cover and in the overview is built from ``ReportContext`` fields and omitted when the
# field is empty, so the report never asserts something nobody recorded.
_COVER_HANDLING = (
    "This report describes weaknesses that could be used against the environment it covers. Treat it as "
    "confidential: share it only with people who need it in order to act on the findings, and store and "
    "transmit it accordingly."
)

# EVERY bullet here states what this report does NOT claim. That constraint is deliberate and is what
# makes the block safe to emit unconditionally: under-claiming cannot be false, whereas an assertion that
# particular work WAS performed can be — and this block is emitted from inside ``_render_summary``, so
# unlike the methodology block it cannot even be dropped without dropping the Executive Summary.
# A third bullet used to read "Testing was non-destructive ... anything outside the agreed scope was not
# touched." It was removed (adversarial review, 2026-08-17): scribble's headline workflow bulk-promotes a
# whole scan job, so for a real deliverable that sentence asserted process facts nobody recorded, in a
# document signed with the assessor's name. Rules-of-engagement statements of that kind belong in the
# per-engagement prose field that is still to be built, written by the assessor — not in a renderer
# constant. ``tests/test_report_standing_prose.py`` pins the rule so it cannot drift back in.
#
# The replacement bullet then said it again in different words — "Systems, accounts and techniques outside
# them WERE NOT EXAMINED" is the same past-tense assertion about this engagement's conduct, and the phrase
# blacklist that was supposed to pin the rule caught "was not touched" and sailed straight past it (second
# adversarial review, same day). It is now written the way every other bullet here is: as something the
# REPORT does not claim, which is a fact about the document and true however the findings got here.
_LIMITATIONS: tuple[str, ...] = (
    "This report describes the environment as it was during the testing window. A change made after "
    "testing — a deployment, a configuration change, a newly published vulnerability — is not reflected "
    "here.",
    "The absence of a finding means a weakness was not observed in the time and scope available. It is "
    "not proof that none exists.",
    "Coverage was bounded by the agreed scope and testing window. This report makes no claim about "
    "systems, accounts or techniques outside them.",
)

# What each severity level MEANS, so the severity bar and the findings index are legible to a reader who
# did not run the assessment — the client's "three plain columns of numbers" was partly this: the ratings
# were shown and never defined. Ordered by ``SEVERITY_ORDER`` at render time, not here.
_SEVERITY_DEFINITIONS: dict[str, str] = {
    "critical": (
        "Leads directly and reliably to full compromise of a system, an account of consequence, or a "
        "sensitive data set. Remediate immediately."
    ),
    "high": (
        "Gives an attacker a serious foothold or access to sensitive data without unusual preconditions. "
        "Remediate urgently."
    ),
    "medium": (
        "Real exposure that needs a further condition to be useful — a valid account, user interaction, "
        "or adjacent network access. Remediate on the normal maintenance cycle."
    ),
    "low": (
        "Limited direct impact on its own; most useful to an attacker in combination with something else."
    ),
    "info": "No direct impact. Recorded for completeness, or as hardening worth doing.",
}


def _assessment_kind(ctx: ReportContext) -> str:
    """The one-line description of what this assessment was, for the masthead and the cover page. Renders
    ``scope_type`` VERBATIM (never title-cased) — see ``_render_summary``: a group named after a scope word
    must stay the document's first capitalized occurrence of it (tests/test_report_html.py)."""
    return f"{_esc(ctx.scope_type)} assessment" if ctx.scope_type else "Penetration test report"


def _date_range(ctx: ReportContext) -> str:
    if not (ctx.start_date or ctx.end_date):
        return ""
    return f'{_esc(ctx.start_date or "?")} – {_esc(ctx.end_date or "present")}'


def _cover_facts(ctx: ReportContext) -> list[tuple[str, str]]:
    """The cover page's fact table — ONLY rows whose data the engagement actually carries. A cover page is
    the one part of a deliverable a client reads as a statement of record, so an empty field is omitted
    rather than printed as "—" (which reads as "recorded as nothing")."""
    facts: list[tuple[str, str]] = []
    client = ctx.client_name or ctx.company_name
    if client:
        facts.append(("Client", _esc(client)))
    if ctx.scope_type:
        facts.append(("Assessment type", _esc(ctx.scope_type)))
    window = _date_range(ctx)
    if window:
        facts.append(("Testing window", window))
    assessor = (ctx.variables.get("ASSESSOR", "") if ctx.variables else "") or ""
    if assessor:
        facts.append(("Assessor", _esc(assessor)))
    facts.append(("Report date", datetime.now(UTC).strftime("%Y-%m-%d")))
    facts.append(("ReportBoard reference", f"#{_esc(str(ctx.engagement_id))}"))
    return facts


def _render_cover(ctx: ReportContext, resolver: _AssetResolver) -> str:
    """The PRINT-ONLY cover page (ext#43): the PDF used to open straight into the masthead and then the
    executive summary, with no title page at all.

    It is a re-layout of front matter the context already carries — client, engagement name, assessment
    kind, window, assessor, the Confidential badge — plus the standing handling notice. On paper it
    REPLACES the masthead (``body.has-cover .masthead`` is hidden in ``@media print``), which is not only
    de-duplication: the masthead is a ``<header>`` *before* ``<main>``, so leaving it visible would print
    it ahead of the cover and the deliverable would still not open on its title page.

    The big title is a ``<div>``, not a second ``<h1>``: the masthead's ``<h1>`` remains the document's
    one top-level heading (the cover is ``display: none`` on screen, so a screen reader never reaches it,
    and Chrome's print path does not carry heading semantics into the PDF anyway).
    """
    facts = "".join(
        f'<div class="cover-fact"><dt>{_esc(label)}</dt><dd>{value}</dd></div>'
        for label, value in _cover_facts(ctx)
    )
    eyebrow = _esc(ctx.client_name or ctx.company_name or "Security Assessment")
    logo = ""
    # The cover mark is an IMAGE, so it obeys the same inlining contract as evidence: base64 only when
    # assets are being inlined (single-file HTML / PDF / zip). In "none" mode the report references images
    # rather than carrying them, and a ~58 KiB data: URI on every page would defeat that — so the cover
    # simply omits the mark there, exactly as a gallery image degrades to a placeholder.
    if ctx.cover_logo and resolver.mode != "none":
        import base64
        b64 = base64.b64encode(ctx.cover_logo).decode("ascii")
        logo = (
            f'<img class="cover-logo" alt="" src="data:{_esc(ctx.cover_logo_content_type)};base64,{b64}" '
            'style="max-height:96px;max-width:240px;display:block;margin:0 auto 20px;object-fit:contain;"/>'
        )
    return (
        '<section class="cover" id="sec-cover">'
        f"{logo}"
        '<div class="cover-top">'
        f'<div class="cover-eyebrow">{eyebrow}</div>'
        f'<div class="cover-title">{_esc(ctx.engagement_name)}</div>'
        f'<div class="cover-kind">{_assessment_kind(ctx)}</div>'
        "</div>"
        f'<dl class="cover-facts">{facts}</dl>'
        '<div class="cover-foot">'
        '<span class="cover-badge">Confidential</span>'
        f'<p class="cover-handling">{_esc(_COVER_HANDLING)}</p>'
        "</div></section>"
    )


def _overview_paragraph(ctx: ReportContext) -> str:
    """The engagement-overview sentences: what this report covers, over what window, by whom — assembled
    from ``ReportContext`` fields, one clause per field, each omitted when the field is empty. This is the
    factual half of the overview; ``ctx.narrative`` (generated from the rollup) follows it."""
    company = ctx.company_name or ctx.client_name
    subject = f"of {_esc(company)}" if company else "of the target environment"
    kind = f"{_esc(ctx.scope_type)} assessment" if ctx.scope_type else "security assessment"
    # "an internal assessment", not "a internal assessment" -- ``scope_type`` is operator-supplied free
    # text, so the article has to follow the value rather than being baked into the sentence.
    article = "an" if kind[:1].lower() in "aeiou" else "a"
    bits = [f"This report covers {article} {kind} {subject}."]
    window = _date_range(ctx)
    if window:
        bits.append(f"Testing was carried out over {window}.")
    assessor = (ctx.variables.get("ASSESSOR", "") if ctx.variables else "") or ""
    if assessor:
        bits.append(f"The assessment was performed by {_esc(assessor)}.")
    return " ".join(bits)


def _prose_to_html(text: str) -> str:
    """Operator free-text -> safe HTML paragraphs: escape, split on blank lines into ``<p>``, single
    newlines become ``<br/>``. The one place a standing-prose override (#Q4) becomes markup."""
    paras = [p for p in text.split("\n\n") if p.strip()]
    return "".join(f"<p>{_esc(p.strip()).replace(chr(10), '<br/>')}</p>" for p in paras)


def _render_front_matter(ctx: ReportContext) -> str:
    """Front matter at the head of the Executive Summary: the engagement overview and the standing scope /
    limitations statement.

    ext#43's third part, reported as "the executive summary reads like a printed dashboard". It was
    accurate: the summary opened on a risk banner, one generated sentence, a severity bar, three metric
    tiles and an index — all true, and none of it telling a reader what was assessed or what the report
    does and does not claim. This block is prose FIRST, with the dashboard below it as supporting detail.
    """
    # ``_esc`` even though these are module constants, matching ``_methodology_prose``: the escaping is
    # what makes editing the prose safe for someone who reaches for an "&" or an angle bracket.
    narrative = f'<p class="summary-narrative">{_esc(ctx.narrative)}</p>' if ctx.narrative else ""
    # Scope/limitations: the operator's per-report override (#Q4) as prose, else the standing bullet list.
    if ctx.scope_limitations_text:
        limits_html = f'<div class="fm-limits">{_prose_to_html(ctx.scope_limitations_text)}</div>'
    else:
        bullets = "".join(f"<li>{_esc(text)}</li>" for text in _LIMITATIONS)
        limits_html = f'<ul class="fm-limits">{bullets}</ul>'
    return (
        '<div class="frontmatter">'
        '<div class="fm-block"><h3>Overview</h3>'
        f'<p class="fm-lead">{_overview_paragraph(ctx)}</p>{narrative}</div>'
        '<div class="fm-block"><h3>Scope and limitations</h3>'
        f'{limits_html}</div>'
        "</div>"
    )


def _render_severity_definitions(rollup) -> str:
    """What the severity ratings mean, directly under the severity bar they explain. Empty when there are no
    findings — same rule as ``_sev_bar``: a clean report has no ratings to explain."""
    if not rollup or rollup.total <= 0:
        return ""
    rows = "".join(
        f'<div class="sd-row"><span class="sev-tag sev-{s}">{_esc(_SEV_LABELS.get(s, s.title()))}</span>'
        f'<span class="sd-text">{_esc(_SEVERITY_DEFINITIONS[s])}</span></div>'
        for s in SEVERITY_ORDER
        if s in _SEVERITY_DEFINITIONS
    )
    return (
        '<div class="sev-defs"><div class="cap">How these ratings are used</div>'
        f"{rows}</div>"
    )


def _render_severity_ratings(ctx: ReportContext) -> str:
    """The Severity Ratings block — what Critical/High/… MEAN. Split out of the Executive Summary (#Q1) so
    it is an independently movable section. Empty when there are no findings (nothing to rate), so a clean
    report omits it and leaves no dangling anchor/nav link — the same rule it followed inside the summary."""
    defs = _render_severity_definitions(ctx.rollup)
    if not defs:
        return ""
    return (
        '<section class="sec" id="sec-severity_ratings">'
        '<h2 class="sec-h">Severity Ratings <span class="chev">▾</span></h2>'
        f'<div class="sec-body">{defs}</div></section>'
    )


def _sev_bar(rollup) -> str:
    """A single stacked severity-distribution bar + legend from the rollup counts -- the summary's one
    chart. Empty string when there are no findings (a clean report shows no bar)."""
    counts = rollup.counts if rollup else {}
    total = rollup.total if rollup else 0
    if total <= 0:
        return ""
    segs, legend = [], []
    for s in SEVERITY_ORDER:
        c = counts.get(s, 0)
        label = _SEV_LABELS.get(s, s.title())
        legend.append(
            f'<span class="item"><span class="sw" style="background:var(--sev-{s})"></span>'
            f"{label} <b>{c}</b></span>"
        )
        if c > 0:
            segs.append(f'<div class="seg sev-{s}" style="flex:{c}" title="{label}: {c}">{c}</div>')
    return (
        '<div class="sevbar-wrap"><div class="sevbar-head">'
        '<span class="t">Findings by severity</span>'
        f'<span class="total"><b>{total}</b> total findings</span></div>'
        f'<div class="sevbar">{"".join(segs)}</div>'
        f'<div class="sevlegend">{"".join(legend)}</div></div>'
    )


_INDEX_IDS_MAX = 3  # ids shown per index cell before collapsing to "+N" — keeps the column skimmable


def _index_ids_cell(ids: list) -> str:
    """A compact index cell for a CWE/CVE id list (#625 Q3): the first few ids, then ``+N`` — never the
    whole list, which would blow the column width. ``—`` when empty (omit-when-empty at the cell level)."""
    if not ids:
        return "—"
    shown = ", ".join(_esc(str(i)) for i in ids[:_INDEX_IDS_MAX])
    extra = len(ids) - _INDEX_IDS_MAX
    return f"{shown} +{extra}" if extra > 0 else shown


def _affected_hosts(f: FindingCtx) -> set[str]:
    """Distinct affected-service labels (``host:port/proto``) for a finding INCLUDING its folded per-host
    instances — the SINGLE source the at-a-glance count, the card badge, AND the Affected Assets section
    all read (via ``_affected_labels``), so the three can never disagree (one-predicate-one-home)."""
    return set(_affected_labels(f)[0])


def _findings_index(ctx: ReportContext) -> str:
    """A scan-then-jump index for the executive summary — ONE ROW PER VULNERABILITY (grouped by title),
    not per host. A fleet-wide issue (default creds on 27 hosts, self-signed certs) is a single line with
    a host COUNT, linking to its finding card; the per-host detail lives in the finding cards below and in
    the By-host rollup. Listing every host here made the "at a glance" index 400+ rows / ~18k px on a real
    engagement — the opposite of at-a-glance.

    Grouped locally by title (not the seam), so it behaves identically mounted or offline. Worst severity
    per vulnerability, worst-first. CVE column is omit-when-empty (union of the group's CVEs); a report
    with no CVE data renders the two-column index."""
    findings = [f for group in ctx.groups for f in group.findings]
    if not findings:
        return ""
    order = list(_SEV_LABELS)  # ["critical", "high", ... "info"]

    def _rank(sev: str) -> int:
        return order.index(sev) if sev in order else len(order)

    class _Kind:
        __slots__ = ("sev", "hosts", "cves", "kev", "id")

        def __init__(self, sev: str, fid) -> None:
            self.sev = sev
            self.hosts: set[str] = set()
            self.cves: set[str] = set()
            self.kev = False
            self.id = fid

    grouped: dict[str, _Kind] = {}
    for f in findings:
        g = grouped.get(f.title)
        if g is None:
            g = grouped[f.title] = _Kind(f.severity, f.id)
        if _rank(f.severity) < _rank(g.sev):
            g.sev = f.severity  # keep the worst severity seen for this vulnerability
        # The host count is the true fleet size — the card AND its folded per-host instances
        # (context._collapse_by_kind moved same-vuln hosts into `.children`), via the shared helper so it
        # matches the card badge exactly. CVE/KEV are likewise unioned across every instance.
        g.hosts |= _affected_hosts(f)
        for inst in (f, *f.children):
            for cve in (inst.cve_ids or []):
                g.cves.add(cve)
            if inst.threat_intel and inst.threat_intel.get("kev"):
                g.kev = True

    ordered = sorted(grouped.items(), key=lambda kv: (_rank(kv[1].sev), kv[0].lower()))
    show_cve = any(g.cves or g.kev for _, g in ordered)
    rows = []
    for title, g in ordered:
        sev = _esc(g.sev)
        sev_label = _esc(_SEV_LABELS.get(g.sev, g.sev.title()))
        n = len(g.hosts)
        cells = [
            f'<td class="ix-sev"><span class="sev-tag sev-{sev}">{sev_label}</span></td>',
            f'<td class="ix-title"><a href="#finding-{g.id}">{_esc(title)}</a></td>',
            f'<td class="ix-host" style="text-align:right">{n if n else "—"}</td>',
        ]
        if show_cve:
            kev_flag = ' <span class="ix-kev" title="CISA KEV-listed">KEV</span>' if g.kev else ""
            cells.append(f'<td class="ix-cve">{_index_ids_cell(sorted(g.cves))}{kev_flag}</td>')
        rows.append("<tr>" + "".join(cells) + "</tr>")
    headers = ('<th>Severity</th><th>Finding</th>'
               '<th style="text-align:right">Hosts</th>')
    if show_cve:
        headers += "<th>CVE</th>"
    return (
        '<div class="index-wrap"><div class="cap">Findings at a glance</div>'
        f'<table class="index"><thead><tr>{headers}</tr></thead>'
        f'<tbody>{"".join(rows)}</tbody></table></div>'
    )


def _render_summary(ctx: ReportContext) -> str:
    rollup = ctx.rollup
    counts = rollup.counts if rollup else {}
    total = rollup.total if rollup else 0
    computed = rollup.overall if rollup else "info"
    clean = total == 0
    # lotek#620: an operator override is an AUTHORED judgement layered on the COMPUTED band. The computed
    # value is never destroyed — it is shown alongside the override so a reader sees both. ``risk_override``
    # None (the default) leaves every line below identical to before the field existed.
    override = ctx.risk_override
    effective = override or computed
    computed_label = "No Findings" if clean else computed.title()
    banner_class = f"risk-{effective}" if (override or not clean) else "risk-clean"
    banner_label = effective.title() if override else computed_label
    # A short, factual severity breakdown for the banner subline -- distinct from the (longer) generated
    # ``summary-narrative`` paragraph below, so the two don't repeat each other. Unaffected by the override:
    # it reports the true finding distribution, which stays honest under any headline adjustment.
    parts = [f"{counts.get(s, 0)} {s}" for s in SEVERITY_ORDER if counts.get(s, 0)]
    banner_sub = " · ".join(parts) if parts else "No findings within the tested scope."
    # lotek#620: when overridden, mark the headline as assessor-adjusted, show the original computed band,
    # and surface the authored rationale — so it never reads as a computed fact.
    if override:
        adjusted_flag = (
            ' <span class="risk-adjusted" title="Overall risk adjusted by the assessor">'
            "⚑ assessor-adjusted</span>"
        )
        computed_note = f'<div class="risk-computed">computed: {_esc(computed_label)}</div>'
        rationale = (ctx.risk_override_rationale or "").strip()
        override_note = (
            '<div class="risk-rationale">'
            '<div class="risk-rationale-h">Assessor&#39;s rationale</div>'
            f'<div class="risk-rationale-b">{_esc(rationale)}</div></div>'
        ) if rationale else ""
    else:
        adjusted_flag = computed_note = override_note = ""

    n_groups = len(ctx.groups)
    # Render the scope verbatim (not title-cased): a group named after a scope word (e.g. "External")
    # must remain the document's first capitalized occurrence of it, so the group-order contract in
    # tests/test_report_html.py (idx "Internal" < idx "External") holds.
    scope = _esc(ctx.scope_type) if ctx.scope_type else "—"
    dates = ""
    if ctx.start_date or ctx.end_date:
        dates = f'{_esc(ctx.start_date or "?")} – {_esc(ctx.end_date or "present")}'
    date_metric = (
        f'<div class="metric"><div class="k">Window</div><div class="v">{dates}</div></div>' if dates else ""
    )
    # Front matter FIRST (ext#43): the overview prose — which carries ``ctx.narrative`` — then the risk
    # verdict, then the chart, its rating definitions, the metric tiles and the index.
    return (
        '<section class="sec" id="sec-summary">'
        '<h2 class="sec-h">Executive Summary <span class="chev">▾</span></h2>'
        '<div class="sec-body">'
        f"{_render_front_matter(ctx)}"
        f'<div class="risk {banner_class}">'
        '<div class="rating"><div class="label">Overall Risk</div>'
        f'<div class="level">{_esc(banner_label)}{adjusted_flag}</div>{computed_note}</div>'
        f'<div class="narr">{_esc(banner_sub)}</div>{override_note}</div>'
        f"{_sev_bar(rollup)}"
        # Severity RATINGS (what Critical/High mean) moved to their own movable `severity_ratings` block
        # (#Q1); the summary keeps the severity BAR chart. See _render_severity_ratings.
        '<div class="metrics">'
        f'<div class="metric"><div class="k">Total Findings</div><div class="v">{total}</div></div>'
        f'<div class="metric"><div class="k">Sections</div><div class="v">{n_groups}</div></div>'
        f'<div class="metric"><div class="k">Scope</div><div class="v">{scope}</div></div>'
        f"{date_metric}"
        "</div>"
        f"{_findings_index(ctx)}"
        "</div></section>"
    )


def _render_groups(ctx: ReportContext, resolver: _AssetResolver) -> str:
    if not ctx.groups:
        return (
            '<section class="sec"><div class="sec-body">'
            '<p class="empty">No findings recorded for this engagement.</p></div></section>'
        )
    return "\n".join(_render_group(g, resolver) for g in ctx.groups)


_BUCKET_ORDER = ("satisfied", "deficient", "not_applicable", "open")


def _rollup_chips(rollup: dict) -> str:
    labels = {"satisfied": "Satisfied", "deficient": "Deficient", "not_applicable": "N/A", "open": "Open"}
    return "".join(
        f'<span class="ck-chip ck-{b}">{labels[b]}: {rollup.get(b, 0)}</span>'
        for b in _BUCKET_ORDER
        if rollup.get(b, 0)
    )


def _finding_link(item) -> str:
    if item.finding_id and item.finding_title:
        return f' <a class="ck-finding" href="#finding-{item.finding_id}">see: {_esc(item.finding_title)}</a>'
    return ""


def _render_checklist_coverage(cl) -> str:
    rows: list[str] = []
    last_section: object = object()
    for it in cl.items:
        if it.section != last_section:
            last_section = it.section
            if it.section:
                rows.append(f'<div class="ck-section">{_esc(it.section)}</div>')
        badge = f'<span class="ck-badge ck-{it.bucket}">{_esc(it.status or it.bucket_label)}</span>'
        note = f'<div class="ck-note">{_esc(it.note)}</div>' if it.note else ""
        rows.append(
            f'<div class="ck-item">{badge}<div class="ck-item-body">'
            f'<div class="ck-item-text">{_esc(it.text)}{_finding_link(it)}</div>{note}</div></div>'
        )
    return (
        f'<article class="ck-list"><div class="ck-head"><h3>{_esc(cl.name)}</h3>'
        f'<div class="ck-rollup">{_rollup_chips(cl.rollup)}</div></div>{"".join(rows)}</article>'
    )


def _render_checklist_compliance(cl) -> str:
    by_fw: dict[str, list] = {}
    fw_order: list[str] = []
    for it in cl.items:
        fw = it.framework or ""
        if fw not in by_fw:
            by_fw[fw] = []
            fw_order.append(fw)
        by_fw[fw].append(it)
    parts = [
        f'<article class="ck-list"><div class="ck-head"><h3>{_esc(cl.name)}</h3>'
        f'<div class="ck-rollup">{_rollup_chips(cl.rollup)}</div></div>'
    ]
    for fw in fw_order:
        if fw:
            parts.append(f'<div class="ck-section">{_esc(fw)}</div>')
        parts.append(
            '<div class="ck-tablewrap"><table class="ck-table"><thead><tr><th>Control</th>'
            "<th>Requirement</th><th>Result</th><th>Notes</th></tr></thead><tbody>"
        )
        for it in by_fw[fw]:
            result = f'<span class="ck-badge ck-{it.bucket}">{_esc(it.bucket_label)}</span>'
            notes = _esc(it.note or "") + _finding_link(it)
            parts.append(
                f'<tr><td class="ck-ctrl">{_esc(it.control_ref or "")}</td>'
                f"<td>{_esc(it.text)}</td><td>{result}</td><td>{notes}</td></tr>"
            )
        parts.append("</tbody></table></div>")
    parts.append("</article>")
    return "".join(parts)


# The standing methodology description: what the assessment process WAS, in phases, plus how severity is
# arrived at. Always rendered (a coverage checklist ADDS its record below it, and is not a substitute for
# describing the approach), because the alternative shipped for months and is what a client complained
# about: the whole Methodology section silently absent, with a live toolbar link into an empty anchor
# (ext#42). Deliberately says nothing about which specific tools ran or which hosts were touched — that is
# per-engagement fact and belongs to the findings, the coverage checklist and the scope statement, not to
# standing boilerplate.
# PRESENT TENSE, throughout, and that is not a style choice — see ``tests/test_report_standing_prose.py``.
# These phases describe the METHOD an assessment of this kind is conducted by. They used to be written as
# past-tense assertions about the engagement in hand ("Every candidate weakness was validated by hand
# before it was reported"), which the renderer cannot know: a report assembled by ``promote_job`` from a
# scan job's findings had the document assert hand-validation of all forty of them. Describing the standard
# method is honest and is what a Methodology section is for; asserting unrecorded work is neither, and no
# operator control exists to remove it (the report-template registry is frozen data, not an editor).

# #470 no-findings mode: the standing GOALS prose. A module constant (not inline) so
# ``scribble.prose.goals_default_text`` prefills the editor with the SAME text the report renders, and the
# two can't drift. Present-tense intent, honest to emit on any engagement (same rule as the methodology
# lead): it states the goal of an assessment of this KIND, never an unverifiable claim about work done.
_GOALS_LEAD = (
    "The goal of an assessment of this kind is to identify and validate the security weaknesses that put "
    "the agreed scope at risk, to establish the real impact of any that are found, and to give "
    "{{COMPANY_NAME}} an accurate, evidence-based account of the security posture of what was tested. This "
    "is a standing statement of intent. The specific objectives agreed for a given engagement are recorded "
    "with its scope and rules of engagement."
)


def _goals_lead(ctx: ReportContext) -> str:
    """The generated Goals text for this engagement, for both renderers. Nobody typed its variable, so an
    engagement with no client name reads "the client" instead of printing the tag."""
    company = (ctx.variables.get("COMPANY_NAME") or "").strip()
    return resolve_text(_GOALS_LEAD, {"COMPANY_NAME": company or "the client"})


# The Strategic Recommendations intro, shared with the ``.docx``.
_STRATEGIC_INTRO = (
    "Longer-horizon recommendations that address the systemic causes behind the findings above, beyond "
    "each finding's tactical fix."
)
# #470: a clean report has no "findings above".
_STRATEGIC_INTRO_CLEAN = "Longer-horizon recommendations for future testing and continued hardening."


def _strategic_intro(ctx: ReportContext) -> str:
    clean = ctx.rollup is not None and ctx.rollup.total == 0
    return _STRATEGIC_INTRO_CLEAN if clean else _STRATEGIC_INTRO


# The lead paragraph of the standing methodology prose. A module constant (not inline) so ext#346's
# prose-override default (``scribble.prose.methodology_default_text``) prefills the editor with the SAME
# lead the report renders, and the two can't drift.
_METHODOLOGY_LEAD = (
    "An assessment of this kind is conducted in the phases below, each feeding the next. This is a "
    "standing description of method, not a log of what was done on this engagement: what a given "
    "engagement covered is recorded on its coverage record and on the findings themselves."
)

_METHODOLOGY_PHASES: tuple[tuple[str, str], ...] = (
    (
        "Scoping and rules of engagement",
        "The in-scope assets, the testing window and the permitted level of intrusiveness are agreed "
        "before testing begins, and testing stays inside them.",
    ),
    (
        "Reconnaissance and enumeration",
        "In-scope assets are enumerated to establish what is actually reachable and what each exposed "
        "service claims to be — the inventory every later phase is measured against.",
    ),
    (
        "Vulnerability identification",
        "Reachable services and applications are examined for known-vulnerable versions, weak "
        "configuration and exposed functionality, using tooling to widen coverage rather than to decide "
        "the result.",
    ),
    (
        "Validation",
        "Candidate weaknesses are validated before they are reported. Where a finding is carried over "
        "from tool output it is reported with the evidence that supports it and with the assessor's "
        "rating rather than the tool's, so a reader can see what a given finding rests on.",
    ),
    (
        "Controlled exploitation and impact assessment",
        "Where the rules of engagement permit it, a validated weakness is exercised only as far as is "
        "needed to establish its real impact — kept to the minimum that demonstrates the consequence, "
        "and short of destructive action.",
    ),
    (
        "Rating and reporting",
        "Each finding is rated on impact and exploitability in the context of this environment. Where a "
        "CVSS vector is available it is recorded on the finding; the severity shown is the assessor's "
        "rating for this environment, which may differ from a vendor's generic score.",
    ),
)

# Per-assessment-type framing, keyed on ``GroupCtx.type_slug`` — rendered only for the types this
# engagement's report sections actually carry, so the section describes THIS report rather than a menu of
# everything Scribble can do. Prose condensed from skill/scribble-report-refine/references/methodology.md
# (the same framing the report-refine skill writes narratives against, so the two cannot contradict).
_METHODOLOGY_FRAMING: dict[str, tuple[str, str]] = {
    "internal": (
        "Internal network",
        "An internal assessment simulates an attacker who already has a foothold inside the network — a "
        "compromised workstation, a malicious insider, an implant dropped by a phishing pretext "
        "elsewhere. Findings in this section are framed as lateral movement and blast radius: what such "
        "an attacker could reach, escalate to, or pivot through once already inside the perimeter.",
    ),
    "external": (
        "External perimeter",
        "An external assessment simulates an anonymous attacker on the open internet with no prior "
        "access. Findings in this section are framed as initial access: what is reachable and "
        "unauthenticated from outside, and what exploiting it hands an attacker as a first foothold.",
    ),
    "web-app": (
        "Web application",
        "A web application assessment targets the application's own logic and trust boundaries rather "
        "than network-level exposure — authentication and authorization, injection, business-logic abuse, "
        "client-side trust. Findings in this section are framed as what a legitimate-looking request can "
        "be made to do that the application's designers did not intend.",
    ),
    "device-mobile": (
        "Device and mobile",
        "A device or mobile assessment covers a physical device and its companion application — local "
        "storage, platform permission boundaries, on-device secrets, inter-process communication, "
        "physical tampering. Findings in this section are framed as what someone holding the device can "
        "extract or bypass, rather than what is reachable over the network.",
    ),
}


def _methodology_prose(ctx: ReportContext) -> str:
    """The standing methodology description + framing for each assessment type present in this report."""
    phases = "".join(
        f'<div class="mth-phase"><div class="mth-k">{_esc(name)}</div>'
        f'<div class="mth-v">{_esc(text)}</div></div>'
        for name, text in _METHODOLOGY_PHASES
    )
    # The lead is load-bearing and has to hold WITH a coverage checklist as well as without one (the
    # "no engagement-specific coverage checklist was recorded" note below only appears when there is
    # none). Without it, present-tense method prose still reads to a client as a description of what was
    # done on their engagement — which for a bulk-promoted report it is not.
    parts = [
        '<article class="mth">'
        f'<p class="mth-lead">{_METHODOLOGY_LEAD}</p>'
        f'<div class="mth-phases">{phases}</div>'
    ]
    seen: set[str] = set()
    framing: list[str] = []
    for group in ctx.groups:
        slug = group.type_slug or ""
        if slug in seen or slug not in _METHODOLOGY_FRAMING:
            continue
        seen.add(slug)
        label, text = _METHODOLOGY_FRAMING[slug]
        framing.append(
            f'<div class="mth-frame"><h3>{_esc(label)}</h3><p>{_esc(text)}</p></div>'
        )
    if framing:
        parts.append(
            '<div class="mth-framing"><div class="mth-frame-cap">Framing by section type</div>'
            f'{"".join(framing)}</div>'
        )
    parts.append("</article>")
    return "".join(parts)


def _methodology_heading(ctx: ReportContext) -> str:
    """The Methodology section's heading — "Methodology and Coverage" when a coverage/reminder checklist
    opted into the report, else "Methodology". One function so the section and the table of contents cannot
    disagree about what the section is called (ext#43)."""
    coverage = [c for c in ctx.checklists if c.kind != "compliance"]
    return "Methodology and Coverage" if coverage else "Methodology"


_COMPLIANCE_HEADING = "Compliance Attestation"


def _render_methodology(ctx: ReportContext) -> str:
    """The Methodology section — ALWAYS non-empty, and always the owner of the ``#sec-methodology``
    anchor the toolbar links to.

    It always carries the standing description (:func:`_methodology_prose`). With coverage/reminder
    checklists that opted into the report it is titled "Methodology and Coverage" and renders them below
    the description as the coverage record; with none it is titled "Methodology" and adds an explicit note
    that no engagement-specific coverage record exists — so the standing text can never be misread as an
    attestation of coverage nobody recorded. Compliance checklists render as their own Compliance
    Attestation appendix, unchanged.
    """
    coverage = [c for c in ctx.checklists if c.kind != "compliance"]
    compliance = [c for c in ctx.checklists if c.kind == "compliance"]
    heading = _methodology_heading(ctx)
    # The operator's per-report Methodology override (#Q4) replaces the generated standing prose; the
    # coverage record (checklists) is engagement DATA, not standing prose, so it still renders below.
    body = f'<article class="mth">{_prose_to_html(ctx.methodology_text)}</article>' \
        if ctx.methodology_text else _methodology_prose(ctx)
    if coverage:
        body += "".join(_render_checklist_coverage(c) for c in coverage)
    else:
        body += (
            '<p class="mth-note muted">No engagement-specific coverage checklist was recorded for this '
            "engagement; the description above is the standing methodology.</p>"
        )
    out = [
        f'<section class="sec group" id="sec-methodology"><h2 class="sec-h">{heading} '
        f'<span class="chev">▾</span></h2><div class="sec-body">{body}</div></section>'
    ]
    if compliance:
        attestation = "".join(_render_checklist_compliance(c) for c in compliance)
        # ``id="sec-compliance"`` so the table of contents can link it (ext#43). It is deliberately NOT a
        # template block key, so it gets no toolbar link — ``nav_keys`` only matches ``id="sec-<block key>"``.
        out.append(
            '<section class="sec group" id="sec-compliance">'
            f'<h2 class="sec-h">{_COMPLIANCE_HEADING} '
            f'<span class="chev">▾</span></h2><div class="sec-body">{attestation}</div></section>'
        )
    return "\n".join(out)


def _render_diagram_item(d: DiagramCtx) -> str:
    """One linked attack-path diagram: vector's self-contained ``export.html`` snapshot inside a
    SANDBOXED iframe (``sandbox="allow-scripts"`` only — deliberately NOT ``allow-same-origin``, so the
    snapshot's own animation JS still runs but the embedded document can never reach this report's DOM,
    cookies, or storage). ``embed_html`` is operator/agent-supplied content (came in over a PAT POST — see
    ``api_pat.scribble_link_attack_path``), so it is HTML-escaped into the ``srcdoc`` ATTRIBUTE like any
    other untrusted string, never interpolated as raw markup."""
    # ext#117: a diagram is a numbered figure like any other, so it always carries a caption line now —
    # falling back to "Attack path" when the operator left the caption blank, because the FIGURE NUMBER
    # is what body text cross-references and an unnumbered diagram breaks the sequence.
    caption_text = figure_caption(d.figure_number, d.caption or DIAGRAM_CAPTION_FALLBACK)
    caption = f'<figcaption class="diagram-caption">{_esc(caption_text)}</figcaption>'
    return (
        f'<figure class="attack-path-item"{_figure_id_attr(d.figure_number)}>'
        f'<iframe class="attack-path-frame" sandbox="allow-scripts" '
        f'srcdoc="{_esc(d.embed_html)}" loading="lazy" '
        # The accessible name gets the same "Attack path" FALLBACK the figcaption got (it used to read
        # a bare "Attack path diagram" for an uncaptioned figure) but NOT the figure number: "Figure 3"
        # describes the document, not the picture, and a screen reader announcing it twice is noise --
        # the same call already made for evidence ``alt`` text.
        f'title="Attack path diagram — {_esc(d.caption or DIAGRAM_CAPTION_FALLBACK)}">'
        "</iframe>"
        f"{caption}"
        "</figure>"
    )


def _render_diagrams(ctx: ReportContext) -> str:
    """Attack Paths block (ext#48): linked vector diagrams, embedded as self-contained HTML snapshots.

    Renders NOTHING when the engagement has no linked diagram — which is every report today, since the
    field is new and additive. That empty return is the load-bearing half of "reports without a diagram
    render identically": combined with ``_render_document``'s empty-block filter, a template that lists
    ``diagrams`` produces byte-for-byte the same document as before this block existed whenever
    ``ctx.diagrams`` is empty (pinned by ``tests/test_report_attack_path.py``).
    """
    if not ctx.diagrams:
        return ""
    items = "".join(_render_diagram_item(d) for d in ctx.diagrams)
    return (
        '<section class="sec group" id="sec-diagrams">'
        '<h2 class="sec-h">Attack Paths <span class="chev">▾</span>'
        f'<span class="count">{len(ctx.diagrams)} '
        f'diagram{"s" if len(ctx.diagrams) != 1 else ""}</span></h2>'
        '<div class="sec-body"><p class="muted evidence-intro">Attack-path diagrams linked to this '
        "engagement, showing how discovered issues chain into a broader compromise.</p>"
        f"{items}</div></section>"
    )


def _chain_cites(finding_ids: list[str], rule_ids: list[str]) -> str:
    """Provenance citation chips (LOT-48/7) for a chain or a single step: the source finding ids +
    rule ids as neutral omit-when-empty chips, mirroring the #625 metadata-chip convention. Soft refs,
    so NO deep link — the ids may be exploiteer/scan output, not findings that render in this report."""
    chips = [f'<span class="chip cite-finding">finding {_esc(fid)}</span>' for fid in finding_ids]
    chips += [f'<span class="chip cite-rule">{_esc(rid)}</span>' for rid in rule_ids]
    return "".join(chips)


def _render_chain_step(s: ChainStepCtx) -> str:
    """One ordered step, with its per-step provenance (LOT-48/7) appended as citation chips when the
    step cites a ``finding_id`` / ``rule_id`` — omitted entirely for a step with neither."""
    cite = _chain_cites([s.finding_id] if s.finding_id else [], [s.rule_id] if s.rule_id else [])
    return (
        f'<li class="chain-step"><span class="chain-step-title">{_esc(s.title)}</span>'
        + (f'<span class="chain-step-desc">{_esc(s.description)}</span>' if s.description else "")
        + (f'<span class="chain-step-cite">{cite}</span>' if cite else "")
        + "</li>"
    )


# ext#248 chain-quality badge: the one line that records how a chain held up when an operator tried it.
# Keyed off ``ChainCtx.status`` (``enums.ChainQuality`` value, "untested" for a legacy/NULL chain). The
# label is human prose; the class drives the colour (worked=good → failed=critical, untested=muted).
_CHAIN_STATUS_LABELS = {
    "untested": "Untested",
    "valid": "Valid",
    "worked": "Worked",
    "partially_worked": "Partially worked",
    "failed": "Failed",
}


def _render_chain_status(status: str) -> str:
    """The chain-quality badge (ext#248) — a coloured chip naming how the chain held up for THIS instance.
    An unknown/empty status falls back to ``untested`` so the badge is always present and theme-styled."""
    key = status if status in _CHAIN_STATUS_LABELS else "untested"
    return (
        f'<span class="chip chain-status chain-status-{key}" '
        f'title="How this chain held up when it was tried">{_esc(_CHAIN_STATUS_LABELS[key])}</span>'
    )


def _render_chain_commands(commands: str) -> str:
    """The copy-pasteable command appendix (ext#248): exploiteer's numbered reproduction block rendered
    verbatim in a monospace box, so a reader can copy the exact commands beside the narrative. Returns
    ``""`` for a prose-only chain (no commands) so it stays byte-identical to a #628 narrative."""
    if not commands.strip():
        return ""
    return (
        '<div class="chain-commands"><p class="chain-commands-label">Commands</p>'
        f"<pre>{_esc(commands)}</pre></div>"
    )


def _render_chain_item(c: ChainCtx) -> str:
    """One imported/authored attack chain (#628, ext#248): title + a chain-quality badge, optional summary,
    chain-level provenance citations (LOT-48/7), an ordered step list, the copy-pasteable command appendix
    (ext#248), and — when the chain carries its own ``embed_html`` snapshot — the visual, drawn through the
    SAME ``_render_diagram_item`` the Attack Paths block uses (a chain embed is un-numbered:
    ``figure_number`` stays None so it renders caption-only and does not disturb the report-wide figure
    sequence)."""
    summary = f'<p class="chain-summary">{_esc(c.summary)}</p>' if c.summary else ""
    cites = _chain_cites(c.source_finding_ids, c.rule_ids)
    provenance = (
        f'<p class="chain-provenance"><span class="chain-cite-label">Sources:</span> {cites}</p>'
        if cites else ""
    )
    steps = "".join(_render_chain_step(s) for s in c.steps)
    steps_html = f'<ol class="chain-steps">{steps}</ol>' if steps else ""
    commands = _render_chain_commands(c.commands)
    embed = (
        _render_diagram_item(
            DiagramCtx(id=c.id, diagram_ref=c.diagram_ref, caption=c.title, embed_html=c.embed_html)
        )
        if c.embed_html
        else ""
    )
    return (
        f'<article class="attack-chain"><h3 class="chain-h">{_esc(c.title)}'
        f" {_render_chain_status(c.status)}</h3>"
        f"{summary}{provenance}{steps_html}{commands}{embed}</article>"
    )


def _render_chains(ctx: ReportContext) -> str:
    """Attack Chains block (#628): authored narratives of how findings chain into a broader compromise.

    Returns ``""`` when the engagement has no chain — the load-bearing half of "a report with no chain
    renders identically to before this block existed" (combined with ``_render_document``'s empty-block
    filter; pinned by ``tests/test_report_attack_path.py``)."""
    if not ctx.chains:
        return ""
    items = "".join(_render_chain_item(c) for c in ctx.chains)
    return (
        '<section class="sec group" id="sec-chains">'
        '<h2 class="sec-h">Attack Chains <span class="chev">▾</span>'
        f'<span class="count">{len(ctx.chains)} '
        f'chain{"s" if len(ctx.chains) != 1 else ""}</span></h2>'
        '<div class="sec-body"><p class="muted evidence-intro">Narrative walk-throughs of how the '
        "findings above chain together into a broader compromise.</p>"
        f"{items}</div></section>"
    )


def _render_rollups(ctx: ReportContext) -> str:
    """By-vulnerability / by-host rollup block (finding-grouping Phase 1b): the SAME grouped views the
    board shows, over the REPORT-VISIBLE findings, so a fleet-wide vulnerability (self-signed cert,
    EternalBlue, LLMNR) reads as one row with a host count instead of one card per host.

    Static tables on purpose — this is the print/PDF deliverable, so a JS-only toggle (as on the board)
    would vanish from the PDF. Jump links live in the exec-summary "Findings at a glance" index; these
    tables ADD the aggregation the index lacks, so they carry no in-doc anchors (which would dangle on a
    nested per-host child anyway). Reuses the themed ``.index`` table styling — no new CSS, theme-aware
    and print-safe for free. Returns ``""`` when both rollups are empty (the seam returns [] off-mount,
    e.g. the offline render tests) — combined with ``_render_document``'s empty-block filter, a report
    with no grouping data renders BYTE-IDENTICALLY to before this block existed."""
    if not ctx.findings_by_kind and not ctx.findings_by_host:
        return ""

    def _sev_pill(sev: str) -> str:
        return f'<span class="sev-tag sev-{_esc(sev)}">{_esc(_SEV_LABELS.get(sev, sev))}</span>'

    def _cves(cves) -> str:
        return ", ".join(_esc(c) for c in cves) or "—"

    kind_tbl = ""
    if ctx.findings_by_kind:
        rows = "".join(
            "<tr>"
            f'<td class="rl-vuln">{_esc(b.label)}</td>'
            f'<td class="rl-sev">{_sev_pill(b.severity)}</td>'
            f'<td class="rl-num" style="text-align:right">{len(b.hosts)}</td>'
            f'<td class="rl-hosts">{", ".join(_esc(h) for h in b.hosts) or "—"}</td>'
            f'<td class="rl-cve">{_cves(b.cves)}</td>'
            "</tr>"
            for b in ctx.findings_by_kind
        )
        kind_tbl = (
            '<div class="index-wrap"><div class="cap">Findings by vulnerability</div>'
            '<table class="index"><thead><tr><th>Vulnerability</th><th>Severity</th>'
            '<th style="text-align:right">Hosts</th><th>Affected hosts</th><th>CVEs</th></tr></thead>'
            f'<tbody>{rows}</tbody></table></div>'
        )

    host_tbl = ""
    if ctx.findings_by_host:
        rows = "".join(
            "<tr>"
            f'<td class="rl-host">{_esc(b.key)}</td>'
            f'<td class="rl-sev">{_sev_pill(b.severity)}</td>'
            f'<td class="rl-num" style="text-align:right">{b.count}</td>'
            f'<td class="rl-vulns">'
            f'{", ".join(_esc(v) for v in sorted({it.label for it in b.items})) or "—"}</td>'
            f'<td class="rl-cve">{_cves(b.cves)}</td>'
            "</tr>"
            for b in ctx.findings_by_host
        )
        host_tbl = (
            '<div class="index-wrap"><div class="cap">Findings by host</div>'
            '<table class="index"><thead><tr><th>Host</th><th>Severity</th>'
            '<th style="text-align:right">Vulns</th><th>Vulnerabilities</th><th>CVEs</th></tr></thead>'
            f'<tbody>{rows}</tbody></table></div>'
        )

    n = len(ctx.findings_by_kind)
    return (
        '<section class="sec group" id="sec-rollups">'
        '<h2 class="sec-h">Findings by Vulnerability <span class="chev">▾</span>'
        f'<span class="count">{n} vulnerabilit{"y" if n == 1 else "ies"}</span></h2>'
        '<div class="sec-body"><p class="muted evidence-intro">The same findings grouped by vulnerability '
        'and by host — a fleet-wide issue collapses to one row spanning every affected host. Full details '
        'are in the findings below.</p>'
        f"{kind_tbl}{host_tbl}</div></section>"
    )


def _render_retest_closeout(ctx: ReportContext) -> str:
    """Retest Closeout block (#622): a finding → most-recent retest outcome table, so a reader sees the
    remediation state of the engagement in one place.

    Returns ``""`` when no report-visible finding carries a retest — the load-bearing half of "a report
    with no retest renders identically to before this block existed" (combined with ``_render_document``'s
    empty-block filter; pinned by ``tests/test_report_print_media.py``). Every cell is ``_esc``-escaped —
    finding titles are engagement-controlled text — and each finding links back to its own
    ``id="finding-<id>"`` anchor, which ``build_report_context`` guarantees exists for every row."""
    if not ctx.retest_closeout:
        return ""
    rows = "".join(
        "<tr>"
        f'<td class="rc-finding"><a href="#finding-{r.finding_id}">{_esc(r.finding_title)}</a></td>'
        f'<td class="rc-sev"><span class="toc-sev sev-{_esc(r.severity)}">'
        f"{_esc(_SEV_LABELS.get(r.severity, r.severity))}</span></td>"
        f'<td class="rc-outcome">{_esc(r.outcome_label)}</td>'
        f'<td class="rc-tested">{_esc(r.tested_on)}</td>'
        f'<td class="rc-rounds">{r.rounds}</td>'
        "</tr>"
        for r in ctx.retest_closeout
    )
    n = len(ctx.retest_closeout)
    return (
        '<section class="sec group" id="sec-retest">'
        '<h2 class="sec-h">Retest Closeout <span class="chev">▾</span>'
        f'<span class="count">{n} finding{"s" if n != 1 else ""}</span></h2>'
        '<div class="sec-body"><p class="muted evidence-intro">Remediation status from the verify-the-fix '
        "retests recorded against these findings. Each row shows the finding's most recent retest "
        'outcome.</p>'
        '<table class="rc-table"><thead><tr><th>Finding</th><th>Severity</th>'
        "<th>Retest outcome</th><th>Tested</th><th>Rounds</th></tr></thead>"
        f"<tbody>{rows}</tbody></table></div></section>"
    )


def _render_goals(ctx: ReportContext) -> str:
    """The Goals block (#470) — what the engagement set out to do. A standing-prose block: the operator's
    per-report override (``ctx.goals_text``) replaces the generated default, same seam as Methodology /
    Scope. Always non-empty (it owns the ``#sec-goals`` anchor the toolbar links to), so it never leaves a
    dangling nav link. Only the ``no-findings`` Layout enables it, so a standard report is byte-identical to
    before this block existed."""
    body = (
        _prose_to_html(ctx.goals_text) if ctx.goals_text
        else f'<p class="mth-lead">{_esc(_goals_lead(ctx))}</p>'
    )
    return (
        '<section class="sec group" id="sec-goals"><h2 class="sec-h">Goals '
        '<span class="chev">▾</span></h2>'
        f'<div class="sec-body"><article class="mth">{body}</article></div></section>'
    )


def _render_strengths(ctx: ReportContext) -> str:
    """The Identified Strengths block (#470) — the specific, technical things that held up well. Authored
    only: returns ``""`` when the operator wrote nothing, so the section OMITS rather than inventing a
    strength or printing boilerplate (the issue: omit when scope was too limited to praise; and the
    renderer cannot know a strength that was not recorded). ``ctx.strengths_text`` is operator prose,
    escaped through ``_prose_to_html``. The empty return plus ``_render_document``'s empty-block filter is
    what makes a report without authored strengths byte-identical to before this block existed."""
    if not ctx.strengths_text:
        return ""
    return (
        '<section class="sec group" id="sec-strengths"><h2 class="sec-h">Identified Strengths '
        '<span class="chev">▾</span></h2>'
        '<div class="sec-body"><p class="muted evidence-intro">Controls and practices that held up well '
        'under testing, called out so they are preserved rather than lost in a report that lists only what '
        f'to fix.</p><article class="mth">{_prose_to_html(ctx.strengths_text)}</article></div></section>'
    )


def _render_strategic_recommendations(ctx: ReportContext) -> str:
    """Strategic Recommendations block (#623): an authored, longer-horizon recommendation list, rendered as
    a numbered list so a reader sees the engagement's forward-looking guidance in one place.

    Returns ``""`` when the engagement has no recommendation — the load-bearing half of "a report with
    none renders identically to before this block existed" (combined with ``_render_document``'s
    empty-block filter; pinned by ``tests/test_strategic_recommendations.py``). Each item is
    ``_esc``-escaped — the text is engagement-controlled prose."""
    if not ctx.strategic_recommendations:
        return ""
    items = "".join(f"<li>{_esc(r.text)}</li>" for r in ctx.strategic_recommendations)
    n = len(ctx.strategic_recommendations)
    return (
        '<section class="sec group" id="sec-strategic">'
        '<h2 class="sec-h">Strategic Recommendations <span class="chev">▾</span>'
        f'<span class="count">{n} '
        f'recommendation{"s" if n != 1 else ""}</span></h2>'
        f'<div class="sec-body"><p class="muted evidence-intro">{_strategic_intro(ctx)}</p>'
        f"<ol class=\"strat-recs\">{items}</ol></div></section>"
    )


def _render_integrity_manifest(artifacts: list[ArtifactCtx]) -> str:
    """A filename → SHA-256 table for engagement-level evidence (#626), so a recipient can verify the
    delivered files were not altered in transit. Rendered INSIDE the Evidence appendix section (no
    anchor of its own — the "Evidence" contents entry already covers it).

    Lists only rows that actually carry a hash (``sha256`` stamped at upload); a legacy row without one
    is silently absent rather than shown as a blank digest. Renders nothing when no row has a hash, so an
    engagement whose evidence predates hashing is byte-identical to before this table existed."""
    hashed = [a for a in artifacts if a.sha256]
    if not hashed:
        return ""
    rows = "".join(
        f'<tr><td class="im-file">{_esc(a.filename)}</td>'
        f'<td class="im-hash"><code>{_esc(a.sha256)}</code></td></tr>'
        for a in hashed
    )
    return (
        '<div class="integrity"><h3 class="im-h">Evidence integrity (SHA-256)</h3>'
        '<p class="muted">Verify a delivered file against its recorded hash: '
        '<code>sha256sum &lt;file&gt;</code>.</p>'
        '<table class="integrity-table"><thead><tr><th>File</th><th>SHA-256</th></tr></thead>'
        f"<tbody>{rows}</tbody></table></div>"
    )


def _render_evidence_appendix(ctx: ReportContext, resolver: _AssetResolver) -> str:
    """ReportBoard-level evidence — ``ReportContext.artifacts``, i.e. artifacts attached to the engagement
    with no ``finding_id``.

    Renders nothing when there are none, which is the normal case and is why the toolbar's Evidence link
    is derived from the rendered anchor rather than hardcoded (see ``_render_document``). Before this
    section existed, such an upload was accepted, stored, answered ``201`` with a URL, and then appeared
    in no deliverable anywhere (ext#40) — the report is where that silence becomes visible again.

    Two bounds apply and both are visible in the output rather than silent: the gallery embeds only IMAGE
    bytes and only within the inlining budget (see ``_MAX_INLINE_ASSET_BYTES`` — everything else is named
    with a "not embedded" chip), and the list itself is capped at ``_MAX_APPENDIX_ITEMS`` with a note
    saying how many items are not shown. The heading always reports the TRUE total.

    ``mode="zip"`` is EXEMPT from the item cap (issue #62): ``export_zip`` builds its archive from
    ``resolver.manifest``, which is populated only by the artifacts this function actually renders (via
    ``resolve_gallery``) — capping the listing in zip mode silently dropped the excess FILES from the
    delivered archive, not just their mention in ``report.html``. A zip entry is a real file (no base64
    inflation, no per-item nh3 cost beyond the cheap gallery markup), so the reasoning that justifies the
    cap in ``inline`` mode (bounding the bytes held in one document string) simply doesn't apply here."""
    if not ctx.artifacts:
        return ""
    total = len(ctx.artifacts)
    shown = ctx.artifacts if resolver.mode == "zip" else ctx.artifacts[:_MAX_APPENDIX_ITEMS]
    withheld = total - len(shown)
    gallery = _render_artifact_gallery(shown, resolver, label=None)
    # Say so when the list is truncated. The count in the heading is the TRUE total either way, so the
    # section can never under-report how much engagement-level evidence the engagement holds.
    note = (
        f'<p class="muted evidence-intro">{withheld} further item'
        f'{"s are" if withheld != 1 else " is"} recorded against this engagement and not listed here '
        f"(this appendix lists at most {_MAX_APPENDIX_ITEMS}).</p>"
        if withheld > 0
        else ""
    )
    return (
        '<section class="sec group" id="sec-evidence">'
        '<h2 class="sec-h">Evidence <span class="chev">▾</span>'
        f'<span class="count">{total} '
        f'item{"s" if total != 1 else ""}</span></h2>'
        '<div class="sec-body"><p class="muted evidence-intro">Evidence recorded against this engagement '
        'as a whole rather than against one finding.</p>'
        f"{gallery}{note}{_render_integrity_manifest(shown)}</div></section>"
    )


def _render_activity_appendix(ctx: ReportContext) -> str:
    """Optional engagement activity trail (lotek#442) — a timestamped log of report-relevant actions
    (finding added, evidence uploaded, diagram created), OPT-IN via the ``activity_log`` template block
    (the "checkbox"). Renders nothing when empty, so a template that includes the block for an engagement
    with no activity stays byte-identical and its TOC entry is likewise omitted (see ``_toc_entries``).
    Bounded by ``_MAX_APPENDIX_ITEMS`` with a visible note; the heading reports the TRUE total. Every
    field is ``_esc``-escaped — the summaries embed engagement-controlled text (finding titles, filenames).
    """
    if not ctx.activity_log:
        return ""
    total = len(ctx.activity_log)
    shown = ctx.activity_log[:_MAX_APPENDIX_ITEMS]
    withheld = total - len(shown)
    rows = "".join(
        f'<tr><td class="act-ts">{_esc(e.timestamp)}</td>'
        f'<td class="act-kind">{_esc(e.kind)}</td>'
        f'<td class="act-summary">{_esc(e.summary)}</td></tr>'
        for e in shown
    )
    note = (
        f'<p class="muted">{withheld} earlier entr{"ies are" if withheld != 1 else "y is"} not listed '
        f"here (this appendix lists at most {_MAX_APPENDIX_ITEMS}).</p>"
        if withheld > 0
        else ""
    )
    return (
        '<section class="sec group" id="sec-activity_log">'
        '<h2 class="sec-h">Activity Log <span class="chev">▾</span>'
        f'<span class="count">{total} entr{"ies" if total != 1 else "y"}</span></h2>'
        '<div class="sec-body"><p class="muted">Timestamped record of engagement activity — findings '
        "added, evidence uploaded, and attack-path diagrams created — for the engagement audit trail.</p>"
        '<table class="act-table"><thead><tr><th>Time</th><th>Type</th><th>Activity</th></tr></thead>'
        f"<tbody>{rows}</tbody></table>{note}</div></section>"
    )


def _render_host_appendix(ctx: ReportContext) -> str:
    """Comprehensive Host Appendix (ext#254): one row per host identified in a finding, host-sorted as a
    reference enumeration rather than the severity-sorted analytical pivot the in-body Findings-by-host
    rollup is. OPT-IN via the ``host_appendix`` block (off by default), so a report that leaves it off is
    byte-identical to before this block existed (combined with ``_render_document``'s empty-block filter).

    Reuses ``ctx.findings_by_host`` — the SAME core bucketer (host seam -> ``app.finding_grouping``) the
    rollup and the board use — so the two surfaces can never disagree on which host carries what. Empty
    (returns ``""``) when the grouping seam returned nothing (off-mount, or no finding carries a host).

    Scope note: "identified" here is every host that produced a finding. Hosts that were scanned but came
    back clean are not in scribble's finding-derived data; enumerating them would need a host-seam
    widening to read the source scan jobs' targets — deliberately out of scope for this block.
    """
    if not ctx.findings_by_host:
        return ""
    hosts = sorted(ctx.findings_by_host, key=lambda b: _natural_key(b.key))
    rows = "".join(
        "<tr>"
        f'<td class="rl-host">{_esc(b.key)}</td>'
        f'<td class="rl-sev"><span class="sev-tag sev-{_esc(b.severity)}">'
        f'{_esc(_SEV_LABELS.get(b.severity, b.severity))}</span></td>'
        f'<td class="rl-num" style="text-align:right">{b.count}</td>'
        f'<td class="rl-vulns">'
        f'{", ".join(_esc(v) for v in sorted({it.label for it in b.items})) or "\u2014"}</td>'
        f'<td class="rl-cve">{", ".join(_esc(c) for c in b.cves) or "\u2014"}</td>'
        "</tr>"
        for b in hosts
    )
    n = len(hosts)
    return (
        '<section class="sec group" id="sec-host_appendix">'
        '<h2 class="sec-h">Host Appendix <span class="chev">▾</span>'
        f'<span class="count">{n} host{"s" if n != 1 else ""}</span></h2>'
        '<div class="sec-body"><p class="muted evidence-intro">Every host identified during this '
        'engagement, in host order — with its worst-severity finding, how many findings it carries, and '
        'the vulnerabilities and CVEs recorded against it. Full details are in the findings above.</p>'
        '<div class="index-wrap"><table class="index"><thead><tr><th>Host</th><th>Severity</th>'
        '<th style="text-align:right">Findings</th><th>Vulnerabilities</th><th>CVEs</th></tr></thead>'
        f'<tbody>{rows}</tbody></table></div></div></section>'
    )


def _render_footer(ctx: ReportContext) -> str:
    generated = datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")
    return f'<div class="foot">Generated by Scribble · engagement #{ctx.engagement_id} · {generated}</div>'


def _toc_entries(ctx: ReportContext, blocks: tuple[str, ...]) -> list[tuple[int, str, str, str]]:
    """``(level, anchor, label, severity)`` for every section this document will contain, in document order.

    Driven by the template's own ``blocks`` and by the same conditions the block renderers use, so the
    contents list what the document has and nothing else: the Evidence appendix appears only when there is
    engagement-level evidence, the Compliance Attestation only when a compliance checklist opted in, the
    Methodology heading is whatever ``_methodology_heading`` calls it, and a template that reorders or drops
    blocks reorders or drops their entries with them. ``severity`` is "" for anything but a finding.

    A group with no ``id`` cannot be linked, which is exactly the one case that produces no entry: the
    "No findings recorded for this engagement" placeholder ``_render_groups`` emits when ``ctx.groups`` is
    empty. ``tests/test_report_cover_and_toc.py`` pins the completeness of this list against the rendered
    document, so a future section that forgets to register here fails rather than going quietly missing.
    """
    entries: list[tuple[int, str, str, str]] = []
    for key in blocks:
        if key == "summary":
            entries.append((1, "sec-summary", "Executive Summary", ""))
        elif key == "severity_ratings":
            # same render condition as _render_severity_ratings (empty when there are no findings), so the
            # TOC entry appears iff the section does — pinned by test_report_cover_and_toc completeness.
            if ctx.rollup and ctx.rollup.total > 0:
                entries.append((1, "sec-severity_ratings", "Severity Ratings", ""))
        elif key == "rollups":
            # Same condition as _render_rollups's render/short-circuit, so the TOC entry appears iff the
            # section does (test_report_cover_and_toc pins this completeness against the rendered doc).
            if ctx.findings_by_kind or ctx.findings_by_host:
                entries.append((1, "sec-rollups", "Findings by Vulnerability", ""))
        elif key == "findings":
            for group in () if findings_block_omitted(ctx, blocks) else ctx.groups:
                entries.append((1, _group_anchor(group), group.name, ""))
                for f in group.findings:
                    entries.append((2, f"finding-{f.id}", f.title, f.severity))
        elif key == "methodology":
            entries.append((1, "sec-methodology", _methodology_heading(ctx), ""))
            if any(c.kind == "compliance" for c in ctx.checklists):
                entries.append((1, "sec-compliance", _COMPLIANCE_HEADING, ""))
        elif key == "diagrams":
            if ctx.diagrams:
                entries.append((1, "sec-diagrams", "Attack Paths", ""))
        elif key == "chains":
            if ctx.chains:
                entries.append((1, "sec-chains", "Attack Chains", ""))
        elif key == "retest":
            if ctx.retest_closeout:
                entries.append((1, "sec-retest", "Retest Closeout", ""))
        elif key == "strategic":
            if ctx.strategic_recommendations:
                entries.append((1, "sec-strategic", "Strategic Recommendations", ""))
        elif key == "goals":
            # #470: Goals always renders (standing prose with a generated default), so it always has an
            # entry — same unconditional rule as the Executive Summary above.
            entries.append((1, "sec-goals", "Goals", ""))
        elif key == "strengths":
            # Same render condition as _render_strengths (authored-only), so the TOC entry appears iff the
            # section does.
            if ctx.strengths_text:
                entries.append((1, "sec-strengths", "Identified Strengths", ""))
        elif key == "evidence":
            if ctx.artifacts:
                entries.append((1, "sec-evidence", "Evidence", ""))
        elif key == "host_appendix":
            # Same render condition as _render_host_appendix, so the TOC entry appears iff the section
            # does (test_report_cover_and_toc pins this completeness against the rendered document).
            if ctx.findings_by_host:
                entries.append((1, "sec-host_appendix", "Host Appendix", ""))
        elif key == "activity_log":
            if ctx.activity_log:
                entries.append((1, "sec-activity_log", "Activity Log", ""))
    return entries


def _render_toc(ctx: ReportContext, blocks: tuple[str, ...]) -> str:
    """The PRINT-ONLY table of contents (ext#43): sections at level 1, each section's findings at level 2.

    No page numbers, deliberately and unavoidably: page numbers require paged-media counters
    (``target-counter()``), which Chrome's print engine does not implement — and Chrome is what renders the
    PDF here. The links are real anchors, so they are live in the PDF as well as on screen; what the printed
    contents give a reader is the document's shape and order.
    """
    entries = _toc_entries(ctx, blocks)
    if not entries:
        return ""
    items = []
    for level, anchor, label, severity in entries:
        sev = (
            f'<span class="toc-sev sev-{_esc(severity)}">{_esc(_SEV_LABELS.get(severity, severity))}</span>'
            if severity
            else ""
        )
        items.append(
            f'<li class="toc-l{level}"><a href="#{_esc(anchor)}">{_esc(label)}</a>{sev}</li>'
        )
    return (
        '<nav class="toc" id="sec-toc" aria-label="Contents">'
        '<div class="toc-cap">Contents</div>'
        f'<ol class="toc-list">{"".join(items)}</ol></nav>'
    )


def _render_block_by_key(
    key: str, ctx: ReportContext, resolver: _AssetResolver, *, blocks: tuple[str, ...] = ()
) -> str:
    """Render one top-level document block by its block key (see ``reporting.layouts``). The filter
    bar travels with the ``findings`` block so it always sits directly above the finding groups, whatever
    order the template puts them in. ``blocks`` is the template's full block list — only the ``toc`` needs
    it, because a table of contents is a statement about the whole document, and ``findings``, which is
    empty in a clean no-findings report."""
    if key == "cover":
        return _render_cover(ctx, resolver)
    if key == "toc":
        return _render_toc(ctx, blocks)
    if key == "summary":
        return _render_summary(ctx)
    if key == "severity_ratings":
        return _render_severity_ratings(ctx)
    if key == "rollups":
        return _render_rollups(ctx)
    if key == "findings":
        if findings_block_omitted(ctx, blocks):
            return ""
        return (
            f"{_render_filter_bar(ctx)}\n"
            '<div id="sec-findings"></div>\n'
            f"{_render_groups(ctx, resolver)}"
        )
    if key == "diagrams":
        return _render_diagrams(ctx)
    if key == "chains":
        return _render_chains(ctx)
    if key == "retest":
        return _render_retest_closeout(ctx)
    if key == "strategic":
        return _render_strategic_recommendations(ctx)
    if key == "goals":
        return _render_goals(ctx)
    if key == "strengths":
        return _render_strengths(ctx)
    if key == "methodology":
        return _render_methodology(ctx)
    if key == "evidence":
        return _render_evidence_appendix(ctx, resolver)
    if key == "host_appendix":
        return _render_host_appendix(ctx)
    if key == "activity_log":
        return _render_activity_appendix(ctx)
    return ""  # unknown key: templates.BLOCK_KEYS guards this; render nothing defensively


def _mode_warning(ctx: ReportContext, blocks: tuple[str, ...]) -> str:
    """Operator-only notice (#470): the no-findings mode is on, but the report carries findings rated above
    Informational. They still print in full; what does not fit is the mode. The caller puts it on the live
    preview only, never in an exported deliverable."""
    counts = ctx.rollup.counts if ctx.rollup else {}
    n = sum(c for sev, c in counts.items() if sev != "info")
    if not n or not is_no_findings_mode(blocks):
        return ""
    return (
        '<div class="no-print" role="alert" id="no-findings-warning" style="margin:16px 0;padding:12px 16px;'
        'border:1px solid var(--sev-high);border-radius:8px;">'
        f"<strong>This report uses the No findings mode, but has {n} finding{'s' if n != 1 else ''} rated "
        "above Informational.</strong> Every finding is printed below. For a report with findings, choose "
        "the Standard preset under Report Layout on the engagement page. This note is only in the "
        "preview, not in the exported report.</div>"
    )


def _render_document(
    ctx: ReportContext,
    resolver: _AssetResolver,
    *,
    layout: ReportLayout,
    theme: ResolvedTheme = _AUTO_THEME,
    engagement_url: str | None = None,
    dashboard_url: str | None = None,
    export_url: str | None = None,
    override_theme_names: tuple[str, ...] = (),
) -> str:
    # A Theme forces the palette by stamping <html data-theme>; "auto" leaves it unstamped so the report
    # follows the viewer's prefers-color-scheme (the default behavior).
    theme_attr = theme.theme.html_attr
    # ...and contributes its Token payload as a SECOND <style>, after the base sheet. It has to be a
    # separate element emitted here rather than concatenated into _CSS, because _CSS is a module-level
    # constant shared by every render — splicing per-request content into it would leak one
    # engagement's Theme into the next. See reporting/theme_css.py for why the override sits where it
    # does in the cascade (short version: the dark and print rules are 0-2-0, so 0-1-0 loses to both).
    assets = build_theme_assets(theme)
    theme_style = f"<style>{assets.css}</style>\n" if assets.css else ""
    # Render the blocks FIRST, then build the toolbar from what they produced: a section link is emitted
    # only for a block that actually put its ``id="sec-<key>"`` anchor in this document, in document
    # order. Deriving the nav from the rendered output (rather than from a fixed list, as it was until
    # ext#42) is what makes a dangling link structurally impossible — a block that renders nothing, or a
    # Layout that drops a block entirely, cannot leave a live link behind it.
    rendered = [
        (k, _render_block_by_key(k, ctx, resolver, blocks=layout.blocks)) for k in layout.blocks
    ]
    blocks = "\n".join(html for _k, html in rendered if html)
    nav_keys = tuple(k for k, html in rendered if f'id="sec-{k}"' in html)
    # ``has-cover`` lets the print sheet hide the masthead when — and only when — a cover page rendered in
    # its place (ext#43). It has to be a class the renderer stamps rather than a CSS ``:has()`` test,
    # because the masthead must keep printing for a Layout that carries no ``cover`` block: dropping it
    # unconditionally would leave such a PDF with no title anywhere.
    body_class = ' class="has-cover"' if any(k == "cover" and html for k, html in rendered) else ""
    header = _render_header(
        ctx,
        layout,
        theme,
        nav_keys=nav_keys,
        engagement_url=engagement_url,
        dashboard_url=dashboard_url,
        export_url=export_url,
        override_theme_names=override_theme_names,
        mark=assets.mark,
    )
    return (
        "<!doctype html>\n"
        f'<html lang="en"{theme_attr}>\n<head>\n<meta charset="utf-8"/>\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1"/>\n'
        f"<title>{_esc(ctx.engagement_name)} — Report</title>\n"
        f"<style>{_CSS}</style>\n{theme_style}</head>\n<body{body_class}>\n"
        f"{header}\n"
        '<main class="wrap">\n'
        # ``export_url`` is set by the live preview route alone.
        f"{_mode_warning(ctx, layout.blocks) if export_url else ''}"
        f"{blocks}\n"
        f"{_render_footer(ctx)}\n"
        "</main>\n"
        f"<script>{_JS}</script>\n"
        "</body>\n</html>\n"
    )


def _effective_layout(
    ctx: ReportContext, sel_layout: ReportLayout, *, layout: str | None, template: str | None
) -> ReportLayout:
    """Which blocks render, in what order. An explicitly-chosen preset PREVIEWS it; with none, the report's
    OWN persisted section order (``ctx.section_order``, resolved from ``ReportBoard.section_order``) is the
    truth — the same order the DOCX/PDF deliverable loops, so the HTML preview and the deliverable agree.

    A preset counts as explicitly chosen when ``?layout=`` is given (any value, incl. ``default`` — the
    switcher's "revert to Standard" preview), OR the legacy single-axis ``?template=`` resolved to a
    NON-default layout (``template=compliance``). ``template=dark`` selects only a theme, leaves the layout
    default, and so is NOT a layout choice — the report's own order stands. A report with no saved order has
    ``ctx.section_order`` defaulted to the standard order, so no selection is byte-identical to the old
    default-preset behaviour.
    """
    explicit = bool(layout) or (bool(template) and sel_layout.name != DEFAULT_LAYOUT)
    if explicit:
        return sel_layout
    return ReportLayout("custom", "This report", tuple(ctx.section_order))


def render_report_html(
    ctx: ReportContext,
    *,
    inline_assets: bool = False,
    artifact_bytes: ArtifactBytes | None = None,
    engagement_url: str | None = None,
    dashboard_url: str | None = None,
    export_url: str | None = None,
    layout: str | None = None,
    theme: str | None = None,
    template: str | None = None,
    override_lookup: OverrideLookup | None = None,
    override_theme_names: tuple[str, ...] = (),
    resolved_theme: ResolvedTheme | None = None,
) -> str:
    """Render a full, self-contained HTML report for ``ctx``.

    ``resolved_theme`` is a Delivery Snapshot thawed from the Engagement (ext#106): when present it is
    rendered verbatim and the ``theme``/``override_lookup`` resolution is bypassed, so a delivered
    report keeps its frozen branding regardless of what the Theme name would resolve to now.

    ``inline_assets=True`` embeds evidence-gallery + inline-content IMAGES as ``data:`` URIs via the
    ``artifact_bytes(storage_path) -> bytes`` callback, so the returned document has zero external
    dependencies. With the default ``inline_assets=False`` (or a missing/failing ``artifact_bytes``),
    assets degrade gracefully to a "not embedded" placeholder rather than a broken reference — and so do a
    non-image artifact and anything over the inlining budget even when ``inline_assets=True``
    (``_MAX_INLINE_ASSET_BYTES`` / ``_MAX_INLINE_TOTAL_BYTES``: this document is a client deliverable held
    whole in one string, so it does not carry raw working material or grow without bound). Use
    :func:`export_zip` to deliver non-image assets as real files.

    ``engagement_url``/``dashboard_url`` (both optional) render a small nav bar (``<nav
    class="report-nav no-print">``, hidden from print/PDF output) linking back to the engagement board
    and the Scribble dashboard -- the report -> app cross-links half of D3 nav (the app -> report
    direction lives in ``scribble/templates/scribble/engagement.html``'s ``View Report`` button).
    Callers with no request/app context (e.g. tests, standalone rendering) simply omit them and get the
    same header as before nav links existed.

    ``layout`` selects which blocks render and in what order; ``theme`` selects the palette. They are
    independent — any Layout renders under any Theme. ``template`` is the pre-#100 single-axis parameter,
    still honoured for bookmarked report URLs; see ``reporting/selection.py`` for the precedence rules.
    """
    resolver = _AssetResolver("inline" if inline_assets else "none", artifact_bytes)
    sel_layout, sel_theme = resolve_selection(
        layout=layout, theme=theme, template=template, override_lookup=override_lookup,
        resolved_theme=resolved_theme,
    )
    return _render_document(
        ctx, resolver, theme=sel_theme,
        layout=_effective_layout(ctx, sel_layout, layout=layout, template=template),
        engagement_url=engagement_url, dashboard_url=dashboard_url, export_url=export_url,
        override_theme_names=override_theme_names,
    )


def export_zip(
    ctx: ReportContext,
    artifact_bytes: ArtifactBytes | None,
    *,
    layout: str | None = None,
    theme: str | None = None,
    template: str | None = None,
    override_lookup: OverrideLookup | None = None,
    loot: Iterable[tuple[str, bytes]] | None = None,
    resolved_theme: ResolvedTheme | None = None,
) -> bytes:
    """Build a ZIP of ``report.html`` (assets externalized to ``artifacts/<name>``) + the referenced
    ``artifacts/`` files, for delivery without one giant inlined HTML file (PLAN.md §7).

    ``loot`` is an optional lazy iterable of ``(arcname, bytes)`` — the engagement's RAW scan-tool output
    (nmap/winpeas/sslyze/…) streamed straight from the object store, written under ``loot/``. The report's
    own attached evidence is ``artifacts/``; this is everything the tools produced, so the bundle is the
    whole engagement, not just what a finding cited. The route supplies it (it holds the host objects seam
    + the actor); ``None`` omits it (e.g. the exporter used with no host)."""
    resolver = _AssetResolver("zip", artifact_bytes)
    sel_layout, sel_theme = resolve_selection(
        layout=layout, theme=theme, template=template, override_lookup=override_lookup,
        resolved_theme=resolved_theme,
    )
    html_doc = _render_document(
        ctx, resolver, theme=sel_theme,
        layout=_effective_layout(ctx, sel_layout, layout=layout, template=template),
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("report.html", html_doc)
        for name, storage_path in resolver.manifest.items():
            if not artifact_bytes:
                continue
            try:
                data = artifact_bytes(storage_path)
            except Exception:
                data = None
            if data:
                zf.writestr(f"artifacts/{name}", data)
        for arcname, data in (loot or ()):
            if data is not None:
                zf.writestr(f"loot/{arcname}", data)
    return buf.getvalue()


_CSS = """
/* Scribble report — modern light-first deliverable (Phase 1 redesign).
   Token-driven: light default + dark on-screen theme + print block. Every class hook the
   render functions emit is styled here, plus new widgets (topbar, masthead, sevbar, index). */
:root {
  --bg: #f6f8fa; --surface: #ffffff; --surface-2: #eff3f6;
  --ink: #131b24; --ink-2: #3d4b59; --muted: #6b7a89;
  --line: #e3e8ed; --line-2: #cbd4dd;
  --accent: #0f7a52; --accent-ink: #0a5b3d; --accent-wash: #e7f3ed;
  --sev-critical: #b3261e; --sev-high: #c2410c; --sev-medium: #a16207;
  --sev-low: #1d6fa5; --sev-info: #64748b;
  --radius: 8px; --measure: 72ch; --maxw: 1080px;
  /* Type stacks as tokens so a Theme can set them (reporting/tokens.py's FONT_TOKENS). These
     three values are byte-identical to the stacks that were hardcoded at the call sites below,
     so introducing them changed nothing visually — but until they existed, a Theme declaring
     `font-body` was setting a variable that nothing read. --font-display is new in the sense
     that no site had a separate heading stack: it defaults to the body stack, and exists so a
     brand with a distinct display face (Synoptek pairs Heebo with Montserrat for its all-caps
     alt-headings) has somewhere to put it. */
  --font-body: system-ui, -apple-system, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
  --font-display: system-ui, -apple-system, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
  --font-mono: ui-monospace, "SF Mono", "JetBrains Mono", Menlo, Consolas, monospace;
}
:root:not([data-theme="light"]) {
  @media (prefers-color-scheme: dark) {
    --bg: #0b1016; --surface: #131c25; --surface-2: #0e161e;
    --ink: #e7eef5; --ink-2: #b6c4d2; --muted: #8698a8;
    --line: #23303d; --line-2: #35485b;
    --accent: #2bb283; --accent-ink: #7ee0bc; --accent-wash: #0f2a20;
    --sev-critical: #ef5a4f; --sev-high: #ef8a44; --sev-medium: #d9a63e;
    --sev-low: #56a6da; --sev-info: #93a3b4;
  }
}
:root[data-theme="dark"] {
  --bg: #0b1016; --surface: #131c25; --surface-2: #0e161e;
  --ink: #e7eef5; --ink-2: #b6c4d2; --muted: #8698a8;
  --line: #23303d; --line-2: #35485b;
  --accent: #2bb283; --accent-ink: #7ee0bc; --accent-wash: #0f2a20;
  --sev-critical: #ef5a4f; --sev-high: #ef8a44; --sev-medium: #d9a63e;
  --sev-low: #56a6da; --sev-info: #93a3b4;
}

* { box-sizing: border-box; }
html { scroll-behavior: smooth; }
body {
  margin: 0; background: var(--bg); color: var(--ink);
  font-family: var(--font-body);
  font-size: 15px; line-height: 1.6;
  -webkit-font-smoothing: antialiased; text-rendering: optimizeLegibility;
}
.wrap { max-width: var(--maxw); margin: 0 auto; padding: 0 28px; }
h1, h2, h3 { margin: 0 0 4px; text-wrap: balance; letter-spacing: -0.01em; }
a { color: var(--accent-ink); text-underline-offset: 2px; }
.muted { color: var(--muted); }
.mono {
  font-family: var(--font-mono);
  font-variant-numeric: tabular-nums;
}
.tnum { font-variant-numeric: tabular-nums; }

/* sticky command bar */
.topbar {
  position: sticky; top: 0; z-index: 50;
  background: color-mix(in srgb, var(--surface) 86%, transparent);
  backdrop-filter: saturate(1.4) blur(8px); border-bottom: 1px solid var(--line);
}
/* The bar now carries back-links AND section jumps AND the actions, which together can exceed the
   1080px measure — so it WRAPS instead of clipping. (It did clip: the back-to-engagement link and the
   Methodology jump were cut mid-word at a 1500px viewport once the back-links moved in here.) Each group is
   flex: 0 0 auto so a squeeze pushes a whole group to the next line rather than breaking a label. */
.topbar .wrap {
  display: flex; align-items: center; gap: 8px 16px; min-height: 52px; padding-top: 7px;
  padding-bottom: 7px; flex-wrap: wrap;
}
.tb-brand, .report-nav, .tb-sections, .tb-actions { flex: 0 0 auto; }
.tb-brand { font-weight: 700; font-size: 14px; display: flex; gap: 8px; align-items: center; }
.tb-mark { width: 9px; height: 18px; border-radius: 2px; background: var(--accent); }
.topbar nav { display: flex; gap: 2px; overflow-x: auto; }
.topbar nav a {
  font-size: 13px; font-weight: 550; color: var(--ink-2); text-decoration: none;
  padding: 6px 9px; border-radius: 6px; white-space: nowrap;
}
.topbar nav a:hover { background: var(--surface-2); color: var(--ink); }
.tb-actions { margin-left: auto; display: flex; gap: 8px; align-items: center; }
.tmpl-switch { display: inline-flex; align-items: center; gap: 6px; font-size: 12px; color: var(--muted); }
.tmpl-switch select {
  font-family: inherit; font-size: 12.5px; color: var(--ink); background: var(--surface);
  border: 1px solid var(--line-2); border-radius: 6px; padding: 5px 8px; cursor: pointer;
}
.btn {
  display: inline-flex; align-items: center; gap: 6px; font-family: inherit;
  font-size: 13px; font-weight: 650; cursor: pointer; border-radius: 7px;
  padding: 7px 13px; border: 1px solid transparent; white-space: nowrap;
}
.btn.primary { background: var(--accent); color: #fff; }
.btn.primary:hover { background: var(--accent-ink); }
.btn.ghost { background: transparent; color: var(--ink-2); border-color: var(--line-2); }
.btn.ghost:hover { border-color: var(--accent); color: var(--ink); }
.btn.is-loading { pointer-events: none; opacity: 0.65; }
.dl-spin {
  display: inline-block; width: 0.9em; height: 0.9em; border: 2px solid currentColor;
  border-right-color: transparent; border-radius: 50%; animation: dl-rot 0.6s linear infinite;
  vertical-align: -0.1em;
}
@keyframes dl-rot { to { transform: rotate(360deg); } }

/* masthead (flat, no gradient) */
.masthead { border-bottom: 1px solid var(--line); padding: 44px 0 30px; }
.masthead .row {
  display: flex; justify-content: space-between; align-items: flex-end; gap: 24px; flex-wrap: wrap;
}
/* Back-links: a toolbar slot (see _render_header / ext#45), ruled off from the section jumps beside
   them so "leave the report" and "jump within it" don't read as one undifferentiated row of links. */
.report-nav {
  display: flex; gap: 2px; align-items: center; font-size: 13px; font-weight: 600;
  padding-right: 10px; border-right: 1px solid var(--line);
}
.report-nav a { white-space: nowrap; }
.eyebrow {
  font-family: var(--font-display);
  font-size: 12px; font-weight: 700; letter-spacing: .13em;
  text-transform: uppercase; color: var(--accent-ink);
}
.masthead h1 { font-size: 32px; line-height: 1.1; font-weight: 720; margin-top: 6px; }
/* A Theme's Mark. Height-capped rather than width-capped because a lockup is wider than it is
   tall and its aspect ratio must not be touched -- the brand books that supply these are explicit
   that the mark is not to be redrawn or re-proportioned. `print-color-adjust: exact` because a
   logo dropped by the print dialog's default "background graphics: off" leaves a blank gap where
   the client expects the issuing firm's identity. */
.brand-mark { margin-bottom: 14px; }
.brand-mark svg, .brand-mark img {
  height: 34px; width: auto; max-width: 260px; display: block;
  print-color-adjust: exact; -webkit-print-color-adjust: exact;
}
.masthead .sub {
  color: var(--muted); font-size: 15px; margin-top: 8px;
  display: flex; gap: 8px 16px; flex-wrap: wrap;
}
.masthead .sub .dot { color: var(--line-2); }
.confidential {
  font-size: 11px; font-weight: 700; letter-spacing: .1em; text-transform: uppercase;
  color: var(--sev-critical);
  border: 1px solid color-mix(in srgb, var(--sev-critical) 40%, transparent);
  background: color-mix(in srgb, var(--sev-critical) 8%, transparent);
  border-radius: 5px; padding: 5px 11px; white-space: nowrap;
}
.toolbar { margin-top: 16px; display: flex; gap: 8px; flex-wrap: wrap; }

/* cover page + table of contents — PRINT ONLY (see reporting/layouts.py). Hidden here in the base
   sheet rather than inside an `@media screen` block so they stay hidden under every non-print medium,
   and shown again only in the `@media print` block at the foot of this sheet. */
.cover, .toc { display: none; }
.cover-eyebrow {
  font-size: 12px; font-weight: 700; letter-spacing: .14em; text-transform: uppercase;
  color: var(--accent-ink);
}
.cover-title {
  font-size: 40pt; line-height: 1.08; font-weight: 720; letter-spacing: -0.02em; margin-top: 10px;
}
.cover-kind { margin-top: 10px; font-size: 15pt; color: var(--ink-2); }
/* Ruled with BORDERS, not with the container-background-through-a-1px-gap trick `.metrics` uses: a border
   is painted even with "Background graphics" off, so the cover's fact table needs no `print-color-adjust`
   entry to survive the print dialog's default (see the @media print note on meaningful fills). */
.cover-facts {
  margin: 0; display: grid; grid-template-columns: 1fr 1fr; column-gap: 24px;
  border-bottom: 1px solid var(--line);
}
.cover-fact { border-top: 1px solid var(--line); padding: 9px 2px; }
.cover-fact dt {
  font-size: 9pt; letter-spacing: .06em; text-transform: uppercase; color: var(--muted); font-weight: 700;
}
.cover-fact dd { margin: 3px 0 0; font-size: 12pt; font-weight: 600; word-break: break-word; }
.cover-foot { border-top: 2px solid var(--sev-critical); padding-top: 12px; }
.cover-badge {
  display: inline-block; font-size: 10pt; font-weight: 700; letter-spacing: .12em; text-transform: uppercase;
  color: var(--sev-critical); border: 1px solid var(--sev-critical); border-radius: 4px; padding: 4px 12px;
}
.cover-handling { margin: 10px 0 0; font-size: 10pt; color: var(--ink-2); max-width: 78ch; }
.toc-cap {
  font-size: 13px; font-weight: 700; letter-spacing: .06em; text-transform: uppercase;
  color: var(--ink-2); border-bottom: 1px solid var(--line); padding-bottom: 8px; margin-bottom: 10px;
}
.toc-list { list-style: none; margin: 0; padding: 0; }
.toc-list li { display: flex; align-items: baseline; gap: 10px; padding: 3px 0; }
.toc-list a { color: var(--ink); text-decoration: none; }
.toc-list li.toc-l1 { font-weight: 650; font-size: 12pt; margin-top: 8px; }
.toc-list li.toc-l2 { padding-left: 22px; font-size: 10.5pt; }
.toc-l2 a { color: var(--ink-2); }
.toc-sev {
  margin-left: auto; font-size: 8.5pt; font-weight: 700; letter-spacing: .04em; text-transform: uppercase;
}
.toc-sev.sev-critical { color: var(--sev-critical); }
.toc-sev.sev-high { color: var(--sev-high); }
.toc-sev.sev-medium { color: var(--sev-medium); }
.toc-sev.sev-low { color: var(--sev-low); }
.toc-sev.sev-info { color: var(--sev-info); }

/* sections */
main.wrap { padding-bottom: 72px; }
section.sec { padding-top: 34px; scroll-margin-top: 64px; }
.sec-h {
  font-family: var(--font-display);
  font-size: 15px; font-weight: 700; letter-spacing: .04em; text-transform: uppercase;
  color: var(--ink-2); margin: 0 0 18px; padding-bottom: 10px; border-bottom: 1px solid var(--line);
  display: flex; align-items: center; gap: 10px; cursor: pointer; user-select: none;
}
.sec-h:hover { color: var(--ink); }
.sec-h .chev { font-size: 11px; color: var(--accent); transition: transform .15s ease; }
.sec-h .count {
  margin-left: auto; font-size: 13px; color: var(--muted);
  font-weight: 500; text-transform: none; letter-spacing: 0;
}
.sec.collapsed .sec-h { margin-bottom: 0; }
.sec.collapsed .sec-h .chev { transform: rotate(-90deg); }
.sec.collapsed .sec-body { display: none; }
.swatch { display: inline-block; width: 10px; height: 10px; border-radius: 3px; }

/* risk banner (verdict card) */
.risk {
  display: grid; grid-template-columns: auto 1fr; gap: 20px; align-items: center; margin: 4px 0 18px;
  background: var(--surface); border: 1px solid var(--line); border-left: 4px solid var(--sev-info);
  border-radius: var(--radius); padding: 18px 22px;
}
.risk .rating { text-align: center; padding-right: 20px; border-right: 1px solid var(--line); }
.risk .rating .label {
  font-size: 10px; letter-spacing: .12em; text-transform: uppercase; color: var(--muted);
}
.risk .rating .level {
  font-size: 25px; font-weight: 800; letter-spacing: -0.02em; line-height: 1.1; margin-top: 4px;
}
.risk .narr { color: var(--ink-2); font-size: 14.5px; line-height: 1.6; max-width: 66ch; }
.risk-critical { border-left-color: var(--sev-critical); }
.risk-critical .level { color: var(--sev-critical); }
.risk-high { border-left-color: var(--sev-high); }
.risk-high .level { color: var(--sev-high); }
.risk-medium { border-left-color: var(--sev-medium); }
.risk-medium .level { color: var(--sev-medium); }
.risk-low { border-left-color: var(--sev-low); }
.risk-low .level { color: var(--sev-low); }
.risk-info { border-left-color: var(--sev-info); }
.risk-info .level { color: var(--sev-info); }
.risk-clean { border-left-color: var(--accent); }
.risk-clean .level { color: var(--accent-ink); }
/* lotek#620: assessor-adjusted overall-risk override -- marker + computed band + rationale */
.risk .rating .level .risk-adjusted {
  display: inline-block; font-size: 10px; font-weight: 700; letter-spacing: .04em;
  text-transform: uppercase; color: var(--muted); vertical-align: middle; margin-left: 6px;
}
.risk .risk-computed { font-size: 11px; color: var(--muted); margin-top: 4px; }
.risk .risk-rationale {
  grid-column: 1 / -1; border-top: 1px dashed var(--line); margin-top: 6px; padding-top: 10px;
}
.risk .risk-rationale-h {
  font-size: 10px; letter-spacing: .12em; text-transform: uppercase; color: var(--muted); margin-bottom: 3px;
}
.risk .risk-rationale-b { color: var(--ink-2); font-size: 13.5px; line-height: 1.55; max-width: 80ch; }

.summary-narrative {
  color: var(--ink); font-size: 15px; line-height: 1.6; margin: 2px 0 18px; max-width: var(--measure);
}

/* front matter at the head of the executive summary — see _render_front_matter. (Wording kept clear of
   the section headings themselves: this stylesheet ships inside the document, so a phrase repeated here
   is a false positive for anything grepping the rendered HTML for that prose.) */
.frontmatter { max-width: var(--measure); margin-bottom: 22px; }
.fm-block + .fm-block { margin-top: 18px; }
.fm-block h3 {
  font-size: 12px; letter-spacing: .07em; text-transform: uppercase;
  color: var(--accent-ink); font-weight: 700; margin-bottom: 6px;
}
.fm-lead { color: var(--ink); font-size: 15px; margin: 0; }
.fm-limits { margin: 0; padding-left: 20px; color: var(--ink-2); font-size: 14.5px; }
.fm-limits li { margin: 4px 0; }

/* what the severity ratings mean, under the bar that uses them */
.sev-defs { margin: 18px 0 8px; max-width: var(--measure); }
.sev-defs .cap {
  font-size: 12px; letter-spacing: .04em; text-transform: uppercase;
  color: var(--muted); font-weight: 600; margin-bottom: 8px;
}
.sd-row { display: flex; gap: 10px; align-items: baseline; padding: 4px 0; }
.sd-row .sev-tag { flex: 0 0 auto; min-width: 78px; justify-content: center; }
.sd-text { color: var(--ink-2); font-size: 14px; }

/* severity distribution bar (the one chart) */
.sevbar-wrap { margin: 20px 0 8px; }
.sevbar-head {
  display: flex; justify-content: space-between; align-items: baseline; margin-bottom: 8px;
}
.sevbar-head .t {
  font-size: 12px; letter-spacing: .04em; text-transform: uppercase; color: var(--muted); font-weight: 600;
}
.sevbar-head .total { font-size: 13px; color: var(--ink-2); }
.sevbar-head .total b { font-weight: 800; font-size: 15px; }
.sevbar {
  display: flex; height: 32px; border-radius: 6px; overflow: hidden; border: 1px solid var(--line);
}
.sevbar .seg {
  display: flex; align-items: center; justify-content: center; min-width: 28px;
  color: #fff; font-size: 12.5px; font-weight: 700; font-variant-numeric: tabular-nums;
}
.sevbar .seg.sev-critical { background: var(--sev-critical); }
.sevbar .seg.sev-high { background: var(--sev-high); }
.sevbar .seg.sev-medium { background: var(--sev-medium); }
.sevbar .seg.sev-low { background: var(--sev-low); }
.sevbar .seg.sev-info { background: var(--sev-info); }
.sevlegend { display: flex; gap: 8px 18px; flex-wrap: wrap; margin-top: 10px; }
.sevlegend .item { display: flex; align-items: center; gap: 7px; font-size: 12.5px; color: var(--ink-2); }
.sevlegend .sw { width: 10px; height: 10px; border-radius: 2px; }
.sevlegend b { font-variant-numeric: tabular-nums; }

/* metrics row */
.metrics {
  display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 1px;
  background: var(--line); border: 1px solid var(--line); border-radius: var(--radius);
  overflow: hidden; margin-top: 6px;
}
.metric { background: var(--surface); padding: 12px 15px; }
.metric .k { font-size: 11px; letter-spacing: .05em; text-transform: uppercase; color: var(--muted); }
.metric .v {
  font-size: 16px; font-weight: 700; margin-top: 3px; letter-spacing: -0.01em; word-break: break-word;
}

/* findings-at-a-glance index */
.index-wrap { margin-top: 24px; }
.index-wrap .cap {
  font-size: 12px; letter-spacing: .04em; text-transform: uppercase;
  color: var(--muted); font-weight: 600; margin-bottom: 8px;
}
table.index { width: 100%; border-collapse: collapse; font-size: 14px; }
table.index thead th {
  text-align: left; font-size: 11px; letter-spacing: .05em; text-transform: uppercase;
  color: var(--muted); font-weight: 600; padding: 7px 10px; border-bottom: 1px solid var(--line-2);
}
table.index tbody td { padding: 9px 10px; border-bottom: 1px solid var(--line); vertical-align: middle; }
table.index tbody tr:hover { background: var(--surface-2); }
table.index td.ix-sev { width: 96px; white-space: nowrap; }
table.index td.ix-title a { color: var(--ink); text-decoration: none; font-weight: 550; }
table.index td.ix-title a:hover { color: var(--accent-ink); text-decoration: underline; }
table.index td.ix-host { color: var(--muted); white-space: nowrap; }
table.index td.ix-cvss {
  text-align: right; white-space: nowrap; font-weight: 650; font-variant-numeric: tabular-nums;
}

/* severity tag + badge (tinted, not saturated pill) */
.sev-tag, .sev-badge {
  display: inline-flex; align-items: center; gap: 6px; font-size: 11.5px; font-weight: 700;
  letter-spacing: .02em; padding: 2px 9px; border-radius: 5px; border: 1px solid transparent;
  text-transform: uppercase;
}
.sev-tag.sev-critical, .sev-badge.sev-critical {
  color: var(--sev-critical);
  background: color-mix(in srgb, var(--sev-critical) 11%, transparent);
  border-color: color-mix(in srgb, var(--sev-critical) 26%, transparent);
}
.sev-tag.sev-high, .sev-badge.sev-high {
  color: var(--sev-high);
  background: color-mix(in srgb, var(--sev-high) 12%, transparent);
  border-color: color-mix(in srgb, var(--sev-high) 26%, transparent);
}
.sev-tag.sev-medium, .sev-badge.sev-medium {
  color: var(--sev-medium);
  background: color-mix(in srgb, var(--sev-medium) 13%, transparent);
  border-color: color-mix(in srgb, var(--sev-medium) 28%, transparent);
}
.sev-tag.sev-low, .sev-badge.sev-low {
  color: var(--sev-low);
  background: color-mix(in srgb, var(--sev-low) 12%, transparent);
  border-color: color-mix(in srgb, var(--sev-low) 26%, transparent);
}
.sev-tag.sev-info, .sev-badge.sev-info {
  color: var(--sev-info);
  background: color-mix(in srgb, var(--sev-info) 13%, transparent);
  border-color: color-mix(in srgb, var(--sev-info) 28%, transparent);
}

/* report disposition (lotek#618): the finding's status, as a quieter sibling of the severity badge.
   Deliberately NOT severity-coloured -- a status is a statement about handling, not about risk, and
   borrowing the severity palette would read as a second severity. Only `--muted`/`--sev-low` tokens,
   so it inherits every theme rather than pinning a colour. */
.status-badge {
  display: inline-flex; align-items: center; font-size: 11px; font-weight: 650;
  letter-spacing: .02em; padding: 2px 8px; border-radius: 5px;
  color: var(--muted); background: color-mix(in srgb, var(--muted) 9%, transparent);
  border: 1px solid color-mix(in srgb, var(--muted) 22%, transparent);
}
.status-badge.st-remediated {
  color: var(--sev-low);
  background: color-mix(in srgb, var(--sev-low) 10%, transparent);
  border-color: color-mix(in srgb, var(--sev-low) 24%, transparent);
}
table.index td.ix-status { color: var(--muted); white-space: nowrap; font-size: 13px; }
table.index td.ix-status.st-remediated { color: var(--sev-low); font-weight: 600; }

/* filters */
.filters { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin: 8px 0 18px; }
.filters input[type=search] {
  background: var(--surface); border: 1px solid var(--line-2); border-radius: 7px; color: var(--ink);
  padding: 8px 11px; font-size: 13px; min-width: 240px; flex: 1 1 240px; font-family: inherit;
}
.filters input[type=search]::placeholder { color: var(--muted); }
.chip-toggle {
  cursor: pointer; user-select: none; border: 1px solid var(--line-2); border-radius: 6px;
  padding: 5px 11px; font-size: 11.5px; font-weight: 700; letter-spacing: .02em;
  text-transform: uppercase; color: var(--muted); opacity: .55;
}
.chip-toggle.on { opacity: 1; }
.chip-toggle.sev-critical.on {
  color: var(--sev-critical); border-color: color-mix(in srgb, var(--sev-critical) 45%, transparent);
}
.chip-toggle.sev-high.on {
  color: var(--sev-high); border-color: color-mix(in srgb, var(--sev-high) 45%, transparent);
}
.chip-toggle.sev-medium.on {
  color: var(--sev-medium); border-color: color-mix(in srgb, var(--sev-medium) 45%, transparent);
}
.chip-toggle.sev-low.on {
  color: var(--sev-low); border-color: color-mix(in srgb, var(--sev-low) 45%, transparent);
}
.chip-toggle.sev-info.on {
  color: var(--sev-info); border-color: color-mix(in srgb, var(--sev-info) 45%, transparent);
}
.sort-toggle { font-size: 12px; color: var(--muted); display: flex; align-items: center; gap: 5px; }
.filter-count { font-size: 12.5px; color: var(--muted); margin-left: auto; }

/* finding cards */
.findings-list { display: flex; flex-direction: column; gap: 14px; }
.finding {
  background: var(--surface); border: 1px solid var(--line); border-left: 3px solid var(--line-2);
  border-radius: var(--radius); padding: 16px 18px 18px;
}
.finding.sev-critical { border-left-color: var(--sev-critical); }
.finding.sev-high { border-left-color: var(--sev-high); }
.finding.sev-medium { border-left-color: var(--sev-medium); }
.finding.sev-low { border-left-color: var(--sev-low); }
.finding.sev-info { border-left-color: var(--sev-info); }
.finding.filtered-out { display: none; }
.finding-head {
  display: flex; justify-content: space-between; align-items: flex-start; gap: 12px; flex-wrap: wrap;
}
.finding h3 { font-size: 16px; font-weight: 680; line-height: 1.3; }
.finding-badges { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
.finding-meta { display: flex; flex-wrap: wrap; gap: 6px 8px; margin: 11px 0 4px; }
.chip {
  display: inline-flex; align-items: center; gap: 5px; font-size: 12px; color: var(--ink-2);
  background: var(--surface-2); border: 1px solid var(--line); border-radius: 5px; padding: 3px 9px;
}
.chip.cvss { color: var(--ink); font-weight: 650; font-variant-numeric: tabular-nums; }
/* #625 metadata chips + #624 references. a { } chip keeps the neutral .chip base; KEV is the one that
   earns emphasis (a known-exploited flag is the point of the chip). */
.chip.cwe a, .chip.cve a, a.chip.cwe, a.chip.cve { color: inherit; text-decoration: none; }
a.chip.cwe:hover, a.chip.cve:hover { text-decoration: underline; }
.chip.kev {
  color: #fff; background: var(--sev-critical, #b42318); border-color: transparent; font-weight: 700;
}
.chip.epss { font-variant-numeric: tabular-nums; }
/* LOT-48/7 chain provenance citations: a muted "Sources:" line of neutral chips under the summary, plus
   per-step chips. Soft refs (not report findings), so they stay neutral — no link affordance. */
.chain-provenance { margin: 6px 0 2px; display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }
.chain-cite-label { font-size: 12px; color: var(--muted); }
.chain-step-cite { display: inline-flex; flex-wrap: wrap; gap: 5px; margin-left: 8px; }
.chip.cite-finding, .chip.cite-rule { font-size: 11px; font-variant-numeric: tabular-nums; }
/* ext#248 chain-quality badge beside the chain title, and the copy-pasteable command appendix. The badge
   colours track the severity scale (worked=good → failed=critical); untested stays neutral/muted. */
.chip.chain-status { font-size: 11px; font-weight: 700; vertical-align: middle; }
.chip.chain-status-worked { color: #fff; background: var(--sev-low, #2e7d32); border-color: transparent; }
.chip.chain-status-valid { color: #fff; background: var(--sev-medium, #b58b00); border-color: transparent; }
.chip.chain-status-partially_worked {
  color: #fff; background: var(--sev-high, #c15700); border-color: transparent;
}
.chip.chain-status-failed {
  color: #fff; background: var(--sev-critical, #b42318); border-color: transparent;
}
.chip.chain-status-untested { color: var(--muted); }
.chain-commands { margin: 8px 0 2px; }
.chain-commands-label { font-size: 12px; color: var(--muted); font-weight: 650; margin: 0 0 4px; }
.chain-commands pre {
  margin: 0; padding: 10px 12px; background: var(--surface-2); border: 1px solid var(--line);
  border-radius: 6px; overflow-x: auto; white-space: pre-wrap; word-break: break-word;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 12.5px; line-height: 1.5;
}
.ref-list { margin: 0; padding-left: 18px; }
.ref-list li { margin: 2px 0; }
table.index td.ix-cwe, table.index td.ix-cve {
  color: var(--muted); white-space: nowrap; font-size: 13px; font-variant-numeric: tabular-nums;
}
.ix-kev {
  display: inline-block; margin-left: 4px; font-size: 10px; font-weight: 700; padding: 0 4px;
  border-radius: 3px; color: #fff; background: var(--sev-critical, #b42318);
}
.finding-body { max-width: var(--measure); }
.finding-body .block { margin-top: 14px; }
.finding-body .block-label {
  font-size: 11px; letter-spacing: .07em; text-transform: uppercase;
  color: var(--accent-ink); font-weight: 700; margin-bottom: 5px;
}
.finding-body .block-body { color: var(--ink-2); font-size: 14.5px; }
.finding-body .block-body p { margin: 4px 0; }
.finding-body .block-body img { max-width: 100%; border-radius: 6px; }
.finding-body .block-body pre {
  background: var(--surface-2); border: 1px solid var(--line); border-radius: 6px;
  padding: 10px 12px; font-size: 12.5px; max-height: 24em; overflow-y: auto;
  /* WRAP long lines (a request URL / curl PoC is one very long token) instead of scrolling
     horizontally -- horizontal overflow is invisibly truncated when the report prints to PDF. */
  white-space: pre-wrap; overflow-wrap: anywhere; word-break: break-word;
}
.finding-body .block-body code {
  font-family: var(--font-mono); font-size: 13px;
}
.empty { color: var(--muted); font-style: italic; }
/* LOT-63: a template tag that never resolved — an unknown variable, or a known one left unpopulated —
   is highlighted yellow so a missing client name (or any gap) is impossible to miss before the report ships.
   Dark ink is forced regardless of theme so the token stays legible on the yellow fill, and
   print-color-adjust:exact carries the fill onto paper/PDF even when "Background graphics" is off. */
.unresolved-var {
  background: #ffff00; color: #131b24;
  padding: 0 2px; border-radius: 2px;
  box-decoration-break: clone; -webkit-box-decoration-break: clone;
  print-color-adjust: exact; -webkit-print-color-adjust: exact;
}
.finding-body .asset-list {
  margin: 4px 0 0; padding-left: 18px;
  /* A fleet vuln can affect dozens of hosts — flow them into balanced ~14em columns instead of one tall
     stack, so 50 assets are a compact grid, not a full page (the original over-tall complaint). */
  columns: 14em; column-gap: 24px;
}
.finding-body .asset-list li {
  margin: 3px 0; font-family: var(--font-mono);
  font-size: 13px; font-variant-numeric: tabular-nums;
  break-inside: avoid;
}
@media print { .finding-body .asset-list { columns: 3; } }
.finding-body .block.recommendations .block-label { color: var(--accent-ink); }

/* children (affected hosts) */
.children {
  margin-top: 14px; border: 1px solid var(--line); border-radius: 7px;
  background: var(--surface-2); overflow: hidden;
}
.children summary {
  cursor: pointer; user-select: none; padding: 9px 13px; font-size: 12px; font-weight: 700;
  letter-spacing: .03em; text-transform: uppercase; color: var(--ink-2);
}
.children summary:hover { color: var(--ink); }
.children-table { width: 100%; border-collapse: collapse; font-size: 13.5px; }
.children-table th, .children-table td {
  padding: 7px 13px; border-top: 1px solid var(--line); text-align: left; vertical-align: top;
}
/* Activity Log appendix (lotek#442) — a plain timestamped table, same visual language as the
   children-table above. */
.act-table { width: 100%; border-collapse: collapse; font-size: 13.5px; }
.act-table th, .act-table td {
  padding: 7px 13px; border-top: 1px solid var(--line); text-align: left; vertical-align: top;
}
.act-table th {
  color: var(--muted); font-weight: 600; font-size: 11px; text-transform: uppercase; letter-spacing: .04em;
}
.act-table td.act-ts {
  white-space: nowrap; color: var(--muted); font-family: var(--font-mono);
}
.act-table td.act-kind { white-space: nowrap; color: var(--muted); text-transform: capitalize; }
.children-table th {
  color: var(--muted); font-weight: 600; font-size: 11px; text-transform: uppercase; letter-spacing: .04em;
}
.children-table td.child-host {
  white-space: nowrap; font-weight: 600; font-family: var(--font-mono);
}
.children-table td.child-evidence { color: var(--muted); }
.children-table td.child-evidence .child-facts { margin-bottom: 6px; }
/* A child instance's evidence gallery lives inside a table cell — tighter grid + shorter thumbs than the
   full-width per-finding gallery, so a per-host screenshot fits the row it belongs to. */
.children-table td.child-evidence .evidence { margin-top: 0; }
.children-table td.child-evidence .evidence-grid {
  grid-template-columns: repeat(auto-fill, minmax(120px, 1fr)); gap: 8px;
}
.children-table td.child-evidence .evidence-item img { height: 92px; }

/* evidence gallery */
.evidence { margin-top: 16px; }
.evidence-label {
  font-size: 11px; letter-spacing: .06em; text-transform: uppercase;
  color: var(--muted); font-weight: 600; margin-bottom: 8px;
}
/* BUG-1 (ext#75): evidence images inline at a READABLE size, not a cropped 128px thumbnail — a
   screenshot is the core of a pentest deliverable and must be legible in the report itself. Single
   column so each image + caption stands on its own; natural size capped to the content column
   (<=680px wide) and by height (<=860px) so a portrait shot can't dominate a page; width/height:auto
   so a small test tile is never upscaled/blurred. Full detail via the existing #ev-<id> lightbox
   (cursor: zoom-in advertises it). The compact child-evidence grid override below is left intact. */
.evidence-grid { display: grid; gap: 14px; grid-template-columns: 1fr; }
.evidence-item {
  border: 1px solid var(--line); border-radius: 7px; overflow: hidden;
  background: var(--surface-2); margin: 0; width: fit-content; max-width: 100%;
}
.evidence-item img {
  display: block; width: auto; height: auto; max-width: min(100%, 680px); max-height: 860px;
  object-fit: contain; background: var(--surface-2); cursor: zoom-in;
}
.evidence-item figcaption, .evidence-item .cap {
  padding: 7px 9px; font-size: 11.5px; color: var(--muted); word-break: break-word;
}
.evidence-item.file { padding: 10px; font-size: 13px; }
.evidence-item.missing { padding: 10px; font-size: 13px; color: var(--muted); }
.evidence-link:hover { opacity: .85; }
.file-chip { color: var(--ink); text-decoration: none; }
.lightbox { display: none; }
.lightbox:target {
  display: flex; position: fixed; inset: 0; z-index: 1000; align-items: center; justify-content: center;
  padding: 24px; background: rgba(3, 8, 15, .92); cursor: zoom-out;
}
.lightbox img {
  max-width: 100%; max-height: 100%; object-fit: contain; box-shadow: 0 8px 40px rgba(0, 0, 0, .6);
}

/* methodology (the standing description; see _render_methodology) */
.mth { max-width: var(--measure); }
.mth-lead { color: var(--ink-2); font-size: 14.5px; margin: 0 0 14px; }
.mth-phases {
  display: grid; gap: 1px; background: var(--line); border: 1px solid var(--line);
  border-radius: var(--radius); overflow: hidden;
}
.mth-phase { background: var(--surface); padding: 11px 15px; }
.mth-k {
  font-size: 11px; letter-spacing: .05em; text-transform: uppercase;
  color: var(--accent-ink); font-weight: 700;
}
.mth-v { color: var(--ink-2); font-size: 14px; margin-top: 3px; }
.mth-framing { margin-top: 20px; }
.mth-frame-cap {
  font-size: 12px; letter-spacing: .04em; text-transform: uppercase;
  color: var(--muted); font-weight: 600; margin-bottom: 8px;
}
.mth-frame { margin-bottom: 14px; }
.mth-frame h3 { font-size: 14.5px; font-weight: 680; }
.mth-frame p { color: var(--ink-2); font-size: 14px; margin: 4px 0 0; }
.mth-note { font-size: 13px; margin-top: 16px; font-style: italic; }

/* engagement-level evidence appendix */
.evidence-intro { font-size: 14px; margin: 0 0 12px; }

/* attack-path diagrams (ext#48) */
.attack-path-item { margin: 0 0 20px; }
.attack-path-frame {
  width: 100%; min-height: 480px; border: 1px solid var(--line); border-radius: var(--radius);
  background: var(--surface);
}
.diagram-caption { font-size: 13px; color: var(--muted); margin-top: 6px; }
@media print { .attack-path-frame { min-height: 600px; } }

/* checklists */
.ck-list {
  background: var(--surface); border: 1px solid var(--line); border-radius: var(--radius);
  padding: 14px 18px; margin: 12px 0;
}
.ck-head { display: flex; justify-content: space-between; align-items: baseline; gap: 12px; flex-wrap: wrap; }
.ck-head h3 { font-size: 15px; font-weight: 680; }
.ck-rollup { display: flex; gap: 7px; flex-wrap: wrap; }
.ck-chip {
  font-size: 11px; font-weight: 650; padding: 2px 9px; border-radius: 5px;
  border: 1px solid var(--line-2); color: var(--muted);
}
.ck-section {
  font-size: 11px; text-transform: uppercase; letter-spacing: .05em; color: var(--muted);
  margin: 12px 0 4px; border-bottom: 1px solid var(--line); padding-bottom: 3px;
}
.ck-item {
  display: flex; gap: 12px; align-items: flex-start; padding: 8px 0; border-top: 1px solid var(--line);
}
.ck-item:first-of-type { border-top: none; }
.ck-item-body { flex: 1; }
.ck-item-text { font-size: 14px; }
.ck-note { font-size: 12.5px; color: var(--muted); margin-top: 2px; }
.ck-finding { font-size: 12px; }
.ck-badge {
  display: inline-block; min-width: 76px; text-align: center; padding: 3px 8px; border-radius: 5px;
  font-size: 10.5px; font-weight: 700; letter-spacing: .03em; text-transform: uppercase;
  color: #fff; flex: 0 0 auto;
}
.ck-satisfied { background: var(--accent-ink); }
.ck-deficient { background: var(--sev-high); }
.ck-not_applicable { background: var(--line-2); color: var(--ink); }
.ck-open { background: var(--sev-low); }
.ck-chip.ck-satisfied {
  color: var(--accent-ink); background: transparent;
  border-color: color-mix(in srgb, var(--accent) 40%, transparent);
}
.ck-chip.ck-deficient {
  color: var(--sev-high); background: transparent;
  border-color: color-mix(in srgb, var(--sev-high) 40%, transparent);
}
.ck-chip.ck-not_applicable { border-color: var(--line-2); background: transparent; }
.ck-chip.ck-open {
  color: var(--sev-low); background: transparent;
  border-color: color-mix(in srgb, var(--sev-low) 40%, transparent);
}
.ck-tablewrap { overflow-x: auto; }
.ck-table { width: 100%; border-collapse: collapse; font-size: 13px; margin: 4px 0 10px; }
.ck-table th, .ck-table td {
  padding: 6px 10px; border-top: 1px solid var(--line); text-align: left; vertical-align: top;
}
.ck-table th { color: var(--muted); font-size: 11px; text-transform: uppercase; font-weight: 600; }
.ck-table td.ck-ctrl { white-space: nowrap; font-weight: 600; font-variant-numeric: tabular-nums; }

.foot {
  margin-top: 44px; padding-top: 14px; border-top: 1px solid var(--line);
  font-size: 12.5px; color: var(--muted);
}

@media (max-width: 760px) {
  .wrap { padding: 0 16px; }
  /* Narrow screens drop the in-document section jumps, but KEEP the back-links (.report-nav) — they
     are the only way out of the report, and the toolbar has room for two. */
  .topbar .tb-sections { display: none; }
  .report-nav { border-right: none; padding-right: 0; }
  .masthead { padding: 30px 0 22px; }
  .masthead h1 { font-size: 25px; }
  .masthead .row { align-items: flex-start; }
  section.sec { padding-top: 26px; }
  .risk { grid-template-columns: 1fr; }
  .risk .rating {
    border-right: none; border-bottom: 1px solid var(--line); padding: 0 0 14px; text-align: left;
  }
  table.index td.ix-host { display: none; }
  .btn { padding: 7px 10px; font-size: 12.5px; }
}
@media (max-width: 520px) { .topbar [data-action="collapse-all"] { display: none; } }
@media (max-width: 460px) {
  .masthead h1 { font-size: 22px; }
  .metrics { grid-template-columns: 1fr 1fr; }
}
@media (prefers-reduced-motion: reduce) { * { transition: none !important; scroll-behavior: auto; } }
:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; border-radius: 3px; }

@media print {
  .lightbox, .lightbox:target { display: none !important; }
  /* SPECIFICITY IS LOAD-BEARING HERE, and getting it wrong is invisible on screen. The dark palette is
     declared on `:root:not([data-theme="light"])` and `:root[data-theme="dark"]` — both 0-2-0 — so a
     plain `:root` print override (0-1-0) LOSES to them no matter that it comes later in the sheet. That
     is measurable: printing from a dark-mode browser computed `body { color: rgb(231,238,245) }` (the
     dark near-white ink) on unpainted white paper. The two selectors below are 0-2-0 and between them
     match every case — no stamp, `data-theme="light"`, `data-theme="dark"` — so paper always gets the
     paper palette. A template that forces the dark theme still prints light: the sheet is white.
     `--sev-*` is pinned here for the same reason (ext#39's second half): it was the one family the print
     block never overrode at all, so a dark-mode viewer printed the dark severity ramp.
     THIS RULE MUST REDECLARE EVERY TOKEN THE DARK THEME DOES — the two families below were the proof.
     `--accent*` was left out of the first version of this fix and nothing caught it: the guard measured
     `body`, which does not use the accent, while `--accent-ink` is the colour of the CLIENT NAME on the
     cover, of every front-matter and methodology and finding-block label, and the BACKGROUND of the
     "Satisfied" attestation badge (forced to paint by `print-color-adjust: exact` above). Printing from a
     dark-mode browser put `#7ee0bc` on white paper — 1.6:1, against 8.3:1 for the paper accent — so page
     one of the deliverable had no readable client name while the `--sev-high` badge beside it was fine.
     `tests/test_report_print_media.py::test_the_print_palette_pins_EVERY_token_the_dark_theme_overrides`
     now diffs the two rules' token sets, so the next family cannot be forgotten quietly. */
  :root:not([data-theme="dark"]), :root[data-theme="dark"] {
    --bg: #fff; --surface: #fff; --surface-2: #f4f6f8; --ink: #10202e; --ink-2: #33424f;
    --muted: #5a6b7b; --line: #dce2e8; --line-2: #c3ccd6;
    --accent: #0f7a52; --accent-ink: #0a5b3d; --accent-wash: #e7f3ed;
    --sev-critical: #b3261e; --sev-high: #c2410c; --sev-medium: #a16207;
    --sev-low: #1d6fa5; --sev-info: #64748b;
  }
  /* Colour that CARRIES MEANING has to survive "Background graphics: off" — the Chrome print-dialog
     DEFAULT, and what a client actually gets. An element left at the permissive `economy` default may
     have its background fill dropped while its text colour is still painted, which is exactly how the
     severity bar printed as an empty outline with #fff numerals on white paper and the legend swatches
     vanished, leaving bare columns of digits. Scoped ON PURPOSE: a blanket `* { print-color-adjust:
     exact }` would also force the page's own --bg onto the paper.
     `.metrics` and `.metric` must be listed TOGETHER: the tile rules are the container's background
     showing through a 1px grid gap, so keeping one background and dropping the other prints either no
     rules at all or one solid grey block.
     `.chip-toggle` is moot while `.filters` is display:none below — kept so the rule doesn't rot if the
     filter chips are ever printed. */
  .sevbar, .sevbar .seg, .sevlegend .sw,
  .sev-tag, .sev-badge, .ck-badge, .chip-toggle,
  .metrics, .metric, .mth-phases, .mth-phase {
    -webkit-print-color-adjust: exact; print-color-adjust: exact;
  }
  body { font-size: 10.5pt; }
  .topbar, .filters, .sec-h .chev, .no-print, .toolbar, .report-nav { display: none !important; }
  /* The printed deliverable opens on its title page, then its contents (ext#43). Both blocks are
     `display: none` in the base sheet and exist ONLY here.
     `body.has-cover .masthead` is not just de-duplication: header.masthead sits BEFORE main.wrap in the
     document, so leaving it visible prints it ahead of the cover and page 1 is still not the title page.
     (Do not write markup tags in these comments: the stylesheet ships inside the document, so a literal
     tag here is matched by anything grepping the rendered HTML — it broke a masthead test once.)
     The class is stamped by the renderer only when a cover actually rendered, so a template without a
     `cover` block keeps its masthead and still has a title on paper. */
  .cover {
    display: flex; flex-direction: column; justify-content: space-between; gap: 24px;
    min-height: 88vh; break-after: page; padding-top: 12px;
  }
  .toc { display: block; break-after: page; padding-top: 12px; }
  .toc-list li { break-inside: avoid; }
  body.has-cover .masthead { display: none !important; }
  .sec.collapsed .sec-body { display: block !important; }
  .metric, .risk, .evidence-item, .ck-item, .ck-table tr, .index-wrap { break-inside: avoid; }
  .mth-phase, .mth-frame { break-inside: avoid; }
  /* A finding card collapsed by vulnerability can list dozens of affected hosts — taller than a page —
     so the card and its host table MUST break across pages; keep only small units atomic. */
  .finding { break-inside: auto; }
  .finding-head { break-inside: avoid; break-after: avoid; }
  .children-table { break-inside: auto; }
  .children-table tr, .children-table thead { break-inside: avoid; }
  .children-table thead { display: table-header-group; }
  /* Reveal the collapsed host-list disclosure in print -- those hosts are the deliverable's content
     now, so a client PDF must show them whether or not the on-screen disclosure was expanded. (No
     summary text or tag literals in this comment: the stylesheet ships in the document, so either would
     be grep-matched in the rendered HTML and break a report test -- see the masthead note above.) */
  details.children > .children-table { display: table !important; }
  details.children > summary { list-style: none; color: var(--ink-2); font-weight: 600; }
  .sec-h { break-after: avoid; }
  .finding-body .block-body pre { max-height: none; overflow: visible; }
  a { color: #10202e; text-decoration: underline; }
}
"""

_JS = """
(function () {
  "use strict";
  // Switchers reload with the chosen parameter so the SERVER re-renders — a Layout change is a
  // different document, not a restyle, so it cannot be done client-side.
  // Layout and Theme are separate axes, but a switcher must write BOTH of them, not just its own.
  // The legacy single-axis `template` carries a Layout AND a Theme together, and it is deleted here
  // because leaving it beside an explicit choice would leave the URL describing two selections. So a
  // switcher that wrote only its own axis silently DISCARDED the other one: arriving at
  // `?template=dark` and changing the Layout produced `?layout=compliance` with no theme, which
  // resolves to `auto` — the dark selection vanished on the first click, defeating exactly the
  // bookmarked-URL guarantee `reporting/selection.py` exists to provide.
  //
  // Both <select>s are server-rendered with the RESOLVED selection already preselected (including the
  // one translated out of a legacy `template=`), so reading the other element's current value is
  // correct, not a guess.
  function bindSelector(id) {
    var el = document.getElementById(id);
    if (!el) return;
    el.addEventListener("change", function () {
      var u = new URL(window.location.href);
      var layout = document.getElementById("layout-select");
      var theme = document.getElementById("theme-select");
      if (layout) u.searchParams.set("layout", layout.value);
      if (theme) u.searchParams.set("theme", theme.value);
      u.searchParams.delete("template");
      window.location.assign(u.toString());
    });
  }
  bindSelector("layout-select");
  bindSelector("theme-select");
  var sections = Array.prototype.slice.call(document.querySelectorAll("section.sec"));
  sections.forEach(function (sec) {
    var h = sec.querySelector(".sec-h");
    if (!h) return;
    h.addEventListener("click", function () { sec.classList.toggle("collapsed"); });
  });
  function setAllCollapsed(collapsed) {
    sections.forEach(function (sec) { sec.classList.toggle("collapsed", collapsed); });
  }
  function openAllChildren() {
    document.querySelectorAll("details.children").forEach(function (d) { d.open = true; });
  }
  document.querySelectorAll("[data-action]").forEach(function (btn) {
    btn.addEventListener("click", function () {
      var a = btn.getAttribute("data-action");
      if (a === "print") { setAllCollapsed(false); openAllChildren(); window.print(); }
      else if (a === "expand-all") { setAllCollapsed(false); }
      else if (a === "collapse-all") { setAllCollapsed(true); }
    });
  });

  // Export downloads: fetch as a blob with a spinner so a slow server render (PDF via LibreOffice) shows
  // progress + a clean failure, instead of a dead link the browser silently waits on.
  document.querySelectorAll("a[data-export]").forEach(function (a) {
    a.addEventListener("click", function (ev) {
      ev.preventDefault();
      if (a.classList.contains("is-loading")) return;
      var label = a.innerHTML;
      a.classList.add("is-loading");
      a.innerHTML = '<span class="dl-spin"></span> Rendering\u2026';
      fetch(a.href).then(function (r) {
        if (!r.ok) throw new Error(r.status);
        var cd = r.headers.get("Content-Disposition") || "";
        var m = /filename="?([^"]+)"?/.exec(cd);
        var name = m ? m[1] : "report";
        return r.blob().then(function (b) { return { blob: b, name: name }; });
      }).then(function (o) {
        var url = URL.createObjectURL(o.blob);
        var dl = document.createElement("a");
        dl.href = url; dl.download = o.name; document.body.appendChild(dl); dl.click(); dl.remove();
        setTimeout(function () { URL.revokeObjectURL(url); }, 2000);
      }).catch(function () {
        window.alert("Export failed \u2014 the PDF service may be unavailable. Try DOCX or \u2318 Print.");
      }).finally(function () {
        a.classList.remove("is-loading"); a.innerHTML = label;
      });
    });
  });

  var cards = Array.prototype.slice.call(document.querySelectorAll(".finding"));
  var chips = Array.prototype.slice.call(document.querySelectorAll("#finding-filters .chip-toggle"));
  var search = document.getElementById("finding-search");
  var countEl = document.getElementById("finding-count");
  function activeSevs() {
    var s = {};
    chips.forEach(function (c) { if (c.classList.contains("on")) s[c.getAttribute("data-sev")] = true; });
    return s;
  }
  function applyFilter() {
    var sevs = activeSevs();
    var q = (search && search.value.trim().toLowerCase()) || "";
    var shown = 0;
    cards.forEach(function (card) {
      var sevOk = sevs[card.getAttribute("data-sev")];
      var textOk = !q || (card.textContent || "").toLowerCase().indexOf(q) !== -1;
      var hit = sevOk && textOk;
      card.classList.toggle("filtered-out", !hit);
      if (hit) shown++;
    });
    if (countEl) countEl.textContent = "showing " + shown + " of " + cards.length;
  }
  chips.forEach(function (c) {
    function toggle() { c.classList.toggle("on"); applyFilter(); }
    c.addEventListener("click", toggle);
    c.addEventListener("keydown", function (e) {
      if (e.key === "Enter" || e.key === " ") { e.preventDefault(); toggle(); }
    });
  });
  if (search) search.addEventListener("input", applyFilter);
  applyFilter();

  // Severity sort is a non-destructive on-screen view toggle; document/print order always reverts
  // to board order (the canonical order == the order the server rendered the cards in).
  var lists = Array.prototype.slice.call(document.querySelectorAll(".findings-list"));
  var originalOrder = lists.map(function (list) { return Array.prototype.slice.call(list.children); });
  var sortBox = document.getElementById("sort-severity");
  function applySort() {
    var bySeverity = sortBox && sortBox.checked;
    lists.forEach(function (list, i) {
      var children = bySeverity
        ? originalOrder[i].slice().sort(function (a, b) {
            return (+a.dataset.sevrank) - (+b.dataset.sevrank);
          })
        : originalOrder[i];
      children.forEach(function (el) { list.appendChild(el); });
    });
  }
  function resetSort() {
    if (sortBox) sortBox.checked = false;
    applySort();
  }
  if (sortBox) sortBox.addEventListener("change", applySort);

  // Load-bearing for ext#117 as well as for readability. A nested child's evidence is numbered BEFORE
  // the parent's own gallery, and children live in a <details> that is CLOSED by default -- so without
  // this, Ctrl+P / Save as PDF would print a PDF whose figure sequence opens at "Figure 2" while the
  // .docx opens at "Figure 1". Pinned by test_report_print_media.py's Ctrl+P guard.
  window.addEventListener("beforeprint", function () {
    setAllCollapsed(false); openAllChildren(); resetSort();
  });
})();
"""
