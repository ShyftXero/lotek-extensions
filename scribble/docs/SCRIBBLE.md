# Scribble (reporting)

Scribble is a pentest **vulnerability-template library plus a Report Board and report engine** — a Python
re-imagining of OWASP FACTION's write-up library and report generation. It is a lotek **extension**: a
separate installable package that lotek discovers through the `lotek.extensions` entry-point group and
mounts at **`/scribble`**, turning scan output and hand-authored findings into a client deliverable
(self-contained HTML, an HTML+artifacts zip, or an editable `.docx`). It loads only when the extension
is enabled; disabled, none of its routes or tables are live. This page covers Scribble only — how
extensions load, how PATs are minted, and how scans run belong to lotek's own manual.

---

## Mount points

| Prefix | Auth | What it is |
|---|---|---|
| `/scribble/…` | host session cookie | the human UI (pages, forms, report renders) |
| `/scribble/api/…` | host session cookie, **CSRF on** | the browser JSON API the pages drive |
| `/scribble/machine/…` | `Authorization: Bearer lotek_pat_…`, **CSRF exempt** | the PAT machine API (see below) |

The three prefixes are deliberately disjoint. `machine_prefix = "/machine"` is declared in
`lotek-extension.toml`'s `[host]` table; that declaration is what makes the host skip its cookie/session
gate and CSRF protection for exactly that sub-path — it must never be widened to cover `/scribble/api`.

## What seeds on first boot

The manifest declares `seed = "scribble.seed:seed_defaults"`; the host runs it once after mounting, and
it is idempotent (a second boot is a no-op, and an operator's in-place edit of a seeded row is never
clobbered).

| Seeded | Count | Notes |
|---|---|---|
| Vuln templates | **63** | 44 converted from FACTION's default library + 19 lotek AD/network/web entries |
| Assessment types | 4 | Internal, External, Web App, Device / Mobile — each with a colour and default board order |
| Built-in `{{VARIABLE}}` keys | 10 | `COMPANY_NAME` `ENGAGEMENT_NAME` `TARGET_HOST` `TARGET_PORT` `TARGET_URL` `ASSESSOR` `TODAY` `START_DATE` `END_DATE` `SEVERITY` |
| Fact-mapped report variables | 8 | `AFFECTED` `DOMAIN` `TARGET_URL` `TARGET_HOST` `MAX_SEVERITY` `AFFECTED_COUNT` `ACCOUNTS` `OBJECTS` |
| VulnMap rows | 11 | scan-finding signature → library template (kerberoast, asreproast, certipy, secretsdump, responder, enum4linux ×3, brutus, dalfox, kubescape) |
| Checklist templates | 7 | `global-pre-engagement` `network-infrastructure` `web-app-api` `owasp-wstg` `owasp-asvs-l1` `pci-dss-segmentation` `ai-llm-security` |

Template import is idempotent **by name**, VulnMap by its `(source, title_pattern, dedupe_prefix)`
match-key, checklists **by slug and never-clobber**. Report variables are the one upgrade-refreshing
seed: an existing key has only its `from_facts`/`target_column` overwritten so a shipped mapping fix
reaches an already-seeded database, while its label/scope/type stay as the operator left them.

---

## UI surfaces

Four sidebar entries come from the manifest's `[[nav]]` tables, in this order:

