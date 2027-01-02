"""Human-facing UI blueprint — the infrastructure inventory (servers + domains + recent audit)."""

from __future__ import annotations

import ipaddress
import json
import logging
import secrets as _secrets
import uuid

from flask import Blueprint, abort, redirect, render_template, request, url_for
from sqlalchemy import select

from registrar._version import __version__
from registrar.cloudinit import _safe_public_key
from registrar.deps import (
    current_actor_id,
    current_actor_is_admin,
    current_actor_username,
    default_engagement_id,
    firewall_default_args,
    firewall_defaults,
    get_config,
    host_audit,
    host_can_operate_on,
    host_can_write,
    host_is_interactive,
    host_visible_engagement_ids,
    host_visible_engagements,
    operator_denied,
    provider_secrets,
    provision_defaults,
    resolve_staged_engagement,
)
from registrar.enums import ServerKind
from registrar.models import AuditRecord, Domain, Server, StagedAction
from registrar.service import (
    FIREWALL_GRACE,
    ActionFailed,
    ApprovalDenied,
    ConfirmationRequired,
    _scope_included,
    approve,
    build_engagement_firewall,
    covered_by_firewall_of,
    execute_self_serve,
    firewall_overdue_ids,
    infra_visible,
    link_engagement,
    provider_catalog,
    reject,
    stage,
    unlink_engagement,
    visible_domains,
    visible_links,
    visible_servers,
    visible_staged,
)

# Compute providers offered in the provision form. "null" is the in-memory dry-run backend (no egress);
# "digitalocean" is the real libcloud backend. Others land as their drivers are proven (phase 4: aws).
_PROVISION_PROVIDERS = ("digitalocean", "null")

# Pentest-flavoured words for an auto-suggested server name (runner-style). The result is a valid hostname
# label (alnum-bounded, dot/hyphen) so it passes create_node's _HOSTNAME_RE.
_NAME_ADJ = ("quiet", "hidden", "amber", "cobalt", "silent", "rogue", "dusk", "iron", "nova", "slate",
             "onyx", "vapor", "crimson", "umbra")
_NAME_NOUN = ("raven", "harbor", "relay", "beacon", "cedar", "falcon", "willow", "cipher", "anchor",
              "drift", "ember", "pylon", "specter", "lantern")
# The form fields carried back verbatim on a validation re-render, so a reject never wipes the operator's
# work (closes the P0 form-wipe loop).
_STICKY_FIELDS = ("name", "provider", "size", "region", "image", "engagement_id", "username",
                  "ssh_public_key", "role", "fw_add_current_ip")


def _suggest_name() -> str:
    return f"{_secrets.choice(_NAME_ADJ)}-{_secrets.choice(_NAME_NOUN)}-{_secrets.token_hex(2)}"


