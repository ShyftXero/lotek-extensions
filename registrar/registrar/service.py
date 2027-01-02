"""Registrar domain operations — the action-safety gate, staged-action state machine, audit, read rule.

Kept free of Flask so it is unit-testable. Invariants enforced here:

- **Tier gate (INV-EXT-03).** A ``confirm``-tier verb (outward effect) never executes inline — it is
  STAGED (a ``registrar_staged_actions`` row). An unclassified verb is confirm-tier (fail closed).
- **Server-side staged approval (INV-EXT-02).** A staged action executes ONLY from ``approve``, which
  requires an INTERACTIVE session (not a PAT/agent), a confirmer DIFFERENT from the initiator, and a
  live write authorization — checked here, server-side, not in the UI.
- **Audit is redacted + dual-written (INV-SECRET-05 / INV-AUDIT-03).** The local ``registrar_audit`` row
  carries a secret-free projection; the same call also appends to CORE ``audit_events`` via the host
  ``audit`` seam (``ext:registrar:*``), in the same transaction as the change.
- **Read rule (B2c).** Transient servers are engagement-scoped; static (org) infra is admin-only.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import re
import socket
import time
import uuid  # noqa: F401  (used in type hints / callers)
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from registrar.cloudinit import (
    compose_firewall_rules,
    default_firewall_rules,
    ensure_relay_reach,
    render_cloud_init,
)
from registrar.drivers import can_rotate_ip, dns_backend, get_compute, get_dns, get_sms, tier_of
from registrar.enums import ServerKind, ServerState, Tier
from registrar.models import AuditRecord, DnsRecord, Domain, Server, ServerEngagement, StagedAction


class ConfirmationRequired(Exception):
    """A confirm-tier verb reached execution without a valid interactive approval."""


class ApprovalDenied(PermissionError):
    """A staged action was approved by an ineligible principal (non-interactive / same-user / unauth)."""


class ActionFailed(RuntimeError):
    """An approved action failed while it ran. The message is fixed and safe to show. The driver's own error
    can carry request details, so it is only the ``__cause__`` and in the server log."""


def _audit_a_target(args: dict) -> str:
    """Where an A-record write points. A ``staged`` or ``rejected`` row is written before anything has
    checked the target, so it is shown only when it parses as an address or a server id."""
    try:
        if args.get("value"):
            return str(ipaddress.IPv4Address(str(args["value"])))
        return f"server:{uuid.UUID(str(args.get('server_id')))}"
    except ValueError:
        return "<invalid>"


# Allow-listed, secret-free projection of each verb's args for the audit detail (INV-SECRET-05).
def _audit_detail(verb: str, args: dict, outcome: dict | None = None) -> str:
    """``outcome`` is the driver's result, present only on an ``executed`` row. Facts the provider decided
    (a rotated address) come from there, never from ``args``, which the caller controls."""
    if verb == "send_sms":
        return "to=<redacted> body=<redacted>"  # never store the recipient or the message
    if verb in ("create_node", "destroy_node", "start_node", "stop_node", "restart_node"):
        # name/ref only. user_data and the injected SSH key never reach the audit (INV-SECRET-05).
        return f"ref={str(args.get('provider_ref', args.get('name', '')))[:64]}"
    if verb == "rotate_ip":
        detail = f"ref={str(args.get('provider_ref', ''))[:64]}"
        rotation = (outcome or {}).get("rotation")
        if rotation:
            detail += f" old={rotation['old_ip']} new={rotation['ip']} released={rotation['released']}"
        return detail
    if verb == "upsert_record" and _is_a_record(args):
        # An A value is an address. Any other type may carry a token (a TXT challenge), so it stays out.
        return (f"domain={str(args.get('domain', ''))[:120]} name={str(args.get('name', '@'))[:120]}"
                f" A={_audit_a_target(args)}")
    if verb in ("upsert_record", "register_domain", "delete_record"):
        return f"domain={str(args.get('domain', args.get('name', '')))[:120]}"
    if verb == "upload_ssh_key":
        return f"name={str(args.get('name', ''))[:64]}"  # never store the public key
    if verb == "set_firewall_rules":
        return f"ref={str(args.get('provider_ref', ''))[:64]} rules={len(args.get('rules', []))}"
    if verb in ("link_engagement", "unlink_engagement"):
        item, eng = (str(args.get(key, ""))[:64] for key in ("item_id", "engagement_id"))
        return f"item={item} engagement={eng}"
    if verb == "connect":
        return f"server={str(args.get('server_id', ''))[:64]} proto={str(args.get('protocol', ''))[:8]}"
    return ""


def record_audit(db: Session, *, verb: str, provider: str, tier: Tier, actor: str | None,
                 result: str, args: dict, host_audit=None, subject_id=None, engagement_id=None,
                 outcome: dict | None = None) -> None:
    """Write the local (UI) audit row AND — when mounted — the core audit_events row via the host seam.
    Both land in the SAME transaction as the change (the caller commits). Neither carries raw args.
    ``engagement_id`` names the engagement in the core row, where the change is about one."""
    db.add(AuditRecord(
        at=datetime.now(UTC), actor=actor, verb=verb, provider=provider, tier=tier.value,
        detail=_audit_detail(verb, args, outcome), result=result,
    ))
    if host_audit is not None:
        after = {"verb": verb, "provider": provider, "tier": tier.value}
        if engagement_id is not None:
            after["engagement_id"] = str(engagement_id)
        host_audit(db, f"ext:registrar:{result}", subject_type="registrar_action",
                   subject_id=subject_id, after=after)


@dataclass
class ActionResult:
    status: str          # executed | staged
    detail: dict


def _node_tags(args: dict) -> list:
    """The tags a ``create_node`` with these args carries: the caller's own, else the engagement tag."""
    if args.get("tags"):
        return args["tags"]
    engagement_id = args.get("engagement_id")
    return [f"eng-{engagement_id}"] if engagement_id else []


def provision_args(args: dict) -> dict:
    """Fill the cloud-init and tag a ``create_node`` needs, without persisting any secret.

    When the caller passes an engagement user and an SSH public key, render the operator-baseline
    cloud-init and tag the node ``eng-<engagement_id>`` so the engagement firewall covers it. A
    caller that passes ``user_data`` directly keeps it. The public key is the only key material that
    reaches the render; it is not copied into the audit projection.
    """
    out = dict(args)
    tags = _node_tags(args)
    if tags:
        out["tags"] = tags
    if out.get("user_data"):
        return out
    username = args.get("username")
    public_key = args.get("ssh_public_key")
    if username and public_key:
        out["user_data"] = render_cloud_init(
            username=str(username), ssh_public_key=str(public_key),
            guacd_source=args.get("guacd_source") or None,
        )
    return out


# Verbs that act on an EXISTING node identified by provider_ref (not a tag, not a new node). These are
# the ones that can cross tenancy if the ref is not checked against the action's engagement.
_NODE_REF_VERBS = ("destroy_node", "start_node", "stop_node", "restart_node", "rotate_ip")
# Verbs that act on an existing DOMAIN identified by name; scoped by the domain's engagement checkout.
_DNS_DOMAIN_VERBS = ("upsert_record", "delete_record")


# A conservative hostname/droplet-name charset: an alnum-bounded label of dots/hyphens. Rejects spaces,
# slashes, shell/path metacharacters and control chars, so the name is safe as a provider resource name
# and as the stored Server.name.
_HOSTNAME_RE = re.compile(r"[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?")


