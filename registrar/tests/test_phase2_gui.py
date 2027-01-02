"""Phase 2 (ext#417): the desktop bootstrap, the OS images, and SSH/RDP/VNC sessions over guacd.

Hermetic: the null driver stands in for a provider, and a fake guacd on a socket pair speaks the real
protocol. The libcloud calls are bound against the signatures of the installed libcloud drivers.
"""

from __future__ import annotations

import inspect
import json
import socket
import threading
import uuid

import pytest
from flask import abort, g, redirect
from simple_websocket import ConnectionClosed
from sqlalchemy import select

from registrar import drivers, service, tunnel
from registrar.access import connect_params
from registrar.cloudinit import compose_firewall_rules, render_cloud_init, render_windows_user_data
from registrar.drivers import CatalogOption, NodeInfo, NullCompute, get_compute
from registrar.enums import ServerKind, ServerState
from registrar.guac import GuacdError, GuacdSocket, decode, encode
from registrar.images import OS_IMAGES, is_windows, match_os_image
from registrar.models import AuditRecord, Server
from tests.conftest import install_setting

KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIexampleblob"


# ── the desktop bootstrap ───────────────────────────────────────────────────────────────────────────


def test_desktop_is_installed_only_when_requested():
    plain = render_cloud_init(username="op", ssh_public_key=KEY, guacd_source="10.0.0.5")
    for word in ("xfce4", "xrdp", "tigervnc", "3389", "5901", "chpasswd"):
        assert word not in plain
    desktop = render_cloud_init(username="op", ssh_public_key=KEY, guacd_source="10.0.0.5", desktop=True)
    for package in ("xfce4", "xrdp", "tigervnc-standalone-server"):
        assert f"  - {package}\n" in desktop
    for port in (22, 80, 443, 3389, 5901):
        assert f"ufw allow from 10.0.0.5 proto tcp to any port {port}" in desktop
    assert "systemctl restart xrdp registrar-vnc" in desktop


def test_desktop_without_a_source_opens_no_port():
    assert "ufw allow" not in render_cloud_init(username="op", ssh_public_key=KEY, desktop=True)


def test_desktop_password_is_made_on_the_box_after_the_firewall_is_up():
    first, second = (render_cloud_init(username="op", ssh_public_key=KEY, desktop=True) for _ in range(2))
    assert first == second  # a rendered password would differ, or be the same on every box
    assert "/dev/urandom" in first
    assert "ssh_pwauth: false" in first
    assert first.index("ufw --force enable") < first.index("/dev/urandom") < first.index("chpasswd")


def test_the_default_user_can_be_created_next_to_the_distribution_group_of_that_name():
    """Debian and Ubuntu ship a group "operator": useradd fails unless the primary group is named."""
    assert "    primary_group: operator\n" in render_cloud_init(username="operator", ssh_public_key=KEY)


def test_files_in_the_home_directory_wait_for_the_user():
    """write_files runs before the user exists. Without defer, root owns the home and the chown fails."""
    rendered = render_cloud_init(username="op", ssh_public_key=KEY, desktop=True)
    entries = rendered.split("write_files:")[1].split("runcmd:")[0].split("  - path: ")[1:]
    home = [e for e in entries if e.startswith("/home/")]
    assert len(home) == 2
    assert all("    defer: true\n" in e for e in home)


def test_the_first_login_is_a_prompt_and_not_the_theme_wizard():
    """The operator's first login is the one that reads the desktop password."""
    rendered = render_cloud_init(username="op", ssh_public_key=KEY)
    assert "POWERLEVEL9K_DISABLE_CONFIGURATION_WIZARD=true" in rendered


# ── Windows user data ───────────────────────────────────────────────────────────────────────────────


def test_windows_user_data_creates_the_user_with_the_key_and_opens_rdp_to_the_source_only():
    script = render_windows_user_data(username="op", ssh_public_key=KEY, guacd_source="10.0.0.5/32")
    assert script.startswith("<powershell>\n") and script.endswith("</powershell>\n")
    assert "New-LocalUser -Name 'op'" in script
    assert f"administrators_authorized_keys\"\nSet-Content -Path $keys -Value '{KEY}'" in script
    assert "-LocalPort 22,80,443,3389 -RemoteAddress '10.0.0.5/32'" in script
    # the built-in rules admit any address, and OpenSSH adds one when it is installed
    closes = [i for i, line in enumerate(script.splitlines()) if "Disable-NetFirewallRule" in line]
    installs = next(i for i, line in enumerate(script.splitlines()) if "Add-WindowsCapability" in line)
    assert closes[0] < installs < closes[1]


@pytest.mark.parametrize("source", [None, "", "guacd.example.com", "10.0.0.5' ; calc '", "0.0.0.0/0 x"])
def test_windows_firewall_is_fail_closed_without_an_address(source):
    script = render_windows_user_data(username="op", ssh_public_key=KEY, guacd_source=source)
    assert "New-NetFirewallRule" not in script
    assert "DefaultInboundAction Block" in script


