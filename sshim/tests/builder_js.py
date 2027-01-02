"""Run the real ``static/builder.js`` in node, so tests check the text an operator would paste."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

BUILDER_JS = Path(__file__).resolve().parent.parent / "sshim" / "static" / "builder.js"
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="needs node")


def build(transport: str, **inputs) -> dict:
    """``{"errors": {field: message}, "commands": [{"label", "text", "assumes"}]}``"""
    script = "const [f, t, i] = process.argv.slice(1);" \
             "process.stdout.write(JSON.stringify(require(f).build(t, JSON.parse(i))))"
    done = subprocess.run(
        ["node", "-e", script, str(BUILDER_JS), transport, json.dumps(inputs)],
        capture_output=True, text=True, timeout=30, check=True,
    )
    return json.loads(done.stdout)


def text(built: dict, label: str) -> str:
    """The one command whose label contains ``label``."""
    (found,) = [c["text"] for c in built["commands"] if label in c["label"]]
    return found
