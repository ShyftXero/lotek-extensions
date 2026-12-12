# Vector RC compatibility candidate

## Plan and authority

Use the operator-selected contract from `/tmp/lotek-rc-2026-12-12/VECTOR-DECISION.md`.
Use #440 as the primary implementation. Preserve #441 and #442 without changes.
Read current source descriptions, formal reviews, inline comments, and the newest #440 Plague review directly from GitHub.
Create a sibling candidate from fetched `origin/main`, then import RC ancestry. Never write the shared RC or source branches.

1. Pin both input forms, conflicts, shared parity, authored behavior, and reverse controls with red tests.
2. Put normalization in kit. Keep only Vector's output schema identifier in its facade.
3. Import compatible #444 behavior with explicit per-file accounting and original ancestry.
4. Run the full Vector and kit suites, including Chromium, on an allowed remote node.
5. Compare baseline failures. Return integration commits and a token-free bundle to the lead.

## Source accounting

Base: `104f0b84d5ed4f1a51e9ef5ae4d90e2e189e519a`.
Imported RC: `ea462eacfaf9f6c89428ec373959e0243bf3ac3a`.
Original #441: `29f7df0e86dcc30bf50c7d3e33230440f21f8c39`.
Original #442: `daabb58605bfb906d27a5187ed7df03b72147ebf`.
Their RC blobs remain unchanged, including `kit/lotek_kit/static/reporting-editor.js`.

### #440

Original source commit: `767ac11cc1920331bbcec3e8e8f78f439fd89228`.
Integrated through a real two-parent merge. Every source path is retained.

| Source paths | Disposition |
| --- | --- |
| `plans/feat/375-vector-data-flow.md`, `vector/vector/templates/vector/editor.html`, `vector/vector/templates/vector/list.html`, `vector/vector/static/vector-editor.css` | Integrated unchanged |
| `vector/tests/test_dataflow.py`, `vector/tests/test_e2e_editor.py`, `vector/tests/test_e2e_tour.py` | Integrated unchanged; additional tests pin compatibility and reverse controls |
| `vector/vector/static/vector-viewer.js`, `vector/vector/static/vector-viewer.css`, `kit/lotek_kit/static/vector-viewer.js`, `kit/lotek_kit/static/vector-viewer.css` | Integrated unchanged; shared assets remain byte-identical |
| `vector/vector/schema.py` | Equivalent normalization implementation moved to kit, with compatible aliases and explicit conflict errors. Vector retains its schema identifier |
| `vector/vector/static/vector-editor.js` | Integrated with the retained-kind option fix in both reverse modes and compatible authoring examples |
| `vector/vector/blueprint.py` | Integrated with a blueprint-local conflict handler. Authorization and host injection remain unchanged |
| `vector/docs/VECTOR.md` | Integrated with canonical contract documentation and corrected #444 guidance |

### #444

Original source commit: `249137bfb229de2fec3be00ed117d6fd480aeee3`.
Integrated through a real content-reviewed two-parent merge, not an ours merge.
The source commit has six changed files. It does not implement a node `type` enum.
Compatible node `type` input uses only #440's actual `source`, `process`, `store`, and `consumer` vocabulary.
Only `diagramType="dataflow"` is recognized in #444. Unknown single-field values keep its legacy default. No new enum mapping is invented.

| Source path | Disposition and proof |
| --- | --- |
| `vector/vector/schema.py` | Equivalent compatible field support in kit. `diagramType="dataflow"` emits `mode="dataflow"`. Dual-field contradictions raise `DiagramConflictError`. Canonical round-trip and shared parity tests cover it |
| `vector/vector/static/vector-editor.js` | Equivalent mode control and mode-aware authoring defaults already supplied by #440. Retain data-asset examples. Exclude the duplicate `meta.diagramType` control and default phase-zero edge rewrite because the selected control is canonical and authored timing must remain unchanged |
| `vector/vector/static/vector-viewer.js` | Equivalent complete, render-only pipeline display through #440's `dataNodesSvg` and mode-aware edge rendering. Exclude rewriting every kind to cyan `data`: this would discard data/batch/sensitive presentation. Preserve authored timing/state/role fields. Complete-flow browser tests prove both forms and seeded attack projection |
| `vector/tests/test_schema.py` | Integrated original round-trip and unknown-default test, adapted to canonical output |
| `vector/tests/test_e2e_editor.py` | Equivalent seeded mode-switch/export regression in `test_e2e_compat.py`. Strengthened to assert every authored edge in preview and standalone HTML, not one edge. Existing #440 authoring/browser tests remain unchanged |
| `vector/docs/VECTOR.md` | Integrated manual stage/node/flow guidance with corrected toolbar location, canonical fields, and per-kind styles. Exclude claims that all kinds render cyan or that the duplicate Meta control remains |

## Findings and resolutions

- #440 BLOCK, normalize-first kit loss: one kit normalization home owns mode, type, title, and edge defaults. Current-tree parity tests exclude only schema identifiers. Public normalize-first Chromium tests render four typed nodes and three authored flows under strict CSP.
- #440 CONCERN, reverse mode controls: clone the selected catalog in either mode and append the retained kind. Browser tests assert data/batch/sensitive controls and exported model values in attack and tour, before and after save/reload, plus a keyboard change.
- #440 BLOCK, current-HEAD release evidence: candidate evidence remains provisional until lead integration. Do not post it as published RC evidence. Final Blade and deep Plague review remain required.
- #444 inline, kit mode loss: alias normalization lives in kit and produces canonical mode.
- #444 inline, stale shared viewer: Vector and kit JS/CSS remain byte-identical.
- #444 inline, insufficient edge counts: both document forms and the seeded #444 switch scenario assert the entire edge count in preview and export. Both forms also assert Open.

## Red and green protocol

Allowed node: hhr2. Task root: `~/vector-rc-compat-20261212`.
Use task-owned temporary files and ephemeral loopback ports. Stage the unchanged browser-host CLI, policy module, and denied-host list. Run the guard before each browser suite.
Use source archives and token-free bundles, never rsync or token URLs/files. Scoped lotek-dev credentials stay in memory.
Install Vector and kit prerequisites on the node. Vector consumes a kit wheel. Refresh that wheel after source changes.

Baseline full suites at fetched main: Vector 210 passed, zero skips. Kit 185 passed, two failures, zero skips.
Both kit failures are the existing non-intro phase-zero parity drift: behavioral document2 and structural source parity. Do not label them new or ignore them. The candidate moves Vector's existing phase-zero repair into the shared home and tests intro/non-intro behavior explicitly.

Initial red contract run: 14 failed, one passed. Two persistence assertions also required an authenticated owner fixture, which was corrected before green validation.
Initial targeted green run: 20 passed, zero skips. Current-tree kit parity: 30 passed.
An intermediate full run found the facade missing the legacy `_MED` constant: Vector 250 passed, one failed. Preserve the old bound exports and rerun full suites on the final commit.
Intermediate kit full suite: 204 passed, zero skips.
A later targeted run passed 24 tests and exposed one debounced-render assertion race. Wait for controls before asserting restored attack playback.

The final report must bind actual counts, skips, type/style diagnostics, screenshot paths, and bundle verification to the exact final candidate SHA.

## Remaining release prerequisites

Lead integration into #445 must preserve all RC ancestry and reporting-editor behavior.
Revalidate the published RC HEAD, including combined core/extension interactions and matched kit release pins.
Record truthful test evidence only for the published RC HEAD. Obtain final-HEAD Blade evidence and one final extra-deep Plague review.
Do not merge main, cut tags, deploy, use reviewer credentials, or override a gate.