def test_windows_user_data_takes_no_injection_and_keeps_account_names_legal():
    script = render_windows_user_data(
        username="op'; calc; 'abcdefghijklmnopqrstuvwxyz", ssh_public_key=f"{KEY} '; calc; '\n</powershell>")
    assert "calc;" not in script
    name = script.split("New-LocalUser -Name '")[1].split("'")[0]
    assert len(name) == 20
    assert script.count("</powershell>") == 1


# ── OS images ───────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("slug, expected", [
    ("ubuntu-lts", "Ubuntu 24.04 (LTS) x64"),
    ("debian", "Debian 13 x64"),
    ("kali", "my kali-linux-2026.4 import"),
    ("windows-server", "Windows 2022 Standard x64"),
])
def test_os_name_finds_the_newest_image_of_that_system(slug, expected):
    names = [
        "Ubuntu 22.04 (LTS) x64", "Ubuntu 24.04 (LTS) x64", "Ubuntu 25.04 x64", "Ubuntu 24.10 x64",
        "Ubuntu 26.10 x64", "WordPress on Ubuntu 26.04", "Debian 9 x64", "Debian 13 x64", "Debian 12 x64",
        "kali-linux-2025.1", "my kali-linux-2026.4 import",
        "Windows 2019 Standard x64", "Windows 2022 Standard x64", "Windows Core 2025 Standard x64",
    ]
    assert match_os_image(slug, names) == expected


def test_os_name_finds_nothing_where_the_provider_has_nothing():
    assert all(match_os_image(slug, names) is None for slug in OS_IMAGES for names in ([], ["Fedora 42"]))


def test_windows_is_known_by_name_or_by_the_callers_word():
    assert is_windows({"image": "windows-server"}) and is_windows({"image": "ami-1", "is_windows": True})
    assert not is_windows({"image": "kali"}) and not is_windows({})


class _Recorder:
    """A libcloud driver that holds images and records ``create_node``."""

    def __init__(self, signature, images):
        self._signature, self._images = signature, images
        self.call = None

    def list_sizes(self):
        return [drivers.CatalogOption("s", "s")]

    list_locations = list_sizes

    def list_images(self):
        return self._images

    def create_node(self, **kw):
        self._signature.bind(None, **kw)  # raises TypeError on a name the real driver does not have
        self.call = kw
        return type("N", (), {"id": "1", "name": kw["name"], "public_ips": [], "state": "pending"})


class _Image:
    def __init__(self, id, name, **extra):
        self.id, self.name, self.extra = id, name, extra


def _libcloud(monkeypatch, provider, images):
    from libcloud.compute.drivers.digitalocean import DigitalOcean_v2_NodeDriver
    from libcloud.compute.drivers.ec2 import EC2NodeDriver
    from libcloud.compute.drivers.vultr import VultrNodeDriverV2

    real = {"digitalocean": DigitalOcean_v2_NodeDriver, "aws": EC2NodeDriver, "vultr": VultrNodeDriverV2}
    recorder = _Recorder(inspect.signature(real[provider].create_node), images)
    monkeypatch.setattr(drivers, "_lc_compute_driver", lambda name: lambda *a, **kw: recorder)
    return get_compute(provider), recorder


@pytest.mark.parametrize("provider", ["digitalocean", "vultr"])
def test_the_installed_libcloud_accepts_how_its_driver_is_built(provider):
    """Against the real class, no network: a fake took a provider name and a secret libcloud refuses."""
    assert get_compute(provider, secrets={f"{provider}_key": "token"}).name == provider


# DigitalOcean's ids are numbers and its names leave the distribution out.
DO_IMAGES = [
    _Image("101", "24.04 (LTS) x64", distribution="Ubuntu", public=True, slug="ubuntu-24-04-x64"),
    _Image("102", "WordPress on Ubuntu 22.04", distribution="Ubuntu", public=True, slug="wordpress"),
    _Image("103", "22.04 (LTS) x64", distribution="Ubuntu", public=True, slug="ubuntu-22-04-x64"),
    _Image("104", "12 x64", distribution="Debian", public=True, slug="debian-12-x64"),
    _Image("105", "kali-2026.4", distribution="Unknown", public=False, type="custom", slug=None),
]


@pytest.mark.parametrize("image, expected", [
    ("ubuntu-lts", "101"), ("debian", "104"), ("kali", "105"),  # by OS name
    ("104", "104"), ("debian-12-x64", "104"),                   # the provider's own id and slug
    (None, "103"),                                              # the default: Ubuntu 22.04
])
def test_digitalocean_boots_the_image_that_was_asked_for(monkeypatch, image, expected):
    driver, recorder = _libcloud(monkeypatch, "digitalocean", DO_IMAGES)
    driver.create_node(name="edge", image=image, user_data="#cloud-config\n", tags=["eng-1"])
    assert recorder.call["image"].id == expected
    assert recorder.call["ex_create_attr"] == {"tags": ["eng-1"]}


def test_vultr_boots_windows_with_its_user_data(monkeypatch):
    driver, recorder = _libcloud(monkeypatch, "vultr", [_Image("1", "Windows 2022 Standard x64")])
    driver.create_node(name="dc", image="windows-server", user_data="<powershell>", tags=["eng-1"])
    assert recorder.call["image"].id == "1"
    assert (recorder.call["ex_userdata"], recorder.call["ex_tag"]) == ("<powershell>", "eng-1")


