# sshim — SSH pivot generator

A disposable **SSH-only pivot**: a poor-man's VPN to a target network over `ssh`, for a quick task.
Two machines on hostile networks rendezvous through an SSH relay using only the resident `ssh` client —
no binary on disk, runs on a borrowed box. When both sides hang up, it's gone. **Not persistent access.**

## Three modes

| Mode | Changes state here or on the target | Stores | Made by |
|------|------|------|------|
| **Relay** | yes: a session, and a relay container when the host provides one | the session, sealed identity | the server |
| **Relay** with **sshuttle** on | yes, the same | the same | the server |
| **Reverse / Callback** | no | a record, only if you save it | your browser |
| **Direct** | no | a record, only if you save it | your browser |

Use Relay when both ends are behind NAT. Use a builder when you own the path and only want the command.

## How to use Relay

1. **Pick a rendezvous.** Phase 1: a 3rd-party box *you* control — a VPS or a tailnet node. **sshim
   ships no rendezvous default**: minting without a host fails with "Rendezvous host is required". (An
   admin can pre-fill a default via the `default_relay_host` setting; it is blank out of the box.)
   The **Port** is blank too. A fixed port is a choice you type:
   - lotek starts a relay container: the container always gets a random high port. A typed
     port does not change it, and the form says so.
   - No container: both legs dial your own SSH server. sshim cannot choose its port, so a blank one is
     refused with "Rendezvous port is required". The form, saved profiles and the machine API
     (`rendezvous_port`) all follow this rule. None of them falls back to 22.
2. **Mint a pivot** (`/sshim/mint`). Confirm the rendezvous, turn sshuttle on if you need a subnet, set a TTL (optionally a
   kill date). Every session gets its **own randomly generated SSH identity** — a fresh username and a
   fresh 18+ character password — and both are shown on the response page. Paste the password at the
   `ssh` prompt: it is never put on the command line, where `ps` could read it.
3. **Run the two legs** — the *anchor* (inside the target network, default Windows `ssh.exe`) and the
   *operator* (you, default Linux `ssh`). Copy each with its Copy button. Both legs dial the SAME
   per-session identity.
4. **Re-fetch anytime** from the running-pivots list (`/sshim/`). The commands are regenerated from the
   stored session, so you can pull them back on a different borrowed box — **and so is the identity**:
   the password is stored sealed (see below) and re-shown to its owner.
5. **Act on several at once.** The list sorts/filters/paginates through the host's shared data-table
   component, and has a leading checkbox column. Check rows (or the header box for the current filter),
   press **Kill N pivots**, and confirm the named targets — the confirmation lists profile + rendezvous
   + port, and the result page names every id that did **not** die. A selection survives filtering and
   paging: hiding a row does not deselect it.

## The builders: Reverse / Callback and Direct

Type the hosts and the commands appear as you type. Nothing is sent to the server, so an open page keeps
working when the server does not.

- **Direct** gives one command for your machine: OpenSSH, Windows OpenSSH, or `plink`. Fill in a subnet
  to get an `sshuttle` command too. `plink` takes one jump host at most.
- **Reverse / Callback** gives two commands. Run the first on the anchor: it calls your server and
  publishes the anchor's own sshd on the server's loopback. Run the second on the server: it signs in to
  the anchor through that port and opens SOCKS on `127.0.0.1:1080`.

Point your tools at `socks5h://`, with the `h`, so that the anchor resolves names. A key file applies to
the last host only. Jump hosts sign in with your agent or `~/.ssh/config`.

The `ssh` commands do not store the last host's key. A jump host is different: `ssh` checks its key as usual,
may ask you to confirm it, and stores it in `known_hosts` on the machine that runs the command.

### Saved commands

**Save command** keeps the exact text, the inputs, a client, an engagement and a note. Find it again under
`/sshim/commands` by client, engagement or target host. Client and engagement are your own labels: they
give nobody access. You and an admin can see a record, nobody else.

**Edit** opens the builder on the saved inputs. The new text replaces the old one, and the old one goes to
the record's history. **Delete** removes the record and its history.

