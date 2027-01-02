# Registrar — offensive-infrastructure inventory + control

Registrar is a bundled lotek extension for **tracking and controlling the infrastructure you stand up
during an engagement** — servers (C2, redirectors), domains, and DNS. It mounts at **`/registrar`** and
is **provider-agnostic**: a backend (DigitalOcean/libcloud, a DNS registrar, an SMS gateway) is a
*driver* selected per action, so the same verbs work whichever provider owns the resource. The bundled
build ships an in-memory **`null`** driver (no egress, no credentials) so the whole staging/audit gate is
exercisable before you wire real provider keys. Outward actions are **confirm-tier**: an agent on a token
can *stage* infra work but can never *fire* it — a human approves in the dashboard.

Registrar is consumed by lotek as a **pinned git dependency** (a `lotek.extensions` entry point), not
vendored and not staged by any script. See `README.md` for the dependency/mount mechanics; this document
is the operator reference for the running surface.

---

## Where it mounts

| Thing | Value |
|---|---|
| URL prefix | `/registrar` |
| Entry point | `lotek.extensions` → `registrar` (module exposing `register(...)`) |
| Browser UI | `/registrar/` |
| Cookie-authed JSON API | `/registrar/api` |
| PAT/Bearer machine API | `/registrar/machine` |
| Owned tables | `registrar_*` |
| Seed | none (Registrar has no seed step) |

The host injects its engine, session factory, and PAT/capability hooks at mount time; standalone
Registrar degrades every host hook to a safe local default. The machine API **fails closed (503)** if no
host provides PAT authentication.

---

## UI surface

Registrar declares a single nav entry (`⌘ Registrar`) pointing at the dashboard:

**`/registrar/` — Infrastructure dashboard.** Four tables — three read-only, plus the staged-action
approval queue:

- **Staged actions** — confirm-tier actions an agent staged, awaiting a human. Each row shows verb,
  provider, args, initiator and age, with **Approve** and **Reject** buttons (plain form POSTs — no
  JS; `#140`). The two-person rule is *visible*: the initiator sees their own row marked "you staged
  this" with no Approve button, and Approve is refused server-side for them regardless. Approve and
  Reject are scoped by the read rule below and are audited (`executed` / `rejected`). Rows are
  admin-only when unbound to an engagement, engagement-scoped otherwise.
- **Servers** — name, kind (`static`/`transient`), state (`planned`/`active`/`missing`/`destroyed`),
  provider, IP, role, engagements. Scoped by the read rule below. A server with no provider firewall after
  30 minutes shows **no firewall** and its provider ref (see *Servers without a firewall*).
- **Domains** — name, provider, registered (yes/no), engagements.
- **Recent actions** — the last 10 audit rows (time, verb, tier, result).