| Nav label | Path | What it does |
|---|---|---|
| Scribble | `/scribble/` | Dashboard: Report Board/finding/client counts + the 10 most recent Report Boards, **scoped to the clients you can see**. The Vuln Templates tile is the one deliberately global number — the library is a shared, tenant-free table. |
| Report Boards | `/scribble/engagements` | Report Board list. Boards are created by importing a core engagement via *Import to Scribble*, the core engagement's *Report board* button, or *Add to report* on a job page. A Report Board is the container for a report's findings, groups, checklists and artifacts. |
| Vuln Library | `/scribble/library` | The seeded templates plus anything you author. Search by name, filter by category/severity/tag, toggle inactive templates into view. |
| Vuln-map | `/scribble/library/vuln-map` | The scan-finding → template mapping `promote_job` resolves through (ext#142). List, add, and delete mappings (source / title pattern / dedupe prefix → template) — the person who notices a wrong mapping is the one who can now fix it. Reachable from the library header. |
| Assessment Types | `/scribble/assessment-types` | The user-managed lookup that names board groups (report sections). Not hardcoded — add your own. |

One further page exists without a nav entry: **`/scribble/checklists`**, the checklist library
(create / import / edit / hide / reset / duplicate / export). Reach it directly.

### The drag board

`/scribble/engagements/<id>` is a two-level drag-and-drop tree — **assessment-type groups → findings**.
Board order *is* document order.

- Create a group from a seeded (or custom) assessment type; add findings to it from a library template,
  or drag existing findings between groups.
- Each group orders its findings **by severity** (`auto_severity`, worst-first) or **manually**. Any
  drag into a group flips it to manual; `POST /scribble/api/groups/<id>` with
  `{"order_mode": "auto_severity"}` — the board's *re-rank by severity* control — is the way back.
- Ungrouped findings sit in their own bucket, always shown severity-first.
- **Multi-select bulk move (ext#143):** tick several findings and a bulk bar offers *Move selected to…*
  a group in one atomic request (`POST /scribble/api/engagements/<id>/findings/move` — the cookie sibling
  of the machine bulk-move; either every id belongs to the Report Board or nothing moves). Single-item drag
  is unchanged.
- A group can be excluded from the rendered report without deleting it. **Deleting a group detaches its
  findings** (they go ungrouped) rather than destroying them — a report section is not the same thing as
  the findings inside it. **Deleting a finding does take its artifacts with it**, rows and files both — but
  **not its nested children**: a promoted parent is an umbrella over the vuln-DB write-up while each child
  holds the per-host evidence, so the children are detached (they become top-level findings) and survive.
  The same split applies to everything else that points at a finding — six columns in all, enumerated at the
  top of `scribble/findings_service.py`: its own state (co-editing CRDT doc, per-finding variable values,
  tags, artifacts) goes with it, while a **checklist item** that linked to it survives with `finding_id`
  cleared. Handling only *some* of that set is not a smaller bug: any surviving reference makes the DELETE an
  FK violation, i.e. a 500 that deletes nothing, and the same applies to deleting a whole Report Board.
- Every rule above is enforced by `scribble/findings_service.py`, which the **machine API calls too** (see
  "The board" under the machine API). The browser and a PAT therefore place a finding identically; there is
  no second implementation of the ordering rules to drift.

Drag-and-drop is native HTML5 with no external sortable library; lotek is CSP-strict, so nothing here
loads from a CDN.

**Attack paths (ext#141).** The Report Board has an *Attack paths* section that links a
[vector](../../vector) diagram into the report without a PAT: the picker lists your Vector diagrams
(via vector's own cookie API, so a diagram you cannot see is never offered), fetches the chosen one's
self-contained `export.html`, and POSTs that snapshot to `POST /scribble/api/engagements/<id>/attack-paths`.
Unlinking is a form POST scoped to the Report Board. The report embeds the snapshot in a sandboxed iframe.

### Finding editor + artifact gallery

`/scribble/findings/<id>` is where the finding is written up. Metadata (title, category, severity,
confidence, status, CVSS score/vector, target host/port/URL, include-in-report) sits above a per-block
rich-text editor. Each content block autosaves independently as you pause typing; the saved HTML is
re-rendered and cached (`content_html`) so list and preview surfaces never drift from the source JSON.

The editor is a dependency-free `contenteditable` surface that reads and writes the same
ProseMirror-JSON document contract TipTap produces — a vetted offline TipTap bundle is a documented
drop-in, but is not what ships.

The **artifact gallery** attaches evidence per finding — screenshots, text, arbitrary files — each with
a caption, an include/exclude toggle and a drag-to-reorder position. Artifacts are always served as
forced `attachment` downloads, never inline in the app origin: evidence can be attacker-influenced (a
scraped page, raw tool output) and must not render inside the dashboard's own origin.

### Live co-editing — what is and is not wired

Read this before promising it to a team:

- **Server side is complete.** A per-`(finding_id, block)` CRDT room (`pycrdt`, the Python bindings for
  Yjs's Rust core) is served over `flask-sock` at `/scribble/ws/findings/<id>/blocks/<block>`, speaking
  the real Yjs sync + awareness wire protocol. Room state persists to `scribble_collab_docs` and is
  reconciled back into the finding's `content_json`/`content_html` on room close.
  `GET /scribble/api/findings/<id>/blocks/<block>/collab-status` reports whether a room is live and how
  many clients are attached.
- **A real vendored Yjs browser client ships** in the package (`scribble/static/collab.js` plus
  `scribble/static/lib/`), but the finding editor page does **not** load it today — the shipped editor
  mounts autosave plus HTTP-polled presence
  (`POST|GET /scribble/api/findings/<id>/blocks/<block>/presence`) only. So out of the box, concurrent
  edits to the same block are last-writer-wins per block, not merged.
- Even with the client attached, merge granularity is **whole-document per debounce**, not per
  keystroke: character-level interleaving and remote cursors need the editor itself to be a real
  ProseMirror/TipTap instance.

Attribution (`created_by`, `owner_id`) is recorded but is **never an access gate** — Report Boards are
team-shared, and tenancy is decided by client membership (below).

---

## Data model

Scribble owns every table prefixed **`scribble_`** (`[db] table_prefix` in the manifest;
`scribble.models:Base` is the authoritative DDL). 21 tables:

| Area | Tables |
|---|---|
| Report Boards | `scribble_engagements`, `scribble_finding_groups`, `scribble_findings`, `scribble_artifacts` |
| Library | `scribble_vuln_templates`, `scribble_vuln_map`, `scribble_assessment_types` |
| Variables | `scribble_variables`, `scribble_variable_values` |
| Tags | `scribble_tags`, `scribble_finding_tags`, `scribble_template_tags` |
| Reports | `scribble_report_templates`, `scribble_report_renders` |
| Checklists | `scribble_checklist_templates`, `scribble_checklist_template_items`, `scribble_engagement_checklists`, `scribble_engagement_checklist_items` |
| Collab | `scribble_collab_docs` |
| Enrichment | `scribble_enrichment_proposals` |
| Standalone-only | `scribble_clients` (empty when mounted — the host's client table is used instead) |

### How it references the host

Every link to lotek core is a **soft reference**, never a foreign key — that is what lets the same
package run standalone or mounted, unchanged.

| Column | Points at | Shape | Notes |
|---|---|---|---|
| `scribble_engagements.client_id` | lotek `Client` | int **or** UUID | The tenancy anchor. Resolved through the host-injected client model at read time, not a relationship. |
| `scribble_engagements.owner_id` | lotek `User` | int **or** UUID | Attribution only. Never an access gate. |
| `scribble_findings.source_finding_id` | lotek `Finding.id` | int | Set when a scan finding is promoted; the key promotion dedupes on. |
| `scribble_findings.asset_id` | lotek `Asset` | int | Optional. |
| `scribble_enrichment_proposals.finding_id` / `.engagement_id` / `.decided_by` | lotek core rows | UUID | This table is v2-native: UUIDv7 PK, `Uuid` columns throughout, `engagement_id` NOT NULL for tenancy. |

`client_id`/`owner_id` use a custom `SoftHostId` column type precisely because a lotek v2 host has
UUIDv7 primary keys while a standalone/legacy one has sequential ints — both round-trip.

Job→Report Board linkage is **not** a Scribble column on lotek's `Job`. Promotion records it on lotek's
own generic `Job.promoted_extension` / `Job.promoted_ref_id` through the host seam, the same two columns
any extension uses; core never interprets what `ref_id` means to the extension that wrote it.

Scribble also never imports lotek's `Finding`/`Job` ORM classes. It reads
`get_job` / `list_findings` / `get_finding` off the injected host services namespace, which return plain
DTOs. Severity validates against the host's own enum when injected; the two vocabularies are
value-for-value identical (`info` `low` `medium` `high` `critical`), so mounting never changes which
severity strings are accepted.

---

## Machine (PAT) API

Twenty-three routes under `/scribble/machine`, Bearer-token authenticated, scope-gated, CSRF-exempt. They
mint no auth of their own: the blueprint's `before_request` delegates to the host's PAT authenticator, and
each route's scope check delegates to the host's own RBAC. `write` scope already implies the token's
user is operator/admin, not a demoted viewer.

**Anything the browser board can do to a finding, a PAT can do too** (since ext#41). That was not true
before: the machine API could create a finding and nothing else, so an agent could not read back what it
had authored, fix wording, group, reorder or delete — its only recovery was delete-and-recreate, which it
also could not do. The board routes below share their mutation logic with the cookie UI
(`scribble/findings_service.py`), so the two surfaces cannot drift on ordering or cascade behaviour.

### Report Boards, templates, evidence, promotion

| Method · path | Scope | Purpose |
|---|---|---|
| `POST /scribble/machine/engagements` | write | Create a Report Board. `name` **and** `client_id` required when mounted; optional `scope_type` (default `external`), `company_name`. Every string is length-capped to its column width (400, never a Postgres truncation 500). |
| `GET /scribble/machine/engagements` | read | List the Report Boards this token may see (scoped — never the whole table). |
| `GET /scribble/machine/engagements/<engagement_id>` | read | One Report Board + `finding_count` / `group_count` / `artifact_count`. |
| `GET /scribble/machine/engagements/<engagement_id>/report` | read | Stream the rendered deliverable: `?format=html` (default) or `docx`. Emits an `ext:scribble:report_read` audit row. |
| `POST /scribble/machine/templates` | write | Author a reusable vuln template. Excluded from AUTOMATIC vuln-map adoption (`machine_authored`). `name`/`category`/`cvss_vector` are length-capped like every other string on this surface. |
| `GET /scribble/machine/templates` | read | List active library templates. Filters: `?q=` (name contains), `?category=`, `?severity=`. |
| `GET /scribble/machine/templates/<template_id>` | read | One template with full `content_json`, CVSS and references. 404 if missing or retired. |
| `POST /scribble/machine/engagements/<engagement_id>/findings` | write | Add a finding from a `template_id`, by promoting one `lotek_finding_id`, **or** by authoring directly from `title` + `severity`. Optional `group_id`, `target_host`, `target_port`, `target_url`. String values are length-capped to their column widths (a 400, never a Postgres truncation 500) — the same caps `PATCH` enforces. |
| `POST /scribble/machine/engagements/<engagement_id>/artifacts` | write | Upload evidence — `multipart/form-data` (`file` field) or JSON with `content_base64` (aliases `data_base64`, `data`) + `filename`. Optional `finding_id`, `caption`, `kind`, `placement`, `idempotency_key`. The response echoes `finding_id` (null = attached to the Report Board itself, which renders in the report's Evidence appendix) and `finding_id_dropped`, which is `true` when the request named a `finding_id` that was not honored — a WELL-FORMED id belonging to another Report Board (or to none at all) is silently dropped rather than 404'd (see the comment at the check — refusing it would leak whether that id exists), and this is how a caller detects the drop. A `finding_id` that does not **parse as a UUID** (scribble's finding ids are UUIDv7, since lotek#335) is refused `400 invalid finding_id` rather than dropped, so `finding_id_dropped: false` cannot mean "your id was gibberish"; an empty/absent one still means Report Board-level. Also optional: `include_in_report` (default `true`) — send `false` for working material you are attaching but do not want in the client deliverable. The response echoes `include_in_report` alongside the two `finding_id` fields. |
| `GET /scribble/machine/engagements/<engagement_id>/artifacts` | read | List the Report Board's evidence — the review surface for what a report is about to publish. `?unattached=1` narrows to the Report Board-level rows (`finding_id` null) the Evidence appendix ships. Each row carries `include_in_report`, `byte_size`, `caption`, `created_by`, `created_at`. |
| `POST /scribble/machine/engagements/<engagement_id>/artifacts/<artifact_id>` | write | Change `include_in_report` and/or `caption` on one artifact; omitted fields are unchanged. The artifact is addressed THROUGH its Report Board, so an id belonging to another Report Board is 404 whatever the caller's grants are. |
| `POST /scribble/machine/engagements/<engagement_id>/attack-paths` | write | Link a vector attack-path diagram into the report's Attack Paths block (ext#48). Scribble has no seam to reach vector directly, so the caller does the fetch: `GET` vector's `/vector/machine/diagrams/<id>/export.html` (already self-contained) and POST the result here as `embed_html`, plus optional `diagram_ref` (vector's diagram id, provenance only), `caption`, `include_in_report` (default `true`), `idempotency_key`. The snapshot is embedded verbatim in a sandboxed `<iframe sandbox="allow-scripts">` (no `allow-same-origin`) — never parsed or executed server-side. Capped at 10 MiB. A Report Board with no linked diagram renders no Attack Paths section at all (the block is fully backward-compatible). |
| `GET /scribble/machine/engagements/<engagement_id>/attack-paths` | read | List the diagrams linked to this Report Board — the review surface for what the Attack Paths block will publish. Each row carries `caption`, `include_in_report`, `order_index`, `has_embed_html` (the snapshot body itself is omitted from the listing). The list is under **`attack_paths`**. |
| `GET /scribble/machine/engagements/<engagement_id>/attack-paths/<attack_path_id>` | read | One linked attack path **including** its stored `embed_html` snapshot (which the listing omits — a row can be 10 MiB). |
| `PATCH /scribble/machine/engagements/<engagement_id>/attack-paths/<attack_path_id>` | write | Edit in place: `include_in_report` and/or `caption`. `include_in_report: false` is the **non-destructive** way to keep a wrongly-linked diagram out of the deliverable — reach for it before `DELETE`. An unknown field is a 400. |
| `DELETE /scribble/machine/engagements/<engagement_id>/attack-paths/<attack_path_id>` | write | Unlink the diagram and delete its snapshot. Survivors are re-packed to a contiguous `order_index`. Only Scribble's snapshot is destroyed — the source diagram lives in vector, so a delete is recoverable by re-linking. |

Every id in a machine route's PATH is a **`<uuid:>`** converter (Scribble's PKs became UUIDv7 in #36 /
lotek#335), so a value that is not a UUID does not match the rule at all and answers a routing 404 —
which is also the correct answer for "no such id", and no view runs. Before that, the ids were `Integer`
and the converters were bounded by hand (`int(min=1, max=2147483647)`): Werkzeug's bare `<int:>` has no
maximum, so a 30-digit path segment routed successfully and then 500'd inside `db.get()` (`OverflowError`
on SQLite; on Postgres a `DataError` that also poisons the open transaction).
`tests/test_scribble_machine_tenancy.py::test_every_machine_route_id_converter_is_BOUNDED` still fails if
a route is ever added with an unbounded integer converter. 🔴 The **cookie** blueprints still use bare
`<int:>` — same defect, session-authenticated, not swept here.
| `POST /scribble/machine/engagements/<engagement_id>/promote-job/<job_id>` | write | **Bulk-promote every finding of a scan job** into the Report Board. |
| `POST /scribble/machine/vuln-map` | write | Curate a scan-finding → template mapping. `template_id` required, plus at least one of `source`, `title_pattern`, `dedupe_prefix`. |
| `GET /scribble/machine/vuln-map` | read | List the mappings. |
| `POST /scribble/machine/resolve-template` | read | Resolve `(source, title, dedupe_key)` to a mapped `template_id`, or null. |

### The board: findings CRUD, grouping, ordering

| Method · path | Scope | Purpose |
|---|---|---|
| `GET /scribble/machine/engagements/<engagement_id>/findings` | read | Every finding **in board order** — the flat board list (`groups[]` each with their `findings[]`, plus `ungrouped[]`). `count` is board rows; `top_level_count` is how many findings the **report** renders, which is the smaller number whenever promotion nested per-host children, a group or finding is excluded from the report, or a finding's status dispositions it out (a `false_positive` — see below). |
| `GET /scribble/machine/findings/<finding_id>` | read | One finding in full: content blocks, evidence artifacts, and its promoted per-host `children`. |
| `PATCH /scribble/machine/findings/<finding_id>` | write | Partial edit: `title`, `severity`, `confidence`, `status`, `category`, `cvss_score`, `cvss_vector`, `target_host`/`target_port`/`target_url`, `analyst_notes`, `include_in_report`, and prose (`description`/`remediation`/`references` as text, or `content_json` per block — always sanitized; each value must be a real ProseMirror doc (`{"type": "doc", …}`), and a value that is not one is a **400**, never a silently emptied block). Omitted = unchanged, explicit `null` = cleared, and an **empty** `description`/`remediation`/`references` (`""` / `[]`) **clears that prose block**. An **unknown field is a 400**, not a silent no-op. |
| `DELETE /scribble/machine/findings/<finding_id>` | write | Delete the finding **and its evidence** (artifact rows + files), its co-editing CRDT state and its per-finding variable values. Nested per-host **children are detached, not deleted** — their ids come back in `detached_children` and they become top-level findings — and a checklist item that linked to it keeps its place with `finding_id` cleared. |
| `POST /scribble/machine/findings/<finding_id>/move` | write | `{"group_id": <id\|null>, "order_index": <int>}` — set group + position. `group_id` is required (`null` = ungrouped). |
| `POST /scribble/machine/engagements/<engagement_id>/findings/move` | write | **Bulk** move: `{"finding_ids": [...], "group_id": <id\|null>, "order_index": <int>}`, listed order preserved. Atomic — one id outside the Report Board refuses the whole request. At most **500** ids per call (`order` on the reorder route likewise). |
| `POST /scribble/machine/engagements/<engagement_id>/groups` | write | Create a report section. `name` required; optional `assessment_type_id`. |
| `PATCH /scribble/machine/engagements/<engagement_id>/groups/<group_id>` | write | Rename (`name`), toggle `include_in_report`, or set `order_mode` (`auto_severity` \| `manual`). |
| `DELETE /scribble/machine/engagements/<engagement_id>/groups/<group_id>` | write | Delete the section; its findings are **detached, not deleted** (they return to `ungrouped`). |
| `POST /scribble/machine/engagements/<engagement_id>/groups/reorder` | write | `{"order": [group_id, ...]}` — top-to-bottom section order. Stale/foreign/duplicate ids are ignored; unmentioned sections keep their relative order at the end. |

Ordering semantics worth knowing before you drive these:

- **`order_index` on a move is a slot in the RENDERED order**, not a raw column write. An `auto_severity`
  group renders worst-severity-first, so `order_index: 0` means "where the board currently shows the first
  card", which is what the browser sends too. It must be **`>= 0`** — `0` already means "before the first",
  so a negative index is a 400 rather than something clamped (clamping reversed a bulk move's listed order,
  every insert landing in slot 0 and pushing the previous one down).
- **The board list is FLAT; the report NESTS.** Promotion aggregates per-host instances of a vuln type under
  a parent finding, and the renderer draws those children inside their parent's card. They are separate rows
  on the board (and in `GET …/findings`), which is deliberate — `order_index` indexes that flat list. So
  `count` over-reports what a client sees: quote `top_level_count`. `GET /findings/<id>` returns a parent's
  `children` explicitly.
- **Any move flips the destination group to `order_mode: "manual"`** — a deliberate placement outranks
  severity ranking. `PATCH …/groups/<id> {"order_mode": "auto_severity"}` is the way back ("re-rank by
  severity").
- **A group from another Report Board is a 404**, never a silent re-home, on both move routes.
- Every mutating route above emits an `ext:scribble:*` audit row and honours `Idempotency-Key`. One
  exception worth knowing: a **retried `DELETE` answers 404**, because the route authorizes the finding
  before it reaches the idempotency seam and by then the row is gone. The effect is still idempotent.

**Discovery — `GET /scribble/machine/openapi.json` (read scope).** An agent does not need this table.
This surface publishes its own OpenAPI 3.1 document, generated by introspecting the live `url_map` plus
the declared response schemas in `scribble/openapi.py`, so it describes exactly the routes THIS instance
has. lotek's `GET /api/v1/openapi.json` lists these routes too (it keys off the same `require_scope`
stamp) and is the right document when you are driving core *and* extensions together — but it documents
no **response** bodies, and the response side is the half a client has to guess. Guessing it wrong is
silent: a driver that assumed `attack_paths` when the payload said `diagrams` reported an uploaded
attack path as *missing* (#116). Prefer the scribble document when writing a scribble client.
`GET /api/v1/guide` is the prose companion for the auth scheme, token format and error envelope; this
page does not restate them.

**Response shapes that have surprised clients** (all three are described precisely in the OpenAPI
document — this is the prose version):

- **`GET …/attack-paths` returns `attack_paths`.** The original key was `diagrams`, which matched
  neither the route nor the resource. `diagrams` was kept as a deprecated alias for one release and
  removed in [#121](https://github.com/ShyftXero/lotek-extensions/issues/121). Use `attack_paths`.
- **`GET …/findings` nests.** Findings live in `groups[].findings[]` plus `ungrouped[]`; there is **no**
  flat top-level `findings` key, so `for f in body["findings"]` raises `KeyError`. `count` is board rows
  (children included); `top_level_count` is what the report renders.
- **Every finding carries `finding_id` as well as `id`.** Same value. `finding_id` is the field name the
  artifact-upload route *accepts*, so reading a finding back and passing `f["finding_id"]` straight to an
  upload used to raise `KeyError`. `id` remains canonical and is not going away.

### Refusal codes worth knowing

| Situation | Response |
|---|---|
| Extension disabled / not mounted | Flask's plain **404** — the blueprint does not exist. There is no "extension not enabled" 503 to special-case. |
| Mounted without a host bundle (standalone Scribble) | **503** `unavailable` — the machine API refuses rather than running unauthenticated. |
| Report Board missing, **or** its client outside your grants | **404**, byte-identical either way. Never 403 — a distinguishable refusal is an existence oracle over the whole id space. |
| Finding missing, **or** belonging to a Report Board outside your grants | **404** `finding not found`, byte-identical either way. `/findings/<id>` carries no Report Board id in the URL, so tenancy is resolved from the row's OWN `engagement_id` — a finding id cannot be paired with a Report Board id you do hold. |
| Group missing, **or** belonging to a different Report Board | **404** `group not found on this engagement`, one message for both. |
| `client_id` outside your grants on create | **404**, same reasoning — and byte-identical for "no such client" and "exists but you hold no grant". The `detail` carries a STATIC next-step hint: a core client created with `POST /api/v1/clients` is *record-only*, and the first engagement under it (`POST /api/v1/engagements`, **admin-only**, which self-grants the creator an `operator` membership) is what mints the membership Scribble checks. Appended unconditionally, so it distinguishes nothing between the two cases. |
| `client_id` omitted while mounted | **400**. A client-less Report Board is readable by nobody, creator included, so creating one is a 201 for work that produced nothing usable. |
| Job missing, or one you cannot view | **404**, decided inside the host, never by Scribble. |
| Artifact over 25 MiB | **413**. |
| A string longer than its column, or a `cvss_score` outside 0.0–10.0 | **400** at the boundary. Bounded in code, not left to the database: on Postgres an over-long `String(n)` value raises `StringDataRightTruncation` (a 500 for what is really a bad request), and SQLite hides it entirely. |
| More than **64** `content_json` blocks, or more than **500** `references` entries | **400** at the boundary, on every route that writes content (`PATCH …/findings/<id>`, `POST …/findings`, `POST /templates`). These are the two content inputs whose *length* costs work per element and whose cost is **persistent** — they land in `content_json`, so every later render of that finding walks them again. Measured before the cap: 5,000 blocks in one 204 KB `PATCH` stored 5,001 blocks; a 200,000-entry `references` list stored 22.2 MB into a single finding. A real deliverable uses three blocks and a handful of references, so the caps are far above legitimate use. A single block's *prose length* is deliberately NOT capped (a long write-up is legitimate; the request body is already bounded by the host's `MAX_CONTENT_LENGTH`). |

### Getting scan findings in

```
1. Run a scan in lotek                 job completes, findings normalized
        |
2. POST /scribble/machine/engagements  { "name": "Q3 external", "client_id": <the job's client_id> }
        |
3. POST /scribble/machine/engagements/<id>/promote-job/<job_id>
        |                              -> every scan finding lands in the engagement,
        |                                 template-rendered or bridged verbatim
        |                              -> { engagement_id, promoted, skipped, parents }
4. Arrange the board                   POST …/groups, POST …/findings/move (bulk), …/groups/reorder
        |                              -> sections, ordering, exclude what doesn't belong
5. Edit each finding                   GET …/findings (read back) then PATCH …/findings/<id>
        |                              -> write-ups, severity/CVSS/target; POST …/artifacts for evidence
        |
6. Export                              HTML (print to PDF) / zip / .docx
```

The easiest source of a correct `client_id` is the job you are about to promote — `GET /api/v1/jobs/<id>`
returns it, and a Report Board collecting a job's findings belongs to that job's client by construction.

Promotion behaviour worth relying on:

- **Explicit and operator-triggered.** There is no automatic post-scan hook. The job Details tab's **Add to report** button (`adopt_job_by_core`) resolves or creates a Report Board and pours the job's findings in one step — nothing floods a Report Board without operator action. A job page surfaces the assigned Report Board's name after a promotion.
- **Inconclusive coverage needs a confirmation.** When a job's scan coverage was never measured, or no
  module produced evidence, **Add all findings to report** and **Add selected findings to report** add
  nothing at first. A page explains why and offers **Add anyway (coverage inconclusive)**. Confirming adds
  the findings and writes a coverage note, attributed to the operator, into the report.
- **Idempotent.** Every promoted finding stamps `source_finding_id`, so a re-run skips exactly what it
  already promoted regardless of title collisions across hosts, and re-POSTing a single
  `lotek_finding_id` returns the existing finding with `"deduped": true` instead of a duplicate.
- **Template-aware.** Each finding resolves to a library template, by its CVE first and then through the
  VulnMap, and is rendered from that write-up. Failing a match, it is bridged verbatim from the scan
  finding's own prose, and a CVE lookup may fill what is empty (see *CVE details*).
- **Aggregating.** Findings that resolve to the same template are nested one level: a parent finding
  carries the write-up, per-host children carry their own target and evidence. The **HTML/PDF** report
  renders that nesting — including each child's own attached evidence, inside that child's row (see
  *Reports*); the `.docx` renderer still emits a text-only *Affected Hosts* list with no child evidence.
  (Nesting is produced by promotion; there is no drag-to-nest control on the board.)

### VulnMap resolution order

`scribble_vuln_map` is a small operator-curated table with a real foreign key into the template library.
Resolution is **most-specific-first**:

1. `dedupe_prefix` — the finding's `dedupe_key` starts with the prefix; longest prefix wins, ties break
   to the lowest id.
2. `source` + `title_pattern` — case-insensitive glob against the finding's title (`*sql injection*`
   for a substring match; a plain string matches exactly).
3. `source` alone.

A stale mapping (template deleted or retired) resolves to null, so the caller cleanly falls back to the
verbatim bridge instead of erroring.

### Facts → report variables

Beyond the 10 structural built-ins, a promoted finding's `{{VARIABLE}}` placeholders are filled from the
scan tool's own structured evidence — the neutral facts a tool declares it emits, mapped to Scribble's
variable vocabulary **declaratively**, by rows in `scribble_variables` (`from_facts` + an optional
`target_column`). No tool name and no `if source == …` branch exists anywhere in the mapping, on either
side of the host boundary. `target_column` is allowlisted to `target_host`, `target_port`, `target_url`
and re-checked at the write site, so a hand-edited row can never steer a write at an arbitrary column.

When several child findings aggregate under one parent, group-level variables are synthesized
deterministically — `AFFECTED` is the sorted distinct hosts, `ACCOUNTS`/`OBJECTS` the union across
children, `AFFECTED_COUNT` and `MAX_SEVERITY` derived the obvious way. Table-driven pure functions, no
model in the loop.

---

## Deliverables

The live HTML view and the downloadable exports use the same Report Board context (`ReportContext` —
the single structure both renderers consume, so HTML and `.docx` cannot drift apart):

| Route | Output |
|---|---|
| `GET /scribble/engagements/<id>/report` | Live self-contained HTML, assets embedded. |
| `GET /scribble/engagements/<id>/report/export?format=html` | The same page as a downloaded `<name>-report.html`, artifacts inlined. |
| `GET /scribble/engagements/<id>/report/export?format=zip` | `<name>-report.zip` — `report.html` beside an `artifacts/` folder it links into. |
| `GET /scribble/engagements/<id>/report/export?format=pdf` | `<name>-report.pdf`, the DOCX output converted server-side; requires the configured converter (HTTP 503 when unavailable). |
| `GET /scribble/engagements/<id>/report/export?format=csv` | `<name>-report.csv` — structured export. |
| `GET /scribble/engagements/<id>/report/export?format=json` | `<name>-report.json` — structured export. |
| `GET /scribble/engagements/<id>/report.docx` | `<name>-report.docx`, rendered via `docxtpl` from Scribble's own authored `default.docx`, evidence images embedded inline. Editable in Word. |

What enters the report: groups in board order (a synthetic *Ungrouped* bucket last), findings ordered by
the group's own mode, `include_in_report` respected at group, finding **and** artifact level, plus a
severity rollup, a generated executive-summary narrative paragraph, and any assigned checklists that opt
into the report.

**A finding's `status` now decides how it lands in the deliverable** (lotek#618, 2026-09-04 — it was
dropped entirely before, which meant a finding you had marked `false_positive` or `fixed` still drove the
client's overall risk rating). One predicate, `scribble.enums.report_disposition`, maps status to a
**disposition**, and every surface — the HTML, the .docx and the rollup — reads that one answer:

| status | disposition | in the report? | drives the risk rating? | label shown |
|---|---|---|---|---|
| `new` | `live` | yes | yes | *(none — nothing to say)* |
| `triaged` | `live` | yes | yes | Triaged |
| `needs_retest` | `live` | yes | yes | Awaiting retest |
| `fixed` | `remediated` | yes | **no** | Remediated |
| `accepted_risk` | `accepted` | yes | **no** | Risk accepted |
| `false_positive` | `excluded` | **no** | no | — |

- **Inclusion is `include_in_report` AND a non-`excluded` disposition.** `include_in_report` remains your
  explicit veto for anything else you want held back; marking a finding `false_positive` removes it from
  the client deliverable on its own, and there is deliberately no "excluded findings" annex.
- The severity rollup, the risk banner and the narrative count **live findings only**. The rollup also
  carries `disposition_counts` (live / remediated / accepted / excluded) so you can see the shape of the
  deliverable — "1 issue, 2 closed out" — rather than inferring it from what is missing.
- The label appears as a chip on the finding and a **Status** column in *Findings at a glance*, and both
  are omitted entirely when every finding is `new` — an untouched Report Board's report is unchanged.
- Labels are deliberately conservative: "Remediated", not "Fixed (verified)". Scribble records that you
  set a status; it does not record that anyone verified a fix, and the report may not claim otherwise.
  Promoted per-host findings render **nested inside their parent's card** (one level), so the report
  shows fewer top-level findings than the board has rows — `GET …/machine/engagements/<id>/findings`
  answers that number as `top_level_count`. It applies the report's own inclusion predicate
  (`enums.report_visible`), so a `false_positive` is absent from it as well as from the document: the
  two numbers cannot disagree, and a drift guard in
  `tests/test_report_disposition_single_source.py` fails if a second copy of the rule appears.

**Evidence reaches the document wherever it is attached** (ext#40, 2026-08-17 — it did not before), in
**both** deliverables (the `.docx` half followed in issue #54; the table below used to record it as an
outstanding gap and no longer does):

| attached to | where it renders (HTML/PDF) | `.docx` |
|---|---|---|
| a top-level finding | that finding's evidence gallery | yes — the finding's evidence list |
| a nested per-host **child** finding | inside that child's row of the parent's *Affected hosts* table | yes — inside the parent's *Affected Hosts* list |
| the **Report Board** (no `finding_id`) | the **Evidence** appendix section, last in the document | yes — the *Evidence Appendix* section |

**Every figure is numbered `Figure N — …`, continuously across the report, and the number is the SAME in
both deliverables** (ext#117). The numbers are assigned once, in `reporting/context.py`'s
`number_figures`, in document order — each finding's evidence (each nested child's first, then the parent's own),
then the attack-path diagrams, then the engagement-level appendix. That is the order both the `default`
and `compliance` HTML templates render and the order `render_report_docx` appends its post-render
sections in, which is what makes the two agree structurally rather than by two renderers separately
remembering to. In the HTML each figure also carries an `id="fig-N"` anchor, so a finding's body text can
cross-reference `#fig-3`. Numbering is assigned to **every** gallery artifact, embedded or not: embed
success depends on the renderer's inlining budget and on whether the caller supplied an artifact reader,
so numbering off it would give one Report Board two different sequences — and for the same reason an
artifact whose bytes did *not* embed still prints the same caption text it would have printed if they
had. Because a child's figures now come first and children sit in a `<details>` that is closed by
default, the report's existing `beforeprint` handler is what keeps **Ctrl+P / Save as PDF** producing a
sequence that opens at Figure 1 rather than Figure 2 — it was a readability nicety before and is
load-bearing now, so it is pinned by a browser test.

The shipped Layouts (`default`, `compliance`, `no-findings`) keep `findings → diagrams → evidence` in
relative order where they carry those blocks, which is what makes the agreement structural. The `.docx` has
no Layout concept, so a future Layout that **dropped** a figure-bearing block would need `number_figures`
to become Layout-aware.

**The `no-findings` report mode** (#470) is a report *style* for an engagement that produced no findings,
or only Informational ones — selectable from the Layout switcher and persistable by applying its *No
findings* preset in the section composer (which writes `section_order`, so the `.docx` honours it too). It
drops the findings analysis (rollups, severity ratings, chains, retest) and leans on the existing Summary (which already renders the
*No Findings* banner and the clean-result narrative at zero findings) plus two editable prose blocks that
answer *why aren't there any findings?*: **Goals** and **Identified Strengths**, with **Recommendations**
supplied by the existing Strategic Recommendations block. The block order is `cover → toc → goals →
methodology → summary → findings → diagrams → strengths → strategic → evidence`. `findings` and `diagrams`
render nothing in a clean report; an Informational finding prints in full, because the Summary names and
links it. A finding rated above Informational prints too, and the live preview (never the export) warns the
operator that the mode doesn't fit. Both new blocks are **OFF by default** in every
other Layout (added to `DEFAULT_SECTION_ORDER` disabled, like the appendices), so a standard report is
byte-identical to before they existed. Their prose is editable per report (the *Report Prose* card on the
engagement page) and reuses the standing-prose seam: **Goals** prefills a generated, honest, present-tense
default and dedups against it exactly like Methodology; **Identified Strengths** has no generated default
and **omits the whole section when empty** — the renderer cannot invent a strength, and the issue says to
omit it when scope was too limited to praise.

**A no-findings section within a larger report**: each section's card on the board has a *No-findings
statement* box (`FindingGroup.no_findings_text`). It prints under *No findings in this section.* in the HTML
and the `.docx`, and only while the section has no finding in the report.

All authored prose (Methodology, Scope, Goals, Identified Strengths, section statements) resolves the
engagement-wide `{{VARIABLE}}` keys, which the prose editors offer under *Insert variable…*: `COMPANY_NAME`,
`ENGAGEMENT_NAME`, `ASSESSOR`, `TODAY`, `START_DATE`, `END_DATE`. A key without a value stays visible as its
tag. Nothing else is evaluated: a payload such as `{{7*7}}` prints as typed.

A Report Board-level artifact is exposed to the renderers as `ReportContext.artifacts` (an additive field
on the otherwise frozen contract) and rendered by the `evidence` block; the section — and its toolbar
link — are absent when there is nothing unattached, which is the normal case.

**Only IMAGES are embedded in the HTML deliverable, and only within a budget.** `report.html` is a single
self-contained file a client receives, and a base64 `data:` URI is 1.33x the file held whole in one string:
three 5 MiB captures attached at Report Board level rendered a 20.0 MiB document (measured), and since the
upload cap is 25 MiB *per* artifact, twenty of them would build ~660 MB per report read. So a non-image
artifact — a `.pcap`, a raw scan dump, vector's `export.html` — is **named** in the report (filename,
caption, recorded size, marked *not embedded*) and its bytes are never read; an image over
`_MAX_INLINE_ASSET_BYTES` (8 MiB), or past `_MAX_INLINE_TOTAL_BYTES` (48 MiB) for the whole render, gets the
same chip. `export_zip` is the delivery path that carries non-image bytes: every artifact goes out as a real
file under `artifacts/`. The appendix also lists at most 200 items and says how many it withheld — a
truncated evidence list that did not admit it would be the same silent omission ext#40 is.

🔴 **A Report Board-level upload PUBLISHES by default — that is a decision, and it is reviewable.** ext#40
changed what an unattached artifact means: it used to reach no deliverable at all, so "unattached" was in
practice "not in the report", and after ext#40 the Evidence appendix ships it. The default is still to
publish, because an agent attaching Report Board-level evidence over the machine API is usually attaching
evidence *for the report* and flipping the default would restore the exact silence ext#40 filed. What was
added alongside it is the ability to decide and to check:

- **Decide at upload.** `include_in_report: false` on the upload attaches the file without publishing it —
  for working material (a raw scan file, internal notes, a `.pcap`, vector's `export.html`). The response
  echoes `include_in_report` either way, so it is never a silent outcome.
- **See the set.** `GET /scribble/machine/engagements/<id>/artifacts?unattached=1` (machine) or
  `GET /scribble/api/engagements/<id>/artifacts` (cookie, ext#51) lists exactly the rows the appendix
  publishes, each with its `include_in_report`. The cookie route lists every artifact on the
  Report Board — finding-attached and Report Board-level alike — where `GET /scribble/api/findings/<id>/artifacts`
  by construction cannot show a `finding_id`-null row. The **Report Board page** also has its own "Engagement
  evidence" panel now (ext#51): the same include/caption/delete controls the finding editor's gallery has,
  for evidence attached to the Report Board rather than to a finding — before this the rendered report was
  the only place these rows became visible.
- **Take one back out.** `POST /scribble/machine/engagements/<id>/artifacts/<artifact_id>` with
  `{"include_in_report": false}`, or from a session the cookie routes `POST /scribble/api/artifacts/<id>`
  and `.../delete` (both reachable from the Report Board page's evidence panel).

Note what still holds regardless: **rows that predate this change were created under the old meaning**, so
the first render after upgrading publishes any Report Board-level artifact an operator attached on the
reasonable assumption that nothing rendered it. Use the list route (or the Report Board page's evidence
panel) on an existing Report Board, and read the Evidence appendix, before sending a report.

**The printed deliverable opens like a document** (ext#43, 2026-08-17 — it opened on the masthead and then
straight into the executive summary before). Two blocks exist only in `@media print`:

| block | what it is |
|---|---|
| `cover` | Title page: client, engagement, assessment kind, then Client · Assessment type · Testing window · Assessor · Report date · Engagement reference — **only the rows the engagement records**, an empty field is omitted rather than printed as `—` — plus the *Confidential* badge and the handling notice. |
| `toc` | Contents: sections at level 1, each section's top-level findings (with severity) at level 2. |

Both are `display: none` on screen: the sticky toolbar's section jumps and the *Findings at a glance* index
already do that navigation live, and on paper both of those are gone. So these two blocks change nothing on
screen (the summary's front matter, below, is a deliberate on-screen change and the only one). On paper the
cover **replaces** the masthead (`body.has-cover .masthead`) — the masthead is a
`<header>` before `<main>`, so leaving it visible would print it ahead of the cover; a template with no
`cover` block keeps its masthead and its title. The contents are **derived** from the template's block list
plus the same conditions the block renderers use, so they cannot list a section the document lacks (and a
test asserts the reverse too, so a new section cannot go missing from them). They carry no page numbers:
that needs `target-counter()`, which Chrome's print engine does not implement.

**The executive summary leads with prose.** Front matter first — an *Engagement overview* (clauses built
from `scope_type` / dates / `ASSESSOR`, each omitted when the field is empty, then the generated narrative)
and a standing *Scope and limitations* statement — with the risk banner, severity bar, metric tiles and
findings index below it. The severity bar now carries rating definitions, so a reader who did not run the
assessment can tell what *High* means. There is still **no per-Report Board editable prose field** anywhere in
the model: the standing text is template-level boilerplate in `render_html.py`
(`_COVER_HANDLING`/`_LIMITATIONS`/`_SEVERITY_DEFINITIONS`), and an authored engagement overview needs a
schema + editor change (see `plans/fix-scribble-report-render-sweep.md`).

**Standing prose may describe METHOD and state LIMITATIONS; it may not assert that work was performed.**
That is a hard rule, pinned by `tests/test_report_standing_prose.py`, and it exists because the renderer has
no way to know: scribble's headline workflow bulk-promotes a whole scan job, so a deliverable can be forty
promoted findings — and the prose is emitted over the assessor's name, next to a section titled *Compliance
Attestation*, with no flag or template that removes it (the report-template registry is frozen data, not an
editor). Two claims were dropped for exactly that reason on 2026-08-17: *"Every candidate weakness was
validated by hand before it was reported"* (the methodology phase is now **Validation**, describing method
in the present tense and saying what a tool-carried finding rests on) and *"Testing was non-destructive …
anything outside the agreed scope was not touched"* (replaced by a coverage bound — what the report does
**not** claim). Rules-of-engagement statements of that kind belong in the per-Report Board prose field a human
writes. The methodology lead now says so outright: it is *a standing description of method, not a log of
what was done on this Report Board.*

The replacement for the second one then said it again in different words and had to be fixed twice:
*"Systems, accounts and techniques outside them were not examined"* is the same past-tense assertion about
conduct, and the phrase list in that test matched `was not touched` and sailed straight past it. The bullet
now reads *"This report makes no claim about systems, accounts or techniques outside them"* — a fact about
the document, true however the findings got here. Worth knowing when you edit this prose: **a phrase
blacklist is a weak instrument**; a rewording is always one edit away from getting past it, so the standing
text has to be read, not just tested.

**Methodology always renders.** With coverage checklists it is *Methodology and Coverage* and they are the
record; with none it is *Methodology* carrying a standing phased description plus framing for the
assessment types this report's sections actually use, and an explicit note that no Report Board-specific
coverage checklist was recorded (so the default cannot be misread as an attestation). The toolbar's
section links are derived from the anchors the blocks actually rendered, so a link into an empty or absent
section is structurally impossible (ext#42) — the toolbar also carries the back-links, leaving the
masthead as the document's own title block (ext#45).

Scribble can export a PDF on the server using the configured Gotenberg converter. It converts the DOCX
output, so it is not the same as printing the HTML view. If PDF conversion is unavailable, the export
returns HTTP 503; browser print-to-PDF remains available from the HTML view. Choose DOCX when the
recipient needs an editable copy.

**The attack path reaches the `.docx` too** (ext#115). The HTML embeds vector's self-contained
`export.html` in a sandboxed iframe and the animation plays; Word has no browser, so `render_docx`
appends an **Attack Paths** section instead — placed before the checklists and the evidence appendix so
the `.docx` section order matches the HTML block order. Per diagram it draws the same geometry the viewer
draws (`zone` is the column, `row` is the row — `vector-viewer.js`'s `geometry()`) as a native Word table,
then the phase walkthrough and the connections resolved to node labels, with the numbered caption
beneath. The model is read out of the `<script type="application/json" id="vap-model">` block vector's
`render.py` already embeds in the stored snapshot — Scribble does not import vector and executes nothing;
every field is coerced and capped, under Scribble's own bounds (zones/rows/phases/edges, and how much
snapshot it will scan at all), because `embed_html` arrives over a PAT POST and nothing proves it came
from vector. A snapshot it cannot read still emits the heading, the caption, and an explicit note that the
figure is interactive in the HTML report: before ext#115 the Word deliverable dropped the diagram in
total silence, which is the defect. Four bounds make a hostile snapshot survivable, all of them found
by this branch's own security review: extraction is **linear** `str.find` scans, not a regex
(the regex it replaced was O(n²) — `"<script " * 8000` measured 15.9s, extrapolating to ~71 minutes at
1 MiB, inside the 10 MiB the link route accepts, on a `re` engine that never yields the GIL to the
gevent hub); `json.loads` runs with `parse_constant` so `Infinity`/`NaN` cannot reach an `int()` and
raise `OverflowError`; every string is scrubbed of the 23 XML-illegal control characters lxml refuses
(three classes — C0 controls, lone surrogates and the noncharacters `FFFE`/`FFFF` — all of which arrive
as the six ASCII characters of a JSON escape, so the route's NUL scrub never sees them); and the node
count, the per-section diagram count and a **section-wide scan budget** are all capped, with the
shortfall named in the document. The shortfall is counted against what the table actually **drew**, not
against the caps, so hosts that vanished with a dropped zone are named too. The rendition also follows
the viewer's own status-chip precedence (an explicit state label wins verbatim; an unknown state key is
not a chip; a node with no state shows its role) so the Word table and the diagram read the same. A raster still was rejected — a `.docx` picture must be raster, and
the diagram only becomes pixels once a browser has run the viewer, so it would mean shipping a headless
browser (or a second, drifting Python renderer) into a mounted extension.

**Printed, the embedded diagram shows its FINAL keyframe.** vector's viewer jumps to the last phase on
`beforeprint` and restores the reader's phase on `afterprint`, and its `@media print` block drops the step
controls and stops the animations — otherwise the printed page rasterized whatever phase the walkthrough
happened to be on, normally the intro, i.e. an empty diagram. One caveat, **not** fixed: the report
embeds each diagram in a `loading="lazy"` iframe, so a diagram still below the fold when the parent
prints may never have booted, and then there is no listener to fire. Scroll it into view first, or use
the toolbar's *Print* button. The print stylesheet marks the elements whose BACKGROUND carries meaning
(severity bar and legend, severity tags/badges, the metric and methodology tiles) `print-color-adjust:
exact`, so they survive Chrome's *Background graphics: off* — the print-dialog default, under which the
severity block used to print blank (ext#39). It also pins the light paper palette at a specificity that
beats the dark-theme selectors (`:root:not([data-theme="dark"]), :root[data-theme="dark"]`, 0-2-0 — a plain
`:root` loses to them however late it appears), so printing from a dark-mode browser does not put near-white
ink on white paper.

That rule must redeclare **every** token the dark theme does, and a test diffs the two rules' token sets
rather than trusting the list. The first version of it pinned `--bg`/`--surface`/`--ink`/`--line`/`--sev-*`
and left the `--accent*` family on its dark values, which no assertion caught because the guard measured
`body` — while `--accent-ink` is the colour of the client name on the cover, of every front-matter,
methodology and finding-block label, and the *background* of the "Satisfied" attestation badge. Printing
from a dark-mode browser put `#7ee0bc` on white paper: 1.6:1, against 8.3:1 for the paper accent.

Both renderers read artifact bytes through a reader confined to Scribble's artifact directory
(`<instance>/artifacts/`), so a crafted `storage_path` cannot escape it, and the `.docx` renderer skips
any single artifact over 25 MiB rather than pulling it into memory.

---

## Checklists

Non-blocking coverage/reminder/compliance lists. Nothing here gates an operation or withholds a report.

- **Library** at `/scribble/checklists`: create, import, edit in place, hide, reset to the shipped
  default, duplicate, export. Editing a builtin flips `customized` (which drives a *modified from
  default* hint plus Reset); hiding drops it from the picker without deleting it.
- **Assignment** is 0..N per Report Board and is a **snapshot** — items are copied on assign, so a later
  library edit never rewrites a delivered Report Board. `template_id` on the assignment is provenance
  only, not a foreign key, so deleting a library template never touches an assigned copy.
- Item `status` is free text (the UI offers the kind's recommended values but accepts a custom label);
  the rollup buckets it. A failed coverage item can link the finding that documents it.
- Three kinds — `coverage`, `reminder`, `compliance` — and the set is fixed, because the report layout
  and status vocabulary are keyed to it. Compliance items carry free-text `framework` + `control_ref`
  for the attestation appendix.

---

## Security posture and gotchas

**Tenancy is asked of the host, never decided here.** Scribble holds no access policy of its own. Every
Report Board surface resolves to the Report Board's `client_id` and asks the host's `can_view_client`
seam. Three shapes, all live:

1. A blueprint-wide fail-closed `before_request` gate on both cookie blueprints, driven by the route's
   own URL converters (`engagement_id`/`eid` directly; `finding_id`/`group_id`/`artifact_id`/`cid`/`iid`
   resolved to their Report Board). A recognized id that does not resolve aborts 404 too.
2. Explicit per-route checks on the machine blueprint, which cannot use that gate — its principal is the
   PAT actor, not a browser session, so the shared gate would 404 every machine route. A machine route
   keyed on a CHILD id (`/machine/findings/<id>`) does the same resolution the gate does for the cookie
   surface: load the row, follow it to its Report Board, ask `can_view_engagement`. The tenancy anchor is
   always the stored `engagement_id`, never a Report Board id supplied alongside the child id.
   `tests/test_scribble_machine_tenancy.py` fails closed on any machine route that is neither
   Report Board-scoped (directly or via a child id), a declared scoped list, nor argued tenant-free — so a
   new route cannot be added without classifying it.
3. Filtering (not aborting) on list surfaces — the dashboard and Report Board list scope in SQL when the
   host supplies a visible-client-id set, otherwise through the per-client predicate. An empty set means
   *this actor holds nothing*, which is not the same as *no set available*; conflating them is how a
   fail-closed check turns fail-open.

Fail-closed specifics: a mounted host that exposes no `can_view_client` gets a refusal, not a fallback
to a local rule. Standalone Scribble (no host bundle) has no authorization model at all and enforces
nothing — that is the one permissive path, and it cannot occur inside lotek.

**A browser write needs write access, also on the shared libraries.** The gate above refuses a read-only
user's write (403) on every route with a Report Board or one of its children in the URL. Routes without
one check for themselves: the vuln templates, the vuln-map, assessment types, checklist templates, the
cover-logo and section-preset libraries, and the evidence upload. Operators may edit the shared libraries.
Only administrators may change report Themes. A new JSON route of this kind calls
`authz.deny_without_write` first, and `tests/test_shared_library_write_authz.py` turns red when it does not.

**A cover logo belongs to a client.** It takes the client of the report it is uploaded for, and only
people who may see that client can see it in the picker, open its image, or pick it for a report. A report
that already uses it still shows it. Logos from before this rule got the client of the reports that used
them, when that was exactly one client. The others are hidden from the picker, not deleted: upload them
again on a report of their client.

**A route that moves data between two tenancy domains checks both ends.** `promote-job` spans the
source job (host-decided) and the destination Report Board (`can_view_engagement`). Until 2026-08-12 it
checked only the source, which meant a `write` token could pour its own scan results into any client's
report. If you add a route that reads from one tenant and writes to another, check both ends or it is
the same bug.

**Ownership is not authorization.** `Engagement.owner_id` is attribution. Do not reintroduce it, or the
host's `Job.owner_id`, as an access key.

**Evidence is untrusted input.** Artifacts always download as attachments, never render inline in the
app origin. Uploads are capped at 25 MiB (checked after base64 decode, with a preflight cap on the
encoded string so an oversized payload is refused before it is buffered), filenames are sanitized and
stored under a UUID-prefixed name inside a per-Report Board directory. `filename` and `caption` are
type-checked at the boundary (a non-string is a 400, not a 500), and `filename` is capped at **222
characters** — the UUID prefix costs 33 of the filesystem's 255, so a longer name is refused with a 400
rather than truncated into the column. That cap counts the *caller's* characters and is therefore not the
whole guard: `secure_filename` NFKD-normalizes, which can make a name **longer** (`"½"` → `"12"`), so a
204-character unicode name passed the cap and still hit `ENAMETOOLONG` — a 500. The stored basename is
bounded in `artifacts_storage.save_bytes`, after sanitization and preserving the extension, which is the
layer that knows the final name and the one the cookie upload path also goes through.

**Machine-surface hygiene.** The CSRF exemption on `/scribble/machine` is only sound because those
routes accept no ambient session cookie. Never add a cookie fallback there, and never widen
`machine_prefix` to cover `/scribble/api`.

**Schema is additive.** `create_all` adds tables and can retrofit a plain new column or index onto an
existing table, but it will not rebuild one — so a database created by an old checkout keeps that
checkout's constraints. Every read site treats a retrofitted column as possibly NULL
(`finding.variables or {}`), and artifact idempotency is enforced by a lookup on
`(engagement_id, idempotency_key)` rather than a composite UNIQUE constraint that could not be added
retroactively.

**Enrichment fills gaps and proposes. It never overrules a person.** Core scan data is never touched, and
a severity changes only when somebody accepts the proposal. See the next section.

## CVE details, severity proposals and the library

When a scan finding with a CVE is promoted, Scribble can look that CVE up. It does so only when the Report
Board allows it (**Edit → Enrich findings with KEV / EPSS threat intel and CVE details**), and never for an
internal engagement. Scribble makes no request itself: the host's `verdicts_for_cves` and `cve_details_for`
hooks do, through whichever extension provides them. An admin manages the CVE-detail sources in exploiteer's
settings. One promotion calls each hook once, however many hosts have the CVE, and writes one audit row per
hook (`threat_intel_lookup` and `cve_detail_lookup`) that names the CVEs it sent. Where several scan findings
share a row, the CVEs of all of them count. When a repeat scan brings another CVE to a row, only what the row
does not know yet is asked. The row then gets the details and perhaps a proposal, but its text stays as it
is.

When the CISA KEV feed does not answer, `threat_intel` holds `"kev": null` for that CVE, or nothing at all,
and never `false`. The finding page then lists the CVE as not checked, and each later scan that finds it on
that host asks again until the feed has answered.

**Where a finding's text comes from**, first match wins:

1. A library template keyed to the finding's CVE. A person wrote it about exactly this vulnerability.
2. A template the vuln-map matches by signature. A person wrote it too, but about a class of problem. One
   rule covers hundreds of CVEs, so it must not hide a more exact write-up.
3. The scanner's own text, and the CVE lookup for a description, remediation or reference list that is still
   empty. Nobody on the team has read either of them, so neither displaces a template.

A lookup never replaces text that is there. The finding page shows the looked-up text beside it, with a
**Copy** button, and names the source and the day it was retrieved. When a source did not answer, the page
says so: missing details do not mean that the CVE is harmless.

Looked-up text is never read as a template. Where it holds `{{`, `{%` or `{#`, Scribble puts an invisible
zero-width space after the first brace, so the report prints `{{7*7}}` and not `49`. Type such a payload
anew if somebody is to copy it from the report. The `cve_detail` field keeps the source's exact text.

Findings that matched a template sit under a parent card, and the report prints the card's text. So a card
that a promotion, or mapping a job again, has just made gets the looked-up text too, where the template left
a gap. A card that was on the board before is not touched.

**Severity proposals.** A CVSS band above the finding's severity raises a proposal. So does a CVE in the CISA
KEV catalogue when the finding is below high. The board lists the open proposals with the reason and outlines
the findings. The same severity for the same reason is one entry for all hosts of a card, and for all flat
findings of one title. Its answer counts for every host it lists, and the page of a single host answers for
that host alone. The page of a card shows the entries of its hosts. **Set to …** applies a proposal to the
finding and to the parent card the report rates it by. **Dismiss** closes it, and a reason you dismissed does
not come back when a scan adds another CVE. Nothing is ever proposed or applied downwards. Deleting a finding or a board deletes
its open proposals. Those somebody answered stay on record.

**Save to library**, on the finding page, stores the description, remediation, references and CVE ids as a
new template, which the next scan with that CVE uses. You give the template its name, and the form offers the
CVE id. A parent card takes the CVE from the hosts under it. Two scan findings on one host can share a row,
which then has the CVEs of both. Where the CVEs differ, you tick which ones the text is about. The finding's
title is not taken, but its category and rating are. **Update** writes the text to the template the finding
came from, and leaves its name, category and rating alone. Both keep the variables, quotes, links and marks
of the text. Pictures stay behind, and a block that holds nothing else is not saved. The newest template wins
when two name the same CVE. Machine-authored templates stay out of automatic matching, also after an update
(INV-EXT-02).

Saving, or changing the vuln-map, does not double what is on a board. A row remembers every scan finding it
stands for. A repeat scan looks at the same host, port and URL for one with the same title and a CVE in
common (or none on both sides), or with the CVE a template is keyed to, and refreshes that row wherever it
is. A new host joins the card that already holds its CVE, and the report prints that card's text.
That also holds for each CVE of a template that names several. A new template's own text shows for CVEs that
have no card on the board yet. A finding you wrote by hand is not linked to the template you save from it: a
scan with that CVE gets a card of its own, and your finding stays as it is.

## Which report Theme renders — three levels, in order

A report resolves its Theme from the first of these that is set:

1. **`?theme=<name>` in the URL.** Explicit and highest, so a report link you *send* renders the Theme
   that link names rather than the recipient's taste — a shared URL has to mean the same thing to
   everybody who opens it. This is also what the report toolbar's switcher uses.
2. **Your own preference.** `preferred_report_theme`, a per-user setting with **no admin gate** — it is
   your view of the report, so it needs no administrator. Set it on lotek's **Settings → Account**
   page, under *Scribble preferences*. Leave it blank to follow the install default. It is declared as
   `[[user_settings]]` in `lotek-extension.toml`; the host owns the form, the identity and the storage,
   and scribble only reads it (`deps.host_user_setting`).
3. **This install's default.** `ScribbleSettings.default_report_theme`, set on the **Report Themes**
   page — admin-gated and audited, because it changes every future deliverable for everyone.

Two consequences worth knowing:

- **A share link and a PAT request see level 3, never level 2.** There is no signed-in reader to have
  a preference, so the host's reader answers the default. That is what keeps a client's copy of a
  report on the install Theme rather than showing them an operator's colour choice.
- **An unrecognised name simply falls back**, the same way an unrecognised `?theme=` does. The
  preference is free text rather than a fixed list because the valid set is the bundled Themes *plus*
  whatever override Themes this install has uploaded — not knowable when the manifest is written.

---

Source, issues and the rest of the extension set:
[https://github.com/ShyftXero/lotek-extensions](https://github.com/ShyftXero/lotek-extensions)
