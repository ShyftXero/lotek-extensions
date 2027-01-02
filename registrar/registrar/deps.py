"""Runtime accessors: the mounted config + the optional host-capability hooks (current actor, can-write)
that arrive through ``config.extras``.

Every host hook is optional and fail-safe: standalone REGISTRAR resolves them to safe defaults, and a
misbehaving host hook never breaks the request it decorates. The host's own role gate is the real write
enforcement — the ``can_write`` hook only drives UI nudges.
"""

from __future__ import annotations

import logging
import re
import uuid
from contextlib import contextmanager

from flask import current_app

from registrar.cloudinit import split_public_keys
from registrar.config import RegistrarConfig


def get_config() -> RegistrarConfig:
    cfg = current_app.extensions.get("registrar")
    if cfg is None:  # pragma: no cover - misconfiguration guard
        raise RuntimeError("REGISTRAR is not registered on this app (call registrar.register).")
    return cfg


@contextmanager
def open_session():
    cfg = get_config()
    session = cfg.session_factory()
    try:
        yield session
    finally:
        session.close()


def _actor():
    try:
        cfg = get_config()
    except RuntimeError:  # pragma: no cover
        return None
    hook = cfg.extras.get("current_actor")
    if hook is None:
        return None
    try:
        return hook()
    except Exception:  # noqa: BLE001 - a throwing host hook must not break the request it decorates
        return None


def current_actor_id() -> uuid.UUID | None:
    """The logged-in host user's id (attribution/scope), or None standalone.

    lotek keys ``User`` on UUIDv7, so a mounted actor's ``id`` is a ``uuid.UUID``. Degrade LOUDLY on a
    surprise type instead of silently returning None (a silent None is the exact degradation the v2
    model exists to avoid; see the Vector extension's identical guard)."""
    actor = _actor()
    ident = getattr(actor, "id", None)
    if isinstance(ident, uuid.UUID):
        return ident
    if ident is not None:
        logging.getLogger("registrar").warning(
            "current_actor_id: host actor id is %s, not a uuid.UUID; attribution will be None",
            type(ident).__name__,
        )
    return None


def current_actor_username() -> str | None:
    actor = _actor()
    return getattr(actor, "username", None) if actor is not None else None


def current_actor_is_admin() -> bool:
    """Admin signal off the injected actor; standalone (no host actor) is treated as admin (single local
    user). Fail-safe: any error -> False when mounted, so a broken hook never widens access."""
    actor = _actor()
    if actor is None:
        try:
            return get_config().extras.get("current_actor") is None
        except RuntimeError:  # pragma: no cover
            return True
    try:
        role = getattr(actor, "role", None)
        if role is not None:
            if getattr(role, "is_admin", None) is True:
                return True
            val = getattr(role, "value", role)
            if isinstance(val, str) and val.lower() == "admin":
                return True
        # Identity compare, NOT bool(): a host User that grows an `is_admin()` METHOD would make
        # `getattr(...)` a truthy bound method and `bool(...)` promote every user to admin (ext#120).
        return getattr(actor, "is_admin", False) is True
    except Exception:  # noqa: BLE001
        return False


def current_actor_is_authenticated() -> bool:
    """True when the host names a user for this request. Mounted: the actor must resolve to a host user
    id, so a missing, raising or unusable actor is False. Standalone (no host hooks at all): True, the
    single local user. A mounted host without the ``current_actor`` hook is False (fail closed)."""
    extras = _extras()
    if extras.get("current_actor") is None:
        return not extras
    return current_actor_id() is not None


def host_can_write() -> bool:
    """Per the optional ``extras['can_write']`` hook; absent/raising -> True (standalone always writable).
    Only drives a UI nudge — the host role gate is the real enforcement, so failing open opens no hole."""
    try:
        cfg = get_config()
    except RuntimeError:  # pragma: no cover
        return True
    hook = cfg.extras.get("can_write")
    if hook is None:
        return True
    try:
        return bool(hook())
    except Exception:  # noqa: BLE001
        return True


