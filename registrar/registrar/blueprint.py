"""Human-facing UI blueprint — the infrastructure inventory (servers + domains + recent audit)."""

from __future__ import annotations

import logging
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
    get_config,
    host_audit,
    host_can_operate_on,
    host_can_write,
    host_is_interactive,
    host_setting,
    host_visible_engagement_ids,
    operator_denied,
    provider_secrets,
    resolve_staged_engagement,
)
from registrar.models import AuditRecord, StagedAction
from registrar.service import (
    ApprovalDenied,
    ConfirmationRequired,
    _scope_included,
    approve,
    execute_self_serve,
    reject,
    stage,
    visible_domains,
    visible_servers,
    visible_staged,
)

# Compute providers offered in the provision form. "null" is the in-memory dry-run backend (no egress);
# "digitalocean" is the real libcloud backend. Others land as their drivers are proven (phase 4: aws).
_PROVISION_PROVIDERS = ("digitalocean", "null")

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
    with cfg.session_factory() as db:
        servers = [
            {"id": str(s.id), "kind": s.kind.value, "state": s.state.value, "name": s.name,
             "provider": s.provider, "ip": s.ip or "-", "role": s.role or "-"}
            for s in visible_servers(db, visible_engagement_ids=visible, is_admin=is_admin)
        ]
        domains = [
            {"name": d.name, "provider": d.provider, "registered": d.registered}
            for d in visible_domains(db, visible_engagement_ids=visible, is_admin=is_admin)
        ]
        # Pending staged (confirm-tier) actions the actor may see — the human half of the approve
        # workflow (INV-EXT-02). `approvable` is False for the initiator's own rows so the two-person
        # rule is VISIBLE (they see it, cannot approve it) rather than an opaque 403 on click.
        me = current_actor_id()
        staged = [
            {"id": str(s.id), "verb": s.verb, "provider": s.provider,
             "args": s.args_json or "{}",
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
                           staged=staged, can_write=host_can_write())


@bp.get("/provision")
def provision_form():
    """Human form to provision a server. An interactive, non-denied operator provisions DIRECTLY on submit
    (self-serve, #451). A PAT/agent (never interactive) or an operator on the admin deny-list instead
    STAGES a confirm-tier ``create_node`` for a different operator to approve — "an agent may stage, never
    fire" still holds, and a denied operator also cannot be the approver."""
    if not host_can_write():
        abort(403)
    return render_template(
        "registrar/provision.html",
        providers=_PROVISION_PROVIDERS,
        default_region=str(host_setting("digitalocean_region", "nyc1") or "nyc1"),
    )


@bp.post("/provision")
def provision_submit():
    """Stage a ``create_node`` from the form. Never executes here (confirm-tier) — approval is the gated,
    two-person step. The provider firewall source defaults to the configured guacd source (fail closed,
    never world-open) when the form leaves it blank."""
    if not host_can_write():
        abort(403)
    f = request.form
    name = (f.get("name") or "").strip()
    if not name:
        return redirect(url_for("registrar.provision_form", error="A server name is required."))
    provider = (f.get("provider") or "null").strip()
    if provider not in _PROVISION_PROVIDERS:
        return redirect(url_for("registrar.provision_form", error=f"Unknown provider {provider!r}."))
    args: dict = {
        "name": name,
        "size": (f.get("size") or "s-1vcpu-1gb").strip(),
        "region": (f.get("region") or "nyc1").strip(),
    }
    for key in ("image", "role"):
        val = (f.get(key) or "").strip()
        if val:
            args[key] = val
    # Username + a valid SSH key are REQUIRED: provision_args only renders the locked-down cloud-init
    # (engagement user, injected key, ufw default-deny baseline) when BOTH are present, so a box provisioned
    # without them would boot with no host firewall and rely solely on the separate provider-firewall
    # action — fail-open. Requiring them here keeps every form-provisioned box fail-closed at first boot.
    args["username"] = (f.get("username") or "operator").strip() or "operator"
    pubkey = (f.get("ssh_public_key") or "").strip()
    if not pubkey:
        return redirect(url_for(
            "registrar.provision_form",
            error="An SSH public key is required — it is how you reach the box and what arms the "
                  "locked-down cloud-init/ufw baseline.",
        ))
    if _safe_public_key(pubkey) == "":
        return redirect(url_for(
            "registrar.provision_form",
            error="That is not a valid single-line SSH public key (expected: <type> <base64> [comment]).",
        ))
    args["ssh_public_key"] = pubkey
    cfg = get_config()
    with cfg.session_factory() as db:
        try:
            # A provisioned server is always engagement-associated and auditable: when the operator picks
            # no engagement, bind it to the default (lotek-adhoc), never leave it unbound. Resolve BOTH the
            # chosen and the default engagement through the SAME operator gate, so a non-operator gets the
            # PermissionError redirect either way. (Associating a server with MULTIPLE engagements is the
            # next step — see the M:N follow-up.)
            engagement_id = (resolve_staged_engagement(f.get("engagement_id"))
                             or resolve_staged_engagement(default_engagement_id()))
        except ValueError as e:
            return redirect(url_for("registrar.provision_form", error=str(e)))
        except PermissionError as e:
            return redirect(url_for("registrar.provision_form", error=str(e)))
        # Carry the engagement into the args too, so provision_args tags the droplet eng-<id> and the
        # per-engagement tag firewall covers it (drivers attach firewalls by tag).
        args["engagement_id"] = str(engagement_id)
        args = firewall_default_args("create_node", args)  # fail-closed firewall source (never world-open)
        # Self-serve: an interactive, non-denied operator provisions directly (no second person). A PAT/
        # agent (not interactive) or a denied operator (admin deny-list) falls back to the two-person
        # staged path — "an agent may stage, never fire" holds, and interns/contractors go through review.
        interactive = host_is_interactive()
        denied = operator_denied()
        if interactive and not denied:
            try:
                execute_self_serve(
                    db, verb="create_node", provider=provider, args=args,
                    actor=current_actor_username(), engagement_id=engagement_id,
                    is_interactive=interactive, can_write=host_can_write(),
                    can_operate_on=host_can_operate_on, is_admin=current_actor_is_admin(),
                    denied=denied, host_audit=host_audit(), secrets=provider_secrets())
            except (ApprovalDenied, ConfirmationRequired, ValueError) as e:
                return redirect(url_for("registrar.provision_form", error=str(e)))
            except Exception:  # noqa: BLE001 - a driver/provider failure must surface as a form error, not a 500
                # Do not leak the driver exception (it can carry request bodies / token fragments) into the
                # UI; log it server-side under a correlation ref and show only that ref.
                ref = uuid.uuid4().hex[:12]
                logging.getLogger("registrar").exception("self-serve provision failed ref=%s", ref)
                return redirect(url_for(
                    "registrar.provision_form",
                    error=f"Provision failed (ref {ref}). Check the registrar provider token/settings, "
                          "or ask an admin to read the server log for this ref."))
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
            approve(db, staged, confirmer_id=current_actor_id(),
                    confirmer_name=current_actor_username(), is_interactive=host_is_interactive(),
                    can_write=host_can_write(), can_operate_on=host_can_operate_on,
                    is_admin=current_actor_is_admin(), confirmer_denied=operator_denied(),
                    host_audit=host_audit(), secrets=provider_secrets())
            notice = "Staged action approved and executed."
            return redirect(url_for("registrar.dashboard", notice=notice))
        except (ApprovalDenied, ConfirmationRequired) as e:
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