def _client_ip() -> str:
    """The operator's apparent source IP, to offer as an inbound-SSH source. X-Forwarded-For first hop (a
    proxied deploy), else the socket peer. It is only a SUGGESTION the operator opts into — never trusted
    for authorization."""
    xff = (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
    return xff or (request.remote_addr or "")


def _engagement_labels() -> dict[uuid.UUID, str]:
    """``{id: "<client> — <eng>"}`` for every engagement the caller may see, from the host
    ``engagement_summaries`` hook. Engagement name is unique only per client, so the globally-unique client
    name is the disambiguator. Empty standalone (no host): a caller then shows the bare id."""
    labels = {}
    for e in host_visible_engagements() or []:
        eid = e.get("id")
        if eid is None:
            continue
        client = (e.get("client_name") or "").strip()
        name = (e.get("name") or "").strip()
        labels[eid] = f"{client} — {name}" if client else (name or str(eid))
    return labels


def _visible_engagement_choices() -> list[dict]:
    """Operable engagements for the by-NAME picker: ``[{"id": <uuid str>, "label": ...}]``.

    Filtered to the ones the initiator can actually operate on: ``resolve_staged_engagement`` requires
    operator capability, so an un-operable choice would only 403 at submit. Standalone -> empty list, and
    the template falls back to a free id field."""
    choices = [{"id": str(eid), "label": label} for eid, label in _engagement_labels().items()
               if host_can_operate_on(eid)]
    choices.sort(key=lambda c: c["label"].lower())
    return choices


def _provision_context(*, provider: str, form: dict | None = None, errors: dict | None = None) -> dict:
    """Everything the provision form needs, shared by the GET render and a POST validation re-render so the
    two can never drift. Probes the selected provider's catalog (fail-soft to the null static catalog) and
    resolves the firewall PREVIEW for the current image + current-IP opt-in."""
    form = form or {}
    defaults = provision_defaults()
    fw = firewall_defaults()
    opt_ip = _truthy(form.get("fw_add_current_ip")) if form else fw["allow_current_ip"]
    current_ip = _client_ip()
    image = form.get("image") if form else defaults["image"]
    is_windows = "windows" in (image or "").lower()
    preview = build_engagement_firewall(
        relay_host=fw["relay_host"],
        operator_ip=current_ip if (opt_ip and current_ip) else None,
        is_windows=is_windows, outbound_open=fw["outbound_open"],
    )
    return {
        "providers": _PROVISION_PROVIDERS,
        "selected_provider": provider,
        "catalog": provider_catalog(provider, secrets=provider_secrets()),
        "defaults": defaults,
        "fw": fw,
        "fw_preview": preview,
        "current_ip": current_ip,
        "suggested_name": (form.get("name") if form else "") or _suggest_name(),
        "engagement_choices": _visible_engagement_choices(),
        "self_serve": host_is_interactive() and not operator_denied(),
        "form": form,
        "errors": errors or {},
    }


def _truthy(value) -> bool:
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


# Args shown as a presence marker instead of verbatim in the approve summary (key material — not a secret,
# but long and not decision-relevant as raw text).
_SUMMARY_REDACT = {"ssh_public_key": "key provided"}

# Bare tokens that mean "the whole internet" but do not parse as a /0 network.
_WORLD_OPEN = {"0.0.0.0", "*", "any", ""}


def _is_world_open(src) -> bool:
    """A source that opens a rule to the whole internet — flagged so an approver cannot miss it. Catches the
    bare tokens AND any /0 network (0.0.0.0/0, ::/0, and equivalent forms like 1.2.3.4/0), not a literal set
    that an equivalent form could slip past."""
    s = str(src).strip()
    if s in _WORLD_OPEN:
        return True
    try:
        return ipaddress.ip_network(s, strict=False).prefixlen == 0
    except ValueError:
        return False


def _fmt_rules(rules) -> str:
    """One readable line per firewall rule for the approve summary, flagging world-open sources."""
    out = []
    for r in rules:
        if not isinstance(r, dict):
            out.append(str(r))
            continue
        direction = r.get("direction", "inbound")
        proto = r.get("protocol", "tcp")
        port = r.get("port", "all")
        # Select the field the DRIVER actually applies (destination for outbound, source for inbound), so an
        # attacker can't show a benign `source` on an outbound rule whose world-open `destination` is what
        # ships. A missing/empty address is treated as world-open (the driver now refuses it, but the summary
        # must still flag it loudly, never hide it behind a "?").
        addr = r.get("destination" if direction == "outbound" else "source")
        flag = " ⚠WORLD-OPEN" if (not addr or _is_world_open(addr)) else ""
        out.append(f"{direction} {proto}/{port} {addr or '(none)'}{flag}")
    return "; ".join(out) or "(none)"


def _staged_summary(args_json: str, servers: dict[str, str] | None = None) -> dict:
    """A COMPLETE, human-readable parse of the staged args for the approve-confirm modal — the approver's
    informed-consent surface for billable, attributable infra. Every arg is surfaced: nothing is silently
    dropped, so a slipped-in field (e.g. a PAT-staged ``user_data`` that runs arbitrary root cloud-init at
    boot) cannot hide from the approver. Key material is shown as a presence marker; custom ``user_data`` is
    flagged prominently with its length; unparseable args are shown as-is rather than swallowed.
    ``servers`` maps a visible server id to a label, so a DNS target reads as a host and not as a UUID."""
    try:
        a = json.loads(args_json or "{}")
    except (ValueError, TypeError):
        return {"(unparseable args)": (args_json or "")[:200]}
    out: dict = {}
    for k, v in a.items():
        if k in _SUMMARY_REDACT:
            out[k] = _SUMMARY_REDACT[k]
        elif k == "server_id":
            out[k] = (servers or {}).get(str(v)) or f"{v} (not a server you can see)"
        elif k == "user_data":
            # The warning rides on the ORIGINAL key, value-side — never a derived key like "⚠ user_data"
            # that a second attacker-supplied key of the same name could collide with and overwrite,
            # suppressing the warning while the payload still runs. Any user_data value triggers this.
            out["user_data"] = f"⚠ CUSTOM cloud-init ({len(str(v))} chars) — runs as ROOT at boot; review"
        elif isinstance(v, (list, tuple)):
            # Non-scalars must not render as "[object Object]" / a comma-mangled blob in the modal: format
            # them server-side into a readable string, flagging world-open sources prominently.
            out[k] = _fmt_rules(v) if k == "rules" else ", ".join(str(x) for x in v)
        elif isinstance(v, dict):
            out[k] = json.dumps(v, separators=(",", ":"))
        else:
            out[k] = v
    return out

bp = Blueprint("registrar", __name__, template_folder="templates")


@bp.context_processor
def _inject_base():
    cfg = get_config()
    return {
        "registrar_base": cfg.base_template,
        "registrar_version": __version__,
        "registrar_can_write": host_can_write(),
        "api_base": cfg.url_prefix.rstrip("/") + "/api",
    }


@bp.get("/")
def dashboard():
    cfg = get_config()
    is_admin = current_actor_is_admin()
    visible = host_visible_engagement_ids()
    labels = _engagement_labels()
    with cfg.session_factory() as db:
        server_rows = visible_servers(db, visible_engagement_ids=visible, is_admin=is_admin)
        overdue = firewall_overdue_ids(db, server_rows)
        servers = [
            {"id": str(s.id), "kind": s.kind.value, "state": s.state.value, "name": s.name,
             "provider": s.provider, "provider_ref": s.provider_ref, "ip": s.ip or "-",
             "role": s.role or "-", "firewall_overdue": s.id in overdue,
             "engagements": [labels.get(e, str(e)) for e in visible_links(s, visible)],
             "linkable": s.kind is not ServerKind.static}
            for s in server_rows
        ]
        server_labels = {s["id"]: f"{s['name']} ({s['ip']})" for s in servers}
        domains = [
            {"id": str(d.id), "name": d.name, "provider": d.provider, "registered": d.registered,
             "engagements": [labels.get(e, str(e)) for e in visible_links(d, visible)]}
            for d in visible_domains(db, visible_engagement_ids=visible, is_admin=is_admin)
        ]
        # Pending staged (confirm-tier) actions the actor may see — the human half of the approve
        # workflow (INV-EXT-02). `approvable` is False for the initiator's own rows so the two-person
        # rule is VISIBLE (they see it, cannot approve it) rather than an opaque 403 on click.
        me = current_actor_id()
        staged = [
            {"id": str(s.id), "verb": s.verb, "provider": s.provider,
             "args": s.args_json or "{}",
             "summary": _staged_summary(s.args_json, server_labels),
             "initiator": str(s.initiator_id) if s.initiator_id else "—",
             "at": s.created_at.strftime("%Y-%m-%d %H:%M"),
             "approvable": s.initiator_id is None or s.initiator_id != me}
            for s in visible_staged(db, visible_engagement_ids=visible, is_admin=is_admin)
        ]
        # Audit is org-wide and un-scopable by engagement (AuditRecord has no engagement_id), so — like
        # the API surfaces (INV-TENANCY-06) — it is admin-only; a non-admin dashboard shows none.
        audit = [
            {"at": a.at.strftime("%Y-%m-%d %H:%M"), "verb": a.verb, "tier": a.tier, "result": a.result}
            for a in (
                db.scalars(select(AuditRecord).order_by(AuditRecord.at.desc()).limit(10)).all()
                if is_admin else []
            )
        ]
    return render_template("registrar/list.html", servers=servers, domains=domains, audit=audit,
                           staged=staged, can_write=host_can_write(), overdue_count=len(overdue),
                           firewall_grace_minutes=int(FIREWALL_GRACE.total_seconds() // 60))


@bp.get("/provision")
def provision_form():
    """Human form to provision a server. An interactive, non-denied operator provisions DIRECTLY on submit
    (self-serve, #451). A PAT/agent (never interactive) or an operator on the admin deny-list instead
    STAGES a confirm-tier ``create_node`` for a different operator to approve — "an agent may stage, never
    fire" still holds, and a denied operator also cannot be the approver.

    ``?provider=`` re-probes a different provider's catalog (the provider <select> reloads the page)."""
    if not host_can_write():
        abort(403)
    provider = request.args.get("provider") or _PROVISION_PROVIDERS[0]
    if provider not in _PROVISION_PROVIDERS:
        provider = _PROVISION_PROVIDERS[0]
    return render_template("registrar/provision.html", **_provision_context(provider=provider))


def _rerender_form(provider: str, form: dict, errors: dict):
    """Re-render the form with the operator's values + per-field errors (HTTP 400). This is the sticky path:
    a validation failure never discards what was typed (closes the P0 form-wipe loop)."""
    return render_template("registrar/provision.html",
                           **_provision_context(provider=provider, form=form, errors=errors)), 400


@bp.post("/provision")
def provision_submit():
    """Validate the whole form in ONE pass and, on success, provision (self-serve) or stage (PAT/agent or a
    denied operator). On any error the form is RE-RENDERED with every value preserved and per-field errors —
    PRG (redirect) only on success.

    Firewall: the box boots with its cloud-init ufw locked to the admin's authoritative guacd source
    (``firewall_default_args`` — fail-closed if unset); outbound is open at boot. The engagement firewall
    shown in the form (relay inbound, egress posture, the operator's opt-in current IP) is a PREVIEW of the
    target posture — the provider-firewall apply is not yet wired for DigitalOcean (libcloud has no DO
    firewall API), tracked in #451 — so this route does not resolve or require the relay at create time."""
    if not host_can_write():
        abort(403)
    f = request.form
    form = {k: f.get(k, "") for k in _STICKY_FIELDS}
    errors: dict[str, str] = {}

    name = (f.get("name") or "").strip()
    if not name:
        errors["name"] = "A server name is required."
    provider = (f.get("provider") or "null").strip()
    if provider not in _PROVISION_PROVIDERS:
        errors["provider"] = f"Unknown provider {provider!r}."
        provider = _PROVISION_PROVIDERS[0]

    username = (f.get("username") or "operator").strip() or "operator"
    # Username + a valid SSH key are REQUIRED: provision_args only renders the locked-down cloud-init
    # (engagement user, injected key, ufw default-deny baseline) when BOTH are present, so a keyless box
    # would boot with no host firewall (fail-open). Requiring them keeps every box fail-closed at first boot.
    pubkey = (f.get("ssh_public_key") or "").strip()
    if not pubkey:
        errors["ssh_public_key"] = ("An SSH public key is required — it is how you reach the box and what "
                                    "arms the locked-down cloud-init/ufw baseline.")
    elif _safe_public_key(pubkey) == "":
        errors["ssh_public_key"] = ("That is not a valid single-line SSH public key "
                                    "(expected: <type> <base64> [comment]).")

    cfg = get_config()
    with cfg.session_factory() as db:
        try:
            # A provisioned server is always engagement-associated and auditable: no engagement picked ->
            # bind to the default (lotek-adhoc), never unbound. Resolve the chosen AND the default through
            # the SAME operator gate, so a non-operator is refused either way. (Multi-engagement association
            # is the M:N follow-up, #452.)
            engagement_id = (resolve_staged_engagement(f.get("engagement_id"))
                             or resolve_staged_engagement(default_engagement_id()))
        except (ValueError, PermissionError) as e:
            errors["engagement_id"] = str(e)
            engagement_id = None

        if errors:
            return _rerender_form(provider, form, errors)

        args: dict = {"name": name, "username": username, "ssh_public_key": pubkey,
                      "size": (f.get("size") or "s-1vcpu-1gb").strip(),
                      "region": (f.get("region") or "nyc1").strip(),
                      "engagement_id": str(engagement_id)}
        role = (f.get("role") or "").strip()
        if role:
            args["role"] = role
        image = (f.get("image") or "").strip()
        if image:
            args["image"] = image
        # Firewall source stays AUTHORITATIVE to the admin's configured guacd source (fail-closed if unset),
        # so the guacd SSH bridge keeps reach and we never override it with a hardcoded host. The engagement's
        # lotek-relay-default inbound posture (plus the operator's opt-in IP / outbound / Windows RDP) is
        # composed by the firewall ENGINE and shown in the form preview; it is applied to the PROVIDER
        # firewall by set_firewall_rules (auto-apply-at-create is a tracked follow-up, #451), not by
        # hijacking the cloud-init ufw source here.
        args = firewall_default_args("create_node", args)

        # Self-serve: an interactive, non-denied operator provisions directly. A PAT/agent (not interactive)
        # or a denied operator (admin deny-list) falls back to the two-person staged path.
        interactive = host_is_interactive()
        denied = operator_denied()
        if interactive and not denied:
            try:
                execute_self_serve(
                    db, verb="create_node", provider=provider, args=args,
                    actor=current_actor_username(), actor_id=current_actor_id(),
                    engagement_id=engagement_id,
                    is_interactive=interactive, can_write=host_can_write(),
                    can_operate_on=host_can_operate_on, is_admin=current_actor_is_admin(),
                    denied=denied, host_audit=host_audit(), secrets=provider_secrets())
            except (ApprovalDenied, ConfirmationRequired, ValueError) as e:
                return _rerender_form(provider, form, {"form": str(e)})
            except Exception:  # noqa: BLE001 - a driver/provider failure must surface as a form error, not a 500
                # Do not leak the driver exception (it can carry request bodies / token fragments) into the
                # UI; log it server-side under a correlation ref and show only that ref.
                ref = uuid.uuid4().hex[:12]
                logging.getLogger("registrar").exception("self-serve provision failed ref=%s", ref)
                return _rerender_form(provider, form, {"form": (
                    f"Provision failed (ref {ref}). Check the registrar provider token/settings, or ask an "
                    "admin to read the server log for this ref.")})
            return redirect(url_for("registrar.dashboard", notice="Server provisioned."))
        stage(db, verb="create_node", provider=provider, args=args, initiator_id=current_actor_id(),
              engagement_id=engagement_id, actor=current_actor_username(), host_audit=host_audit())
    reason = "you are on the provisioning deny-list" if denied else "this is not an interactive session"
    return redirect(url_for(
        "registrar.dashboard",
        notice=f"Provision staged ({reason}) — a different operator approves it below to create the server.",
    ))


def _load_visible_staged_or_404(db, staged_id):
    """Fetch a staged row the current actor is allowed to see, or 404 — mirrors the read scope so a
    staged id from another tenant can't be approved/rejected by guessing it (INV-TENANCY-06)."""
    staged = db.get(StagedAction, staged_id)
    if staged is None or not _scope_included(
        staged.engagement_id, visible_engagement_ids=host_visible_engagement_ids(),
        is_admin=current_actor_is_admin(),
    ):
        abort(404)
    return staged


def _repoint_notice(detail: dict, *, is_admin: bool) -> str:
    """Say where the DNS repoints of a rotation wait, and how many records got none. An org-level repoint is
    not in a non-admin's list."""
    hidden = 0 if is_admin else len(detail.get("repoint_needs_admin", []))
    listed = len(detail.get("repoint_staged", [])) - hidden
    out = ""
    if listed:
        out += (f" {listed} DNS {'repoint' if listed == 1 else 'repoints'} to the new address "
                f"{'awaits' if listed == 1 else 'await'} approval below.")
    if hidden:
        out += (f" {hidden} DNS {'repoint needs' if hidden == 1 else 'repoints need'} an admin's approval "
                f"and {'is' if hidden == 1 else 'are'} not listed below. "
                "Ask an admin: until then DNS keeps the old address.")
    skipped = detail.get("repoint_skipped", 0)
    if skipped:
        one = skipped == 1
        out += (f" {skipped} DNS {'record still holds' if one else 'records still hold'} the old address and "
                f"got no repoint. Ask an admin to repoint {'it' if one else 'them'}: the server log names "
                f"{'it' if one else 'them'}.")
    return out


@bp.post("/staged/<uuid:staged_id>/approve")
def approve_staged_ui(staged_id):
    """Browser (no-JS form) approval. The service re-checks every gate server-side (INV-EXT-02): an
    interactive session, a confirmer different from the initiator, write authz, and the confirmer's own
    operator capability on the action's engagement. PAT callers never reach an interactive session, so
    the deliberate absence of a machine approve route is preserved."""
    cfg = get_config()
    with cfg.session_factory() as db:
        staged = _load_visible_staged_or_404(db, staged_id)
        try:
            result = approve(db, staged, confirmer_id=current_actor_id(),
                             confirmer_name=current_actor_username(), is_interactive=host_is_interactive(),
                             can_write=host_can_write(), can_operate_on=host_can_operate_on,
                             is_admin=current_actor_is_admin(), confirmer_denied=operator_denied(),
                             host_audit=host_audit(), secrets=provider_secrets())
            notice = "Staged action approved and executed."
            notice += _repoint_notice(result.detail, is_admin=current_actor_is_admin())
            return redirect(url_for("registrar.dashboard", notice=notice))
        except (ApprovalDenied, ConfirmationRequired, ActionFailed) as e:
            return redirect(url_for("registrar.dashboard", error=str(e)))


@bp.post("/staged/<uuid:staged_id>/reject")
def reject_staged_ui(staged_id):
    """Browser (no-JS form) rejection. Declines a staged action without executing it; audited."""
    cfg = get_config()
    with cfg.session_factory() as db:
        staged = _load_visible_staged_or_404(db, staged_id)
        try:
            reject(db, staged, rejector_id=current_actor_id(),
                   rejector_name=current_actor_username(), is_interactive=host_is_interactive(),
                   can_write=host_can_write(), can_operate_on=host_can_operate_on,
                   host_audit=host_audit())
            return redirect(url_for("registrar.dashboard", notice="Staged action rejected."))
        except (ApprovalDenied, ConfirmationRequired) as e:
            return redirect(url_for("registrar.dashboard", error=str(e)))


_INFRA_MODELS: dict[str, type[Server] | type[Domain]] = {"servers": Server, "domains": Domain}


def _load_visible_infra_or_404(db, kind, item_id, *, lock=False):
    """Fetch a server or a domain the current actor is allowed to see, or 404. ``lock`` holds the row, so
    two changes to the links of one item run one after the other."""
    item = db.get(_INFRA_MODELS[kind], item_id, with_for_update=lock)
    if item is None or not infra_visible(
        item, visible_engagement_ids=host_visible_engagement_ids(), is_admin=current_actor_is_admin(),
    ):
        abort(404)
    return item


@bp.get("/<any(servers, domains):kind>/<uuid:item_id>/engagements")
def infra_engagements(kind, item_id):
    """The page that links one server or domain to engagements."""
    if not host_can_write():
        abort(403)
    labels = _engagement_labels()
    with get_config().session_factory() as db:
        item = _load_visible_infra_or_404(db, kind, item_id)
        linked = [{"id": str(e), "label": labels.get(e, str(e)), "removable": host_can_operate_on(e),
                   "firewall": isinstance(item, Server) and covered_by_firewall_of(item, e)}
                  for e in visible_links(item, host_visible_engagement_ids())]
        name = item.name
    taken = {e["id"] for e in linked}
    choices = _visible_engagement_choices()
    return render_template("registrar/engagements.html", kind=kind, item_id=item_id, name=name,
                           linked=linked, pickable=bool(choices),
                           choices=[c for c in choices if c["id"] not in taken])


@bp.post("/<any(servers, domains):kind>/<uuid:item_id>/engagements/<any(link, unlink):change>")
def change_infra_engagements(kind, item_id, change):
    """Link or unlink one engagement (no-JS form). The service holds the rules and writes the audit."""
    if not host_can_write():
        abort(403)
    with get_config().session_factory() as db:
        item = _load_visible_infra_or_404(db, kind, item_id, lock=True)
        try:
            engagement_id = resolve_staged_engagement(request.form.get("engagement_id", "").strip())
            if engagement_id is None:
                raise ValueError("choose an engagement")
            if change == "link":
                link_engagement(db, item, engagement_id, can_operate_on=host_can_operate_on,
                                is_admin=current_actor_is_admin(), actor=current_actor_username(),
                                host_audit=host_audit())
            else:
                unlink_engagement(db, item, engagement_id, can_operate_on=host_can_operate_on,
                                  actor=current_actor_username(), host_audit=host_audit())
        except (PermissionError, ValueError) as e:
            return redirect(url_for("registrar.dashboard", error=f"{item.name}: {e}"))
        return redirect(url_for("registrar.dashboard", notice=f"Engagements of {item.name} updated."))