def _norm_domain(value) -> str:
    """Canonical form for comparing a DNS name: case-folded, no trailing root dot, trimmed. Applied to
    BOTH the arg and the stored name so the tenancy check has no validator/consumer differential (a
    ``Victim.Example.`` stored name and a ``victim.example`` arg must compare equal, not slip the gate)."""
    return (value or "").strip().rstrip(".").lower()


# A record name relative to its zone: the apex, a wildcard, or labels.
_RECORD_NAME_RE = re.compile(r"@|\*|(\*\.)?[A-Za-z0-9_]([A-Za-z0-9_.-]{0,250}[A-Za-z0-9_])?")


def _is_a_record(args: dict) -> bool:
    return str(args.get("rtype") or "A").upper() == "A"


def _find_domain(db: Session, name) -> Domain | None:
    """The inventory row for a DNS name, compared normalized on both sides (see :func:`_norm_domain`)."""
    wanted = _norm_domain(name)
    return next((d for d in db.scalars(select(Domain)).all() if _norm_domain(d.name) == wanted), None)


def _resolve_args(db: Session, *, verb: str, args: dict, engagement_id, secrets: dict | None = None) -> dict:
    """Validate an A-record write and turn its ``server_id`` into that server's current address.

    An A record points at a tracked VM (``server_id``) or at any host (``value``, an IPv4 literal). The
    address is read when the action EXECUTES, so a VM that rotated after staging still resolves right.
    A bound action may only name a server of its own engagement. Other verbs and types pass unchanged.
    """
    if verb != "upsert_record":
        return args
    server_id = args.get("server_id")
    if not _is_a_record(args):
        if server_id:
            raise ApprovalDenied("server_id is only supported for an A record")
        return args
    name = str(args.get("name") or "@").lower()
    domain = _norm_domain(args.get("domain"))
    if not _RECORD_NAME_RE.fullmatch(name) or name == domain or name.endswith(f".{domain}"):
        raise ApprovalDenied("the record name must be relative to the domain (for example 'www' or '@')")
    try:
        ttl = int(args.get("ttl", 300))
    except (TypeError, ValueError):
        ttl = 0
    if not 1 <= ttl <= 2**31 - 1:
        raise ApprovalDenied("ttl must be a positive number of seconds")
    value = args.get("value")
    if bool(value) == bool(server_id):
        raise ApprovalDenied("an A record needs exactly one of value or server_id")
    if server_id:
        value = _server_address(db, server_id, engagement_id=engagement_id, secrets=secrets)
    try:
        value = str(ipaddress.IPv4Address(str(value)))
    except ValueError:
        raise ApprovalDenied("an A record must point at an IPv4 address") from None
    return {**args, "rtype": "A", "name": name, "ttl": ttl, "value": value}


def _server_address(db: Session, server_id, *, engagement_id, secrets: dict | None) -> str:
    try:
        server = db.get(Server, uuid.UUID(str(server_id)))
    except ValueError:
        raise ApprovalDenied("server_id is not a valid UUID") from None
    if server is None or (engagement_id is not None and engagement_id not in server.engagement_ids):
        raise ApprovalDenied("target server is not tracked for this engagement")
    if server.state in (ServerState.destroyed, ServerState.missing):
        raise ApprovalDenied(f"target server is {server.state.value}")
    if not server.ip and server.provider_ref:
        # A cloud create returns before the address exists, so the row can still be blank. Ask once.
        try:
            nodes = get_compute(server.provider, secrets=secrets).list_nodes()
        except Exception:  # noqa: BLE001 - a provider error can carry request details; log it, do not show it
            logging.getLogger("registrar").exception("address lookup for server %s failed", server.id)
            raise ApprovalDenied("could not read the target server's address from its provider") from None
        server.ip = next((n.ip for n in nodes if str(n.provider_ref) == server.provider_ref), None)
    if not server.ip:
        raise ApprovalDenied("target server has no public address yet")
    return server.ip


# An opaque provider id (a droplet/instance ref, a DNS record id): alnum-led, then alnum/._- . Rejects
# '/', '?', '#', '%', '..', whitespace and control chars so the value is safe as a URL path segment.
_OPAQUE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")


def _path_arg_error(verb: str, args: dict) -> str | None:
    """Return a message if a value that becomes a provider API PATH SEGMENT is malformed, else None.

    Shared by the confirm-tier gate (:func:`_authorize_target`) and the direct-tier executor
    (:func:`execute_direct`), so NO tier — a read like ``get_node``/``list_records`` or an approved
    outward action — can reach a driver's path builder (NameComDns ``.../domains/<domain>/records/<id>``,
    Incus ``.../instances/<ref>``) with a traversing or injecting value. Pure input hygiene; tenancy is
    separate (``_authorize_target`` / the read scope)."""
    if verb in ("list_records", "upsert_record", "delete_record"):
        if not _HOSTNAME_RE.fullmatch(_norm_domain(args.get("domain"))):
            return "a valid domain is required for this action"
        rid = str(args.get("record_id") or "")
        if verb == "delete_record" and rid and not _OPAQUE_ID_RE.fullmatch(rid):
            return "record_id has an unexpected format"
    elif verb in _NODE_REF_VERBS or verb == "get_node":
        ref = str(args.get("provider_ref") or "")
        if ref and not _OPAQUE_ID_RE.fullmatch(ref):
            return "provider_ref has an unexpected format"
    return None


def _target_servers(db: Session, provider: str, ref, engagement_id):
    """Inventory rows a by-ref action may touch. Scoped to the action's engagement when it is bound, so a
    persist never mutates another engagement's server; unbound (admin) actions match by ref alone."""
    stmt = select(Server).where(Server.provider == provider, Server.provider_ref == str(ref))
    if engagement_id is not None:
        stmt = stmt.where(Server.engagement_links.any(ServerEngagement.engagement_id == engagement_id))
    return db.scalars(stmt).all()


def _require_operator_on_all(engagement_ids, can_operate_on) -> None:
    """Refuse a change to infra shared with an engagement the actor does not operate on. Infra linked to
    A and B is B's too, so an operator on A alone may use it but not change or share it."""
    if can_operate_on is not None and not all(can_operate_on(eid) for eid in engagement_ids):
        raise ApprovalDenied("the target is linked to an engagement you are not an operator on")


def covered_by_firewall_of(server: Server, engagement_id: uuid.UUID) -> bool:
    """Whether the provider firewall of ``engagement_id`` reaches this server. It attaches by the tag the
    node was created with, and a link does not change that tag.

    A row with no tag on record may be older than the record, so its first engagement counts as the tag.
    A ``missing`` node may come back with its tag, so only a destroyed one is out of reach."""
    if server.state is ServerState.destroyed:
        return False
    if server.firewall_tag is None:
        return server.engagement_ids[:1] == [engagement_id]
    return server.firewall_tag == f"eng-{engagement_id}"


