"""Booking: date-range engagement bookings against each operator's own capacity.

A staff tool. It books spans of days, never meeting times. Everything host-specific is injected through
:func:`register`, never imported, so the package runs standalone and mounts into lotek unchanged.
"""

from __future__ import annotations

from booking._version import __version__
from booking.config import BookingConfig
from booking.db import create_all, make_session_factory

__all__ = ["register", "BookingConfig", "__version__"]


def register(
    app,
    engine,
    *,
    url_prefix: str = "/booking",
    base_template: str = "booking/base.html",
    session_factory=None,
    create_tables: bool = True,
    **_host_models,
) -> BookingConfig:
    """Attach Booking to ``app`` against ``engine`` and return its :class:`BookingConfig`.

    ``**_host_models`` absorbs what the mount framework passes and Booking does not use.
    """
    from booking.blueprint import bp

    if create_tables:
        create_all(engine)

    cfg = BookingConfig(
        session_factory=session_factory or make_session_factory(engine),
        engine=engine,
        url_prefix=url_prefix,
        base_template=base_template,
    )
    app.extensions["booking"] = cfg
    app.register_blueprint(bp, url_prefix=url_prefix)
    return cfg
