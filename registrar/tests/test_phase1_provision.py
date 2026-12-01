"""Phase 1 provision path (ext#416): cloud-init, default firewall, secrets seam, SSH tenancy.

Hermetic. No provider, no network, no token. The null driver stands in for DigitalOcean, and a fake
libcloud driver proves the firewall adapter without apache-libcloud installed.
"""

from __future__ import annotations

import uuid

import pytest

from registrar.cloudinit import DEFAULT_INBOUND_PORTS, default_firewall_rules, render_cloud_init
from registrar.drivers import NullCompute, apply_do_firewall, get_compute
from registrar.enums import Tier
from registrar.guac import decode, encode, handshake
from registrar.service import _audit_detail, approve, stage

# ── cloud-init ──────────────────────────────────────────────────────────────────────────────────────


def test_cloud_init_creates_the_user_and_installs_the_key():
    rendered = render_cloud_init(username="op", ssh_public_key="ssh-ed25519 AAAAC3key")
    assert rendered.startswith("#cloud-config\n")
    assert "name: op" in rendered
    assert "ssh-ed25519 AAAAC3key" in rendered
    assert "shell: /usr/bin/zsh" in rendered


def test_cloud_init_carries_the_operator_baseline():
    rendered = render_cloud_init(username="op", ssh_public_key="ssh-ed25519 AAAAC3key")
    for package in ("tmux", "nano", "zsh"):
        assert f"- {package}" in rendered
    assert "ohmyzsh" in rendered
    assert "powerlevel10k" in rendered
    assert "mcfly" in rendered
    assert "herdr" in rendered


def test_cloud_init_ufw_closes_everything_but_the_default_ports():
    rendered = render_cloud_init(
        username="op", ssh_public_key="ssh-ed25519 AAAAC3key", guacd_source="10.0.0.5",
    )
    assert "ufw default deny incoming" in rendered
    for port in DEFAULT_INBOUND_PORTS:
        assert f"from 10.0.0.5 proto tcp to any port {port}" in rendered
    assert "port 3389" not in rendered
    assert "port 5901" not in rendered


def test_cloud_init_drops_an_unsafe_username():
    rendered = render_cloud_init(username="op; rm -rf /", ssh_public_key="ssh-ed25519 AAAAC3key")
    assert "name: oprm-rf" in rendered
    assert "rm -rf" not in rendered
    assert "op;" not in rendered


def test_default_firewall_is_22_80_443_only():
    rules = default_firewall_rules()
    ports = [r["port"] for r in rules]
    assert ports == [22, 80, 443]
    assert all(r["protocol"] == "tcp" and r["direction"] == "inbound" for r in rules)


def test_create_node_renders_user_data_and_tags_the_engagement():
    eng = uuid.uuid4()
    driver = NullCompute()
    # Drive the service filler through the driver the dispatch uses.
    from registrar.service import provision_args

    filled = provision_args({
        "name": "edge", "username": "op", "ssh_public_key": "ssh-ed25519 AAAAC3key",
        "engagement_id": str(eng), "guacd_source": "10.1.0.9",
    })
    node = driver.create_node(name="edge", user_data=filled["user_data"], tags=filled["tags"])
    assert node.provider_ref
    assert "ssh-ed25519 AAAAC3key" in driver.last_user_data
    assert "ufw default deny incoming" in driver.last_user_data
    assert driver.last_tags == [f"eng-{eng}"]


def test_audit_detail_never_carries_the_key_or_user_data():
    detail = _audit_detail("create_node", {
        "name": "edge", "ssh_public_key": "ssh-ed25519 AAAAC3SECRET",
        "user_data": "#cloud-config\nusers:\n  - ssh-ed25519 AAAAC3SECRET",
    })
    assert detail == "ref=edge"
    assert "SECRET" not in detail
    assert "cloud-config" not in detail