def _do_image(id, name, distribution, kind, *, public=False, slug=None):
    """One image as DigitalOcean's API lists it."""
    return {"id": id, "name": name, "distribution": distribution, "type": kind, "public": public,
            "slug": slug, "regions": ["nyc1"], "min_disk_size": 25, "created_at": "2026-01-01T00:00:00Z"}


# Disks of boxes the account runs. Each would win: by its version, by the same name, or by standing first.
DO_DISKS = [
    _do_image(900, "ubuntu-22-04-client-a", "Ubuntu", "snapshot"),
    _do_image(901, "debian-20260101-client-a", "Debian", "snapshot"),
    _do_image(902, "kali-2099.1-client-a", "Unknown OS", "backup"),
    _do_image(903, "24.04 (LTS) x64", "Ubuntu", "snapshot"),
    _do_image(904, "windows-2025-client-a", "Unknown OS", "snapshot"),
    _do_image(905, "debian-20270101", "Debian", "a type nobody knows"),
]
DO_STOCK = [
    _do_image(201, "24.04 (LTS) x64", "Ubuntu", "base", public=True, slug="ubuntu-24-04-x64"),
    _do_image(202, "22.04 (LTS) x64", "Ubuntu", "snapshot", public=True, slug="ubuntu-22-04-x64"),
    _do_image(203, "12 x64", "Debian", "base", public=True, slug="debian-12-x64"),
    _do_image(204, "kali-2026.4", "Unknown OS", "custom"),
    _do_image(205, "debian-20260202-hardened", "Debian", "custom"),
]


@pytest.fixture
def digitalocean(monkeypatch):
    """The real libcloud driver on the API's own answer: libcloud leaves the image type out."""
    def _driver(listing):
        driver = get_compute("digitalocean", secrets={"digitalocean_key": "token"})
        do, booted = driver._driver, []
        monkeypatch.setattr(do, "_paginated_request", lambda url, key: listing)
        for catalog in ("list_sizes", "list_locations"):
            monkeypatch.setattr(do, catalog, lambda: [CatalogOption("s", "s")])

        def create_node(**kw):
            booted.append(kw["image"].id)
            return type("N", (), {"id": "1", "name": kw["name"], "public_ips": [], "state": "pending"})

        monkeypatch.setattr(do, "create_node", create_node)
        return driver, booted

    return _driver


@pytest.mark.parametrize("image, expected", [
    ("ubuntu-lts", "201"), ("debian", "203"), ("kali", "204"),  # by OS name
    (None, "202"),                                              # the default
    ("debian-", "205"), ("ubuntu-22-04-x64", "202"),            # by a part of the name, by slug
    ("205", "205"),                                             # an imported image by its id
])
@pytest.mark.parametrize("order", [1, -1])
def test_digitalocean_never_boots_the_disk_of_another_box(digitalocean, image, expected, order):
    driver, booted = digitalocean((DO_DISKS + DO_STOCK)[::order])
    driver.create_node(name="edge", image=image)
    assert booted == [expected]


@pytest.mark.parametrize("image", [
    "ubuntu-lts", "debian", "kali", "windows-server", None, "client-a", "901", "902"])
def test_an_account_with_only_disks_of_boxes_has_no_image(digitalocean, image):
    driver, booted = digitalocean(DO_DISKS)
    with pytest.raises(ValueError, match="has no image"):
        driver.create_node(name="edge", image=image)
    assert booted == []


def test_the_form_does_not_offer_the_disk_of_another_box(digitalocean):
    driver, _ = digitalocean(DO_DISKS + DO_STOCK)
    assert [o.id for o in driver.list_images()] == ["201", "202", "203", "204", "205"]


@pytest.mark.parametrize("image", ["windows-server", "no-such-image"])
def test_a_missing_image_is_an_error_and_boots_nothing(monkeypatch, image):
    driver, recorder = _libcloud(monkeypatch, "digitalocean", DO_IMAGES)
    with pytest.raises(ValueError, match="has no image"):
        driver.create_node(name="edge", image=image)
    assert recorder.call is None


@pytest.mark.parametrize("image", ["kali", "Kali Ubuntu", None])
def test_aws_never_picks_an_ami_by_its_name(monkeypatch, image):
    driver, recorder = _libcloud(monkeypatch, "aws", [_Image("ami-evil", "Kali Ubuntu 22.04")])
    with pytest.raises(ValueError, match="existing AMI"):
        driver.create_node(name="edge", image=image)
    assert recorder.call is None


# ── provisioning through the form ───────────────────────────────────────────────────────────────────


@pytest.fixture
def created(monkeypatch):
    """Every ``create_node`` the null driver got."""
    calls: list[dict] = []
    original = NullCompute.create_node

    def record(self, **kw):
        calls.append(kw)
        return original(self, **kw)

    monkeypatch.setattr(NullCompute, "create_node", record)
    return calls


def _submit(client, **fields):
    return client.post("/registrar/provision", data={
        "name": "edge", "provider": "null", "username": "op", "ssh_public_key": KEY, **fields})