def _authorize_target(db: Session, *, verb: str, provider: str, args: dict, engagement_id,
                      is_admin: bool = False, can_operate_on=None) -> None:
    """Refuse a confirm-tier action that targets infra OUTSIDE the action's engagement (tenancy).

    The staging gate proves the initiator operates on ``staged.engagement_id`` and the approval gate
    re-proves it for the confirmer — but neither checks that the action's TARGET (a droplet ref, a domain
    name, a firewall tag) actually BELONGS to that engagement. Without this, an operator could stage e.g.
    ``destroy_node(provider_ref=<another engagement's droplet>)`` or ``delete_record(domain=<another
    engagement's domain>)`` bound to their OWN engagement, clear both gates, and act on infrastructure
    they cannot see. So:

    * ``register_domain`` creates org-level inventory -> admin only (no engagement owns a domain yet).
    * Unbound (``engagement_id is None``) actions are gated on ``is_admin`` by :func:`approve`; nothing to
      re-scope here (an admin manages org infra). ``create_node`` has no existing target and is exempt.
    * A bound ``destroy/start/stop/restart/rotate_ip`` may only touch a Server tracked for that engagement.
    * A bound ``upsert_record/delete_record`` may only touch a Domain checked out to that engagement.
    * Both also need the executing human to operate on EVERY engagement the target is linked to.
    * A bound ``set_firewall_rules`` may only touch that engagement's own tag (``eng-<id>``), and needs an
      operator on EVERY engagement of every server under that tag.
    * ``create_node`` names must be a valid hostname label (bound and unbound).
    * ``rotate_ip`` needs a provider that can do it (bound and unbound).
    """
    if verb == "create_node" and not _HOSTNAME_RE.fullmatch(str(args.get("name") or "")):
        raise ApprovalDenied("create_node name must be a valid hostname label")
    # Path-segment hygiene for EVERY caller (bound AND unbound/admin), ahead of the unbound return and the
    # engagement checks below — a DNS domain/record_id or a node provider_ref must never reach a driver's
    # path builder malformed. (execute_direct runs the same check for direct-tier reads.)
    path_err = _path_arg_error(verb, args)
    if path_err:
        raise ApprovalDenied(path_err)
    if verb == "rotate_ip" and not can_rotate_ip(provider):
        raise ApprovalDenied(f"public IP rotation is not supported for provider {provider!r}")
    if verb in ("register_domain", "upload_ssh_key"):
        # Both mutate ORG-LEVEL provider state shared across engagements (a registered domain; an SSH key
        # in the shared cloud account), so neither is engagement-scopable: admin approver only.
        if not is_admin:
            raise ApprovalDenied(f"{verb} is org-level (shared account) and requires an admin approver")
        return
    if engagement_id is None:
        return
    if verb == "create_node":
        # create_node has no existing target, but a BOUND create must not smuggle a different engagement:
        # the droplet tag (eng-<id>) decides which engagement firewall covers it and how the row binds.
        # Force agreement with the authoritative staged engagement; reject a foreign engagement/tag.
        arg_eng = args.get("engagement_id")
        if arg_eng is not None and str(arg_eng) != str(engagement_id):
            raise ApprovalDenied("create_node engagement does not match the staged engagement")
        for tag in (args.get("tags") or []):
            if str(tag).startswith("eng-") and str(tag) != f"eng-{engagement_id}":
                raise ApprovalDenied("create_node carries a foreign engagement tag")
        return
    if verb in _NODE_REF_VERBS:
        ref = args.get("provider_ref")
        if not ref:
            return
        server = db.scalar(
            select(Server).where(Server.provider == provider, Server.provider_ref == str(ref))
        )
        if server is None or engagement_id not in server.engagement_ids:
            raise ApprovalDenied(
                "target server is not tracked for this engagement (cross-engagement action refused)"
            )
        _require_operator_on_all(server.engagement_ids, can_operate_on)
    elif verb in _DNS_DOMAIN_VERBS:
        # Shape already validated at the top (bound + unbound). Domain.name is unique (one row per name),
        # so a normalized-name match is unambiguous; compare normalized on BOTH sides (no case/dot
        # differential).
        match = _find_domain(db, args.get("domain"))
        if match is None or engagement_id not in match.engagement_ids:
            raise ApprovalDenied(
                "target domain is not checked out to this engagement (cross-engagement action refused)"
            )
        _require_operator_on_all(match.engagement_ids, can_operate_on)
    elif verb == "set_firewall_rules":
        # A bound firewall op must name its own engagement tag. An empty ref no longer skips the gate
        # (it would otherwise apply a firewall tagged "" at the provider — a stray org-level artifact).
        ref = str(args.get("provider_ref") or "")
        if ref != f"eng-{engagement_id}":
            raise ApprovalDenied(
                "firewall tag does not match this engagement (cross-engagement action refused)"
            )
        for server in db.scalars(select(Server).where(Server.provider == provider)):
            if covered_by_firewall_of(server, engagement_id):
                _require_operator_on_all(server.engagement_ids, can_operate_on)


def _persist_record(db: Session, *, provider: str, args: dict, result: dict, engagement_id) -> None:
    """Track an A record that was just set. ``result["tracked"]`` says whether the inventory took it.

    An admin (unbound) write to a domain with no row yet adds the domain as org-level inventory. A domain
    tracked on ANOTHER real provider is left alone, and a dry run never overwrites what is really live. A
    real write takes over a domain that only the dry run held, so a later repoint goes to the real provider.
    The dry-run records are dropped then, because they never existed there.
    """
    provider = dns_backend(provider)
    domain = _find_domain(db, args["domain"])
    if domain is None and engagement_id is None:
        domain = Domain(name=_norm_domain(args["domain"]), provider=provider)
        db.add(domain)
        db.flush()
    elif domain is not None and provider != "null" and dns_backend(domain.provider) == "null":
        domain.records.clear()
        domain.provider = provider
        db.flush()
    result["tracked"] = domain is not None and dns_backend(domain.provider) == provider
    if not result["tracked"]:
        return
    row = db.scalar(select(DnsRecord).where(DnsRecord.domain_id == domain.id, DnsRecord.rtype == "A",
                                            DnsRecord.name == args["name"]))
    if row is None:
        row = DnsRecord(domain_id=domain.id, rtype="A", name=args["name"])
        db.add(row)
    row.value, row.ttl = args["value"], args["ttl"]
    row.provider_ref = str(result["record"].get("id") or "")[:255] or None


def _a_records_on(db: Session, addresses: set) -> list[DnsRecord]:
    """The tracked A records that point at one of ``addresses``."""
    return list(db.scalars(select(DnsRecord).where(DnsRecord.rtype == "A", DnsRecord.value.in_(addresses))))


