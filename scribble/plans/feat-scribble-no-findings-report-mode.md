# feat(scribble): a "no-findings" report mode

## Ask (#470)

A selectable report **mode** (Layout) for engagements that produced no findings (or only
Informational ones). Structurally close to the compliance-first Layout, mostly prose. Sections:

- **Goals**
- **Approach / Methodology** (existing `methodology` block)
- **Summary / Assessment Summary** (existing `summary` block — already renders the clean / "No
  Findings" narrative with zero findings)
- **Identified Strengths** (omit if scope too limited to praise)
- **Recommendations** (existing `strategic` block — already omits when empty)

Acceptance:
1. A selectable report mode renders the no-findings structure.
2. Reuses existing engagement variables; prose is editable, not hard-coded.

## Design (mirrors the existing standing-prose + Layout seams)

The mode is a new **Layout** (`no-findings`), the same mechanism as `compliance`. Two sections are
new; the rest already exist, so the change is: add two editable prose blocks, then assemble a Layout.

- **Goals** — a standing-prose block with an honest, present-tense generated default (like
  `methodology`): always renders when the block is enabled, override replaces the default. New
  nullable `ReportBoard.goals_text` column, `prose.goals_default_text()`, editor prefill + dedup via
  `prose.override_for_storage` (same as methodology/scope).
- **Identified Strengths** — an authored-only block (like `strategic`): renders ONLY when the
  operator wrote something, omit-when-empty (the issue's "omit if scope was too limited to praise",
  and honest — the renderer cannot invent strengths). New nullable `ReportBoard.strengths_text`
  column, editor with a prompt placeholder, no generated boilerplate rendered.

Both new blocks are added to `BLOCK_KEYS` / `BLOCK_LABELS` / `DEFAULT_SECTION_ORDER` **disabled by
default** (like `host_appendix` / `activity_log`), so every existing Layout and saved report is
byte-identical. They are enabled only inside the `no-findings` Layout.

`no-findings` Layout block order (issue's narrative order, cover/toc first, evidence last):
`cover, toc, goals, methodology, summary, findings, diagrams, strengths, strategic, evidence`.
`findings` and `diagrams` render nothing in a clean report; an Informational finding prints in full.

A **no-findings section within a larger report**: `FindingGroup.no_findings_text`, typed on the
section's board card, prints under "No findings in this section." while the section is empty.

All authored prose resolves the engagement's `{{VARIABLE}}`s once, in `build_report_context`.

## Touch list

- `reporting/layouts.py` — block keys/labels, DEFAULT_SECTION_ORDER (disabled), `no-findings` Layout.
- `models.py` — `goals_text`, `strengths_text`, `FindingGroup.no_findings_text` nullable Text columns.
- migration `*_no_findings_prose.py` — additive, idempotent (down_revision = current head).
- `prose.py` — `goals_default_text()` (+ default const home in render_html).
- `reporting/context.py` — carry `goals_text`, `strengths_text`.
- `reporting/render_html.py` — `_GOALS_LEAD`, `_render_goals`, `_render_strengths`, dispatch, nav labels.
- `reporting/render_docx.py` — `_append_goals`, `_append_strengths`, `_section(...)` entries.
- `engagement_ui.py` — `save_report_prose` extends to the two fields; prose-partial defaults.
- `templates/scribble/_report_prose.html` — Goals + Identified Strengths editable fields.
- `docs/SCRIBBLE.md` — document the mode.
- tests: `tests/test_report_no_findings.py` (+ the layout/preset/standing-prose suites still green).