def _extras() -> dict:
    try:
        return get_config().extras or {}
    except RuntimeError:  # pragma: no cover
        return {}


def host_can_operate_on(engagement_id: uuid.UUID) -> bool:
    """Operator capability on ``engagement_id`` for the current principal, via the host seam
    (INV-TENANCY-05). Standalone -> True; mounted error -> False (fail closed)."""
    hook = _extras().get("can_operate_on")
    if hook is None:
        return True
    try:
        return bool(hook(engagement_id))
    except Exception:  # noqa: BLE001 - mounted authorization failure fails closed
        return False


# lotek's well-known ad-hoc engagement id (core's ``models.LOTEK_ADHOC_ENGAGEMENT_ID``). Every
# write-capable user is auto-made a member, so it is the safe DEFAULT engagement for a newly-created
# resource when the operator picks none. It is mirrored here as a stable constant because the host
# contract does not yet expose it — NOT an import of lotek (the rail forbids importing lotek, not
# referencing a documented, stable, well-known id). A host hook (``extras["default_engagement_id"]``) is
# PREFERRED when present, so this coupling disappears the moment lotek adds one. Tracked as a follow-up.
_LOTEK_ADHOC_ENGAGEMENT_ID = uuid.UUID("019858d0-0000-7000-8000-0000000ad40c")


def default_engagement_id() -> uuid.UUID:
    """The engagement a newly-created resource (e.g. a provisioned server) binds to when the operator
    chooses none: lotek-adhoc. Prefers a host-provided ``default_engagement_id`` hook; otherwise the
    well-known ad-hoc id. Every created resource is therefore engagement-associated and auditable."""
    try:
        hook = get_config().extras.get("default_engagement_id")
    except RuntimeError:  # pragma: no cover - off-request / standalone
        hook = None
    if callable(hook):
        try:
            val = hook()
            if val is not None:
                return val if isinstance(val, uuid.UUID) else uuid.UUID(str(val))
        except Exception:  # noqa: BLE001 - a throwing host hook must not break provisioning
            pass
    return _LOTEK_ADHOC_ENGAGEMENT_ID


def resolve_staged_engagement(raw) -> uuid.UUID | None:
    """Parse + authorize the engagement a confirm-tier action is staged *for*.

    Binding the staged row to an engagement is what arms ``service.approve``'s confirm-time operator
    re-check (INV-EXT-02): without it ``StagedAction.engagement_id`` is always None and that guard is
    dead (ext#139). The symmetry is deliberate — the INITIATOR must hold operator capability on the
    engagement at stage time (here), and the DIFFERENT confirmer's capability is re-checked at approve
    time. ``None``/empty -> an org-level/unbound action (admin-only to read, no operator binding).

    Raises ``ValueError`` on a malformed id and ``PermissionError`` when the initiator is not an
    operator on the target engagement; the API callers map those to 400 / 403.
    """
    if raw is None or raw == "":
        return None
    try:
        eid = raw if isinstance(raw, uuid.UUID) else uuid.UUID(str(raw))
    except (ValueError, AttributeError, TypeError):
        raise ValueError(f"engagement_id is not a valid UUID: {raw!r}") from None
    if not host_can_operate_on(eid):
        raise PermissionError("not an operator on the target engagement")
    return eid


def host_visible_engagement_ids():
    """Engagements the current principal may read (to scope transient-server lists), or ``None``
    standalone (no scoping). Mounted error -> empty set (fail closed)."""
    hook = _extras().get("visible_engagement_ids")
    if hook is None:
        return None
    try:
        return hook()
    except Exception:  # noqa: BLE001
        return frozenset()


def host_visible_engagements():
    """Engagement summaries the current principal may read: a list of
    ``{"id", "name", "client_id", "client_name"}`` dicts (host ``engagement_summaries`` hook), so the
    provision form can offer engagements BY NAME instead of by opaque UUID. Scoped identically to
    ``visible_engagement_ids`` on the host side. ``None`` standalone (no host / no scoping -> the form
    falls back to free id entry). Mounted error -> ``[]`` (fail soft: a picker lookup must not break the
    request it configures)."""
    hook = _extras().get("engagement_summaries")
    if hook is None:
        return None
    try:
        return hook()
    except Exception:  # noqa: BLE001 - a throwing host hook must not break provisioning
        return []