def _persist_rotation(db: Session, *, provider: str, args: dict, result: dict, engagement_id,
                      initiator_id, actor, host_audit) -> None:
    """Store the new address and stage one DNS repoint per tracked A record that held the old one.

    A repoint is an outward change of its own, so it is STAGED, never run here. Each is bound to an
    engagement that the server and the domain share (the rotation's own, if it is one of them), because
    ``approve`` checks both against it. ``result["repoint_staged"]``
    lists the staged ids, and ``result["repoint_needs_admin"]`` those of them that are org-level, so only an
    admin sees and approves. A domain checked out only to other engagements is left alone:
    ``result["repoint_skipped"]`` only counts such records, because the caller may not see that engagement,
    and the server log names them.

    A node with no server row (made outside Registrar) is added as static org-level inventory when a tracked
    record held its address, so that the repoint follows it like any other server. Only an admin gets here
    with such a node: :func:`_authorize_target` refuses it for a bound action.
    """
    rotation = result["rotation"]
    result["repoint_staged"], result["repoint_needs_admin"], result["repoint_skipped"] = [], [], 0
    ref = args.get("provider_ref")
    servers = list(_target_servers(db, provider, ref, engagement_id))
    if not servers and ref and engagement_id is None and _a_records_on(db, {rotation["old_ip"]}):
        server = Server(kind=ServerKind.static, state=ServerState.active, name=str(ref)[:255],
                        provider=provider, provider_ref=str(ref), ip=rotation["old_ip"])
        db.add(server)
        db.flush()
        servers.append(server)
    for server in servers:
        old = {server.ip, rotation["old_ip"]} - {None, rotation["ip"]}
        server.ip = rotation["ip"]
        for rec in _a_records_on(db, old):
            shared = [e for e in rec.domain.engagement_ids if e in server.engagement_ids]
            if rec.domain.engagement_ids and not shared:
                result["repoint_skipped"] += 1
                logging.getLogger("registrar").warning(
                    "rotation of %s left the A record %s.%s on its old address %s: the domain is checked out "
                    "to another engagement", ref, rec.name, rec.domain.name, rec.value)
                continue
            row = _add_staged(
                db, verb="upsert_record", provider=rec.domain.provider,
                args={"domain": rec.domain.name, "rtype": "A", "name": rec.name, "ttl": rec.ttl,
                      "server_id": str(server.id)},
                initiator_id=initiator_id, actor=actor, host_audit=host_audit,
                engagement_id=engagement_id if engagement_id in shared else next(iter(shared), None))
            result["repoint_staged"].append(str(row.id))
            if row.engagement_id is None:
                result["repoint_needs_admin"].append(str(row.id))


def _persist_result(db: Session, *, verb: str, provider: str, args: dict, result: dict,
                    engagement_id=None, initiator_id=None, actor: str | None = None,
                    host_audit=None) -> None:
    """Reflect an executed action into the server and DNS inventory.

    The dashboard and the SSH tunnel both read ``Server`` rows. Without this, an approved ``create_node``
    would boot a droplet on the provider that NEVER appears in lotek — an invisible, billable orphan with
    no SSH link and no reconcile anchor. Runs in the SAME transaction as the staged-status flip and the
    audit (the caller commits once), so inventory, audit, and status land atomically; a failure here
    aborts the whole action exactly like an audit failure does (INV-AUDIT-03 posture), rather than
    silently diverging the inventory from reality.

    Keyed on ``(provider, provider_ref)`` and idempotent, so a replayed execution never double-inserts.
    """
    if verb == "create_node":
        node = (result or {}).get("node") or {}
        ref = node.get("provider_ref")
        if not ref:
            return
        firewall_tag = next((str(t)[:255] for t in _node_tags(args) if str(t).startswith("eng-")), None)
        existing = db.scalar(
            select(Server).where(Server.provider == provider, Server.provider_ref == str(ref))
        )
        if existing is None or existing.state in (ServerState.destroyed, ServerState.missing):
            # A new node. Under a reused ref (an Incus ref is the node name) it takes over the row of the
            # node that is gone, so EVERY field is written: nothing of the old node may stay, least of all
            # its engagements, which decide who sees and controls the row. Of the old node, the audit keeps
            # its ref and when it was created and destroyed, not its role or IP.
            row = existing or Server()
            row.kind = ServerKind.transient
            row.state = ServerState.active
            row.name = str(node.get("name") or args.get("name") or "node")[:255]
            row.provider = provider
            row.provider_ref = str(ref)
            row.ip = node.get("ip")
            row.role = str(args.get("role"))[:120] if args.get("role") else None
            row.firewall_tag = firewall_tag
            row.notes = None
            # Keep a link that stays: a second one for the same engagement would break the unique pair.
            row.engagement_links = [
                link for link in row.engagement_links if link.engagement_id == engagement_id
            ]
            if engagement_id is not None and not row.engagement_links:
                row.engagement_ids.append(engagement_id)
            row.created_at = datetime.now(UTC)
            row.destroyed_at = None
            db.add(row)
        else:
            # A live row keeps its engagement: a create never takes a node from the engagement that owns it.
            existing.state = ServerState.active
            if node.get("ip"):
                existing.ip = node.get("ip")
    elif verb == "destroy_node":
        # Only record a destroy the driver actually confirmed — a failed/again-billable droplet must not
        # read as destroyed in the inventory (reconcile marks a truly-gone one `missing` separately).
        if not (result or {}).get("destroyed"):
            return
        ref = args.get("provider_ref")
        if ref:
            for s in _target_servers(db, provider, ref, engagement_id):
                s.state = ServerState.destroyed
                s.destroyed_at = datetime.now(UTC)
    elif verb in ("start_node", "restart_node"):
        ref = args.get("provider_ref")
        if ref:
            node = (result or {}).get("node") or {}
            for s in _target_servers(db, provider, ref, engagement_id):
                s.state = ServerState.active
                if node.get("ip"):
                    s.ip = node.get("ip")
    elif verb == "rotate_ip":
        _persist_rotation(db, provider=provider, args=args, result=result, engagement_id=engagement_id,
                          initiator_id=initiator_id, actor=actor, host_audit=host_audit)
    elif verb == "upsert_record" and _is_a_record(args):
        _persist_record(db, provider=provider, args=args, result=result, engagement_id=engagement_id)
    elif verb == "delete_record" and result.get("deleted"):
        domain = _find_domain(db, args.get("domain"))
        if domain is not None and dns_backend(domain.provider) == dns_backend(provider):
            db.execute(delete(DnsRecord).where(DnsRecord.domain_id == domain.id,
                                               DnsRecord.provider_ref == str(args.get("record_id"))))


# Provider catalogs (sizes/images/regions) for the provision form. Probing a real provider is a network
# round-trip and is rate-limited, and the catalog is provider-global (not per-operator), so it is cached by
# provider name with a short TTL. The cache key is the provider only — secrets authenticate the probe but
# the result is public catalog data.
_CATALOG_TTL_SECONDS = 600
_catalog_cache: dict[str, tuple[float, dict[str, list[dict]]]] = {}


def provider_catalog(provider: str = "null", *, secrets: dict | None = None,
                     force: bool = False) -> dict[str, list[dict]]:
    """Return ``{"sizes": [...], "images": [...], "regions": [...]}`` as ``{id, label}`` dicts for the
    provision form's dropdowns, cached per provider for ``_CATALOG_TTL_SECONDS``.

    Fail-soft: if a real-provider probe raises (bad credentials, network, rate limit), fall back to the
    null backend's static (DigitalOcean-shaped) catalog so the form always renders with valid default
    slugs rather than empty dropdowns. ``force`` bypasses the cache (e.g. a manual refresh)."""
    now = time.monotonic()
    if not force:
        hit = _catalog_cache.get(provider)
        if hit is not None and (now - hit[0]) < _CATALOG_TTL_SECONDS:
            return hit[1]
    probe_failed = False
    try:
        driver = get_compute(provider, secrets=secrets)
        catalog = {
            "sizes": [{"id": o.id, "label": o.label} for o in driver.list_sizes()],
            "images": [{"id": o.id, "label": o.label} for o in driver.list_images()],
            "regions": [{"id": o.id, "label": o.label} for o in driver.list_regions()],
        }
        # An empty axis (a backend that cannot enumerate, like Incus) falls back so the picker is usable.
        if not all(catalog.values()):
            fallback = _null_catalog()
            for axis, opts in catalog.items():
                if not opts:
                    catalog[axis] = fallback[axis]
    except Exception:  # noqa: BLE001 - a probe failure must not break the form; serve the static fallback
        catalog = _null_catalog()
        probe_failed = True
    # Do NOT cache a failed probe's fallback under the real provider key: a transient failure (a bad token
    # at startup, a blip) would otherwise pin DO-static slugs for the whole TTL and mask recovery once the
    # credential is fixed. Only a real, successful probe (or the genuine null backend) is cached.
    if not probe_failed:
        _catalog_cache[provider] = (now, catalog)
    return catalog


