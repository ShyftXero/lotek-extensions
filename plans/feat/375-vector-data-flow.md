# Vector manual data-flow mode

Issue: ShyftXero/lotek-extensions#375.

## Dependency

Open button issue #374 is closed. Commit 983b813 is on origin/main.
The editor opens exported HTML in a new tab and revokes its object URL.
Keep that action and both download actions unchanged.

## Design

Add a manual data-flow mode based on the /archify dataflow style.
Reuse ordered columns as stages, typed nodes, and labeled flows.
Store the mode as `meta.mode = "dataflow"` in the existing document.
Keep phases, node states and attack roles when switching modes.
Render the whole pipeline without a phase timeline or attack-team panels.
Keep the kit viewer assets byte-identical to Vector's viewer assets.
Do not add host dependencies, permissions or database columns.

## Verification

Run schema, API, persistence, import, export, tenancy and browser checks on hhr2.
Run the kit parity and shared asset checks there.
This host is denied for browser and heavy test work.