@pytest.mark.parametrize("image", list(OS_IMAGES))
def test_provision_from_each_os_image(client, created, session_factory, image):
    assert _submit(client, image=image).status_code == 302
    assert created[0]["image"] == image
    windows = image == "windows-server"
    assert created[0]["user_data"].startswith("<powershell>" if windows else "#cloud-config")
    assert KEY in created[0]["user_data"]
    with session_factory() as db:
        assert db.scalars(select(Server)).one().state is ServerState.active


def test_form_desktop_reaches_the_box_on_linux_and_is_moot_on_windows(client, created):
    _submit(client, image="debian", desktop="1")
    _submit(client, image="debian")
    _submit(client, image="windows-server", desktop="1")
    assert ["xfce4" in c["user_data"] for c in created] == [True, False, False]


def test_form_knows_windows_behind_a_numeric_image_id(client, created, monkeypatch):
    monkeypatch.setattr(service, "_catalog_cache", {})
    monkeypatch.setattr(NullCompute, "list_images",
                        lambda self: [CatalogOption("501", "Windows 2022 Standard x64")])
    _submit(client, image="501")
    assert created[0]["user_data"].startswith("<powershell>")


def test_form_offers_only_the_systems_the_provider_has(client, monkeypatch):
    monkeypatch.setattr(service, "_catalog_cache", {})
    monkeypatch.setattr(NullCompute, "list_images", lambda self: [CatalogOption("1", "Debian 12 x64")])
    options = {line.split('value="')[1].split('"')[0]: "disabled" in line
               for line in client.get("/registrar/provision?provider=null").text.splitlines()
               for line in line.split("<option")[1:]}
    assert {slug: options[slug] for slug in OS_IMAGES} == {
        "ubuntu-lts": True, "debian": False, "kali": True, "windows-server": True}


def test_form_keeps_the_desktop_choice_when_it_is_refused(app, client):
    install_setting(app, fw_relay_host="203.0.113.1")
    page = _submit(client, desktop="1", ssh_public_key="")
    assert page.status_code == 400
    assert 'id="pv-desktop" value="1" style="accent-color:#37c9d6" checked' in page.text
    assert "<td>5901</td>" in page.text  # and the firewall preview shows it


def test_desktop_ports_open_to_known_sources_only():
    rules = compose_firewall_rules(relay_ip="10.1.1.1", desktop=True)
    assert {(r["port"], r["source"]) for r in rules if r["direction"] == "inbound"} == {
        (port, "10.1.1.1") for port in (22, 80, 443, 3389, 5901)}
    assert not [r for r in compose_firewall_rules(relay_ip=None, desktop=True) if r["direction"] == "inbound"]


# ── guacd: framing and handshake ────────────────────────────────────────────────────────────────────


def test_framing_counts_characters_not_bytes():
    assert encode("pässwörd€") == "9.pässwörd€;"
    assert decode("1.a,0.;3.b;c;2.x") == ([("a", ""), ("b;c",)], "2.x")
    assert decode("") == ([], "")


@pytest.mark.parametrize("text", ["x.a;", "1.ab;"])
def test_framing_refuses_what_is_not_the_protocol(text):
    with pytest.raises(GuacdError):
        decode(text)


class FakeGuacd:
    """guacd's side of a socket pair: answers ``select`` with ``args`` and records what it is sent."""

    def __init__(self, names, *, answer: str | None = None):
        self.ours, self._theirs = socket.socketpair()
        self.ours.settimeout(5)
        self._theirs.settimeout(5)
        self._answer = encode("args", *names) if answer is None else answer
        self.got: list[tuple[str, ...]] = []
        self.after: list = []  # bytes, or a callable that returns them: sent once the connection is open
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def opener(self, address, timeout):
        self.address = address
        return self.ours

    def _run(self):
        rest = ""
        while data := self._theirs.recv(65536):
            got, rest = decode(rest + data.decode())
            for instruction in got:
                self.got.append(instruction)
                if instruction[0] == "select":
                    for byte in self._answer.encode():  # as badly split as TCP can
                        self._theirs.sendall(bytes([byte]))
                    if not self._answer:
                        self._theirs.close()
                        return
                elif instruction[0] == "connect":
                    for piece in self.after:
                        self._theirs.sendall(piece() if callable(piece) else piece)
                elif instruction[0] == "disconnect":
                    self._theirs.close()
                    return


def test_handshake_sends_the_values_guacd_asks_for_in_its_order():
    guacd = FakeGuacd(["VERSION_1_5_0", "port", "hostname", "drive-path", "password"])
    link = GuacdSocket("h", 1, opener=guacd.opener)
    link.open("rdp", {"hostname": "203.0.113.10", "port": "3389", "password": "p€", "unasked": "x"},
              width=1280, height=800, dpi=96)
    link.send(encode("disconnect"))
    guacd.thread.join(5)
    assert guacd.got[0] == ("select", "rdp")
    assert ("size", "1280", "800", "96") in guacd.got
    assert guacd.got[-2] == ("connect", "VERSION_1_1_0", "3389", "203.0.113.10", "", "p€")