def _null_catalog() -> dict[str, list[dict]]:
    from registrar.drivers import NullCompute
    n = NullCompute()
    return {
        "sizes": [{"id": o.id, "label": o.label} for o in n.list_sizes()],
        "images": [{"id": o.id, "label": o.label} for o in n.list_images()],
        "regions": [{"id": o.id, "label": o.label} for o in n.list_regions()],
    }


def resolve_relay_ip(host: str) -> str | None:
    """Resolve the lotek relay hostname to an IP address at provision time. A CANONICAL IP literal passes
    through; a hostname is resolved via DNS. Returns None on failure — the caller decides whether to refuse
    rather than create a box lotek cannot reach.

    The literal check uses ``ipaddress.ip_address`` (not ``inet_aton``, which accepts non-canonical forms
    like ``10.0.0`` / ``127.1`` and would return a bogus firewall source unchanged); a mistyped relay host
    now falls through to DNS and, failing that, to None instead of silently becoming a malformed source."""
    host = (host or "").strip()
    if not host:
        return None
    try:
        return str(ipaddress.ip_address(host))  # already a canonical IP literal
    except ValueError:
        pass
    try:
        return socket.gethostbyname(host)
    except OSError:
        return None


def _configured_relay_ip() -> str | None:
    """The resolved relay IP from the configured ``fw_relay_host``, or None. Fail-soft: outside a Flask app
    context (a pure service-level unit test), or with no network, this returns None and the caller simply
    skips the relay re-assert — it never raises."""
    try:
        from registrar.deps import firewall_defaults
        relay_host = (firewall_defaults().get("relay_host") or "").strip()
    except Exception:
        return None
    return resolve_relay_ip(relay_host) if relay_host else None


def build_engagement_firewall(*, relay_host: str, operator_ip: str | None = None,
                              extra_sources: list[str] | None = None, is_windows: bool = False,
                              outbound_open: bool = True, resolve=None) -> dict:
    """Resolve the relay host and compose the engagement firewall.

    Returns ``{"relay_ip": <ip|None>, "rules": [...]}``. When the relay cannot be resolved, ``relay_ip`` is
    None; ``rules`` still composes from the operator/extra sources, but the CALLER must refuse to provision
    in that case (never create a box lotek cannot reach). ``resolve`` is injectable for tests; it defaults
    to :func:`resolve_relay_ip`, looked up at call time so a test can monkeypatch it."""
    resolve = resolve or resolve_relay_ip
    relay_ip = resolve(relay_host)
    rules = compose_firewall_rules(relay_ip=relay_ip, operator_ip=operator_ip,
                                   extra_sources=extra_sources, is_windows=is_windows,
                                   outbound_open=outbound_open)
    return {"relay_ip": relay_ip, "rules": rules}


def _dispatch(verb: str, provider: str, args: dict, secrets: dict | None = None) -> dict:
    if verb in ("list_nodes", "create_node", "destroy_node",
                "start_node", "stop_node", "restart_node", "rotate_ip",
                "upload_ssh_key", "set_firewall_rules"):
        d = get_compute(provider, secrets=secrets)
        if verb == "list_nodes":
            return {"nodes": [n.__dict__ for n in d.list_nodes()]}
        if verb == "create_node":
            filled = provision_args(args)
            return {"node": d.create_node(
                name=filled.get("name", "node"),
                size=filled.get("size", "s-1vcpu-1gb"),
                region=filled.get("region", "nyc1"),
                ssh_key_ids=filled.get("ssh_key_ids"),
                image=filled.get("image"),
                user_data=filled.get("user_data"),
                tags=filled.get("tags"),
            ).__dict__}
        if verb == "destroy_node":
            return {"destroyed": d.destroy_node(args.get("provider_ref", ""))}
        if verb == "start_node":
            return {"node": d.start_node(args.get("provider_ref", "")).__dict__}
        if verb == "stop_node":
            return {"node": d.stop_node(args.get("provider_ref", "")).__dict__}
        if verb == "restart_node":
            return {"node": d.restart_node(args.get("provider_ref", "")).__dict__}
        if verb == "rotate_ip":
            return {"rotation": d.rotate_ip(args.get("provider_ref", ""))}
        if verb == "upload_ssh_key":
            return {"key": d.upload_ssh_key(name=args.get("name", ""), public_key=args.get("public_key", ""))}
        if verb == "set_firewall_rules":
            rules = args.get("rules")
            if not rules:
                # Fail closed: no explicit source -> no inbound rule (never world-open). The API seam
                # fills `source` from the configured guacd_source; an explicit caller value is honored.
                rules = default_firewall_rules(source=args.get("source"))
            # Re-assert lotek reach UNCONDITIONALLY on every edit, from EVERY surface: the relay SSH:22
            # (+ RDP:3389 on Windows) rule is non-removable, so a firewall edit can never lock lotek out of a
            # box it provisioned. The relay IP is the caller's threaded `relay_ip` when present, else is
            # resolved HERE from the configured `fw_relay_host` — so the guarantee does not depend on a caller
            # remembering to thread it (an invariant that relied on a caller-supplied arg was no invariant).
            relay_ip = args.get("relay_ip")
            if not relay_ip:
                relay_ip = _configured_relay_ip()
            if relay_ip:
                rules = ensure_relay_reach(rules, relay_ip=relay_ip,
                                           is_windows=bool(args.get("is_windows")))
            return {"firewall": d.set_firewall_rules(args.get("provider_ref", ""), rules=rules)}
    if verb in ("list_records", "upsert_record", "register_domain", "delete_record"):
        d = get_dns(provider, secrets=secrets)
        if verb == "list_records":
            return {"records": d.list_records(args.get("domain", ""))}
        if verb == "upsert_record":
            return {"record": d.upsert_record(args.get("domain", ""), rtype=args.get("rtype", "A"),
                                              name=args.get("name", "@"), value=args.get("value", ""),
                                              ttl=args.get("ttl", 300))}
        if verb == "register_domain":
            return {"domain": d.register_domain(args.get("name", ""))}
        if verb == "delete_record":
            return {"deleted": d.delete_record(args.get("domain", ""), args.get("record_id", ""))}
    if verb == "send_sms":
        return {"sms": get_sms(provider).send_sms(to=args.get("to", ""), body=args.get("body", ""))}
    raise ValueError(f"unknown verb: {verb}")


