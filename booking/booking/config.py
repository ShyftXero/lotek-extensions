"""Runtime configuration for a mounted Booking instance, held on ``app.extensions['booking']``.

``extras`` is the seam a host fills with its capabilities (``current_actor`` / ``can_write`` / ``audit`` /
``extension_setting`` / ``display_identity``). Standalone leaves it empty, and ``deps.py``
documents each default.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class BookingConfig:
    session_factory: Any
    engine: Any
    url_prefix: str = "/booking"
    base_template: str = "booking/base.html"
    extras: dict[str, Any] = field(default_factory=dict)
