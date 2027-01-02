"""The Reverse/Callback and Direct command builders: pages that hold no state.

``static/builder.js`` computes the commands in the browser. This module only serves the form, so it must
never import ``sshim.db``, ``sshim.models``, ``sshim.service`` or ``sshim.records``, and it has its own
blueprint because the main one sweeps the database before each request. Saving is an endpoint the page
calls (``sshim.save_command``), not something this module can do. ``tests/test_builder.py`` pins that.
"""

from __future__ import annotations

from flask import Blueprint, render_template, url_for

from sshim.deps import get_config

builder_bp = Blueprint("sshim_builder", __name__, template_folder="templates", static_folder="static")


@builder_bp.get("/build/<any(reverse, direct):transport>")
def build(transport: str):
    return render_builder(transport, save_url=url_for("sshim.save_command"))


def render_builder(transport: str, *, save_url: str, record=None) -> str:
    """The form, blank or opened on a saved record's inputs."""
    return render_template(
        "sshim/builder.html",
        sshim_base=get_config().base_template,
        transport=transport,
        record=record,
        inputs=record.inputs if record else {},
        save_url=save_url,
    )
