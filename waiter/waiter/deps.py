"""The host capabilities Waiter reads. Each one takes the config, because the drainer thread has no request.

Every hook that decides access fails closed: an absent or broken hook refuses.
"""

from __future__ import annotations

import uuid
from typing import Any

from flask import current_app

from waiter.config import WaiterConfig

#: ``key: (default, lowest, highest)``, equal to ``[[settings]]`` in the manifest. A test checks it.
LIMITS = {
    "max_active_sessions": (10, 1, 50),
    "max_session_mb": (50, 1, 1000),
    "max_total_mb": (1000, 1, 2000),
}


def get_config() -> WaiterConfig:
    return current_app.extensions["waiter"]


def current_actor(cfg: WaiterConfig) -> Any | None:
    """The signed-in host user, or ``None``. Waiter has no identity of its own, so without a host there is
    nobody: a partial mount must never open captured evidence."""
    hook = cfg.extras.get("current_actor")
    return hook() if hook is not None else None


def actor_id(actor: Any) -> uuid.UUID | None:
    ident = getattr(actor, "id", None)
    return ident if isinstance(ident, uuid.UUID) else None


def is_operator(cfg: WaiterConfig) -> bool:
    hook = cfg.extras.get("can_write")
    return hook is not None and bool(hook())


def limit(cfg: WaiterConfig, key: str) -> int:
    """An admin limit, clamped again to the declared range. A bad value gives the default."""
    default, low, high = LIMITS[key]
    hook = cfg.extras.get("extension_setting")
    try:
        value = int(hook(key, default)) if hook is not None else default
    except (TypeError, ValueError, OverflowError):
        return default
    return min(max(value, low), high)


def private_mode_block_reason() -> str:
    """Why private hosting is off. No host offers the capability yet, so there is nothing to probe: the
    lease contract and this reason change together."""
    return (
        "This lotek offers no private capture hosting. Registrar must first provide a name pool, a server "
        "lease, readiness checks and expiry through the host."
    )
