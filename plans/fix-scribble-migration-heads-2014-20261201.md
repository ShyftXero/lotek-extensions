# Plan: fix/scribble-migration-heads-2014-20261201

- **Branch:** `fix/scribble-migration-heads-2014-20261201`
- **Worktree:** `/home/user/lotek-extensions.fix-scribble-heads-2014-20261201`
- **Base:** `bc92d37fe89c02a62de8271058bc7d50f5496ddd`
- **Incident:** ShyftXero/lotek-core#2014
- **PR:** not opened yet
- **Status:** migration repair verified. Mounted and release proof remain in progress.

## Purpose

Restore Scribble migration and mount readiness without rewriting either published branch.
The operator extends the incident goal to functional Scribble on core main and production.
This extension repair is one prerequisite, not a production deployment.

## Trace

Scribble owns a separate Alembic graph in `scribble/scribble/migrations/`.
`scribble.db._alembic_config()` selects that script directory and receives the host connection.
It does not add core migrations to `version_locations`.
Its `migrations/env.py` uses `scribble_alembic_version` and restricts autogenerate to Scribble tables.
The two published files are:

- `b5e2c8a1f730_finding_group_machine_authored.py`
- `e9c4a2b7f310_widen_finding_target_url_to_text.py`

Both descend from `c7d9f1b3e5a2`.
The fresh path builds current model tables and stamps head.
The existing path upgrades head.
Both paths reject this fork.
Keep both published revisions and all historical migration files unchanged.
Add one empty merge, `f4a7d2c9e601`.
Do not change stamping, upgrade targets, schema reconciliation, or mount error handling.

A legacy adoption test also exposes premature native enum creation.
The prepass calls model `create_all()` for existing tables.
That call creates `retestoutcome` before the historical migration owns it.
The later revision fails with `DuplicateObject` on a clean PostgreSQL database.
Remove that nominal no-op and create native enum types only for columns the prepass actually adds.
Preserve all released revisions.
Fix the historical fixture to insert into `scribble_engagements`, not its later renamed table.
Give each adoption test its own database, including its legacy tables and enum types.

## Graphs

Before:

```mermaid
flowchart TD
    P[c7d9f1b3e5a2] --> A[b5e2c8a1f730: head]
    P --> B[e9c4a2b7f310: head]
```

After:

```mermaid
flowchart TD
    P[c7d9f1b3e5a2] --> A[b5e2c8a1f730]
    P --> B[e9c4a2b7f310]
    A --> M[f4a7d2c9e601: head]
    B --> M
```

## Evals

- **Hypothesis:** A merge and scoped enum prepass restore fresh and legacy migrations while retaining records and core history.
- **Mode / aggression:** 2 / 1.
- **Capability evals:**
  - [ ] Record the two-head baseline and fresh/existing migration failures on a fresh hhr checkout.
  - [ ] Verify one head and retained published ancestry through `test_migration_heads_2014.py`.
  - [ ] Prove full historical `upgrade head` on fresh PostgreSQL.
  - [ ] Prove `run_migrations()` on a fresh PostgreSQL database.
  - [ ] Upgrade from the shared parent, each published head, and both branch markers.
  - [ ] Preserve synthetic report boards, findings, manually authored groups, machine-authored groups, and core references.
  - [ ] Preserve a synthetic core version row and unrelated host records.
  - [ ] Verify widened text fields and non-null conservative provenance defaults.
  - [ ] Preserve the schema/table-count contract across the empty merge.
  - [ ] Prove the legacy prepass does not create enum types for future tables.
  - [ ] Prove an enum column added to an existing table receives its required type, once.
- **Regression evals:**
  - [ ] Run the existing single-head, adoption, UUID, deduplication, and additive migration coverage against PostgreSQL.
  - [ ] Retain every historical migration byte and dependency lock.
  - [ ] Run changed-file Ruff, pyrefly, whitespace, and doc guards.
- **Graders:** Alembic graph assertions, PostgreSQL record/schema assertions, and pytest outcome comparison.
- **Baseline method:** Use an isolated hhr checkout. Do not detach or modify a pinned session worktree.
- **Verdict:** The 13 focused PostgreSQL checks change from 13 failed to 13 passed, with no skips.

### Measured results

The broader 28-test migration scope changes from 20 failed, 7 passed, and 1 error to 6 failed and 22 passed.
The deterministic outcome comparison identifies 15 fixed failures, zero newly broken tests, and six already-red tests.
The remaining failures are in older UUID and deduplication fixtures that use a shared scratch database.
They are not reported as green.

The initial adoption fixture inserts into a table name that does not exist at the baseline revision.
Its shared cleanup also leaves historical tables and enum types behind.
The corrected fixture owns one database per test and uses the historical table name.
Its row-preservation assertion uses SQL because today's ORM includes later model-only columns.
The host's separate column reconcile must still be verified by mounted tests.

The new enum prepass probe fails before the runtime change: `retestoutcome` exists before its owning revision runs.
After the fix, that type remains absent until its owning migration runs.
A positive probe proves a newly added enum column still receives its required type and works on a second pass.

Ruff and pyrefly pass for all changed Python paths on hhr2.
A baseline environment build fails with `ENOSPC` because hhr2's `/tmp` is full.
A real-disk `TMPDIR` completes the build.
Only this incident's own core test workspaces move to real disk, with symlinks retaining their original paths.
The published 95bf workspace and uploaded artifacts remain untouched.

## Invariants

The governing contract is Lotek `INVARIANTS.md`.
INV-INTEGRITY-03 binds soft core references and forbids cross-Base foreign keys.
INV-TENANCY-07 forbids an extension reaching scoped core tables around the host seam.
The merge adds no data access, DDL, DML, reference column, or authorization rule.
The prepass retains its existing-table boundary and prepares only a newly added column's enum type.
The PostgreSQL tests use synthetic host sentinels only.
No real production data enters the test range.

## Follow-up gates

- [ ] Independent review of the exact extension HEAD.
- [ ] Merge approval and the extension's normal release workflow.
- [ ] Re-pin core to the reviewed extension release.
- [ ] Core PR #2015 review and merge.
- [ ] Mounted browser/API proof: report board creation, finding save/reload, and report generation/export.
- [ ] Resolve scanner-manifest drift and old Dalfox image.
- [ ] Required full-suite, invariant, extension-pin, and release-liveness evidence.
- [ ] Authorized follow-up core release and production adoption.
- [ ] Verify production health and real Scribble functionality after recovery.

## Authority boundaries

Do not run production SQL or change production configuration manually.
Do not roll back, use `RAILS_OVERRIDE`, forge evidence, access reviewer keys, or stamp review.
The operator's prior no-worker and no-review-handoff restriction remains in force.
Request a decision if independent review becomes the only remaining gate.
The old 95bf override is not permission to bypass a new release gate.
Keep the published hhr2 release workspace and its uploaded evidence untouched.