The **Manage** link in a server or domain row opens the page that links it to more engagements or
takes one off. See [Several engagements](#several-engagements).

There is still no create/destroy *button* — an outward change is STAGED through the API's tiered
`action` flow (below) and only ever executed by a second human clicking **Approve** here. A `can_write`
host signal gates the Approve/Reject controls; `service.approve`/`service.reject` are the enforcement
(interactive session, confirmer ≠ initiator for approve, live write authz, engagement-operator
re-check). Approval remains **absent from the machine surface** on purpose (INV-EXT-02): a PAT stages,
a human approves.

---

## Data model

All tables are `registrar_`-prefixed and live in the shared host database. Every surrogate PK is a
**UUIDv7** (application-generated, monotonic — `ORDER BY id` sorts by creation). `engagement_id`
is a **UUID soft reference** to a core lotek `Engagement`: **no cross-schema FK**
(Registrar can run standalone), just the UUID recorded on the row. Registrar stores **no authorization
data and no `client_id`** — tenancy is the host's, resolved per request through the host seam.

| Table | Holds | Key columns / relationships |
|---|---|---|
| `registrar_servers` | Tracked hosts | `kind` (static/transient), `state`, `name`, `provider`, `provider_ref`, `ip`, `role`, `firewall_tag` (the `eng-<id>` tag the node was created with), `destroyed_at` |
| `registrar_server_engagements` | The engagements a server is used for, one row each | `server_id` → `registrar_servers` (FK, `ON DELETE CASCADE`), `engagement_id` (soft ref), unique together |
| `registrar_domains` | Domain inventory | `name` (unique), `provider`, `registered` |
| `registrar_domain_engagements` | The engagements a domain is checked out to, one row each (none = available) | `domain_id` → `registrar_domains` (FK, `ON DELETE CASCADE`), `engagement_id` (soft ref), unique together |
| `registrar_dns_records` | DNS records under a domain | `domain_id` → `registrar_domains` (FK, `ON DELETE CASCADE`), `rtype`, `name`, `value`, `ttl`, `provider_ref` (the provider's record id). Only the A records Registrar sets are tracked |
| `registrar_staged_actions` | Confirm-tier actions awaiting human approval | `verb`, `provider`, `args_json` (real args, needed to execute — never in the audit), `engagement_id`, `initiator_id`, `status` (pending/executed/rejected), `confirmed_by`, `confirmed_at` |
| `registrar_audit` | Append-only local trail | `at`, `actor`, `verb`, `provider`, `tier`, `detail` (secret-free projection), `result` (executed/staged/error) — **insert-only**, never updated or deleted |

**Attribution is denormalised on purpose** (provider/ref/ip/timestamps live on the row) so a record
**outlives the provider it came from** and stays meaningful after the resource is gone.

### Read rule

- **Transient** servers and domains are scoped to the engagements the caller may read (via the host
  `visible_engagement_ids` seam; for a PAT that resolves from the token principal). One readable
  engagement among several is enough.
- **Static (org) infra is admin-only**, on the lists and on the SSH page. So is anything with no
  engagement.
- **A direct read of a real provider** (`list_nodes`, `list_records`) is **admin-only**, because the account
  spans every engagement. Others get `403` and use the `servers` and `domains` lists. The `null` dry run is
  open to all.
- A list or a page names only those engagements of an item that the caller may read.
- Standalone (no host actor) is treated as a single local admin — nothing is scoped out.

### Several engagements

A provisioned server starts with one engagement: the chosen one, or the shared `lotek-adhoc`. More can be
linked from the dashboard. Each change is audited (`link_engagement` / `unlink_engagement`).

- **Link:** you operate on the new engagement and on every engagement that holds the item already. An item
  with no engagement needs an admin. A static server cannot be linked.
- **Remove:** you operate on the engagement you remove. The last engagement of a server stays. So does
  the one whose firewall covers the server, until the server is destroyed.
- **Act on a shared item** (destroy, start, stop, restart, rotate its IP, change DNS): the human who executes it operates
  on every engagement it is linked to.
- **Firewall:** a link does not retag the server. It stays under the firewall of the engagement it was
  provisioned for. To change that firewall, you operate on every engagement of every server under it. So
  sharing one server also limits who changes the firewall for the others. To move a server to another
  engagement for good, destroy it and provision a new one there.
- **No tag on record:** a server from before `firewall_tag` was stored counts as under the firewall of its
  oldest engagement.

`GET .../servers` and `GET .../domains` return `engagement_ids`. The former single fields `engagement_id`
(server) and `checked_out_to` (domain) stay, and hold the oldest engagement the caller may read.

**Upgrade:** the first start copies the former `registrar_servers.engagement_id` and
`registrar_domains.checked_out_to` into the link tables. The old columns stay in the database, unread. An
older version that is put back does not know the links made since.

---

## Action-safety model

Every driver verb declares an **effect-locality tier** — decided by *where the effect is observable*, not
by reversibility:

- **`direct`** — a read / an internal change. Runs **inline**.
- **`confirm`** — any verb whose effect is observable **outside this instance** (a provider mutation, a
  DNS record at a resolver, an SMS to a real phone). **Never runs autonomously.** It is **staged** and
  executes only from an explicit human approval step.

The host **resolves a verb's tier and fails closed**: an unrecognized verb is treated as `confirm` and
staged, never executed.

| Verb | Axis | Tier | Behavior via `POST .../action` |
|---|---|---|---|
| `list_nodes` | compute | direct | runs inline (200); admin-only on a real provider |
| `get_node` | compute | direct | *declared direct in the driver contract but not currently wired into the action dispatcher — returns `bad_request`* |
| `create_node` | compute | confirm | staged only (202) |
| `destroy_node` | compute | confirm | staged only (202) |
| `rotate_ip` | compute | confirm | staged only (202); gives the node a new public IPv4, then stages the DNS repoints (see below) |
| `list_records` | dns | direct | runs inline (200); admin-only on a real provider |
| `upsert_record` | dns | confirm | staged only — a record write takes effect at third-party resolvers and is TTL-cached, so its effect is outward |
| `register_domain` | dns | confirm | staged only (202) |
| `send_sms` | sms | confirm | staged only (202); recipient + body are **redacted** from the audit |
| *(any unknown verb)* | — | confirm | staged only — fail closed |

### A records and public IP rotation

**Set or swap an A record** with `upsert_record`. Send the same call again with another target to swap it.

```json
{ "verb": "upsert_record", "provider": "digitalocean", "engagement_id": "<uuid>",
  "args": { "domain": "example.com", "name": "www", "rtype": "A", "ttl": 300, "server_id": "<uuid>" } }
```

- Name the target with **either** `server_id` (a server Registrar tracks) **or** `value` (the IPv4 address
  of any host). Both, or neither, is refused.
- `server_id` resolves to the server's address when the action **executes**, not when it is staged.
- `name` is relative to the domain. Use `@` for the apex. An empty name means the apex too, for every record
  type.
- name.com refuses a `ttl` under 300.
- An engagement-bound action needs a domain checked out to that engagement, and a server of that
  engagement. An unbound action needs an admin approver. It adds a domain that has no row yet to the
  inventory as org-level.
- The result carries `tracked`. It is `false` when the domain is tracked on another real provider. Registrar
  then leaves its own record row alone, and a later rotation does not repoint that record.
- A dry run (`null`, or an unknown provider name) also tracks the domain, as `null`. The first A record
  written on a real provider takes the domain over and drops its dry-run records. A later dry run does not
  take it back.

**Rotate a public IP** with `rotate_ip` and the node's `provider_ref`. Only DigitalOcean (and the `null` dry
run) supports it. Approving it for another provider is refused with the reason, and the action stays pending:
reject it. When it has run, Registrar stages one `upsert_record` for each tracked A record that held the
old address. Approve these to repoint DNS. Domains that share an engagement with the node and org-level
domains are covered. A repoint is bound to a shared engagement: the rotation's own, if it is one of them.
Whoever approves it operates on every engagement the domain is checked out to. An org-level one needs an admin: the notice after the approval says so, and the JSON result lists
it in `repoint_needs_admin` as well as in `repoint_staged`. A domain checked out only to engagements
that the node is not linked to is not touched. This includes every checked-out domain when the node is org-level. The notice
says how many records were left on the old address, `repoint_skipped` in the JSON result counts them, and the
server log names them. Repoint these by hand, with `value`.

A node made outside Registrar has no server row, and only an admin can approve its rotation. If a tracked A
record held its old address, Registrar adds the node to the inventory as a static, org-level server named
after its `provider_ref`. Its repoints are then staged like those of any other server.

Know this before you rotate on DigitalOcean:

- Rotation uses **reserved IPs**. The first one adds a reserved IP. The droplet's own address cannot be
  released and **stays reachable** until you destroy the droplet (`released: false`). Later rotations release
  the old reserved IP.
- **Outbound** traffic still leaves from the droplet's own address, unless you route it through the anchor
  gateway on the box.
- DNS points at the released address until you approve the repoint and the TTL runs out. Somebody else can
  be given that address. Set a low TTL first, and approve the repoint at once.
- If a repoint fails or is rejected, stage that `upsert_record` again. A later rotation does not do it for you,
  because the record still holds the address from before.
- Destroying a droplet does not release its reserved IP. Release it at the provider, or it stays billed.

### Servers without a firewall

`create_node` and `set_firewall_rules` are two staged actions. If nobody approves the second one, the node
keeps running and billing with at most its host ufw. Registrar flags such a node 30 minutes after creation:
on the dashboard, and as `firewall_overdue: true` in both server lists.

- The flag is worked out on each read. No job has to run.
- The flag clears when a `set_firewall_rules` for the node's tag (`eng-<engagement_id>`) executes. A
  firewall that was applied before the node was created counts too, because it attaches by tag.
- A node that is created under the ref of a destroyed or missing one is a new node. It takes over the
  inventory row with its own engagement, role, IP and 30 minutes. Every other link is dropped. Of the old
  node, the audit log keeps the ref and when it was created and destroyed, not its role or IP.
- A node created without the tag stays flagged, because no engagement firewall can reach it.
- Registrar never destroys a flagged node by itself. To tear it down, stage `destroy_node` with
  `{"provider_ref": "<ref>"}`. A human approves it.
- Only the `null` driver applies a firewall today. A node on a real provider stays flagged until its
  driver can apply one.

### The two-person approval gate

A staged (`confirm`-tier) action executes through **one path only** — the cookie-authed
`POST /registrar/api/staged/<id>/approve`. Server-side, that path requires **all** of:

1. an **interactive dashboard session** (a human; any PAT/machine caller is rejected),
2. a **confirmer different from the initiator**,
3. **live write authorization**, and
4. for an engagement-bound action, the confirmer's **own operator capability on that engagement**,
   re-checked at execution time (never inherited from the initiator). When the target is shared, this
   holds for every engagement it is linked to.

An action that the provider refuses ends as `failed`, and nothing it asked for is stored. The dashboard shows
a fixed sentence with the action's id. The JSON route answers `502` with the same sentence. The provider's own
error is only in the server log, under that id. Part of the action may have taken effect, so check the provider
before you stage it again.

There is deliberately **no approve route on the machine API** — see below.

---

## Machine (PAT) API

Mounted on its own blueprint at **`/registrar/machine`**. This is the surface host tools/agents drive with
a **Bearer personal access token + scope RBAC** — the same contract as lotek's own `/api/v1` and the
other extensions' machine surfaces. It is distinct from the cookie-authed browser API at `/registrar/api`;
the host exempts this prefix from the session gate and CSRF because it takes no cookie. Each route
authenticates in `before_request` and is gated by a required scope; identity comes from the PAT principal.

| Method | Path | Scope | Purpose |
|---|---|---|---|
| GET | `/registrar/machine/servers` | `read` | List servers visible to the token's principal (transient engagement-scoped; admin sees all). Each row carries `provider_ref` and `firewall_overdue`. |
| GET | `/registrar/machine/domains` | `read` | List all domains (name, provider, registered, checkout). |
| POST | `/registrar/machine/action` | `write` | Run a **direct**-tier verb inline (200); **stage** a confirm-tier verb (202). Never executes a confirm-tier verb. |
| GET | `/registrar/machine/staged` | `read` | List pending staged (confirm-tier) actions awaiting a human approval. |
| GET | `/registrar/machine/audit` | `read` | The 50 most recent audit records (verb, provider, tier, result, redacted detail). |

`POST /registrar/machine/action` request body (`ActionRequest`):

```json
{ "verb": "list_nodes", "provider": "null", "args": {} }
```

- Direct-tier verb → `200 {"status":"executed","detail":{...}}`.
- Confirm-tier (or unknown) verb → `202 {"status":"staged","staged_id":"<uuid>","note":"..."}`.
- Direct-tier verb on any provider but `null`, without an admin → `403`.
- Missing `verb` → `400`; a direct call that resolves confirm-tier → `409`.

**There is no `POST /registrar/machine/staged/<id>/approve` route, by design.** A PAT is never
interactive, so it can never satisfy the approval gate — omitting the route makes "*a PAT stages, a human
approves*" explicit at the surface instead of only enforced a layer down. An agent's reach is:
read inventory → stage an outward action → read the pending queue and the audit. Firing it stays human.

### Discovery

An agent does not need this document to find the surface. lotek's OpenAPI generator treats any extension
view carrying the machine-scope marker as a PAT-drivable endpoint and hoists its request model into the
spec's components, so **Registrar's machine routes and the `ActionRequest` schema appear automatically**
in:

- `GET /api/v1/openapi.json` — the full machine surface, this extension's routes included.
- `GET /api/v1/guide` — the agent-oriented walkthrough.

Use those for the authoritative, live contract (paths, scopes, schemas); this table is the operator
summary, not a second source of truth for the core API.

---

## Output / deliverable

Registrar does not render a client report (that is Scribble's job). Its operator-facing output is:

- **The infrastructure inventory** — the `/registrar/` dashboard and the `servers` / `domains` list
  endpoints, kept accurate against providers by the reconcile pass (a transient server the provider no
  longer reports is flagged **`missing`**, loudly — never silently dropped or terminalized on an
  unreachable provider).
- **The audit trail** — the defensibility artifact. Every privileged action writes a **secret-free**
  row to `registrar_audit`, and when mounted the *same call, in the same transaction* also appends to
  core `audit_events` via the host `audit` seam (`ext:registrar:<result>`). That dual write is what lets
  the engagement's infra actions be reconstructed against lotek's central trail.

---

## Providers / drivers

Three pluggable axes, each an ABC: `ComputeDriver`, `DnsDriver`, `SmsDriver`. The MVP ships one in-memory
`null` backend per axis (no egress, no credentials) so the gate/audit/staging machinery runs end-to-end
before any provider is wired. Real backends implement the same ABCs and are opt-in:

```sh
pip install .[providers]   # apache-libcloud (compute + DNS) + twilio (SMS)
```

The provider is chosen per action (`"provider"` in the request body); `"null"` is the default no-op
backend. An unknown provider slug falls back to the `null` backend.

**Incus.** The `incus` backend uses the instance name as the `provider_ref`. A name has 1 to 63 letters,
digits or hyphens, with no hyphen at either end. The driver refuses any other name before it contacts Incus.
A create succeeds only after Incus creates and starts the instance. If the start fails, the driver deletes
the new instance, and the inventory gets no row. A destroy of an instance that Incus no longer has succeeds,
so its row is marked destroyed.

---

## Gotchas & security posture

- **Confirm-tier is human-only; a PAT can only stage.** No machine approval route exists. Approval
  requires an interactive session, a *different* confirmer, live write authz, and (for engagement-bound
  actions) a re-checked operator capability.
- **Fail closed on unknown verbs.** Anything not in the driver verb tables is confirm-tier → staged,
  never executed.
- **The machine API fails closed (503) with no host.** Standalone Registrar has no PAT scheme, so a
  machine route with no host gate refuses rather than running unauthenticated.
- **Audit is secret-free.** An SMS recipient/body and provider credentials **never** land in
  `registrar_audit` or `audit_events` — the detail is an allow-listed projection. The real args live only
  on the staged-action row, needed to execute.
- **Tenancy is the host's.** Registrar stores no authorization data. Transient servers are
  engagement-scoped through the host seam; static org infra is admin-only. A mounted host-hook failure
  fails **closed** (empty visibility, no operate capability); standalone degrades to a single local admin.
- **The SSH WebSocket authenticates for itself.** When mounted, it closes before any lookup unless the
  host names a user. It then applies the same read rule as the SSH page.
- **`registrar_audit` is insert-only** — no UPDATE, no DELETE path exists in code.
- **Reconcile flags drift, it does not reconcile destructively.** A transient server missing from the
  provider is marked `missing`; it is never auto-destroyed on an unreachable provider.

---

## Reference

- Repository: <https://github.com/ShyftXero/lotek-extensions>
