#!/usr/bin/env python3
"""Stands in for ``interactsh-client`` 1.4.1: the same flags, files, streams and exit on SIGINT.

Driven by files in ``$FAKE_DIR``: ``refuse`` ends it at registration, ``feed`` and ``errors`` are copied to
stdout and stderr as they grow, ``late`` is written during the final drain, ``stubborn`` ignores SIGINT.
"""

import json
import os
import signal
import sys
import time
from pathlib import Path

home = Path(os.environ["FAKE_DIR"])
args = sys.argv[1:]
(home / "started").write_text(json.dumps({"args": args, "env": dict(os.environ)}))


def option(name):
    return args[args.index(name) + 1]


if (home / "refuse").exists():
    print("[FTL] Could not create client: certificate verification failed", file=sys.stderr)
    sys.exit(1)


def end(*_):
    if (home / "late").exists():
        sys.stdout.write((home / "late").read_text())
        sys.stdout.flush()
    sys.exit(1)


signal.signal(signal.SIGINT, signal.SIG_IGN if (home / "stubborn").exists() else end)
server = option("-server").removeprefix("http://")
Path(option("-payload-store-file")).write_text(f"{(home / 'name').read_text()}.{server}\n")
offsets = {"feed": 0, "errors": 0}
while True:
    for name, stream in (("feed", sys.stdout), ("errors", sys.stderr)):
        path = home / name
        text = path.read_text() if path.exists() else ""
        stream.write(text[offsets[name]:])
        stream.flush()
        offsets[name] = len(text)
    time.sleep(0.02)
