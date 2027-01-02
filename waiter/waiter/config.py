"""Runtime configuration of a mounted Waiter, held on ``app.extensions['waiter']`` by ``register()``.

The host fills ``extras`` with its capabilities AFTER ``register()`` returns, so every reader resolves a
hook late.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any


@dataclass
class WaiterConfig:
    session_factory: Any
    engine: Any
    #: The host's persistent secret key, read late: the host may set it after ``register()``.
    secret_key: Callable[[], str | bytes | None]
    url_prefix: str = "/waiter"
    base_template: str = "waiter/base.html"
    extras: dict[str, Any] = field(default_factory=dict)
    #: Where the collector answered last. To find it again costs Docker calls, so it is kept until it fails.
    collector_url: str | None = None
    #: When an idle worker last looked for the collector (``time.monotonic``).
    looked_at: float | None = None
