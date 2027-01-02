"""The Reverse/Callback and Direct builders: what they generate, and that they hold no state."""
from __future__ import annotations

import ast
import shlex
from pathlib import Path

import pytest
from builder_js import build, needs_node, text
from flask import Flask
from sqlalchemy import create_engine

import sshim
from sshim import builder

DIRECT = {"anchor_host": "dmz.example", "anchor_user": "ops"}
REVERSE = {"server_host": "ops.example", "server_user": "callback", "publish_port": "22022",
           "anchor_host": "jump.example", "anchor_user": "ops"}


# ── no state ──────────────────────────────────────────────────────────────────

def test_the_builder_module_does_not_import_the_database():
    names = set()
    for node in ast.walk(ast.parse(Path(builder.__file__).read_text())):
        if isinstance(node, ast.Import):
            names |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            names |= {node.module, *(f"{node.module}.{a.name}" for a in node.names)}
    assert not names & {"sshim.db", "sshim.models", "sshim.service", "sshim.records", "sqlalchemy"}, names


@pytest.mark.parametrize("transport", ["reverse", "direct"])
def test_the_page_renders_without_touching_the_database(tmp_path, transport):
    def no_database():
        raise AssertionError("the builder opened a database session")

    app = Flask(__name__)
    sshim.register(app, create_engine("sqlite://"), instance_path=tmp_path, create_tables=False,
                   session_factory=no_database)
    page = app.test_client().get(f"/sshim/build/{transport}")
    assert page.status_code == 200
    assert f'data-transport="{transport}"' in page.text and "builder.js" in page.text
    assert f'href="/sshim/build/{transport}" aria-current="page"' in page.text
    assert app.test_client().get("/sshim/static/builder.js").status_code == 200
    assert app.test_client().get("/sshim/build/relay").status_code == 404


# ── Direct ────────────────────────────────────────────────────────────────────

@needs_node
def test_direct_gives_openssh_windows_and_plink():
    built = build("direct", **DIRECT)
    assert built["errors"] == {}
    assert [c["label"] for c in built["commands"]] == [
        "You: OpenSSH", "You: Windows OpenSSH", "You: plink"]
    assert text(built, "You: OpenSSH") == (
        "ssh -D 127.0.0.1:1080 -N -o UserKnownHostsFile=/dev/null -o StrictHostKeyChecking=accept-new "
        "-o LogLevel=ERROR -o ExitOnForwardFailure=yes -o ServerAliveInterval=15 -o ServerAliveCountMax=3 "
        "-p 22 -- ops@dmz.example")
    windows = text(built, "Windows")
    assert windows.startswith("ssh.exe ") and "UserKnownHostsFile=NUL" in windows
    assert text(built, "plink") == "plink -ssh -N -D 127.0.0.1:1080 -P 22 ops@dmz.example"
    assert all(c["assumes"] for c in built["commands"])


@needs_node
def test_direct_with_a_subnet_adds_sshuttle():
    built = build("direct", **DIRECT, cidr="10.10.5.0/24", anchor_port="2222", key="~/.ssh/id", jumps="j@b1")
    args = shlex.split(text(built, "sshuttle"))
    assert args[:3] == ["sshuttle", "--dns", "-e"]
    assert args[4:] == ["-r", "ops@dmz.example:2222", "10.10.5.0/24"]
    inner = args[3]
    assert inner.startswith("ssh -o ") and "-i ~/.ssh/id" in inner and "-J j@b1:22" in inner
    assert " -N" not in inner and " -D" not in inner, "sshuttle runs its own remote command"


@needs_node
def test_jump_hosts_reach_every_variant_and_plink_says_when_it_cannot():
    one = build("direct", **DIRECT, jumps="bob@bastion.example:2200")
    assert "-J bob@bastion.example:2200 " in text(one, "You: OpenSSH")
    assert text(one, "plink") == (
        'plink -ssh -N -D 127.0.0.1:1080 -proxycmd "plink -ssh -P 2200 -nc dmz.example:22 '
        'bob@bastion.example" -P 22 ops@dmz.example')
    two = build("direct", **DIRECT, jumps="bob@b1:2200, b2")
    assert "-J bob@b1:2200,b2:22 " in text(two, "You: OpenSSH")
    (plink,) = [c for c in two["commands"] if "plink" in c["label"]]
    assert plink["text"] == "" and "one jump host" in plink["assumes"]