@pytest.mark.parametrize("answer", ["", encode("error", "no such protocol", "519")])
def test_handshake_fails_when_guacd_gives_no_args(answer):
    link = GuacdSocket("h", 1, opener=FakeGuacd([], answer=answer).opener)
    with pytest.raises(GuacdError):
        link.open("rdp", {}, width=1, height=1, dpi=96)
    link.close()


def test_connect_params_per_protocol():
    creds = {"hostname": "203.0.113.10", "username": "op", "password": "pw"}
    ssh = connect_params("ssh", **creds, private_key="")
    assert (ssh["port"], ssh["password"]) == ("22", "pw")
    keyed = connect_params("ssh", **creds, private_key="KEY")
    assert (keyed["private-key"], keyed["passphrase"]) == ("KEY", "pw") and "password" not in keyed
    rdp = connect_params("rdp", **creds, private_key="KEY")
    assert (rdp["port"], rdp["resize-method"]) == ("3389", "display-update") and "KEY" not in rdp.values()
    assert connect_params("vnc", **creds, private_key="")["port"] == "5901"


# ── the WebSocket bridge ────────────────────────────────────────────────────────────────────────────


class FakeBrowser:
    """The flask-sock socket: plays ``messages``, then closes once ``until`` text has arrived."""

    mode = "werkzeug"

    def __init__(self, *messages, until=""):
        self._messages, self._until = list(messages), until
        self.sent, self.closed = "", False
        self._arrived = threading.Event()
        self.sock = socket.socket()

    def receive(self, timeout=None):
        if self.closed:
            raise ConnectionClosed()
        if self._messages:
            message = self._messages.pop(0)
            return message() if callable(message) else message
        if self._until and not self._arrived.wait(timeout):
            return None
        self.closed = True
        raise ConnectionClosed()

    def send(self, data):
        if self.closed:
            raise ConnectionClosed()
        self.sent += data
        if self._until and self._until in self.sent:
            self._arrived.set()

    def close(self, *a, **k):
        self.closed = True
        self._arrived.set()


OPENING = json.dumps({"username": "op", "password": "S3CRET", "private_key": "", "width": 1001,
                      "height": 99999, "dpi": "x", "drive-path": "/etc"})


@pytest.fixture
def server_id(session_factory):
    with session_factory() as db:
        server = Server(kind=ServerKind.transient, name="edge", engagement_id=uuid.uuid4(),
                        ip="203.0.113.10")
        db.add(server)
        db.commit()
        return server.id


def _open(app, monkeypatch, browser, server_id, protocol="rdp", origin="http://localhost"):
    monkeypatch.setattr("flask_sock.Server", lambda environ, **kw: browser)
    headers = {"Origin": origin} if origin else {}
    with app.test_request_context(f"/registrar/ws/{protocol}/{server_id}", headers=headers):
        assert app.preprocess_request() is None  # the host's gates, which run before any view
        app.view_functions[f"registrar_{protocol}_ws"](server_id=server_id)


def _use(monkeypatch, guacd):
    monkeypatch.setattr(tunnel, "GuacdSocket", lambda h, p: GuacdSocket(h, p, opener=guacd.opener))


@pytest.mark.parametrize("protocol, port", [("ssh", "22"), ("rdp", "3389"), ("vnc", "5901")])
def test_a_session_runs_the_same_way_over_each_protocol(
        app, monkeypatch, session_factory, audit_log, server_id, protocol, port):
    guacd = FakeGuacd(["hostname", "port", "password", "drive-path"])
    picture = encode("png", "zażółć").encode()
    guacd.after = [picture[:9], picture[9:]]  # splits a character in two
    _use(monkeypatch, guacd)
    browser = FakeBrowser(OPENING, encode("key", "97", "1"), until=picture.decode())
    _open(app, monkeypatch, browser, server_id, protocol)
    guacd.thread.join(5)
    assert guacd.got[0] == ("select", protocol)
    assert ("size", "1001", "8192", "96") in guacd.got  # the window, within bounds
    # the address is the server's, and a parameter the browser slips in goes nowhere
    assert ("connect", "203.0.113.10", port, "S3CRET", "") in guacd.got
    assert ("key", "97", "1") in guacd.got
    assert browser.sent == picture.decode() and browser.closed
    with session_factory() as db:
        rows = db.scalars(select(AuditRecord).order_by(AuditRecord.id)).all()
    assert [(r.verb, r.result) for r in rows] == [("connect", "open"), ("connect", "close")]
    assert all(r.detail == f"server={server_id} proto={protocol}" for r in rows)
    assert "S3CRET" not in str(audit_log.events)


def test_the_session_ends_when_guacd_ends_it(app, monkeypatch, server_id):
    guacd = FakeGuacd([])
    _use(monkeypatch, guacd)
    browser = FakeBrowser(OPENING, encode("disconnect"), until="never")
    _open(app, monkeypatch, browser, server_id)
    guacd.thread.join(5)
    assert not guacd.thread.is_alive() and browser.closed


