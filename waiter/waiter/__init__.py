"""Waiter: out-of-band interaction capture with interactsh, mountable into lotek.

An operator starts a session and gets an interactsh address. A supervised ``interactsh-client`` in a
container collects what reaches it, and Waiter stores each interaction until an operator deletes it. The
host injects identity, audit, settings and the container. Waiter imports none of them.
"""

from __future__ import annotations

from pathlib import Path

from waiter._version import __version__
from waiter.config import WaiterConfig
from waiter.db import create_all, make_session_factory

__all__ = ["WaiterConfig", "__version__", "register"]


def register(
    app,
    engine,
    *,
    url_prefix: str = "/waiter",
    instance_path: str | Path | None = None,
    base_template: str = "waiter/base.html",
    session_factory=None,
    create_tables: bool = True,
    drain: bool = True,
    **_host_models,
) -> WaiterConfig:
    """Attach Waiter to ``app``. ``drain=False`` leaves the background collection off, for tests."""
    from waiter.blueprint import bp
    from waiter.collect import Drainer

    instance = Path(instance_path) if instance_path else Path(app.instance_path)
    instance.mkdir(parents=True, exist_ok=True)
    if create_tables:
        create_all(engine)
    cfg = WaiterConfig(
        session_factory=session_factory or make_session_factory(engine),
        engine=engine,
        instance_path=instance,
        url_prefix=url_prefix,
        base_template=base_template,
    )
    app.extensions["waiter"] = cfg
    app.register_blueprint(bp, url_prefix=url_prefix)
    if drain:
        # On the first request to ANY page of the host, not here: register() also runs in migrations and
        # CLI commands, which must not collect, and the host injects its hooks only after it returns.
        app.before_request(Drainer(cfg).ensure_running)
    return cfg