def execute_direct(db: Session, *, verb: str, provider: str = "null", args: dict | None = None,
                   actor: str | None = None, is_admin: bool = False, host_audit=None,
                   secrets: dict | None = None) -> ActionResult:
    """Run a DIRECT-tier (read/internal) verb inline. A confirm-tier verb must be staged, not run here.

    A real provider answers for its whole account, which spans every engagement, so such a read needs
    ``is_admin`` (INV-TENANCY-06). Only the ``null`` dry run is open to every caller. Others read the
    scoped inventory: :func:`visible_servers` and :func:`visible_domains`."""
    args = args or {}
    if tier_of(verb) is not Tier.direct:
        raise ConfirmationRequired(f"verb '{verb}' is confirm-tier; it must be staged, not executed inline")
    if provider != "null" and not is_admin:
        raise ApprovalDenied("reading a provider account requires an admin")
    # Same path-segment hygiene the confirm gate applies, so a direct-tier read (get_node, list_records)
    # cannot reach a driver's path builder with a traversing/injecting value.
    path_err = _path_arg_error(verb, args)
    if path_err:
        raise ValueError(path_err)
    result = _dispatch(verb, provider, args, secrets=secrets)
    record_audit(db, verb=verb, provider=provider, tier=Tier.direct, actor=actor, result="executed",
                 args=args, host_audit=host_audit)
    db.commit()
    return ActionResult(status="executed", detail=result)


def execute_self_serve(db: Session, *, verb: str, provider: str = "null", args: dict | None = None,
                       actor: str | None = None, actor_id: uuid.UUID | None = None,
                       engagement_id=None, is_interactive: bool,
                       can_write: bool, can_operate_on=None, is_admin: bool = False,
                       denied: bool = False, host_audit=None, secrets: dict | None = None) -> ActionResult:
    """Execute a confirm-tier verb WITHOUT two-person control — self-serve provisioning by a single
    interactive, non-denied operator (amends INV-EXT-02: two-person control is no longer mandatory for an
    interactive operator; see lotek-extensions #451).

    Applies EVERY :func:`approve` safety gate except confirmer≠initiator:

    * ``is_interactive`` — a PAT / non-interactive agent is refused ("an agent may stage, never fire").
      This is the hard line that keeps the loosening human-only; it fails closed.
    * ``denied`` — defense in depth for the admin self-serve deny-list (interns/contractors). The caller
      already routes a denied operator to :func:`stage`; passing ``denied=True`` here is refused anyway,
      so a future caller that forgets the deny-list check cannot let a denied operator self-fire.
    * ``can_write`` — live host write authz.
    * for a bound action, the actor's OWN operator capability on the engagement (``can_operate_on``);
    * for an UNBOUND (org-level) action, ``is_admin`` — org-level infra stays admin-only;
    * path-segment hygiene (``_path_arg_error``) and the target-ownership tenancy gate
      (``_authorize_target``), identical to the staged path.

    Durability: a committed ``executing`` audit row is written BEFORE the irreversible provider call, and a
    provider failure is recorded ``failed`` and re-raised — parity with ``approve``'s pre-dispatch claim,
    so a self-serve create can never become a live, unaudited, invisible droplet. (A double-SUBMIT of the
    form can still create two droplets; that needs a ``(provider, engagement, name)`` inventory uniqueness
    and is a tracked follow-up — it affects the staged path equally.)

    No staged row is written: the action is direct. It is auditable as a single-actor confirm-tier
    ``executing`` → ``executed`` pair with no preceding ``staged`` event.
    """
    args = args or {}
    if tier_of(verb) is not Tier.confirm:
        raise ValueError(f"verb '{verb}' is not confirm-tier; use execute_direct for direct-tier verbs")
    if not is_interactive:
        raise ApprovalDenied(
            "self-serve execution requires an interactive dashboard session, not a machine/PAT caller")
    if denied:
        raise ApprovalDenied("operator is on the provisioning deny-list and may not provision directly")
    if not can_write:
        raise ApprovalDenied("not authorized to provision")
    if engagement_id is not None and can_operate_on is not None and not can_operate_on(engagement_id):
        raise ApprovalDenied("not an operator on the target engagement")
    if engagement_id is None and not is_admin:
        raise ApprovalDenied("org-level (unbound) actions require an admin")
    path_err = _path_arg_error(verb, args)
    if path_err:
        raise ValueError(path_err)
    # Tenancy: the action may only touch infra tracked for its engagement (INV-TENANCY), same as approve.
    _authorize_target(db, verb=verb, provider=provider, args=args,
                      engagement_id=engagement_id, is_admin=is_admin, can_operate_on=can_operate_on)
    args = _resolve_args(db, verb=verb, args=args, engagement_id=engagement_id, secrets=secrets)
    # Durable attempt marker COMMITTED before the real-money provider call, so a crash or a commit failure
    # after the call still leaves an audit trail — never a silent, invisible, billable orphan.
    record_audit(db, verb=verb, provider=provider, tier=Tier.confirm, actor=actor,
                 result="executing", args=args, host_audit=host_audit)
    db.commit()
    try:
        result = _dispatch(verb, provider, args, secrets=secrets)
    except Exception:
        record_audit(db, verb=verb, provider=provider, tier=Tier.confirm, actor=actor,
                     result="failed", args=args, host_audit=host_audit)
        db.commit()
        raise
    # Reflect into inventory in the SAME transaction as the success audit.
    _persist_result(db, verb=verb, provider=provider, args=args, result=result,
                    engagement_id=engagement_id, initiator_id=actor_id, actor=actor, host_audit=host_audit)
    record_audit(db, verb=verb, provider=provider, tier=Tier.confirm, actor=actor,
                 result="executed", args=args, host_audit=host_audit, outcome=result)
    db.commit()
    return ActionResult(status="executed", detail=result)


def stage(db: Session, *, verb: str, provider: str = "null", args: dict | None = None,
          initiator_id: uuid.UUID | None, engagement_id=None, actor: str | None = None,
          host_audit=None) -> StagedAction:
    """Record a confirm-tier action as PENDING. It does NOT execute — approval is a separate, gated step."""
    args = args or {}
    if tier_of(verb) is Tier.direct:
        raise ValueError(f"verb '{verb}' is direct-tier; stage() is for confirm-tier verbs")
    row = _add_staged(db, verb=verb, provider=provider, args=args, initiator_id=initiator_id,
                      engagement_id=engagement_id, actor=actor, host_audit=host_audit)
    db.commit()
    return row


def _add_staged(db: Session, *, verb: str, provider: str, args: dict, initiator_id, engagement_id,
                actor: str | None, host_audit) -> StagedAction:
    """Add the pending row and its audit to the caller's transaction. The caller commits."""
    row = StagedAction(verb=verb, provider=provider, args_json=json.dumps(args), initiator_id=initiator_id,
                       engagement_id=engagement_id, status="pending", created_at=datetime.now(UTC))
    db.add(row)
    db.flush()
    record_audit(db, verb=verb, provider=provider, tier=Tier.confirm, actor=actor, result="staged",
                 args=args, host_audit=host_audit, subject_id=row.id)
    return row