@pytest.fixture
def host(app, hooks, monkeypatch, session_factory, server_id):
    """A host that resolves the principal once per request, as lotek does, and what may change meanwhile."""
    live = {"operates": True, "sees": True, "gate": lambda: None}

    @app.before_request
    def gate():
        g.rights = dict(live)
        return live["gate"]()

    with session_factory() as db:
        engagement = db.get(Server, server_id).engagement_ids[0]
    hooks["can_operate_on"] = lambda eid: g.rights["operates"]
    hooks["visible_engagement_ids"] = lambda: {engagement} if g.rights["sees"] else set()

    def change(what):
        if what == "destroyed":
            with session_factory() as db:
                db.get(Server, server_id).state = ServerState.destroyed
                db.commit()
        elif callable(what):
            live["gate"] = what
        else:
            live[what] = False

    return change


def _host_is_down():
    raise OSError("down")


CHANGES = {
    "read-only": "operates", "off the engagement": "sees", "server destroyed": "destroyed",
    "signed out": lambda: redirect("/login"), "forbidden": lambda: abort(403), "host down": _host_is_down,
}


@pytest.mark.parametrize("change", CHANGES.values(), ids=CHANGES.keys())
def test_a_running_session_takes_no_more_input_once_access_ends(app, monkeypatch, host, server_id, change):
    guacd = FakeGuacd([])
    _use(monkeypatch, guacd)

    def key_after_the_change():
        host(change)
        return encode("key", "98", "1")

    browser = FakeBrowser(OPENING, encode("key", "97", "1"), key_after_the_change, until="never")
    _open(app, monkeypatch, browser, server_id)
    guacd.thread.join(5)
    assert not guacd.thread.is_alive() and browser.closed
    assert ("key", "97", "1") in guacd.got and ("key", "98", "1") not in guacd.got


@pytest.mark.parametrize("change", CHANGES.values(), ids=CHANGES.keys())
def test_a_running_session_shows_nothing_more_once_access_ends(app, monkeypatch, host, server_id, change):
    monkeypatch.setattr(tunnel, "_ACCESS_INTERVAL", 0)
    guacd = FakeGuacd([])

    def picture_after_the_change():
        host(change)
        return encode("png", "late").encode()

    guacd.after = [picture_after_the_change]
    _use(monkeypatch, guacd)
    browser = FakeBrowser(OPENING, until="late")
    _open(app, monkeypatch, browser, server_id)
    assert browser.sent == "" and browser.closed


def test_an_idle_session_ends_when_access_does(app, monkeypatch, session_factory, host, server_id):
    monkeypatch.setattr(tunnel, "_ACCESS_INTERVAL", 0)
    guacd = FakeGuacd([])
    _use(monkeypatch, guacd)
    waited = []
    # a message of None: nothing was typed until the timeout
    browser = FakeBrowser(OPENING, lambda: host("operates"), lambda: waited.append("on"), until="never")
    _open(app, monkeypatch, browser, server_id)
    guacd.thread.join(5)
    assert not guacd.thread.is_alive() and browser.closed and not waited
    with session_factory() as db:
        rows = db.scalars(select(AuditRecord).order_by(AuditRecord.id)).all()
    assert [r.result for r in rows] == ["open", "close"]


@pytest.mark.parametrize("message", [
    encode("mouse", "5", "5", "1"), encode("size", "800", "600"), encode("clipboard", "0", "text/plain"),
    encode("blob", "0", "cm0="), encode("sync", "1") + encode("key", "98", "1"),
], ids=["mouse", "size", "clipboard", "stream", "key behind a sync"])
def test_nothing_that_drives_the_box_passes_on_an_old_answer(app, monkeypatch, host, server_id, message):
    guacd = FakeGuacd([])
    _use(monkeypatch, guacd)

    def after_the_change():
        host("operates")
        return message

    browser = FakeBrowser(OPENING, encode("key", "97", "1"), after_the_change, until="never")
    _open(app, monkeypatch, browser, server_id)
    guacd.thread.join(5)
    assert not guacd.thread.is_alive() and browser.closed
    assert guacd.got[-1] == ("key", "97", "1")


def test_messages_that_drive_nothing_do_not_ask_each_time(app, monkeypatch, host, server_id):
    monkeypatch.setattr(tunnel, "_ACCESS_INTERVAL", 60)
    guacd = FakeGuacd([])
    _use(monkeypatch, guacd)
    asked = []
    monkeypatch.setattr(tunnel._LiveAccess, "_ask", lambda self: asked.append(1) or True)
    browser = FakeBrowser(OPENING, encode("sync", "1"), encode("nop"), encode("sync", "2"))
    _open(app, monkeypatch, browser, server_id)
    guacd.thread.join(5)
    assert guacd.got[-3:] == [("sync", "1"), ("nop",), ("sync", "2")] and len(asked) == 1


@pytest.mark.parametrize("message", ["3.key,2.98,1.1", "3.key,2.98,1.1,10.", "key", "9" * 5000 + ".x;"],
                         ids=["no end", "open element", "no length", "endless length"])