@needs_node
def test_only_a_jump_host_brings_the_known_hosts_warning():
    """-J starts a second ssh, and the host key options do not reach it."""
    for transport, inputs, where in [("direct", {**DIRECT, "cidr": "10.10.5.0/24"}, "this machine"),
                                     ("reverse", REVERSE, "the anchor")]:
        assert not any("known_hosts" in c["assumes"] for c in build(transport, **inputs)["commands"])
        for command in build(transport, **inputs, jumps="b1")["commands"]:
            warned = f"stores it in known_hosts on {where}" in command["assumes"]
            assert warned == (" -J " in command["text"]), command["label"]


@needs_node
def test_ipv6_and_windows_key_paths():
    built = build("direct", anchor_host="2001:db8::5", jumps="[2001:db8::1]:2200", key=r"C:\keys\id",
                  cidr="2001:db8:1::/64")
    assert "-J [2001:db8::1]:2200 " in text(built, "You: OpenSSH")
    assert text(built, "You: OpenSSH").endswith("-- 2001:db8::5"), "no user means no user@"
    assert "-i C:/keys/id" in text(built, "You: OpenSSH"), "a POSIX shell would eat the backslash"
    assert r"-i C:\keys\id" in text(built, "Windows")
    assert "-r [2001:db8::5]:22" in text(built, "sshuttle")


# ── Reverse / Callback ────────────────────────────────────────────────────────

@needs_node
def test_reverse_gives_the_callback_and_the_command_on_the_server():
    built = build("reverse", **REVERSE, key="~/.ssh/cb", server_key="~/.ssh/ops", jumps="b1")
    anchor, server = text(built, "jump.example: OpenSSH"), text(built, "2. On the server")
    assert "-R 127.0.0.1:22022:127.0.0.1:22 " in anchor and anchor.endswith("-- callback@ops.example")
    assert "-i ~/.ssh/cb " in anchor and "-J b1:22 " in anchor
    assert "-D 127.0.0.1:1080 " in server and server.endswith("-p 22022 -- ops@127.0.0.1")
    assert "-i ~/.ssh/ops " in server and "-J" not in server


@needs_node
def test_autossh_and_keepalive():
    built = build("reverse", **REVERSE, autossh=True, keepalive="0")
    assert text(built, ": autossh").startswith("autossh -M 0 -R ")
    assert text(built, "Windows").startswith("ssh.exe ")
    assert text(built, "2. On the server").startswith("ssh ")
    assert not any("ServerAlive" in c["text"] for c in built["commands"])


# ── a bad field yields no command ─────────────────────────────────────────────

@needs_node
def test_an_empty_form_asks_for_the_required_fields():
    assert build("direct") == {"errors": {"anchor_host": "required"}, "commands": []}
    assert set(build("reverse")["errors"]) == {"server_host", "anchor_host", "publish_port"}


@needs_node
@pytest.mark.parametrize("field,value", [
    ("anchor_host", "a.example; id"), ("anchor_host", "$(id)"), ("anchor_host", "-oProxyCommand=id"),
    ("anchor_host", "a\nid"), ("anchor_host", "10.0.0.1:22"),
    ("anchor_user", "ops;id"), ("anchor_user", "-x"), ("key", "id; id"),
    ("key", "-oX"), ("key", "a'b"), ("cidr", "10.0.0.0/8;id"), ("jumps", "b1,$(id)"), ("jumps", "b1,,b2"),
    ("jumps", "u@h:70000"), ("anchor_port", "0"), ("anchor_port", "65536"), ("socks_port", "1e3"),
    ("keepalive", "-1"),
])
def test_an_unsafe_or_out_of_range_value_yields_no_command(field, value):
    built = build("direct", **{**DIRECT, field: value})
    assert list(built["errors"]) == [field] and built["commands"] == []


@needs_node
def test_the_port_limits_are_inclusive():
    for port in ("1", "65535"):
        assert f"-p {port} " in text(build("direct", **DIRECT, anchor_port=port), "You: OpenSSH")
    assert build("reverse", **{**REVERSE, "publish_port": "1024"})["commands"]
    assert build("reverse", **{**REVERSE, "publish_port": "1023"})["errors"], "needs root on the server"