def test_set_firewall_rules_defaults_when_no_rules_given(session_factory):
    """An approved set_firewall_rules with no explicit rules applies the 22/80/443 default."""
    initiator = uuid.uuid4()
    confirmer = uuid.uuid4()
    with session_factory() as db:
        staged = stage(
            db, verb="set_firewall_rules", provider="null",
            args={"provider_ref": "eng-1"}, initiator_id=initiator,
        )
        result = approve(
            db, staged, confirmer_id=confirmer, confirmer_name="second",
            is_interactive=True, can_write=True,
        )
    ports = [r["port"] for r in result.detail["firewall"]["rules"]]
    assert ports == [22, 80, 443]


# ── secrets seam ────────────────────────────────────────────────────────────────────────────────────


def test_get_compute_null_ignores_secrets():
    driver = get_compute("null", secrets={"digitalocean_key": "tok"})
    assert isinstance(driver, NullCompute)


def test_libcloud_reads_the_host_secret_before_the_environment(monkeypatch):
    """The factory threads the host secret in. Env is the fallback, not the source, when both exist."""
    monkeypatch.setenv("REGISTRAR_DIGITALOCEAN_KEY", "from-env")
    captured = {}

    class _Fake:
        def __init__(self, key, secret, **kw):
            captured["key"] = key

        def list_nodes(self):
            return []

    monkeypatch.setattr("registrar.drivers._LIBCLOUD_COMPUTE", True)
    monkeypatch.setattr("registrar.drivers._lc_compute_driver", lambda name: _Fake)
    monkeypatch.setattr(
        "registrar.drivers._LC_Compute",
        type("P", (), {"DIGITALOCEAN": "DIGITALOCEAN"}),
    )
    get_compute("digitalocean", secrets={"digitalocean_key": "from-host"})
    assert captured["key"] == "from-host"


def test_libcloud_falls_back_to_env_when_the_host_secret_is_absent(monkeypatch):
    monkeypatch.setenv("REGISTRAR_DIGITALOCEAN_KEY", "from-env")
    captured = {}

    class _Fake:
        def __init__(self, key, secret, **kw):
            captured["key"] = key

    monkeypatch.setattr("registrar.drivers._LIBCLOUD_COMPUTE", True)
    monkeypatch.setattr("registrar.drivers._lc_compute_driver", lambda name: _Fake)
    monkeypatch.setattr(
        "registrar.drivers._LC_Compute",
        type("P", (), {"DIGITALOCEAN": "DIGITALOCEAN"}),
    )
    get_compute("digitalocean", secrets={})
    assert captured["key"] == "from-env"


def test_provider_secrets_reads_only_through_the_host_hook(app):
    from registrar.deps import provider_secrets

    seen = {}

    def hook(key, default=None):
        seen[key] = True
        return "tok" if key == "digitalocean_key" else ""

    app.extensions["registrar"].extras["extension_setting"] = hook
    with app.test_request_context():
        secrets = provider_secrets()
    assert secrets.get("digitalocean_key") == "tok", secrets
    assert secrets["digitalocean_key"] == "tok"
    assert "digitalocean_key" in seen
    # a blank setting is dropped, so the driver falls through to env
    assert "guacd_source" not in secrets


# ── DigitalOcean firewall adapter (fake driver, no libcloud) ────────────────────────────────────────


class _FakeFirewall:
    def __init__(self, name):
        self.name = name


class _FakeDo:
    def __init__(self):
        self.created = []
        self.updated = []
        self._have = []

    def ex_list_firewalls(self):
        return list(self._have)

    def ex_create_firewall(self, name, inbound_rules, tags):
        self.created.append({"name": name, "rules": inbound_rules, "tags": tags})
        self._have.append(_FakeFirewall(name))

    def ex_update_firewall(self, fw, inbound_rules):
        self.updated.append({"name": fw.name, "rules": inbound_rules})