def test_a_message_that_is_not_whole_instructions_ends_the_session(app, monkeypatch, server_id, message):
    """The rest could come in a message that looks harmless, and complete a key on an old answer."""
    guacd = FakeGuacd([])
    _use(monkeypatch, guacd)
    browser = FakeBrowser(OPENING, encode("key", "97", "1"), message, encode("sync", "1"), until="never")
    _open(app, monkeypatch, browser, server_id)
    guacd.thread.join(5)
    assert not guacd.thread.is_alive() and browser.closed
    assert guacd.got[-1] == ("key", "97", "1")


def test_no_session_opens_when_access_ends_before_the_credentials_come(
        app, monkeypatch, session_factory, host, server_id):
    monkeypatch.setattr(tunnel, "GuacdSocket", _no_guacd)

    def opening_after_the_change():
        host("operates")
        return OPENING

    browser = FakeBrowser(opening_after_the_change)
    _open(app, monkeypatch, browser, server_id)
    assert browser.closed and browser.sent == ""
    with session_factory() as db:
        assert db.scalars(select(AuditRecord)).all() == []


def test_an_idle_session_asks_at_most_once_per_interval(app, monkeypatch, host, server_id):
    monkeypatch.setattr(tunnel, "_ACCESS_INTERVAL", 60)
    asked = []
    with app.test_request_context("/"):
        access = tunnel._LiveAccess(server_id)
        monkeypatch.setattr(access, "_ask", lambda: asked.append(1) or True)
        assert access.holds() and access.holds()
    assert len(asked) == 1


def _no_guacd(*a, **k):
    raise AssertionError("reached guacd")


@pytest.mark.parametrize("origin", [None, "null", "https://evil.example", "https://localhost"])
def test_another_site_cannot_open_a_session(app, monkeypatch, server_id, origin):
    monkeypatch.setattr(tunnel, "GuacdSocket", _no_guacd)
    browser = FakeBrowser(OPENING)
    _open(app, monkeypatch, browser, server_id, origin=origin)
    assert browser.closed and browser.sent == ""


def test_a_shared_server_opens_for_an_operator_on_any_of_its_engagements(
        app, client, hooks, monkeypatch, session_factory, server_id):
    with session_factory() as db:
        server = db.get(Server, server_id)
        first, second = server.engagement_ids[0], uuid.uuid4()
        server.engagement_ids.append(second)
        db.commit()
    hooks["visible_engagement_ids"] = {first, second}
    page = f"/registrar/server/{server_id}/rdp"
    for operates_on, status in ((first, 200), (second, 200), (uuid.uuid4(), 404)):
        hooks["can_operate_on"] = lambda eid, mine=operates_on: eid == mine
        assert client.get(page).status_code == status
        assert (page in client.get("/registrar/").text) is (status == 200)


def test_a_read_only_member_sees_the_server_but_gets_no_session(app, client, hooks, monkeypatch, server_id):
    hooks["can_operate_on"] = lambda eid: False
    monkeypatch.setattr(tunnel, "GuacdSocket", _no_guacd)
    browser = FakeBrowser(OPENING)
    _open(app, monkeypatch, browser, server_id)
    assert browser.closed and browser.sent == ""
    assert client.get(f"/registrar/server/{server_id}/rdp").status_code == 404
    dashboard = client.get("/registrar/").text
    assert "edge" in dashboard and f"/server/{server_id}/" not in dashboard


@pytest.mark.parametrize("first", [None, b"{}", "not json", "[]", "x" * 70_000])
def test_a_bad_first_message_is_answered_and_closed(app, monkeypatch, server_id, first):
    monkeypatch.setattr(tunnel, "GuacdSocket", _no_guacd)
    browser = FakeBrowser(first)
    _open(app, monkeypatch, browser, server_id)
    assert decode(browser.sent)[0][0][0] == "error" and browser.closed


def test_an_unreachable_guacd_is_told_to_the_browser_and_audited(
        app, monkeypatch, session_factory, server_id):
    def refused(*a, **k):
        raise ConnectionRefusedError

    monkeypatch.setattr(tunnel, "GuacdSocket", refused)
    browser = FakeBrowser(OPENING)
    _open(app, monkeypatch, browser, server_id)
    assert decode(browser.sent)[0] == [("error", "guacd is not reachable", "515")]
    with session_factory() as db:
        rows = db.scalars(select(AuditRecord).order_by(AuditRecord.id)).all()
    assert [r.result for r in rows] == ["open", "close"]


def test_a_send_is_whole_even_when_the_socket_takes_it_in_pieces():
    class Slow:
        out = b""

        def send(self, data):
            self.out += data[:3]
            return 3

        def sendall(self, data):
            while data:
                data = data[self.send(data):]

        def recv(self, size):
            return b"in"

    slow = Slow()
    whole = tunnel._WholeSends(slow)
    assert whole.send(b"0123456789") == 10
    assert slow.out == b"0123456789" and whole.recv(1) == b"in"


