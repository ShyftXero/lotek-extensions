# Scribble migration fork repair

Status: blocked. Source repair is ready for review. Mounted validation is incomplete.

## Scope

Repair issue #423 with one extension-only merge revision.
Preserve every published revision file and parent.
Do not change Core pins, deployment data, or workflows.

The frozen source is bc92d37fe89c02a62de8271058bc7d50f5496ddd.
The repaired Core is 0657ed58ab3aae189644e629c858cabb19f78a63.
Both extension heads have parent c7d9f1b3e5a2.
The version directory is scribble/scribble/migrations/versions.
Scribble owns scribble_alembic_version. Core owns alembic_version.

```mermaid
flowchart LR
    P[c7d9f1b3e5a2] --> A[b5e2c8a1f730: section provenance]
    P --> B[e9c4a2b7f310: finding text widths]
    A --> M[a423b5e9c710: proposed merge]
    B --> M
```

## Evals

Hypothesis: an additive merge restores a single head and the wheel mount without changing existing report data.

Capability checks:
- Reproduce the frozen wheel mount failure on hhr2 against repaired Core.
- Verify one head and both unchanged published parent relationships.
- Run fresh PostgreSQL mount and full baseline-to-head migration replay.
- Upgrade from the fork parent, each branch head, and both applied heads.
- Check report rows, sections, finding references, artifact metadata, and synthetic bytes.
- Install a real wheel into disposable Core. Verify discovery and authenticated mounted behavior.

Regression checks:
- Run all Scribble tests in the Scribble subproject.
- Run required Ruff and pyrefly checks.
- Preserve all published migration files byte-for-byte.
- Verify host rows and host version pointers stay unchanged during extension upgrades.

Graders: Alembic graph scan, PostgreSQL row equality, pytest, Ruff, pyrefly, mounted HTTP and browser checks.

## Baseline

hhr2 workspace: /tmp/scribble-423-20261201-1305.
The existing single-head test fails with b5e2c8a1f730 and e9c4a2b7f310.
A wheel built from frozen source ships the manifest and entry point.
Repaired Core boots but records Scribble's MultipleHeads migration error.
Scribble does not mount and has no routes.
Evidence: evidence/frozen-mount.log.
Old migration evidence workspaces remain unchanged.

## Results and blocker

The same eight focused tests fail before the repair and pass after it.
Six cases use PostgreSQL: fresh mount, baseline replay, fork parent, each branch head, and both applied heads.
Each populated upgrade preserves reflected report, section, finding, and artifact rows exactly.
Synthetic host bytes and the host version pointer remain unchanged.
Second mounts preserve the same rows.
All 29 published migration files remain byte-identical to the frozen source.
The only graph change is a423b5e9c710 with both published heads as parents.

The new revision and test pass Ruff and pyrefly.
Required full-subproject checks are not green.
Baseline pyrefly already reports undefined ResolvedTheme in reporting/render_docx.py:1421.
Baseline Ruff also reports existing import, undefined-name, syntax, and line-length defects outside this repair.
Do not hide these defects or change unrelated reporting code in this PR.

The full Scribble suite starts after Chromium staging and the installed browser-host check passes.
The run reports failures before completion. It does not produce a valid full-suite result.
hhr2's 20 GiB /tmp filesystem reaches 100 percent usage.
The mounted probe upload then fails. Stop this test path rather than retry it.
Terminate the test by its exact PID, 620117, and preserve its incomplete log.
No repaired wheel is built or installed. No authenticated mounted result is claimed.
The frozen wheel identity is bc92d37fe89c02a62de8271058bc7d50f5496ddd.
Local evidence: /home/user/scribble-423-evidence-20261201.
Remote evidence: /tmp/scribble-423-20261201-1305/evidence.
The old Core and migration workspaces remain untouched.

## Proposed Core regression

Add tests/test_scribble_migration_mount.py when Core consumes the released extension tag.
Install the real wheel before the test. Do not skip if Scribble fails to mount.
Assert its shipped manifest, entry point, site-packages import path, and expected migration head.
Boot repaired Core with PostgreSQL and all bundled extensions.
Use a synthetic user with a real engagement membership.
Assert the authenticated list, import, finding write/read, and foreign-engagement refusal.
Check sidebar links and the rendered board with an allowed-node browser.
The unexecuted candidate probe is preserved with the local evidence, not shipped as extension code.

## Release requirements

This PR does not restore production.
After review and merge, the existing release-tag workflow must publish an immutable extension tag.
Wait for the separate Core recovery publication.
A later Core change must update all extension pins to the common released extension tag.
The common-tag guard must pass before the next Core release.
Production verification follows that released pair.
