# Registrar: engagement infrastructure lifecycle (architecture decision)

Design record for [#415](https://github.com/ShyftXero/lotek-extensions/issues/415): turn Registrar
from an infrastructure *inventory* into a full engagement *lifecycle* control plane (provision,
firewall, SSH/users, Guacamole RDP/VNC/SSH, DNS/IP swap).

This document is the decision and the seam map. It does not add feature code. The phased build is
tracked in the sub-issues filed against #415 (phases 1 to 4).

**Scope of this doc:** where each new capability bolts onto the existing seams, which seams already
hold, and the three seam risks that must be settled before phase 1 code lands. Risks are marked
**verified** (I ran something) or **unverified** (reasoned from the code, not executed) at the end.

---

## 1. The ground truth to build on

Registrar already owns the hard parts of this feature and they do not change:

- **The driver ABCs** (`registrar/drivers.py`): `ComputeDriver`, `DnsDriver`, `SmsDriver`. Each
  declares its verbs and each verb's effect-locality `Tier`. A `null` in-memory backend per axis
  exercises the whole gate with no egress.
- **The action-safety gate** (`registrar/service.py`): a `confirm`-tier verb (outward effect) is
  never run inline. It is staged (`registrar_staged_actions`) and executes only from
  `service.approve`, which requires an interactive human, a confirmer different from the initiator,
  live write authz, and (for an engagement-bound action) a re-checked operator capability.
- **The tenancy read rule** (`service.visible_servers` / `_scope_included`): transient servers are
  engagement-scoped through the host `visible_engagement_ids` seam; static org infra is admin-only;
  standalone is a single local admin.
- **The dual-write audit** (`service.record_audit`): a secret-free local row in `registrar_audit`
  plus, when mounted, a core `audit_events` append through `extras['audit']`, in the same
  transaction as the change.
- **The host seam** (`registrar/deps.py`, `registrar/host.py`, `registrar/config.py`): `config.extras`
  carries the host capability hooks. Everything host-specific is injected, never imported.

**The decision in one line:** every new capability in #415 is an *additive driver implementation plus
a new verb in the existing tier table*, plus one new access-layer blueprint (the guacd tunnel) that
reuses the same tenancy and audit seams. Nothing in the gate, the staging machine, or the tenancy
rule is rewritten. The `null` backend and the ABCs stay drop-in, which is also an acceptance
criterion.

---

## 2. libcloud driver seam against the existing ABCs

The libcloud backends already exist in `drivers.py` and already slot into the ABCs:

- `LibcloudCompute(provider)` implements `ComputeDriver` for `digitalocean`, `vultr`, `aws`, `azure`.
- `LibcloudDns(provider)` implements `DnsDriver` for `digitalocean`, `godaddy`, `namecheap`.
- The registry (`_COMPUTE`, `_DNS`) maps a provider slug to a factory; `get_compute(provider)` /
  `get_dns(provider)` resolve it; an unknown slug falls back to `null`. `tier_of(verb)` fails closed
  to `confirm` for any verb not in the tables.

What #415 adds to this seam, in order of how little it disturbs the ABC:

1. **`create_node` gets a `user_data` (cloud-init) parameter.** The ABC signature today is
   `create_node(*, name, size, region, ssh_key_ids)`. libcloud's DigitalOcean `create_node` takes
   `ex_user_data`; EC2 takes `ex_userdata`. Add `user_data: str | None = None` to the ABC and map it
   per provider inside `LibcloudCompute.create_node`. The `null` backend ignores it. This is the only
   ABC signature change phase 1 needs.
2. **`set_firewall_rules` gets a real DigitalOcean implementation.** The verb and ABC method already
   exist; `LibcloudCompute.set_firewall_rules` currently raises `NotImplementedError`. DigitalOcean's
   libcloud driver exposes `ex_create_firewall` / `ex_get_firewall` / `ex_update_firewall`. See the
   tag-based model in section 4. EC2 uses a security group (section 11).
3. **IP rotation is two existing-shaped verbs, not a new axis.** `rotate_ip` on `ComputeDriver`
   (confirm-tier): release the droplet's current public IP / reserved IP and assign a fresh one via
   the DigitalOcean reserved-IP API (`ex_create_floating_ip` / `ex_attach_floating_ip` in libcloud),
   then the caller stages an `upsert_record` to repoint DNS. Two staged actions, both audited, both
   through the gate already there.

No new driver *axis* is introduced. Guacamole is **not** a driver (it is an access blueprint, section
5): it mutates nothing outward on a provider, so it does not belong in the tier table.

### Where the ABC earns its keep

The ABC is the reason the phase plan is cheap. `service._dispatch` already routes every compute verb
through `get_compute(provider)`; adding `rotate_ip` is one branch there plus one ABC method plus one
libcloud call. The `null` backend keeps the gate testable with no DigitalOcean token, which is how
phase 1 ships its tests.

---

## 3. cloud-init render path

cloud-init is **rendered in-process and handed to `create_node` as `user_data`**. The app never
shells out per request (the issue is explicit: `doctl` is bootstrap-convenience only; the app talks
libcloud directly).

Render path:

```
template row (DB)  ─┐
image row (DB)      ├─►  render_cloud_init(template, image, engagement_user, injected_ssh_key,
security_stance   ─┘        guacd_source_ip)  ─►  user_data string  ─►  create_node(user_data=...)
```

- **Composed from reusable fragments, not one monolith.** The issue calls for an operator baseline
  (tmux/herdr, nano, zsh + oh-my-zsh + powerlevel10k, mcfly) and optional desktop (xfce4 + xrdp,
  tigervnc). Each is a fragment; a template composes the fragments it needs. Fragments are strings,
  concatenated under a single `#cloud-config` with merged `packages:`, `runcmd:`, and `users:`
  blocks. A Jinja template per fragment is the obvious fit (Jinja is already a Registrar dependency);
  do not reach for a cloud-init DSL library.
- **Secrets never land in the rendered text at rest.** The injected SSH *public* key is fine in
  user_data. The ephemeral per-engagement credential (if a password is set for xrdp/vnc) is generated
  per provision, passed into the render in memory, and is the same value the reveal policy guards.
  The rendered user_data is not persisted to a `registrar_` row; only the fact of the provision and
  its redacted detail are audited.
- **Host-level ufw as defense in depth.** A `runcmd:` fragment sets `ufw default deny incoming`, then
  allows only the guacd source IP to 22/3389/5901. This is belt-and-suspenders behind the provider
  firewall (section 4), not a replacement for it.
- **Readiness signal.** The last `runcmd:` step calls back a Registrar webhook (or a scoped PAT call)
  when SSH is up, so the server row flips `planned` to `active`. Until that fires the row stays
  `planned`; the reconcile pass (`stage_from_reconcile`) still marks a vanished droplet `missing`.
  Idempotent and re-runnable is a cloud-init property we keep by using `runcmd` guards, not by
  re-rendering.

**Decision:** cloud-init lives as `registrar/cloudinit.py` (pure, Flask-free, unit-testable like
`service.py`), rendering fragments selected by the template row. It is pure data in, string out, so it
tests with `assert` against a rendered snapshot and needs no provider.

---

## 4. DigitalOcean tag-based firewall model

DigitalOcean Cloud Firewalls attach to droplets **by tag**, not by droplet id: you create a firewall
with an inbound/outbound rule set and a `tags` list, and every droplet carrying that tag inherits the
rules live. This is the mechanism that satisfies "applied to every droplet the engagement owns."

Model:

- **One tag per engagement:** `eng-<engagement_id>`. Every droplet Registrar provisions for an
  engagement is created with that tag (libcloud `ex_create_node` `ex_tags`).
- **One firewall per engagement**, named `registrar-eng-<engagement_id>`, with `tags=[eng-<id>]`.
  Editing the engagement's ingress/egress rules is one `set_firewall_rules` call that updates that
  firewall; the change applies to every tagged droplet at once. No per-droplet rule plumbing.
- **Default inbound policy (acceptance criterion):** closed except `tcp/22`, `tcp/80`, `tcp/443`.
  Egress allowed. Every other port is an explicit per-engagement addition. The default set is the
  one every template starts from; templates and operators open more by exception.
- **Source restriction:** where the issue wants it, inbound SSH/RDP/VNC is restricted to the guacd
  host's private (VPC) IP, so targets never expose remote access to the public internet. The guacd
  source IP is a `security_stance` / host-setting value, threaded into both the firewall rule and the
  ufw fragment.
- **Tier:** `set_firewall_rules` is already `confirm`-tier. A rule edit is an outward effect (it
  changes what the internet can reach), so it stages and a human approves, and it audits with a
  rule-count projection (`service._audit_detail` already does `ref=... rules=N`, secret-free).

`set_firewall_rules` is implemented against libcloud's DigitalOcean firewall extension methods; the
tag indirection means the method operates on the engagement's firewall object, not on a droplet.

---

## 5. Flask WebSocket to guacd tunnel

This is the one genuinely new surface and the one real integration risk. The decision:

- **Run only `guacd` (the C daemon, in Docker) on the relay host.** No Tomcat web app, no Postgres.
  Registrar (Flask) is the entire control plane. This matches the issue and keeps the moving parts
  to: guacd container + one Flask WebSocket route + `guacamole-common-js` on a canvas.
- **One WebSocket route per connection,** on its own blueprint. For each connection Registrar:
  1. closes unless the host names a user (standalone has one local user), then resolves the target
     server for that principal through the **existing tenancy scope** (`visible_servers` / the
     engagement read rule), refusing a server the principal cannot see;
  2. assembles host/user/credential **in memory** (never logged, never in a `registrar_` row), the
     same reveal-guarded ephemeral credential from the provision;
  3. opens a TCP socket to guacd, performs the guacamole protocol handshake for the requested
     protocol (`ssh` / `rdp` / `vnc`), passing viewport width/height/dpi from the client;
  4. bridges bytes both ways between the browser WebSocket and the guacd socket until either closes.
- **Transport decision: `flask-sock`, matching the existing runner terminal.** Core already ships a
  long-lived `flask_sock.Sock` bridge at `src/app/terminal_ws.py` (`/ws/runner-terminal/<id>`), the
  exact shape this needs. Reuse the pattern; do not introduce SocketIO for this (SocketIO is for the
  fan-out emit bus, not a raw byte bridge). `flask-sock` must be added to Registrar's own
  dependencies (see risk 2: it is in the host venv but not the extension's).
- **The session lives on guacd, not the browser,** until its LAST participant leaves (corrected in
  phase 4, checked against guacd 1.6.0). A reload of the only open page therefore ends it. A session with
  somebody else in it goes on.
- **Frontend:** `guacamole-common-js` on a canvas in the Registrar server-detail view. Attach mouse
  and keyboard, map resize to a guacd `size` instruction, and reuse the core runner **Pop Out** and
  **Fullscreen** pattern (`runner_detail.html`) rather than inventing one.
- **Audit:** a `connect` event (open/close, principal, server, protocol) writes a `registrar_audit`
  row and a core `audit_events` append through the same seam. Credentials never appear in either.

**Why this is not a driver:** a guac connection mutates nothing on a provider. It is a read-path
access action scoped by tenancy, so it lives on its own blueprint and audits, but it is not in the
tier table and is not staged. It does not need the two-person gate; it needs the tenancy gate.

---

## 6. Template and image rows as data

Both are **rows, not code**, so a new template or image is data, not a deploy. Two small owned tables:

- **`registrar_templates`:** `name`, `os_image_ref` (FK to an image row), `bootstrap_fragments`
  (ordered list of fragment keys, JSON), `default_firewall_rules` (JSON, starts from the 22/80/443
  default), `post_boot_install` (JSON), `notes`. Ships at least: socat redirector, Caddy placeholder
  site, C2 server (Sliver / Mythic / AdaptixC2). Editable in admin settings.
- **`registrar_images`:** `name`, `provider`, `image_ref` (provider-specific: a DigitalOcean slug, an
  AWS AMI). The same logical image (`ubuntu-lts`, `kali`, `debian`, `windows-server`) resolves to a
  different `image_ref` per provider, so a template stays provider-neutral and the render path looks
  up the ref for the chosen provider at provision time.

The cloud-init render (section 3) reads the template's fragment list and the resolved image ref. The
default firewall rules (section 4) come from the template. Admin-definable means these are edited
through the host's admin settings surface, which is also where the provider tokens live (section 7).

The template/image tables follow the existing model conventions in `models.py`: UUIDv7 PKs, no
cross-schema FK, `registrar_` prefix. The image-to-template link is an in-schema FK (both are
Registrar-owned), unlike `engagement_id` which stays a soft ref to core.

---

## 7. Tenancy and audit path

Unchanged from today's Registrar rules, reused, not rebuilt:

- **Tenancy:** a transient server is linked to one or more engagements; every new action (provision, connect,
  firewall edit, DNS swap, IP rotation) resolves visibility through `host_visible_engagement_ids()` /
  `host_can_operate_on()`. The guac tunnel refuses a server outside the principal's visible set before
  it ever touches guacd. Static org infra stays admin-only. Standalone stays single local admin.
- **Staging + approval:** every outward verb (`create_node`, `destroy_node`, `set_firewall_rules`,
  `rotate_ip`, `upsert_record`) is `confirm`-tier, staged, and executed only by a second interactive
  human through `service.approve`. The machine (PAT) API stages; it never approves. The guac connect
  action is tenancy-gated but not staged (it is a read-path access, not an outward mutation).
- **Audit:** every provision, firewall change, DNS swap, IP rotation, and connect writes a secret-free
  `registrar_audit` row and, when mounted, a core `audit_events` append via `extras['audit']`, in the
  same transaction as the change. `service._audit_detail` already has secret-free projections for the
  compute, DNS, SSH-key, and firewall verbs; add one for `rotate_ip` and one for the connect event.

---

## 8. Provision-to-connect flow

```mermaid
sequenceDiagram
    autonumber
    actor Op as Operator (browser)
    participant UI as Registrar UI / PAT API
    participant Svc as service.py (gate + audit)
    participant Stg as registrar_staged_actions
    actor Appr as 2nd human (approve)
    participant CI as cloudinit.py (render)
    participant LC as LibcloudCompute (DO)
    participant FW as DO firewall (tag eng-<id>)
    participant VM as Droplet
    participant WS as Flask guac WS blueprint
    participant GD as guacd (Docker, relay host)

    Op->>UI: provision(template, image, engagement)
    UI->>Svc: stage create_node (confirm-tier)
    Svc->>Stg: pending row + audit(result=staged)
    Appr->>Svc: approve (interactive, confirmer != initiator)
    Svc->>CI: render_cloud_init(template, image, ssh_key, guacd_ip)
    CI-->>Svc: user_data
    Svc->>LC: create_node(user_data, ex_tags=[eng-<id>])
    LC->>VM: boot + cloud-init (user, ssh key, ufw, baseline/desktop)
    Svc->>FW: set_firewall_rules (22/80/443, src=guacd) [staged+approved]
    FW-->>VM: rules apply by tag
    VM-->>UI: readiness webhook -> state active
    Svc->>Svc: audit(result=executed) local + core audit_events

    Op->>WS: open ssh/rdp/vnc (server detail canvas)
    WS->>Svc: tenancy check (visible_servers / engagement scope)
    WS->>GD: handshake protocol + viewport
    GD->>VM: connect (private IP, restricted ingress)
    GD-->>WS: display stream
    WS-->>Op: guacamole-common-js canvas (popout / fullscreen)
    WS->>Svc: audit connect (open/close, no creds)
```

---

## 9. Seam risks, with evidence

### Risk 1: can the parent worker carry a long-lived WebSocket without starving HTTP? VERIFIED (mostly holds)

- **Production holds.** The gunicorn entrypoint `src/app/wsgi.py` runs **gevent**: its first statement
  is `from gevent import monkey; monkey.patch_all()`, and the module comment states it is loaded per
  worker as `gunicorn app.wsgi:application`. gevent cooperatively multiplexes greenlets, so a
  long-lived WebSocket yields on I/O and does not block HTTP in the same worker.
- **The pattern already exists in-tree.** `src/app/terminal_ws.py` runs two long-lived
  `flask_sock.Sock` endpoints (`/ws/runner-terminal/<id>`) under this same deployment. The guac
  tunnel is the same shape. `flask_sock` (0.7.0), `gevent` (26.8.0), `simple_websocket` (1.1.0), and
  `gevent_websocket` are all installed in the host venv (confirmed by listing
  `lotek/.venv/.../site-packages`).
- **The dev server does not hold, and that is the real exposure.** `sockets.py` defaults
  `LOTEK_SOCKETIO_ASYNC_MODE` to `threading`, and `wsgi.py` says `lotek serve` (single-process dev)
  "never imports it, so it keeps the threading async mode and an un-patched stdlib." Under threading,
  each live WebSocket consumes a worker thread; a handful of concurrent guac sessions can exhaust the
  thread pool and starve HTTP on a dev box. **Decision:** the guac tunnel is a gevent-deployment
  feature; document that embedded remote access requires the gunicorn/gevent entrypoint, and cap
  concurrent sessions defensively. This is not a blocker for production, it is a dev-mode caveat.
- **Corrected in phase 4: it is the other way round.** With `[app].workers` above 1, lotek starts gunicorn with
  `geventwebsocket.gunicorn.workers.GeventWebSocketWorker`. That worker answers the WebSocket handshake
  itself, and `flask-sock` answers it again, so no session connects. The default single-process server works,
  with one thread per session. Plain `gunicorn -k gevent` works too, but lotek does not start that.

*How verified:* read `src/app/wsgi.py`, `src/app/sockets.py`, `src/app/terminal_ws.py`; listed the
host venv site-packages for `flask_sock` / `gevent` / `simple_websocket`.

### Risk 2: is a guacd protocol client package importable in the extension environment? VERIFIED (it is not)

- **Nothing guac-related imports in either venv.** `import guacamole` / `guac` / `guacamole_client` /
  `guacamole_protocol` / `pyguacamole` all `ImportError` in the Registrar venv. Listing both
  `lotek-extensions/.venv` and `lotek/.venv` site-packages shows no `guac*` package at all.
- **`flask_sock` is in the host venv but not the extension's.** The extension's `pyproject.toml`
  dependencies do not list it; `terminal_ws.py` (which imports it) lives in core. So the tunnel
  blueprint must declare `flask-sock` as a Registrar dependency, not assume the host provides it.
- **Decision:** there is no maintained, importable Python guacd protocol client to lean on today. The
  guacamole wire protocol is a simple text instruction format (`<len>.<value>,<len>.<value>,...;`), so
  the realistic path is a small in-tree protocol client (a few dozen lines, handshake + instruction
  framing) rather than a new dependency. Whether a *maintained PyPI package* exists that is worth
  adopting instead is **unverified** (I did not query PyPI); what is verified is that nothing is
  importable now, so phase 1 must either vendor a tiny client or add and pin one.

*How verified:* ran `python3 -c "import <pkg>"` for five candidate names in the Registrar venv;
listed both venvs' site-packages; read the extension `pyproject.toml`.

### Risk 3: where do provider tokens enter through the host settings seam? VERIFIED (seam exists, drivers bypass it)

- **The drivers read process env directly today.** `LibcloudCompute.__init__` and `LibcloudDns.__init__`
  call `os.environ.get("REGISTRAR_<PROVIDER>_KEY" / "_SECRET" / "_REGION")`; Incus and name.com read
  their own env vars. `get_compute(provider)` takes only a slug and has **no parameter to inject a
  host-resolved secret**.
- **The correct host settings seam already exists and is unused by Registrar.** Core ships
  `app/extension_settings.py`: an extension declares `[[settings]]` in its wheel manifest; the host
  owns the admin form, the gate, storage in the shared `settings` table (`ext:<name>:<key>`), and the
  audit row. A `secret = true` field is stored through the runner-token cipher
  (`crypto.encrypt_token`), never rendered back, and redacted from audit. At runtime the extension
  reads values through `extras['extension_setting'](key, default)`. **Bugreport already uses exactly
  this** (`bugreport/bugreport/deps.py: host_setting()` reading `_extras().get("extension_setting")`,
  with `[[settings]]` declared in its manifest).
- **The gap:** Registrar declares **no** `[[settings]]` block in `lotek-extension.toml` and reads
  **no** host setting; the provider tokens live only as process env vars, which is exactly the "secrets
  in the clear" posture the issue says to avoid ("All secrets (tokens) come from the host settings
  seam, never the DB in clear").
- **Decision:** phase 1 adds a `[[settings]]` block (per-provider token, `secret = true`) to the
  manifest, a `host_setting`-style reader in `registrar/deps.py`, and threads the resolved secret into
  the driver factory (`get_compute(provider, secrets=...)`) so `LibcloudCompute` takes its key from the
  host seam first and falls back to env only for standalone/dev. The env path stays as the standalone
  default; the host path is the mounted default.

*How verified:* read `registrar/drivers.py` (env reads, factory signature), `app/extension_settings.py`
(the seam), `bugreport/bugreport/deps.py` + its manifest (a live consumer), and grepped the mount-time
`extras` assembly (`extras["extension_setting"] = make_reader(...)` in `app/extensions.py`).

### Unverified (reasoned from code, not executed)

- That a specific maintained PyPI guacd client is or is not worth adopting (I checked importability,
  not PyPI).
- DigitalOcean's exact libcloud firewall/reserved-IP method names and behavior at runtime (read from
  the libcloud driver surface described in `drivers.py` comments, not exercised against a live token).
- cloud-init idempotency and the readiness webhook end to end (no droplet was booted).
- That gevent holds under N concurrent guac sessions at the byte-bridge layer (the pattern is proven
  for the runner terminal; guac framing was not load-tested).

---

## 10. Phase map (see the sub-issues on #415)

1. **MVP:** libcloud `ComputeDriver` (DigitalOcean) create/reboot/destroy, cloud-init (user, SSH key,
   ufw), tag-based firewall, guacd in Docker, Flask WebSocket tunnel, SSH in the embedded canvas plus
   popout/fullscreen. Settles risks 2 and 3 (tunnel dependency + token seam).
2. **GUI access:** xfce4 + xrdp and tigervnc in the bootstrap, RDP and VNC sessions, resize handling,
   theme polish.
3. **Network and DNS:** A-record set/swap and public IP rotation through the libcloud `DnsDriver` and
   the provider IP APIs.
4. **Breadth:** AWS driver (libcloud), multi-user view/control sharing, session recording, clipboard
   and file transfer. Section 11 says how it was built.

---

## 11. Phase 4 as built

- **The ABC held, with one addition.** DigitalOcean attaches a firewall by tag, before or after a launch.
  EC2 wants the security group AT launch. So a driver may say `firewall_at_boot`, and the service then calls
  `ensure_firewall` before `create_node`. The default is a no-op, so no other driver changed.
- **Sharing is guacd's own join.** `select <connection id>` joins a live connection, from any worker.
  Registrar stores the id, whom the opener lets in, and who is there. It keeps no registry of sockets.
- **Sharing is the opener's decision**, not a right of every operator, because a participant acts with the
  opener's login.
- **The bridge parses, it does not pass bytes.** It lets only known instructions through to guacd, strips
  clipboard and files from what a watcher and a recording get, and audits each file by its path.
- **Recording happens in the bridge,** in the format guacamole-common-js replays. guacd can record too, but
  only to its own disk, out of reach of the tenancy rule and of the object store.