# ── the page ────────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("protocol", ["ssh", "rdp", "vnc"])
def test_each_protocol_has_a_page_with_a_canvas_popout_and_fullscreen(client, server_id, protocol):
    page = client.get(f"/registrar/server/{server_id}/{protocol}").text
    assert f'data-ws="/registrar/ws/{protocol}/{server_id}"' in page
    for part in ("rs-screen", "Pop out", "Fullscreen", "session.js", "guacamole-common"):
        assert part in page
    assert ("private_key" in page) is (protocol == "ssh")
    assert "-----" not in page  # a PEM header, even as a hint, reads as a leaked key to secret scanners
    assert "Pop out" not in client.get(f"/registrar/server/{server_id}/{protocol}?popout=1").text
    assert f"/registrar/server/{server_id}/{protocol}" in client.get("/registrar/").text


def test_the_page_knows_no_other_protocol_and_serves_its_scripts(client, server_id):
    assert client.get(f"/registrar/server/{server_id}/telnet").status_code == 404
    for name in ("session.js", "vendor/guacamole-common-1.6.0.min.js"):
        assert client.get(f"/registrar/static/{name}").status_code == 200


def test_a_destroyed_server_offers_no_session(client, session_factory, server_id):
    with session_factory() as db:
        db.get(Server, server_id).state = ServerState.destroyed
        db.commit()
    assert f"/server/{server_id}/" not in client.get("/registrar/").text
    assert client.get(f"/registrar/server/{server_id}/ssh").status_code == 404


def _addressless(session_factory):
    with session_factory() as db:
        server = Server(kind=ServerKind.transient, name="new", provider="null", provider_ref="n-1",
                        state=ServerState.active)
        db.add(server)
        db.commit()
        return server.id


def test_the_page_fetches_the_address_the_provider_gave_after_boot(client, session_factory, monkeypatch):
    monkeypatch.setattr(NullCompute, "list_nodes", lambda self: [
        NodeInfo("other", "x", ip="203.0.113.1"), NodeInfo("n-1", "new", ip="203.0.113.77")])
    server_id = _addressless(session_factory)
    assert "203.0.113.77" in client.get(f"/registrar/server/{server_id}/ssh").text
    with session_factory() as db:
        assert db.get(Server, server_id).ip == "203.0.113.77"


def test_the_page_stands_while_the_provider_has_no_address_or_is_down(client, session_factory, monkeypatch):
    server_id = _addressless(session_factory)
    assert "no address yet" in client.get(f"/registrar/server/{server_id}/ssh").text

    def down(self):
        raise OSError("down")

    monkeypatch.setattr(NullCompute, "list_nodes", down)
    assert client.get(f"/registrar/server/{server_id}/ssh").status_code == 200


# What Vultr answers to a create call, cut to what libcloud reads. The address comes later.
VULTR_NEW = {
    "id": "n-1", "label": "dc", "main_ip": "0.0.0.0", "v6_main_ip": "", "internal_ip": "",
    "plan": "vc2-1c-1gb", "os_id": 1, "os": "Windows", "region": "ams", "ram": 1, "disk": 1, "vcpu_count": 1,
    "date_created": "", "netmask_v4": "", "gateway_v4": "0.0.0.0", "v6_network": "", "v6_network_size": 0,
    "app_id": 0, "image_id": "", "features": [], "tag": "", "allowed_bandwidth": 1, "firewall_group_id": "",
    "status": "pending", "power_status": "running", "server_status": "none",
}


@pytest.mark.parametrize("placeholder", ["0.0.0.0", "::", ""])
def test_a_placeholder_is_no_address(app, client, session_factory, monkeypatch, placeholder):
    """Vultr says 0.0.0.0 until it assigns an address. guacd would connect to its own host."""
    driver = get_compute("vultr", secrets={"vultr_key": "token"})
    vultr, answer = driver._driver, VULTR_NEW | {"main_ip": placeholder}
    for catalog in ("list_sizes", "list_locations", "list_images"):
        monkeypatch.setattr(vultr, catalog, lambda: [_Image("1", "Windows 2022 Standard x64")])
    monkeypatch.setattr(vultr, "create_node", lambda **kw: vultr._to_node(answer))
    monkeypatch.setattr(vultr, "list_nodes", lambda: [vultr._to_node(answer)])
    monkeypatch.setattr(vultr, "reboot_node", lambda node: True)
    monkeypatch.setattr(service, "get_compute", lambda *a, **kw: driver)

    def run(verb, **args):
        with session_factory() as db:
            service.execute_self_serve(db, verb=verb, provider="vultr", args=args, is_interactive=True,
                                       can_write=True, is_admin=True)
            server = db.scalars(select(Server)).one()
            return server.id, server.ip

    server_id, ip = run("create_node", name="dc", image="windows-server")
    assert ip is None
    page = f"/registrar/server/{server_id}/rdp"
    assert "no address yet" in client.get(page).text  # the provider still lists the placeholder
    monkeypatch.setattr(tunnel, "GuacdSocket", _no_guacd)
    browser = FakeBrowser(OPENING)
    _open(app, monkeypatch, browser, server_id)
    assert decode(browser.sent)[0] == [("error", "the server has no address yet", "519")]
    answer["main_ip"] = "203.0.113.77"
    assert "203.0.113.77" in client.get(page).text
    answer["main_ip"] = placeholder
    assert run("restart_node", provider_ref="n-1") == (server_id, "203.0.113.77")
