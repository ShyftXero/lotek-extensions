# Plan: feat/399-sshim-builders

- **Issue:** https://github.com/ShyftXero/lotek-extensions/issues/399
- **Status:** 🟢 ready for review

## Purpose
Relay runs something. Reverse/Callback and Direct only build a command. They shared one model, so a
command builder left session rows behind. Split them.

## Decisions
- **Reverse mechanism:** publish the anchor's sshd on the server's loopback, then `ssh -D` through it. No
  client to install, and the anchor resolves names.
- **Placement:** own blueprint (`sshim/builder.py`), because the main one sweeps the database before each
  request. It must not import the database modules.
- **Records:** own tables. Client and engagement are free-text labels, not core references, so a record
  carries no authorization data. Visibility is the owner-or-admin rule of `service.py`.
- **Direct L3:** stays in the builder, as an extra `sshuttle` command when a subnet is given.
- **sshuttle under Relay:** a toggle in the UI. The stored name stays `relay_sshuttle`, because the host's
  telemetry seam receives it. So those rows need no rewrite.
- **Old `direct_socks` rows:** a profile moves to a saved command. A session is copied and marked, since it
  can still hold a sealed password in use.

## Left out
- Bulk edit of one shared field, and permalinks.
