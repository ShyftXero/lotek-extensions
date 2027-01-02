"""End to end: run the GENERATED text against real sshds and fetch a random key through the tunnel.

Every sshd here is a throwaway on 127.0.0.1, started as the current user, so this needs no docker and no
root. The text runs exactly as generated. Only the environment is prepared: a one-line ``ssh`` on PATH
adds ``-F <test config>``, so the developer's own ~/.ssh is neither read nor written.

What it proves: the fetch works while the tunnel is up and fails when it is down, so the bytes came
through it. What it does not prove: network isolation (all the boxes are this host), plink or sshuttle.
"""
from __future__ import annotations

import getpass
import http.server
import os
import secrets
import shutil
import signal
import socket
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from builder_js import build, needs_node, text

from sshim import plan

SSHD = shutil.which("sshd", path=f"{os.environ.get('PATH', '')}:/usr/sbin:/usr/local/sbin")
SSH = shutil.which("ssh")
pytestmark = [
    needs_node,
    pytest.mark.skipif(not (SSHD and SSH and shutil.which("curl")), reason="needs sshd, ssh and curl"),
]
ME = getpass.getuser()


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_open(port: int, seconds: float = 15) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        with socket.socket() as s:
            s.settimeout(1)
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return True
        time.sleep(0.1)
    return False


@pytest.fixture
def lab(tmp_path):
    """``sshd()`` starts a box, ``leg(text)`` runs a command, ``fetch(port)`` reads the key over SOCKS."""
    started: list[subprocess.Popen] = []
    key = tmp_path / "id"
    for path in (key, tmp_path / "host"):
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(path)], check=True)
    client = tmp_path / "ssh_config"
    client.write_text(f"IdentityFile {key}\nStrictHostKeyChecking no\n"
                      f"UserKnownHostsFile {tmp_path / 'known'}\nBatchMode yes\n")
    (tmp_path / "bin").mkdir()
    shim = tmp_path / "bin" / "ssh"
    shim.write_text(f'#!/bin/sh\nexec {SSH} -F {client} "$@"\n')
    shim.chmod(0o755)

    def run(argv, **kw):
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, start_new_session=True, **kw)
        started.append(proc)
        return proc

    def sshd() -> int:
        port = _free_port()
        config = tmp_path / f"sshd_{port}"
        config.write_text(
            f"ListenAddress 127.0.0.1:{port}\nHostKey {tmp_path / 'host'}\nPidFile none\nUsePAM no\n"
            f"AuthorizedKeysFile {key}.pub\nStrictModes no\nPasswordAuthentication no\n")
        with (tmp_path / f"sshd_{port}.log").open("w") as log:
            run([SSHD, "-D", "-e", "-f", str(config)], stderr=log)
        assert _wait_open(port), (tmp_path / f"sshd_{port}.log").read_text()
        return port

    def leg(command: str):
        env = {**os.environ, "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}"}
        return run(["sh", "-c", command], env=env)

    def stop(proc):
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGTERM)
        proc.wait(timeout=10)

    canary = secrets.token_hex(16).encode()

    class Target(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(canary)

        def log_message(self, format, *args):
            pass

    target = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Target)
    threading.Thread(target=target.serve_forever, daemon=True).start()

    def fetch(socks: int) -> bool:
        """True when the random key arrives through the proxy. The proxy resolves the name."""
        got = subprocess.run(
            ["curl", "-s", "-m", "10", "--noproxy", "", "--proxy", f"socks5h://127.0.0.1:{socks}",
             f"http://localhost:{target.server_port}/"], capture_output=True, check=False)
        return got.stdout == canary

    yield SimpleNamespace(sshd=sshd, leg=leg, stop=stop, fetch=fetch, key=Path(key), known=tmp_path / "known")
    for proc in reversed(started):
        stop(proc)
    target.shutdown()
    target.server_close()


@pytest.mark.parametrize("through_a_jump_host", [False, True])
def test_the_direct_command_opens_a_working_socks_proxy(lab, through_a_jump_host):
    socks = _free_port()
    jumps = f"{ME}@127.0.0.1:{lab.sshd()}" if through_a_jump_host else ""
    built = build("direct", anchor_host="127.0.0.1", anchor_port=str(lab.sshd()), anchor_user=ME,
                  key=str(lab.key), socks_port=str(socks), jumps=jumps)
    assert not lab.fetch(socks)
    tunnel = lab.leg(text(built, "You: OpenSSH"))
    assert _wait_open(socks) and lab.fetch(socks)
    assert lab.known.exists() == through_a_jump_host, "only a jump host's key is stored, as the page says"
    lab.stop(tunnel)
    assert not lab.fetch(socks)


def test_the_reverse_pair_gives_a_working_socks_proxy_on_the_server(lab):
    socks, published = _free_port(), _free_port()
    built = build("reverse", server_host="127.0.0.1", server_port=str(lab.sshd()), server_user=ME,
                  publish_port=str(published), anchor_host="jump.example", anchor_port=str(lab.sshd()),
                  anchor_user=ME, key=str(lab.key), server_key=str(lab.key), socks_port=str(socks))
    callback = lab.leg(text(built, "1. On jump.example: OpenSSH"))
    assert _wait_open(published), "the anchor did not call back"
    lab.leg(text(built, "2. On the server"))
    assert _wait_open(socks) and lab.fetch(socks)
    lab.stop(callback)
    assert not lab.fetch(socks), "the proxy must depend on the callback"


def test_the_relay_pair_still_carries_the_key(lab):
    """Relay is unchanged: both generated legs through one rendezvous."""
    relay = plan.Profile(name="t", topology="relay_reverse_socks", rendezvous_host="127.0.0.1",
                         rendezvous_port=lab.sshd(), rendezvous_user=ME)
    rendered = plan.render_plan(plan.mint(relay))
    # Here both boxes are one host, so the operator's listener needs a port of its own.
    socks, shared = _free_port(), rendered.session.socks_port
    operator = rendered.operator["posix"].replace(f"-L {shared}:", f"-L {socks}:")
    anchor = lab.leg(rendered.anchor["posix"])
    assert _wait_open(shared)
    lab.leg(operator)
    assert _wait_open(socks) and lab.fetch(socks)
    lab.stop(anchor)
    assert not lab.fetch(socks)
