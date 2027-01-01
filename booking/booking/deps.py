"""Runtime accessors: the mounted config and the host capabilities that arrive in ``config.extras``.

No ``current_actor`` hook at all means standalone: one local user, who is staff and admin. Mounted, both
:func:`is_staff` and :func:`is_admin` fail closed. ``is_staff`` guards READS too (client names), so unlike the
``host_can_write`` of the sibling extensions it must not answer True when the hook is absent or raises.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

from flask import current_app

from booking.config import BookingConfig
from booking.service import Viewer

_log = logging.getLogger("booking")


def get_config() -> BookingConfig:
    return current_app.extensions["booking"]


def _hook(name: str):
    return get_config().extras.get(name)


def _standalone() -> bool:
    return _hook("current_actor") is None


def _actor():
    hook = _hook("current_actor")
    if hook is None:
        return None
    try:
        return hook()
    except Exception:  # noqa: BLE001 - a broken identity hook means "nobody"
        _log.warning("host current_actor hook failed", exc_info=True)
        return None


def actor_id() -> uuid.UUID | None:
    ident = getattr(_actor(), "id", None)
    return ident if isinstance(ident, uuid.UUID) else None


def is_staff() -> bool:
    """Whether the caller may use Booking: a logged-in user with the host's write capability."""
    if _standalone():
        return True
    can_write = _hook("can_write")
    if _actor() is None or can_write is None:
        return False
    try:
        return can_write() is True
    except Exception:  # noqa: BLE001
        _log.warning("host can_write hook failed", exc_info=True)
        return False


def _role() -> str | None:
    role = "admin" if _standalone() else getattr(_actor(), "role", None)
    return getattr(role, "value", role)


def is_admin() -> bool:
    return _role() == "admin"


def viewer() -> Viewer:
    return Viewer(account=actor_id(), handles_all=_role() in ("manager", "admin"))


def host_identity():
    return _hook("display_identity")


def account_login(user_id: uuid.UUID | None) -> str | None:
    """The username behind an account id, for display. ``None`` when unknown."""
    hook = host_identity()
    return getattr(hook(user_id), "login", None) if hook and user_id else None


def host_audit():
    return _hook("audit")


def today() -> date:
    """Today in the ONE timezone that defines a day for everybody (the admin's ``timezone`` setting)."""
    setting = _hook("extension_setting")
    try:
        name = (setting("timezone", "UTC") if setting else None) or "UTC"
        zone = UTC if name == "UTC" else ZoneInfo(name)
    except Exception:  # noqa: BLE001 - a mistyped zone must not take the page down
        _log.warning("timezone setting is unusable, falling back to UTC", exc_info=True)
        zone = UTC
    return datetime.now(zone).date()