# Provider credential keys declared in lotek-extension.toml. Read through the host seam; never logged.
_SECRET_KEYS = (
    "digitalocean_key", "digitalocean_region",
    "vultr_key", "aws_key", "aws_secret", "aws_region",
    "azure_key", "azure_secret", "guacd_host", "guacd_port", "guacd_source",
)


def host_setting(key: str, default=None):
    """One ADMIN-scope setting the host holds for Registrar, via ``extras['extension_setting']``.

    The HOST owns the form, the admin gate, storage and the audit row. Registrar only reads.
    Standalone (no host) and any error resolve to ``default``: a settings lookup must never be the
    thing that breaks the request it configures. A secret value is returned to the caller and must
    not be logged or written to a row.
    """
    hook = _extras().get("extension_setting")
    if hook is None:
        return default
    try:
        value = hook(key, default)
    except Exception:  # noqa: BLE001 - a throwing host hook must not break the request it configures
        return default
    return default if value is None else value


def operator_ssh_keys() -> list[str]:
    """The signed-in operator's own saved SSH public keys, from the ``[[user_settings]]`` entry on their
    Account page. The HOST owns the form, the identity and the storage. Standalone, with no signed-in user,
    or on any error there are none: a lookup must not break the form it fills."""
    hook = _extras().get("extension_user_setting")
    if hook is None:
        return []
    try:
        return split_public_keys(str(hook("ssh_public_keys", "") or ""))
    except Exception:  # noqa: BLE001 - a throwing host hook must not break the request it configures
        return []


# Verbs whose default inbound firewall source is filled from settings when the caller omits it.
_FIREWALL_DEFAULT_VERBS = ("create_node", "set_firewall_rules")


def guacd_firewall_source() -> str | None:
    """The source new-box ingress is restricted to BY DEFAULT: the configured ``guacd_source``, else
    the ``guacd_host`` the SSH bridge already reaches, else ``None``.

    Never world-open. ``None`` tells the service to emit NO open inbound rule (fail closed), so a box is
    world-exposed only when a caller passes ``source``/``guacd_source`` explicitly (including 0.0.0.0/0).
    """
    for key in ("guacd_source", "guacd_host"):
        value = str(host_setting(key, "") or "").strip()
        if value:
            return value
    return None


def firewall_default_args(verb: str, args: dict) -> dict:
    """Fill the default firewall source for a provisioning verb from settings, when the caller omitted it.

    An explicit caller value (``source`` or ``guacd_source``, including ``0.0.0.0/0``) is preserved. When
    neither is set and no setting is configured, both resolve to ``None`` and the service fails closed.
    """
    if verb not in _FIREWALL_DEFAULT_VERBS:
        return args
    out = dict(args)
    source = guacd_firewall_source()
    out.setdefault("source", source)
    out.setdefault("guacd_source", source)
    return out


def _as_bool(value, default: bool = False) -> bool:
    """Coerce a host setting (bool / int / "true"/"false"/"1" string) to a bool. None -> default."""
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _parse_names(raw) -> frozenset[str]:
    """Lower-cased, comma- or whitespace-separated username set from a raw setting value."""
    return frozenset(p.strip().lower() for p in re.split(r"[,\s]+", str(raw or "")) if p.strip())