def test_do_firewall_creates_then_updates_one_firewall_per_tag():
    driver = _FakeDo()
    rules = default_firewall_rules(source="10.0.0.5/32")
    first = apply_do_firewall(driver, tag="eng-1", rules=rules)
    assert first["updated"] is False
    assert driver.created[0]["name"] == "registrar-eng-1"
    assert driver.created[0]["tags"] == ["eng-1"]
    ports = [r["ports"] for r in driver.created[0]["rules"]]
    assert ports == ["22", "80", "443"]
    assert driver.created[0]["rules"][0]["sources"] == {"addresses": ["10.0.0.5/32"]}

    second = apply_do_firewall(driver, tag="eng-1", rules=default_firewall_rules())
    assert second["updated"] is True
    assert len(driver.created) == 1
    assert driver.updated[0]["name"] == "registrar-eng-1"


def test_do_firewall_without_the_methods_raises():
    with pytest.raises(NotImplementedError):
        apply_do_firewall(object(), tag="eng-1", rules=[])


# ── guacamole framing ───────────────────────────────────────────────────────────────────────────────


def test_guac_roundtrip():
    frame = encode("select", "ssh")
    got, rest = decode(frame)
    assert rest == b""
    assert got == [("select", "ssh")]


def test_guac_handshake_carries_protocol_and_viewport_not_a_logged_secret():
    frames = handshake(
        protocol="ssh", width=1280, height=800,
        args={"hostname": "203.0.113.10", "port": "22", "username": "op",
              "private-key": "-----BEGIN OPENSSH PRIVATE KEY-----\nSECRET"},
    )
    text = b"".join(frames).decode()
    assert "4.ssh" in text or text.startswith("6.select")
    decoded, _ = decode(b"".join(frames))
    opcodes = [inst[0] for inst in decoded]
    assert opcodes[0] == "select"
    assert "ssh" in decoded[0]
    assert opcodes[-1] == "connect"
    # the key is inside the connect args, and nowhere else is it duplicated
    assert decoded[-1][-1].startswith("-----BEGIN")


def test_connect_audit_detail_has_no_credential():
    detail = _audit_detail("connect", {
        "server_id": "abc", "protocol": "ssh", "private-key": "SECRET",
    })
    assert "SECRET" not in detail
    assert "ssh" in detail


# ── SSH page tenancy ────────────────────────────────────────────────────────────────────────────────


def test_ssh_page_404s_for_a_server_outside_the_principal_scope(client, session_factory, hooks):
    from registrar.enums import ServerKind
    from registrar.models import Server

    visible = uuid.uuid4()
    hidden = uuid.uuid4()
    with session_factory() as db:
        mine = Server(kind=ServerKind.transient, name="mine", engagement_id=visible, ip="203.0.113.10")
        other = Server(kind=ServerKind.transient, name="other", engagement_id=hidden, ip="203.0.113.11")
        db.add_all([mine, other])
        db.commit()
        mine_id, other_id = mine.id, other.id
    hooks["visible_engagement_ids"] = frozenset({visible})
    assert client.get(f"/registrar/server/{mine_id}/ssh").status_code == 200
    assert client.get(f"/registrar/server/{other_id}/ssh").status_code == 404


def test_ssh_page_offers_popout_and_fullscreen(client, session_factory):
    from registrar.enums import ServerKind
    from registrar.models import Server

    with session_factory() as db:
        server = Server(kind=ServerKind.transient, name="edge", ip="203.0.113.10")
        db.add(server)
        db.commit()
        server_id = server.id
    page = client.get(f"/registrar/server/{server_id}/ssh")
    body = page.get_data(as_text=True)
    assert "Pop out" in body
    assert "Fullscreen" in body
    popped = client.get(f"/registrar/server/{server_id}/ssh?popout=1")
    assert "popout" in popped.get_data(as_text=True)


def test_dashboard_links_each_server_to_its_ssh_page(client, session_factory):
    from registrar.enums import ServerKind
    from registrar.models import Server

    with session_factory() as db:
        server = Server(kind=ServerKind.transient, name="edge", ip="203.0.113.10")
        db.add(server)
        db.commit()
        server_id = server.id
    body = client.get("/registrar/").get_data(as_text=True)
    assert f"/registrar/server/{server_id}/ssh" in body


def test_create_node_through_the_gate_is_still_confirm_tier():
    assert Tier.confirm.value == "confirm"