A record is a note. lotek does not run it, watch it or know if the tunnel is up.

Direct used to be a topology you could mint. Stored Direct profiles moved to saved commands. Stored Direct
sessions were copied there, and the sessions age out as before. The machine API refuses `direct_socks`.

## Relay topologies

| | mode | when | DNS |
|-|------|------|-----|
| **A** | relay + reverse SOCKS5 | both sides behind NAT | **remote** (anchor resolves) — free |
| **C** | relay, sshuttle on | Linux operator wants full-subnet L3 | remote; needs sudo + Python on anchor |

## What it is NOT

SSH-only. No shell, no staged payload, no bind/reverse shell, no MSFVenom/meterpreter. sshim builds
`ssh` forward commands and nothing else.

## Residue

`ssh` writes nothing to `known_hosts` (`UserKnownHostsFile=/dev/null`|`NUL`), accepts the host key on
first use, and forwards loopback-only. Every pivot leaves **shell history** on a borrowed box: the UI
says so and offers the `powershell -EncodedCommand` renderer to keep the cleartext out of it. A pivot over a
core-hosted relay also leaves a **key file**, `~/.sshim-<port>.key`, until you delete it.

## Phase 2 (not built)

A profile will later be able to request a **lotek-hosted single-use relay** instead of an operator box,
through the `exclusive_container_acquire`/`exclusive_container_release` host seam (lotek#1747). Phase 1
works entirely without it and never calls either hook (`deps.exclusive_container_acquire` is documented
and unused, so the next slice has one obvious place to land).

## The deviation-risk banner

A pivot is safest when its inbound port is random and its credential is a one-use secret. sshim states
plainly when a configuration departs from that, on **both** the mint page and the session detail:

- the inbound (rendezvous) port is a fixed, well-known service port — 22, 443
  and friends — on a public host; and/or
- the credentials are static: a reusable password, a saved profile carrying one, or a non-ephemeral key.

A blank rendezvous port never raises it; a typed 22 or 443 does.

It is silent for the secure default (random port, one-use 18-character ephemeral password) and it never
blocks the action — it names the risk and lets the operator accept it. One predicate decides it
(`sshim/plan.py:deviation_risks`), so the two pages cannot disagree.

## Credential model — one identity per pivot

Every session gets its **own** randomly generated low-privilege identity instead of a shared literal
user:

- **`ssh_user`** — `p` + 8 hex (9 chars). It must start with a **letter** (Linux `useradd` rejects a
  leading digit; Windows OpenSSH accounts follow the same shape) and stays under the 16-character
  ceiling both accept.
- **`ssh_password`** — a random, URL-safe secret of **at least 18 visible characters**
  (`plan.gen_password`, 24 in practice).

Both are threaded into **every** generated command, for **both** legs (operator and anchor dial the same
rendezvous identity). A profile can still pin a real account — an **explicit** `rendezvous_user` /
`anchor_user` wins over the generated one (`plan.rendezvous_identity` / `plan.anchor_identity` are the
only places that decide this). Leave the user field blank on the mint form to get the generated one.

sshim generates no key: `ssh -i` needs a key file on the borrowed box, which is residue.

### Core-hosted relay: a one-use private key

When core hosts the relay, the relay **refuses passwords**. Core returns a user and an Ed25519 private key
made for that one container, and sshim uses them instead of the generated user and password:

- Both legs run `ssh -i ~/.sshim-<port>.key`, where `<port>` is the relay's public port. The sshuttle leg
  passes the same key to its jump through `ProxyCommand`, because `ssh -J` cannot carry one.
- Save the key at that path on **each** box before you run its leg. The detail page has a save command for
  Linux (mode 0600) and one for Windows PowerShell. Neither puts the key on a command line.
- The machine API returns it as `plan.ssh_private_key`, and the path as `plan.key_file`. `ssh_password` is
  `null` for such a pivot.
- `sshim_sessions.ssh_private_key` holds it sealed, by the rules below. The key stops working when core
  removes the container (kill or TTL).
- If core returns no private key, the mint fails. sshim never falls back to a password there.

### Where the password lives (it changed)

⚠️ sshim used to say "the password is shown once and never stored". That rule is **reversed**: the
borrowed-box re-fetch case needs it back, so `sshim_sessions.ssh_password` holds it **sealed**.

- The ciphertext comes from `sshim/secretbox.py`: a 32-byte key created **0600 in the instance dir** on
  first use, HMAC-SHA256 as both keystream and authentication tag. The key is never in the DB, never in
  a log, never in the package. (An extension may not import core's `EncryptedToken`.)
- It is **never cleartext in the row**, and it is **never on a command line** — so re-rendering a stored
  session still produces byte-identical commands.
- A missing or corrupt key **fails closed**: the detail page says the secret could not be unsealed and
  offers a re-mint, instead of printing garbage at a prompt.
- Only the **single-session detail** (owner or admin) reveals it. **List surfaces — including
  `GET /sshim/machine/sessions` — never carry it all.**

### What this does NOT do — read before promising anyone a login

A generated `ssh_user`/`ssh_password` only works if something **provisions that account** on the
rendezvous host. **sshim does not create accounts.**

- A **core-hosted relay container** does not use it: core provisions its own user, with a key (see above).
- An **externally-owned rendezvous** (a VPS, the lotek host's own sshd) gets nothing from sshim: it
  cannot mint an account there. The operator must **pin a real user** in the profile (or accept that the
  pasted credential must already exist on that box).

The UI never implies sshim created an account it did not.

## Bulk kill

`POST /sshim/sessions/bulk-kill` takes repeated `ids` fields and kills each pivot through the SAME
per-pivot path as the single kill: `load_visible` per id (an unknown *or* not-yours id is `not_found`,
indistinguishable — no existence oracle), one audit entry **per pivot**, and `give_back_relay` per id.
The response is a **per-id** result (`killed` / `not_found`), so a partial failure names exactly which
pivots died and which did not; it never reports a batch as a success. The machine twin is
`POST /sshim/machine/sessions/bulk-kill` with `{"ids": ["…"]}`, returning the same shape plus
`killed` / `failed` counts.

The confirmation is **server-rendered** (the single-pivot kill's `confirm=1` gate at scale), so it is
not a client-side nicety: nothing is torn down until a second request carries every listed id back.

How the table sorts: Status uses the lifecycle order **active → expired → killed**
(`plan.status_rank`), and Expires / Kill at sort on the **ISO timestamp** (`data-sort-value`), not the
rendered `HH:MM:SS` — a clock alone is wrong across days.

## Lifetime — TTL plus an opt-in kill date

`ttl_minutes` works exactly as before (clamped to the admin `max_ttl_minutes`). On top of it a session
can carry a **`kill_at`** — an optional, explicit bound set by the mint form's "Kill at" field
(`datetime-local`, read as **UTC**; blank = none):

- a session whose `kill_at` has passed reports the terminal status **`killed`** and its commands stop
  being served (the detail page refuses the plan; the machine detail returns `409 session_dead`);
- a TTL-expired session behaves as it always did — it reads `expired` and stays visible for a short
  grace period so the death is not a mystery;
- the live window is `min(expires_at, kill_at)` — one predicate, `plan.dies_at`, feeding
  `plan.effective_status`.

### Reaping (there is no core reaper in Phase 1)

sshim notices its own expiries:

- a **throttled sweep** on the browser blueprint's `before_request` — at most once every
  `service.SWEEP_INTERVAL_SECONDS` (30s) per process, so a burst of page loads costs one `UPDATE`;
- a **forced reap** for an operator or cron: `flask sshim-reap` (reports `killed=N expired=M`).

The sweep is **idempotent and concurrency-safe**: the kill-date arm is a single conditional `UPDATE`
(`... WHERE kill_at <= now AND status <> 'killed'`), and the TTL arm writes nothing at all because
`expired` is derived, never stored. Running it twice — or on two workers at once — cannot double-kill or
rewrite an expiry.