def operator_denied(username: str | None = None) -> bool:
    """True when the operator is on the admin self-serve deny-list (interns, contractors, …), OR
    (fail-closed) when mounted and the deny-list cannot be determined.

    A denied operator cannot provision directly (the gate routes them to stage-for-approval) and cannot be
    the approver (approving executes the action). ``username`` defaults to the current actor.

    Fail-closed, because this decision gates real provisioning:
    - No settings hook at all (standalone, or a host without a settings seam) -> no deny-list -> NOT denied
      (single local user).
    - Mounted (settings hook present) but the actor is unresolvable, or the hook raises -> treated as
      DENIED, so an error reading the list can never silently grant self-serve."""
    extras = _extras()
    hook = extras.get("extension_setting")
    if hook is None:
        return False  # standalone / no settings seam -> no deny-list configurable
    name = username if username is not None else current_actor_username()
    if not name:
        return True  # mounted + list configurable but no resolvable actor -> fail closed
    try:
        raw = hook("provision_deny_operators", "")
    except Exception:  # noqa: BLE001 - a mounted deny-list that cannot be read fails closed (denied)
        return True
    return name.strip().lower() in _parse_names(raw)


def provision_defaults() -> dict:
    """Operator-set provision-form defaults, from settings: provider / size / region / image / username.

    Blank/absent settings fall back to sane built-ins. The FORM populates its pickers from the provider;
    these are only the pre-selected values."""
    return {
        "provider": str(host_setting("default_provider", "digitalocean") or "digitalocean"),
        "size": str(host_setting("default_size", "s-1vcpu-1gb") or "s-1vcpu-1gb"),
        "region": str(host_setting("digitalocean_region", "nyc1") or "nyc1"),
        "image": str(host_setting("default_image", "") or ""),
        "username": str(host_setting("default_username", "operator") or "operator"),
    }


def firewall_defaults() -> dict:
    """Default firewall posture from settings.

    - ``relay_host``: hostname resolved at create time; its IP is the ONLY default inbound SSH source
      (besides a configured non-loopback guacd source), so lotek always keeps reach (``fw_relay_host``,
      default ``lotek-pentest.com``).
    - ``allow_current_ip``: whether to offer/pre-check the operator's current IP for inbound SSH.
    - ``outbound_open``: whether egress is unrestricted by default.
    - ``inbound_rules`` / ``outbound_rules``: further default rules as text, in the syntax of
      ``cloudinit.parse_firewall_rules``. The outbound ones count only while egress is restricted.
    """
    return {
        "relay_host": str(host_setting("fw_relay_host", "lotek-pentest.com") or "lotek-pentest.com").strip(),
        "allow_current_ip": _as_bool(host_setting("fw_allow_current_ip", False)),
        "outbound_open": _as_bool(host_setting("fw_outbound_open", True), default=True),
        "inbound_rules": str(host_setting("fw_inbound_rules", "") or ""),
        "outbound_rules": str(host_setting("fw_outbound_rules", "") or ""),
    }


def provider_secrets() -> dict:
    """The provider credential bundle for the driver factory. Empty when unset (env fallback then).

    Only keys the manifest declares are read. Blank values are dropped so the driver falls through
    to its environment variable instead of treating "" as a token.
    """
    out = {}
    for key in _SECRET_KEYS:
        value = host_setting(key, "")
        if value:
            out[key] = value
    return out


def host_audit():
    """The host's audited-write callable (``(db, action, *, subject_type, subject_id, before, after)``),
    or None standalone. NOT swallowed: an audit failure must abort the action (defensibility) — the
    caller runs it inside the same transaction as the change."""
    return _extras().get("audit")


def host_is_interactive() -> bool:
    """Whether the current request is an interactive dashboard session (a human), via the host seam.

    This is now load-bearing: it is the sole barrier that keeps self-serve provisioning human-only
    (``service.execute_self_serve`` refuses a non-interactive caller). So it FAILS CLOSED when mounted — a
    mounted host that did not inject ``is_interactive`` (version skew) is treated as NOT interactive, never
    as a human. Only true standalone (no host hooks at all) is interactive by default (single local user).
    A raising hook also fails closed."""
    extras = _extras()
    hook = extras.get("is_interactive")
    if hook is None:
        return not extras  # standalone (empty extras) -> True; mounted-without-hook -> False (fail closed)
    try:
        return bool(hook())
    except Exception:  # noqa: BLE001
        return False