def approve(db: Session, staged: StagedAction, *, confirmer_id: uuid.UUID | None,
            confirmer_name: str | None, is_interactive: bool, can_write: bool,
            confirmer_denied: bool, can_operate_on=None, is_admin: bool = False,
            host_audit=None, secrets: dict | None = None) -> ActionResult:
    """Execute a staged action — the ONLY path that runs a confirm-tier verb (INV-EXT-02). Server-side:
    an interactive session, a confirmer different from the initiator, live write authz, AND:

    * for an engagement-bound action, the confirmer's own operator capability on that engagement
      re-checked at execution time (never inherited from the initiator); plus the by-ref target must be
      tracked for that engagement (``_authorize_target``);
    * for an UNBOUND (org-level) action, ``is_admin`` — unbound infra is admin-only to read, so it must be
      admin-only to execute too, otherwise a non-admin could stage+approve an unbound by-ref verb against
      any droplet and dodge the engagement scope entirely (fail-open tenancy gate).

    Raises :class:`ActionFailed` when the action ran and failed. The row is then ``failed``."""
    if staged.status != "pending":
        raise ConfirmationRequired(f"staged action is already {staged.status}")
    if not is_interactive:
        raise ApprovalDenied("approval requires an interactive dashboard session, not a machine/PAT caller")
    if confirmer_id is None or confirmer_id == staged.initiator_id:
        raise ApprovalDenied("the confirmer must be a different user than the initiator")
    if not can_write:
        raise ApprovalDenied("not authorized to approve")
    # The self-serve deny-list (interns/contractors) also bars APPROVING: approving executes the action,
    # so a denied operator who could approve would provision by proxy. Admins are never denied.
    if confirmer_denied and not is_admin:
        raise ApprovalDenied("this operator is on the provisioning deny-list and may not approve actions")
    eng = staged.engagement_id
    if eng is not None and can_operate_on is not None and not can_operate_on(eng):
        raise ApprovalDenied("the confirmer is not an operator on the action's engagement")
    if eng is None and not is_admin:
        raise ApprovalDenied("org-level (unbound) actions require an admin approver")
    args = json.loads(staged.args_json or "{}")
    # Tenancy: an action may only touch infra tracked for its engagement (INV-TENANCY).
    _authorize_target(db, verb=staged.verb, provider=staged.provider, args=args,
                      engagement_id=staged.engagement_id, is_admin=is_admin,
                      can_operate_on=can_operate_on)
    args = _resolve_args(db, verb=staged.verb, args=args, engagement_id=staged.engagement_id,
                         secrets=secrets)
    # Atomically CLAIM the row BEFORE the (non-idempotent, real-money) provider side-effect: flip
    # pending->executing with a conditional UPDATE and COMMIT the claim before dispatch. A concurrent
    # approver or a re-approve after a mid-flight failure then finds the row no longer 'pending' and
    # cannot dispatch it a second time; a crash leaves a non-re-approvable 'executing' row for an operator
    # to reconcile, never a silent duplicate droplet. (Rolling back the DB can't un-create a droplet, so
    # the claim must be durable before the call, not merely in the same transaction after it.)
    now = datetime.now(UTC)
    claimed = db.execute(
        update(StagedAction)
        .where(StagedAction.id == staged.id, StagedAction.status == "pending")
        .values(status="executing", confirmed_by=confirmer_id, confirmed_at=now)
    ).rowcount
    db.commit()
    if claimed != 1:
        db.refresh(staged)
        raise ConfirmationRequired(f"staged action is already {staged.status}")
    db.refresh(staged)
    try:
        result = _dispatch(staged.verb, staged.provider, args, secrets=secrets)
    except Exception as e:
        # The provider call failed (or never ran): leave the row 'executing' (not re-approvable) and
        # audit the failure, so an operator reconciles rather than the UI offering a second provision.
        staged.status = "failed"
        record_audit(db, verb=staged.verb, provider=staged.provider, tier=Tier.confirm,
                     actor=confirmer_name, result="failed", args=args, host_audit=host_audit,
                     subject_id=staged.id)
        db.commit()
        logging.getLogger("registrar").exception("staged action %s failed", staged.id)
        raise ActionFailed(
            f"The action failed (ref {staged.id}). Part of it may have taken effect: check the provider and "
            "the server log for this ref before you stage it again.") from e
    staged.status = "executed"
    # Reflect the executed action into the server inventory (same transaction) so a provisioned droplet
    # actually shows up in lotek instead of running as an invisible orphan. See _persist_result.
    _persist_result(db, verb=staged.verb, provider=staged.provider, args=args, result=result,
                    engagement_id=staged.engagement_id, initiator_id=staged.initiator_id,
                    actor=confirmer_name, host_audit=host_audit)
    record_audit(db, verb=staged.verb, provider=staged.provider, tier=Tier.confirm, actor=confirmer_name,
                 result="executed", args=args, host_audit=host_audit, subject_id=staged.id, outcome=result)
    db.commit()
    return ActionResult(status="executed", detail=result)


def reject(db: Session, staged: StagedAction, *, rejector_id: uuid.UUID | None,
           rejector_name: str | None, is_interactive: bool, can_write: bool,
           can_operate_on=None, host_audit=None) -> ActionResult:
    """Reject a staged confirm-tier action WITHOUT executing it. Same interactive + write + engagement-
    operator gates as :func:`approve`, MINUS the confirmer-different-from-initiator rule: rejecting runs
    nothing, so it is safe for the initiator to cancel their own pending action. Sets ``rejected`` and
    audits (result=``rejected``), so a declined action is as attributable as an executed one."""
    if staged.status != "pending":
        raise ConfirmationRequired(f"staged action is already {staged.status}")
    if not is_interactive:
        raise ApprovalDenied("rejection requires an interactive dashboard session, not a machine/PAT caller")
    if not can_write:
        raise ApprovalDenied("not authorized to reject")
    eng = staged.engagement_id
    if eng is not None and can_operate_on is not None and not can_operate_on(eng):
        raise ApprovalDenied("the rejector is not an operator on the action's engagement")
    staged.status = "rejected"
    staged.confirmed_by = rejector_id
    staged.confirmed_at = datetime.now(UTC)
    record_audit(db, verb=staged.verb, provider=staged.provider, tier=Tier.confirm, actor=rejector_name,
                 result="rejected", args=json.loads(staged.args_json or "{}"), host_audit=host_audit,
                 subject_id=staged.id)
    db.commit()
    return ActionResult(status="rejected", detail="staged action rejected")


def link_engagement(db: Session, item: Server | Domain, engagement_id: uuid.UUID, *, can_operate_on,
                    is_admin: bool, actor: str | None, host_audit=None) -> None:
    """Associate a server or a domain with one more engagement. Linking an existing link changes nothing.

    A link gives the whole team of ``engagement_id`` the infra, so the actor must operate on it AND on
    every engagement that holds the infra already. Infra with no link is org-level: admin only."""
    if isinstance(item, Server) and item.kind is ServerKind.static:
        raise ApprovalDenied("static infrastructure is org-level and cannot be linked to an engagement")
    if not item.engagement_ids and not is_admin:
        raise ApprovalDenied("org-level (unbound) infrastructure requires an admin")
    _require_operator_on_all([*item.engagement_ids, engagement_id], can_operate_on)
    if engagement_id in item.engagement_ids:
        return
    item.engagement_ids.append(engagement_id)
    _commit_link_change(db, item, engagement_id, verb="link_engagement", actor=actor, host_audit=host_audit)


def unlink_engagement(db: Session, item: Server | Domain, engagement_id: uuid.UUID, *, can_operate_on,
                      actor: str | None, host_audit=None) -> None:
    """Take an engagement off a server or a domain. The actor must operate on that engagement.

    The last link of a server stays: without one a running, billable box would vanish from its team's
    inventory. So does the engagement whose firewall covers the server: its operators would keep control of
    that firewall. A domain without a link is simply available again."""
    _require_operator_on_all([engagement_id], can_operate_on)
    if engagement_id not in item.engagement_ids:
        return
    if isinstance(item, Server) and len(item.engagement_ids) == 1:
        raise ValueError("a server needs at least one engagement; link another one first")
    if isinstance(item, Server) and covered_by_firewall_of(item, engagement_id):
        raise ValueError("the server is under the firewall of this engagement, so it stays linked until the "
                         "server is destroyed")
    item.engagement_ids.remove(engagement_id)
    _commit_link_change(db, item, engagement_id, verb="unlink_engagement", actor=actor, host_audit=host_audit)


def _commit_link_change(db: Session, item: Server | Domain, engagement_id: uuid.UUID, *, verb: str,
                        actor: str | None, host_audit) -> None:
    record_audit(db, verb=verb, provider=item.provider, tier=Tier.direct, actor=actor, result="executed",
                 args={"item_id": item.id, "engagement_id": engagement_id}, host_audit=host_audit,
                 subject_id=item.id, engagement_id=engagement_id)
    db.commit()


def visible_links(item: Server | Domain, visible_engagement_ids) -> list[uuid.UUID]:
    """The item's engagements the caller may know of, oldest link first. Every surface that NAMES the
    engagements of an item goes through here: seeing shared infra must not reveal who else uses it."""
    return [e for e in item.engagement_ids
            if visible_engagement_ids is None or e in visible_engagement_ids]


def server_json(s: Server, visible_engagement_ids, overdue: set[uuid.UUID]) -> dict:
    """One server as both JSON APIs return it. ``overdue`` comes from :func:`firewall_overdue_ids`.
    ``engagement_id`` is the oldest visible link, kept for callers from before a server could have several."""
    ids = [str(e) for e in visible_links(s, visible_engagement_ids)]
    return {"id": str(s.id), "kind": s.kind.value, "state": s.state.value, "name": s.name,
            "provider": s.provider, "provider_ref": s.provider_ref, "ip": s.ip, "role": s.role,
            "firewall_overdue": s.id in overdue,
            "engagement_ids": ids, "engagement_id": ids[0] if ids else None}


def domain_json(d: Domain, visible_engagement_ids) -> dict:
    """One domain as both JSON APIs return it. ``checked_out_to`` is the oldest visible link, kept for
    callers from before a domain could have several."""
    ids = [str(e) for e in visible_links(d, visible_engagement_ids)]
    return {"id": str(d.id), "name": d.name, "provider": d.provider, "registered": d.registered,
            "engagement_ids": ids, "checked_out_to": ids[0] if ids else None}


def infra_visible(item: Server | Domain, *, visible_engagement_ids, is_admin: bool) -> bool:
    """Whether the caller may see a server or a domain (B2c, INV-TENANCY-06).

    Static (org) servers are admin-only. Anything else is visible through ANY of its engagements. An item
    with no link is org-level, so admins see it: otherwise a droplet an admin provisioned unbound would be
    in the inventory yet invisible to everyone."""
    if isinstance(item, Server) and item.kind is ServerKind.static:
        return is_admin or visible_engagement_ids is None
    return any(
        _scope_included(eid, visible_engagement_ids=visible_engagement_ids, is_admin=is_admin)
        for eid in (item.engagement_ids or [None])
    )


def visible_servers(db: Session, *, visible_engagement_ids, is_admin: bool) -> list[Server]:
    """The servers the caller may see, by :func:`infra_visible`."""
    return [
        s for s in db.scalars(select(Server)).all()
        if infra_visible(s, visible_engagement_ids=visible_engagement_ids, is_admin=is_admin)
    ]


def _scope_included(bound_engagement_id, *, visible_engagement_ids, is_admin: bool) -> bool:
    """The read-scope rule for ONE engagement binding, shared by every registrar list (INV-TENANCY-06):

    * ``visible_engagement_ids is None`` -> standalone / no host scoping -> everything is visible.
    * a row bound to an engagement is visible iff that engagement is in the caller's visible set.
    * an UNBOUND row (no engagement) is org-level inventory, like a ``static`` server -> admin-only.
    """
    if visible_engagement_ids is None:
        return True
    if bound_engagement_id is None:
        return is_admin
    return bound_engagement_id in visible_engagement_ids


def visible_domains(db: Session, *, visible_engagement_ids, is_admin: bool) -> list[Domain]:
    """The domains the caller may see, by :func:`infra_visible`."""
    return [
        d for d in db.scalars(select(Domain).order_by(Domain.name)).all()
        if infra_visible(d, visible_engagement_ids=visible_engagement_ids, is_admin=is_admin)
    ]


def visible_staged(db: Session, *, visible_engagement_ids, is_admin: bool) -> list[StagedAction]:
    """Pending staged actions scoped to the actor's engagements (INV-TENANCY-06). An engagement-bound
    staged action is visible only to a caller who can see that engagement; an unbound one is org-level
    -> admin-only. Standalone sees all."""
    rows = db.scalars(
        select(StagedAction).where(StagedAction.status == "pending")
        .order_by(StagedAction.created_at.desc())
    ).all()
    return [
        s for s in rows
        if _scope_included(s.engagement_id, visible_engagement_ids=visible_engagement_ids,
                           is_admin=is_admin)
    ]


# How long a new node may run before a missing provider firewall is flagged. The firewall is a second
# staged action that a second person approves, so a fresh node without one is normal for a while.
FIREWALL_GRACE = timedelta(minutes=30)


def firewall_overdue_ids(db: Session, servers: list[Server], *,
                         now: datetime | None = None) -> set[uuid.UUID]:
    """Ids of the ``servers`` that outlived ``FIREWALL_GRACE`` with no provider firewall on record.

    The inverse of :func:`stage_from_reconcile`: the provider has the node, but ``set_firewall_rules`` was
    never approved, failed, or named another tag. At most its host ufw protects the node, and it bills.

    Derived on every read, so it needs no scheduler, and it clears when a firewall lands. It only FLAGS:
    teardown is ``destroy_node``, which a human must approve (INV-EXT-02). The evidence is the executed
    audit row, because both execution paths (``approve`` and ``execute_self_serve``) write it.
    """
    cutoff = (now or datetime.now(UTC)) - FIREWALL_GRACE
    fenced = {
        (provider, (detail or "").rsplit(" rules=", 1)[0])
        for provider, detail in db.execute(
            select(AuditRecord.provider, AuditRecord.detail).distinct()
            .where(AuditRecord.verb == "set_firewall_rules", AuditRecord.result == "executed")
        )
    }
    return {
        s.id for s in servers
        if s.kind is ServerKind.transient and s.provider_ref
        and s.state not in (ServerState.missing, ServerState.destroyed)
        and s.created_at.replace(tzinfo=UTC) <= cutoff  # stored as naive UTC
        and (s.firewall_tag is None or (s.provider, f"ref={s.firewall_tag}") not in fenced)
    }


def stage_from_reconcile(db: Session, provider: str = "null") -> int:
    """Import live provider state and flag drift LOUDLY (INV-DEPLOY-03): a transient server the provider
    no longer reports is marked ``missing`` (never silently dropped, never terminalized on an unreachable
    provider). Returns the count newly marked missing. MVP: the null backend reports nothing gone."""
    live = {n.provider_ref for n in get_compute(provider).list_nodes()}
    marked = 0
    for s in db.scalars(select(Server)).all():
        if (s.provider == provider and s.provider_ref and s.provider_ref not in live
                and s.kind is ServerKind.transient and s.state is not ServerState.missing):
            s.state = ServerState.missing
            marked += 1
    db.commit()
    return marked
