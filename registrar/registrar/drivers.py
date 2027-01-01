"""Provider-driver abstraction — pluggable compute, DNS, and SMS backends.

A driver is an ABC; concrete backends implement it. The MVP ships one **in-memory** backend per axis
(``null``) so the whole gate/audit/staging machinery is exercised without any egress or credentials.

Real backends:
- ``LibcloudCompute``: DigitalOcean, Vultr, AWS, Azure via apache-libcloud (a hard dependency).
- ``IncusCompute``: Incus VMs via the Incus REST API over a Unix socket (no extra dep).
- ``LibcloudDns``: DigitalOcean DNS, GoDaddy, Namecheap via apache-libcloud DNS module.
- ``NameComDns``: name.com REST API (no libcloud driver exists for name.com).

**Effect-locality tiers (B4/INV-EXT-03), not reversibility.** Any verb whose effect is observable
OUTSIDE this instance is ``confirm``-tier and is never agent-autonomous. Read/inventory verbs are
``direct``. The host RESOLVES a verb's tier and fails closed: an unclassified verb is ``confirm``.

Credentials come from the host settings seam first (``secrets=`` on the factory, filled from
``extras['extension_setting']``) and fall back to environment variables for standalone/dev. See each
class's docstring for the exact names. A secret never lands in a row or an audit detail.
"""

from __future__ import annotations

import http.client
import json
import logging
import os
import random
import re
import socket
import time
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from urllib.parse import quote, urlsplit

from registrar.enums import Tier

try:
    from libcloud.compute.providers import get_driver as _lc_compute_driver
    from libcloud.compute.types import Provider as _LC_Compute
    _LIBCLOUD_COMPUTE = True
except ImportError:
    _LIBCLOUD_COMPUTE = False
    _lc_compute_driver = None  # patched in tests when libcloud is absent
    _LC_Compute = None

try:
    from libcloud.dns.providers import get_driver as _lc_dns_driver
    from libcloud.dns.types import Provider as _LC_DNS
    _LIBCLOUD_DNS = True
except ImportError:
    _LIBCLOUD_DNS = False


@dataclass
class NodeInfo:
    provider_ref: str
    name: str
    ip: str | None = None
    state: str = "active"


@dataclass(frozen=True)
class CatalogOption:
    """One selectable option for a provision dropdown: the provider slug the API wants (``id``) plus a
    human label for the picker (``label``)."""
    id: str
    label: str


def _size_label(s) -> str:
    """Human label for a libcloud ``NodeSize`` (defensive — real objects vary by provider, the test fake
    carries only ``id``)."""
    sid = str(getattr(s, "id", "") or getattr(s, "name", "") or "")
    bits = []
    vcpus = (getattr(s, "extra", {}) or {}).get("vcpus")
    if vcpus:
        bits.append(f"{vcpus} vCPU")
    ram = getattr(s, "ram", None)
    if ram:
        bits.append(f"{ram / 1024:g} GB RAM" if ram >= 1024 else f"{ram} MB RAM")
    disk = getattr(s, "disk", None)
    if disk:
        bits.append(f"{disk} GB disk")
    return f"{sid} — {' / '.join(bits)}" if bits else sid


def _region_label(loc) -> str:
    lid = str(getattr(loc, "id", "") or "")
    name = getattr(loc, "name", None)
    return f"{name} ({lid})" if name and name != lid else lid


class ComputeDriver(ABC):
    """Provision/track hosts.

    Read verbs (direct tier): ``list_nodes``, ``get_node``.
    Outward verbs (confirm tier, staged + human-approved): ``create_node``, ``destroy_node``,
    ``start_node``, ``stop_node``, ``restart_node``, ``rotate_ip``, ``upload_ssh_key``,
    ``set_firewall_rules``.
    """

    name = "null"
    VERBS: dict[str, Tier] = {
        "list_nodes": Tier.direct, "get_node": Tier.direct,
        "create_node": Tier.confirm, "destroy_node": Tier.confirm,
        "start_node": Tier.confirm, "stop_node": Tier.confirm, "restart_node": Tier.confirm,
        "rotate_ip": Tier.confirm,
        "upload_ssh_key": Tier.confirm, "set_firewall_rules": Tier.confirm,
    }

    @abstractmethod
    def list_nodes(self) -> list[NodeInfo]: ...
    @abstractmethod
    def create_node(self, *, name: str, size: str = "s-1vcpu-1gb", region: str = "nyc1",
                    ssh_key_ids: list[str] | None = None, image: str | None = None,
                    user_data: str | None = None, tags: list[str] | None = None) -> NodeInfo: ...
    @abstractmethod
    def destroy_node(self, provider_ref: str) -> bool: ...
    @abstractmethod
    def start_node(self, provider_ref: str) -> NodeInfo: ...
    @abstractmethod
    def stop_node(self, provider_ref: str) -> NodeInfo: ...
    @abstractmethod
    def restart_node(self, provider_ref: str) -> NodeInfo: ...
    @abstractmethod
    def upload_ssh_key(self, *, name: str, public_key: str) -> dict: ...
    @abstractmethod
    def set_firewall_rules(self, provider_ref: str, *, rules: list[dict]) -> dict: ...

    def rotate_ip(self, provider_ref: str) -> dict:
        """Give the node a fresh public IPv4 and release the one it replaces.

        Returns ``{"provider_ref", "ip", "old_ip", "released"}``. ``released`` is False when the old
        address is still held. Not abstract: a backend without an IP API stays valid and refuses here.
        """
        raise NotImplementedError(f"public IP rotation is not supported for provider {self.name!r}")

    # Catalog probes for the provision form's dropdowns (slice 3). Default empty so a backend that cannot
    # enumerate (e.g. Incus) simply contributes nothing; the null + libcloud backends override.
    def list_sizes(self) -> list[CatalogOption]:
        return []

    def list_images(self) -> list[CatalogOption]:
        return []

    def list_regions(self) -> list[CatalogOption]:
        return []


def _record_key(rtype, name) -> tuple[str, str]:
    """The one spelling of a record's type and name. An empty name and "@" are both the apex, and DNS ignores
    letter case. Compare by this, or an upsert misses the live record and adds a second one beside it."""
    return str(rtype or "A").upper(), str(name or "@").lower()


class DnsDriver(ABC):
    """Manage DNS. ``upsert_record`` is confirm-tier — a record write takes effect at third-party
    resolvers and is cached for its TTL, so its effect is outward (B4)."""

    name = "null"
    VERBS: dict[str, Tier] = {
        "list_records": Tier.direct,
        "upsert_record": Tier.confirm, "register_domain": Tier.confirm,
        "delete_record": Tier.confirm,
    }

    @abstractmethod
    def list_records(self, domain: str) -> list[dict]: ...
    @abstractmethod
    def upsert_record(self, domain: str, *, rtype: str, name: str, value: str, ttl: int = 300) -> dict: ...
    @abstractmethod
    def register_domain(self, name: str) -> dict: ...
    @abstractmethod
    def delete_record(self, domain: str, record_id: str) -> bool: ...


class SmsDriver(ABC):
    name = "null"
    VERBS: dict[str, Tier] = {"send_sms": Tier.confirm}

    @abstractmethod
    def send_sms(self, *, to: str, body: str) -> dict: ...


# ── null in-memory backends (no egress, no credentials) ─────────────────────────────────────────────

@dataclass
class NullCompute(ComputeDriver):
    name: str = field(default="null")
    _nodes: dict[str, NodeInfo] = field(default_factory=dict)
    _ssh_keys: dict[str, dict] = field(default_factory=dict)

    def list_nodes(self) -> list[NodeInfo]:
        return list(self._nodes.values())

    # Last rendered user_data and last applied firewall, kept in memory so a test can assert the
    # provision path handed cloud-init and the default rule set through. Never persisted.
    last_user_data: str | None = None
    last_tags: list[str] = field(default_factory=list)
    last_firewall: dict = field(default_factory=dict)

    def create_node(self, *, name: str, size: str = "s-1vcpu-1gb", region: str = "nyc1",
                    ssh_key_ids: list[str] | None = None, image: str | None = None,
                    user_data: str | None = None, tags: list[str] | None = None) -> NodeInfo:
        ref = f"null-{uuid.uuid4().hex[:12]}"
        info = NodeInfo(provider_ref=ref, name=name, ip="203.0.113.10", state="active")
        self._nodes[ref] = info
        self.last_user_data = user_data
        self.last_tags = list(tags or [])
        return info

    def destroy_node(self, provider_ref: str) -> bool:
        return self._nodes.pop(provider_ref, None) is not None

    def start_node(self, provider_ref: str) -> NodeInfo:
        n = self._nodes.get(provider_ref)
        if n:
            n.state = "active"
        return n or NodeInfo(provider_ref, "unknown", state="not-found")

    def stop_node(self, provider_ref: str) -> NodeInfo:
        n = self._nodes.get(provider_ref)
        if n:
            n.state = "off"
        return n or NodeInfo(provider_ref, "unknown", state="not-found")

    def restart_node(self, provider_ref: str) -> NodeInfo:
        n = self._nodes.get(provider_ref)
        if n:
            n.state = "active"
        return n or NodeInfo(provider_ref, "unknown", state="not-found")

    def rotate_ip(self, provider_ref: str) -> dict:
        n = self._nodes.get(provider_ref)
        old_ip = n.ip if n else None
        # A different documentation range than create_node uses, so the address always changes.
        ip = f"198.51.100.{random.randint(1, 254)}"
        if n:
            n.ip = ip
        return {"provider_ref": provider_ref, "ip": ip, "old_ip": old_ip, "released": True}

    def upload_ssh_key(self, *, name: str, public_key: str) -> dict:
        key_id = f"null-key-{uuid.uuid4().hex[:8]}"
        self._ssh_keys[key_id] = {"id": key_id, "name": name}
        return {"id": key_id, "name": name}

    def set_firewall_rules(self, provider_ref: str, *, rules: list[dict]) -> dict:
        applied = {"provider_ref": provider_ref, "rules_applied": len(rules), "rules": list(rules)}
        self.last_firewall = applied
        return applied

    # Static, DigitalOcean-shaped catalogs so the provision form is fully usable in dry-run (and so a
    # real-provider probe has a valid fallback when it fails) — the slugs are genuine DO slugs.
    def list_sizes(self) -> list[CatalogOption]:
        return [
            CatalogOption("s-1vcpu-1gb", "s-1vcpu-1gb — 1 vCPU / 1 GB RAM / 25 GB disk"),
            CatalogOption("s-1vcpu-2gb", "s-1vcpu-2gb — 1 vCPU / 2 GB RAM / 50 GB disk"),
            CatalogOption("s-2vcpu-4gb", "s-2vcpu-4gb — 2 vCPU / 4 GB RAM / 80 GB disk"),
            CatalogOption("s-4vcpu-8gb", "s-4vcpu-8gb — 4 vCPU / 8 GB RAM / 160 GB disk"),
        ]

    def list_images(self) -> list[CatalogOption]:
        return [
            CatalogOption("ubuntu-22-04-x64", "Ubuntu 22.04 (LTS) x64"),
            CatalogOption("ubuntu-24-04-x64", "Ubuntu 24.04 (LTS) x64"),
            CatalogOption("debian-12-x64", "Debian 12 x64"),
            CatalogOption("kali", "Kali Linux (marketplace)"),
        ]

    def list_regions(self) -> list[CatalogOption]:
        return [
            CatalogOption("nyc1", "New York 1 (nyc1)"),
            CatalogOption("nyc3", "New York 3 (nyc3)"),
            CatalogOption("sfo3", "San Francisco 3 (sfo3)"),
            CatalogOption("ams3", "Amsterdam 3 (ams3)"),
            CatalogOption("sgp1", "Singapore 1 (sgp1)"),
        ]


@dataclass
class NullDns(DnsDriver):
    name: str = field(default="null")
    _records: list[dict] = field(default_factory=list)

    def list_records(self, domain: str) -> list[dict]:
        return [r for r in self._records if r["domain"] == domain]

    def upsert_record(self, domain: str, *, rtype: str, name: str, value: str, ttl: int = 300) -> dict:
        rtype, name = _record_key(rtype, name)
        rec = {"id": uuid.uuid4().hex[:8], "domain": domain, "rtype": rtype,
               "name": name, "value": value, "ttl": ttl}
        self._records = [r for r in self._records
                         if not (r["domain"] == domain and r["rtype"] == rtype and r["name"] == name)]
        self._records.append(rec)
        return rec

    def register_domain(self, name: str) -> dict:
        return {"domain": name, "registered": True}

    def delete_record(self, domain: str, record_id: str) -> bool:
        before = len(self._records)
        self._records = [r for r in self._records if r.get("id") != record_id]
        return len(self._records) < before


@dataclass
class NullSms(SmsDriver):
    name: str = field(default="null")
    sent: list[dict] = field(default_factory=list)

    def send_sms(self, *, to: str, body: str) -> dict:
        rec = {"to": to, "body": body, "status": "queued"}
        self.sent.append(rec)
        return rec


# ── Incus backend (Unix-socket REST, no extra deps) ──────────────────────────────────────────────────

# An Incus instance name, which is also its ``provider_ref``: 1 to 63 letters, digits and hyphens, with no
# hyphen at either end. These are the rules of Incus itself. Nothing in this set can be percent-encoded, so
# the name that the tenancy gate compares is the name that Incus acts on.
_INCUS_NAME_RE = re.compile(r"[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?")


def _instance_path(name: str) -> str:
    """The API path of one instance. Every instance path comes from here, so no name skips the check."""
    if not _INCUS_NAME_RE.fullmatch(name):
        raise ValueError("an Incus instance name must be 1 to 63 letters, digits or hyphens, "
                         "with no hyphen at either end")
    return f"/1.0/instances/{quote(name, safe='')}"


class IncusError(RuntimeError):
    """Incus refused a request, or the background operation behind it did not succeed.

    ``status`` is the HTTP status of a refused request, and ``None`` for a failed operation.
    """

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class IncusCompute(ComputeDriver):
    """Incus VMs via the Incus REST API over a Unix socket.

    Env: REGISTRAR_INCUS_SOCKET (default /var/lib/incus/unix.socket)
         REGISTRAR_INCUS_PROJECT (default: default)
    Incus lets you practice/test without cloud costs.
    """

    name: str = "incus"

    def __init__(self):
        self._socket = os.environ.get("REGISTRAR_INCUS_SOCKET", "/var/lib/incus/unix.socket")
        self._project = os.environ.get("REGISTRAR_INCUS_PROJECT", "default")

    def _req(self, method: str, path: str, body: dict | None = None) -> dict:
        """Send one request. Raise :class:`IncusError` unless Incus reports success.

        An ``async`` response means only that Incus accepted the work. Use :meth:`_run` to wait for it.
        """
        conn = http.client.HTTPConnection("localhost")
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.connect(self._socket)
        conn.sock = sock
        headers = {"Content-Type": "application/json"} if body is not None else {}
        project = quote(self._project, safe="")
        qs = f"?project={project}" if "?" not in path else f"&project={project}"
        conn.request(method, path + qs, json.dumps(body) if body is not None else None, headers)
        resp = conn.getresponse()
        data = json.loads(resp.read())
        # Check the body too: ``/wait`` sends its 200 before it knows the outcome.
        if resp.status >= 400 or data.get("type") not in ("sync", "async"):
            raise IncusError(f"Incus {method} {path} failed: {data.get('error') or resp.status}", resp.status)
        return data

    def _wait_op(self, op_url: str) -> None:
        """Wait for a background operation. Raise :class:`IncusError` unless it ends in success (200)."""
        op_id = quote(urlsplit(op_url).path.rsplit("/", 1)[-1], safe="")
        op = self._req("GET", f"/1.0/operations/{op_id}/wait").get("metadata") or {}
        if op.get("status_code") != 200:
            raise IncusError(f"Incus operation failed: {op.get('err') or op.get('status') or 'no status'}")

    def _run(self, method: str, path: str, body: dict | None = None) -> None:
        """Send one request and wait until its work is done."""
        self._finish(self._req(method, path, body))

    def _finish(self, resp: dict) -> None:
        """Wait for the work behind a response, if it has any."""
        if resp["type"] == "async":
            self._wait_op(resp["operation"])

    def list_nodes(self) -> list[NodeInfo]:
        nodes = []
        # recursion=2 returns each instance with its state, so no name goes back into a path here.
        for inst in self._req("GET", "/1.0/instances?recursion=2").get("metadata") or []:
            state = inst.get("state") or {}
            ip = next((addr["address"] for iface in (state.get("network") or {}).values()
                       for addr in iface.get("addresses") or []
                       if addr.get("family") == "inet" and addr.get("scope") == "global"), None)
            nodes.append(NodeInfo(provider_ref=inst["name"], name=inst["name"], ip=ip,
                                  state=(state.get("status") or "unknown").lower()))
        return nodes

    def create_node(self, *, name: str, size: str = "s-1vcpu-1gb", region: str = "nyc1",
                    ssh_key_ids: list[str] | None = None, image: str | None = None,
                    user_data: str | None = None, tags: list[str] | None = None) -> NodeInfo:
        path = _instance_path(name)
        body: dict = {"name": name, "source": {"type": "image", "alias": image or "ubuntu/22.04"}}
        if user_data:
            body["config"] = {"user.user-data": user_data}
        self._run("POST", "/1.0/instances", body)
        try:
            self._run("PUT", f"{path}/state", {"action": "start", "force": False})
        except IncusError as start_error:
            # No inventory row follows from an error, so an instance left here would be invisible and would
            # block its name. It is safe to delete: the create above succeeded, so the instance is ours.
            try:
                self.destroy_node(name)
            except IncusError as e:
                raise IncusError(f"{start_error}. Instance {name} is left on the host: {e}") from e
            raise
        return NodeInfo(provider_ref=name, name=name, state="active")

    def destroy_node(self, provider_ref: str) -> bool:
        path = _instance_path(provider_ref)
        try:
            self._run("PUT", f"{path}/state", {"action": "stop", "force": True})
        except IncusError:
            pass  # A stopped instance cannot be stopped. Incus refuses to delete one that still runs.
        try:
            resp = self._req("DELETE", path)
        except IncusError as e:
            if e.status == 404:
                return True  # Already gone. An error here would keep its inventory row active for good.
            raise
        self._finish(resp)
        return True

    def start_node(self, provider_ref: str) -> NodeInfo:
        self._run("PUT", f"{_instance_path(provider_ref)}/state", {"action": "start", "force": False})
        return NodeInfo(provider_ref=provider_ref, name=provider_ref, state="active")

    # A clean stop or restart waits for the guest, for up to ten minutes. These two return as soon as Incus
    # accepts the request, so that a guest that hangs does not hold the web request.
    def stop_node(self, provider_ref: str) -> NodeInfo:
        self._req("PUT", f"{_instance_path(provider_ref)}/state", {"action": "stop", "force": False})
        return NodeInfo(provider_ref=provider_ref, name=provider_ref, state="off")

    def restart_node(self, provider_ref: str) -> NodeInfo:
        self._req("PUT", f"{_instance_path(provider_ref)}/state", {"action": "restart", "force": False})
        return NodeInfo(provider_ref=provider_ref, name=provider_ref, state="active")

    def upload_ssh_key(self, *, name: str, public_key: str) -> dict:
        # Incus uses cloud-init or exec to inject keys; no native key upload API.
        # ponytail: key injection via exec at create time is the upgrade path.
        raise NotImplementedError("Incus SSH key injection requires cloud-init config at create_node time")

    def set_firewall_rules(self, provider_ref: str, *, rules: list[dict]) -> dict:
        # Incus uses iptables/nftables profiles; apply via profile ACLs.
        # ponytail: Incus ACL profiles are the upgrade path (PUT /1.0/network-acls/<name>).
        raise NotImplementedError("Incus firewall rules require Incus ACL profiles — not yet wired")


# ── libcloud-backed compute (DigitalOcean, Vultr, AWS, Azure) ────────────────────────────────────────

_LC_PROVIDER_MAP = {
    "digitalocean": "DIGITAL_OCEAN",
    "vultr": "VULTR",
    "aws": "EC2",
    "azure": "AZURE_ARM",
}

# The libcloud providers whose public IP Registrar can rotate.
_LC_ROTATE_IP = ("digitalocean",)

# Env var names per provider: REGISTRAR_<PROVIDER>_KEY / _SECRET / _REGION
# DigitalOcean: KEY=personal_access_token, SECRET unused
# Vultr: KEY=api_key, SECRET unused
# AWS: KEY=access_key_id, SECRET=secret_access_key, REGION=us-east-1
# Azure: KEY=tenant_id, SECRET=subscription_id (plus REGISTRAR_AZURE_APP_ID / _APP_SECRET)


def _provider_secret(provider: str, field_name: str, secrets: dict | None) -> str:
    """One provider credential. Host seam first (``secrets``), env fallback for standalone/dev.

    ``secrets`` keys match the ``[[settings]]`` keys: ``<provider>_key``, ``<provider>_secret``,
    ``<provider>_region``. An empty host value falls through to the env var so a mounted install
    with the setting unset still works the way a standalone one does.
    """
    key = f"{provider}_{field_name}"
    if secrets and secrets.get(key):
        return str(secrets[key])
    return os.environ.get(f"REGISTRAR_{provider.upper()}_{field_name.upper()}", "")


# DigitalOcean applies a reserved-IP assign/unassign asynchronously. Poll this often, this many times.
_RESERVED_IP_POLL_SECONDS = 2
_RESERVED_IP_POLLS = 20


class LibcloudCompute(ComputeDriver):
    """apache-libcloud compute driver (DigitalOcean, Vultr, AWS EC2, Azure ARM).

    Backed by apache-libcloud (a hard dependency of this extension).
    Credentials: the host settings seam (``secrets=``) first, then
    REGISTRAR_<PROVIDER>_KEY / _SECRET / _REGION for standalone.
    """

    def __init__(self, provider: str, secrets: dict | None = None):
        if not _LIBCLOUD_COMPUTE:
            raise RuntimeError("apache-libcloud not installed (it is a hard dependency; run `uv sync`)")
        lc_name = _LC_PROVIDER_MAP.get(provider)
        if lc_name is None:
            raise ValueError(f"unsupported libcloud provider: {provider!r}")
        key = _provider_secret(provider, "key", secrets)
        secret = _provider_secret(provider, "secret", secrets)
        region = _provider_secret(provider, "region", secrets) or "nyc1"
        cls = _lc_compute_driver(getattr(_LC_Compute, lc_name))
        kw: dict = {}
        if provider == "aws":
            kw["region"] = region
        elif provider == "azure":
            kw["subscription_id"] = secret
            secret = os.environ.get("REGISTRAR_AZURE_APP_SECRET", "")
        # libcloud's DigitalOcean driver refuses any secret that is not None, even an empty one.
        self._driver = cls(key, secret or None, **kw)
        self.name = provider
        self._provider = provider

    def _by_ref(self, provider_ref: str):
        for n in self._driver.list_nodes():
            if n.id == provider_ref:
                return n
        raise ValueError(f"node {provider_ref!r} not found")

    def _to_info(self, n) -> NodeInfo:
        ip = n.public_ips[0] if n.public_ips else None
        state = str(n.state).lower() if hasattr(n.state, "__str__") else "unknown"
        return NodeInfo(provider_ref=n.id, name=n.name, ip=ip, state=state)

    def _reserved_ip_of(self, node):
        """The DigitalOcean reserved IP assigned to ``node``, or None. libcloud calls it a floating IP."""
        if self._provider != "digitalocean":
            return None
        return next((ip for ip in self._driver.ex_list_floating_ips()
                     if ip.node_id is not None and str(ip.node_id) == str(node.id)), None)

    def _current_info(self, node) -> NodeInfo:
        """``_to_info``, but a reserved IP wins over the droplet's own address. Without this a restart
        after a rotation would write the pre-rotation address back into the inventory."""
        info = self._to_info(node)
        reserved = self._reserved_ip_of(node)
        if reserved is not None:
            info.ip = reserved.ip_address
        return info

    def list_nodes(self) -> list[NodeInfo]:
        return [self._to_info(n) for n in self._driver.list_nodes()]

    def create_node(self, *, name: str, size: str = "s-1vcpu-1gb", region: str = "nyc1",
                    ssh_key_ids: list[str] | None = None, image: str | None = None,
                    user_data: str | None = None, tags: list[str] | None = None) -> NodeInfo:
        sizes = {s.id: s for s in self._driver.list_sizes()}
        locations = {loc.id: loc for loc in self._driver.list_locations()}
        sz = sizes.get(size) or next(iter(sizes.values()))
        loc = locations.get(region) or next(iter(locations.values()))
        images = self._driver.list_images()
        if image:
            img = next((i for i in images if i.id == image or image.lower() in i.name.lower()), None)
        else:
            img = None
        # prefer ubuntu 22.04; fallback to first available
        img = img or next(
            (i for i in images if "ubuntu" in i.name.lower() and "22" in i.name), None
        ) or images[0]
        kw: dict = {}
        if ssh_key_ids:
            kw["ex_ssh_key_ids"] = ssh_key_ids
        if user_data:
            # DigitalOcean takes ex_user_data; EC2 takes ex_userdata. Pass the one the driver has.
            if self._provider == "aws":
                kw["ex_userdata"] = user_data
            else:
                kw["ex_user_data"] = user_data
        if tags:
            kw["ex_tags"] = list(tags)
        node = self._driver.create_node(name=name, size=sz, image=img, location=loc, **kw)
        return self._to_info(node)

    def destroy_node(self, provider_ref: str) -> bool:
        return self._driver.destroy_node(self._by_ref(provider_ref))

    def start_node(self, provider_ref: str) -> NodeInfo:
        node = self._by_ref(provider_ref)
        info = self._current_info(node)
        self._driver.start_node(node)
        return info

    def stop_node(self, provider_ref: str) -> NodeInfo:
        node = self._by_ref(provider_ref)
        self._driver.stop_node(node)
        return self._to_info(node)

    def restart_node(self, provider_ref: str) -> NodeInfo:
        node = self._by_ref(provider_ref)
        info = self._current_info(node)
        self._driver.reboot_node(node)
        return info

    def _move_reserved_ip(self, ip, node_id, action) -> None:
        """Run ``action`` and wait until the provider reports ``ip`` on ``node_id`` (None = unassigned).

        A request can be refused while the previous one is still settling, so a refused request is
        retried. An accepted one is not sent again. Raises if the state is not reached in time.
        """
        accepted, error = False, None
        for _ in range(_RESERVED_IP_POLLS):
            try:
                accepted = accepted or bool(action())
                now = next((i for i in self._driver.ex_list_floating_ips()
                            if i.ip_address == ip.ip_address), None)
                if now is not None and str(now.node_id) == str(node_id):
                    return
            except Exception as e:  # noqa: BLE001 - kept and chained below if the state never arrives
                error = e
            time.sleep(_RESERVED_IP_POLL_SECONDS)
        raise RuntimeError(f"reserved IP {ip.ip_address} did not reach the expected assignment") from error

    def rotate_ip(self, provider_ref: str) -> dict:
        """Swap the droplet's reserved IP for a new one (DigitalOcean only).

        A droplet holds at most one reserved IP, so the old one is unassigned before the new one is
        assigned, and released last. If a step fails, the old address is put back. The droplet's own
        address cannot be released while the droplet exists: the first rotation adds a reserved IP
        next to it and reports ``released=False``.
        """
        if self._provider not in _LC_ROTATE_IP:
            return super().rotate_ip(provider_ref)
        drv = self._driver
        node = self._by_ref(provider_ref)
        old = self._reserved_ip_of(node)
        # libcloud puts the region NAME on the node. The create call needs the location with the slug.
        region = node.extra.get("region")
        location = next((loc for loc in drv.list_locations(ex_available=False) if loc.name == region), None)
        if location is None:
            raise ValueError(f"region {region!r} of node {provider_ref!r} not found")
        new = drv.ex_create_floating_ip(location)
        try:
            if old is not None:
                self._move_reserved_ip(old, None, lambda: drv.ex_detach_floating_ip_from_node(node, old))
            self._move_reserved_ip(new, node.id, lambda: drv.ex_attach_floating_ip_to_node(node, new))
        except Exception:
            self._undo_rotation(node, old, new)
            raise
        released = old is not None and self._release_reserved_ip(old)
        old_ip = old.ip_address if old is not None else self._to_info(node).ip
        return {"provider_ref": provider_ref, "ip": new.ip_address, "old_ip": old_ip, "released": released}

    def _release_reserved_ip(self, ip) -> bool:
        """Release ``ip``. A failure is logged, not raised: the caller's outcome already stands, and the
        address stays reserved (and billed) until someone releases it."""
        try:
            if self._driver.ex_delete_floating_ip(ip):
                return True
        except Exception:  # noqa: BLE001
            logging.getLogger("registrar").exception("release of reserved IP %s failed", ip.ip_address)
            return False
        logging.getLogger("registrar").error("release of reserved IP %s was refused", ip.ip_address)
        return False

    def _undo_rotation(self, node, old, new) -> None:
        self._release_reserved_ip(new)
        if old is None:
            return
        try:
            self._move_reserved_ip(
                old, node.id, lambda: self._driver.ex_attach_floating_ip_to_node(node, old))
        except Exception:  # noqa: BLE001 - the original failure is the one to raise
            logging.getLogger("registrar").exception(
                "could not put reserved IP %s back on node %s", old.ip_address, node.id)

    def upload_ssh_key(self, *, name: str, public_key: str) -> dict:
        # libcloud exposes ex_import_keypair_from_string on EC2; DO uses ex_create_ssh_key
        if hasattr(self._driver, "ex_create_ssh_key"):
            key = self._driver.ex_create_ssh_key(name=name, ssh_key_pub=public_key)
            return {"id": str(key.id), "name": key.name}
        if hasattr(self._driver, "ex_import_keypair_from_string"):
            key = self._driver.ex_import_keypair_from_string(name=name, key_material=public_key)
            return {"name": key.name}
        raise NotImplementedError(f"SSH key upload not supported for provider {self._provider!r}")

    def set_firewall_rules(self, provider_ref: str, *, rules: list[dict]) -> dict:
        """Apply an engagement firewall.

        ``provider_ref`` is the engagement tag (``eng-<id>``), not a droplet id: DigitalOcean
        firewalls attach by tag, so one update covers every droplet the engagement owns. EC2
        security groups stay unimplemented until phase 4.
        """
        if self._provider != "digitalocean":
            raise NotImplementedError(
                f"set_firewall_rules not yet implemented for {self._provider!r}"
            )
        return apply_do_firewall(self._driver, tag=provider_ref, rules=rules)

    def list_sizes(self) -> list[CatalogOption]:
        return [CatalogOption(str(s.id), _size_label(s)) for s in self._driver.list_sizes()]

    def list_images(self) -> list[CatalogOption]:
        imgs = self._driver.list_images()
        if self._provider == "digitalocean":
            # DO returns distributions + marketplace apps + the account's snapshots; the picker wants
            # base distributions. Keep those when the provider tags them, else fall back to everything.
            dist = [i for i in imgs if (getattr(i, "extra", {}) or {}).get("type") == "distribution"]
            imgs = dist or imgs
        return [CatalogOption(str(i.id), getattr(i, "name", None) or str(i.id)) for i in imgs]

    def list_regions(self) -> list[CatalogOption]:
        return [CatalogOption(str(loc.id), _region_label(loc)) for loc in self._driver.list_locations()]


def _do_inbound(rules: list[dict]) -> list[dict]:
    """Map Registrar rule dicts to the DigitalOcean inbound firewall shape libcloud expects.

    A rule MUST name its source. An address-less inbound rule is rejected (not silently defaulted to
    ``0.0.0.0/0``) — defaulting a missing address to world-open was a fail-open that also let a rule dodge
    the approve-summary's world-open flag."""
    inbound = []
    for rule in rules:
        if rule.get("direction", "inbound") != "inbound":
            continue
        source = rule.get("source")
        if not source:
            raise ValueError("inbound firewall rule has no source (refusing to default to world-open)")
        inbound.append({
            "protocol": rule.get("protocol", "tcp"),
            "ports": str(rule.get("port", "")),
            "sources": {"addresses": [source]},
        })
    return inbound


def _do_outbound(rules: list[dict]) -> list[dict]:
    """Map Registrar outbound rule dicts to the DigitalOcean outbound firewall shape. A rule MUST name its
    destination; an address-less outbound rule is rejected rather than defaulted to ``0.0.0.0/0``."""
    out = []
    for rule in rules:
        if rule.get("direction") != "outbound":
            continue
        destination = rule.get("destination")
        if not destination:
            raise ValueError("outbound firewall rule has no destination (refusing to default to world-open)")
        entry: dict = {
            "protocol": rule.get("protocol", "tcp"),
            "destinations": {"addresses": [destination]},
        }
        if rule.get("protocol") != "icmp":
            entry["ports"] = str(rule.get("port", "all"))
        out.append(entry)
    return out


def apply_do_firewall(driver, *, tag: str, rules: list[dict]) -> dict:
    """Create or update the one DigitalOcean firewall bound to ``tag``.

    The firewall is named ``registrar-<tag>``. A later edit finds it and updates it in place, so the
    change reaches every droplet carrying the tag at once. Inbound and outbound rules both come from the
    rule set AS COMPOSED — egress is NEVER inferred from an empty list (that was a fail-open: any caller
    passing inbound-only rules got silent allow-all egress). The engagement firewall ENGINE
    (compose_firewall_rules) emits explicit outbound allow-all rules when ``fw_outbound_open`` is set, so an
    open-egress posture is always an explicit decision in the rule set, not a default here. A rule set that
    names no outbound rules therefore creates a firewall with deny-all egress (fail-closed); on UPDATE it
    preserves the existing firewall's outbound rules rather than clobbering them to empty.
    """
    name = f"registrar-{tag}"[:255]
    inbound = _do_inbound(rules)
    outbound = _do_outbound(rules)
    existing = None
    if hasattr(driver, "ex_list_firewalls"):
        for fw in driver.ex_list_firewalls():
            if getattr(fw, "name", None) == name:
                existing = fw
                break
    if existing is not None and hasattr(driver, "ex_update_firewall"):
        # Don't let an inbound-only edit wipe egress: keep the existing outbound rules when none are named.
        out_rules = outbound if outbound else list(getattr(existing, "outbound_rules", None) or [])
        driver.ex_update_firewall(existing, inbound_rules=inbound, outbound_rules=out_rules)
        return {"provider_ref": tag, "firewall": name, "rules_applied": len(inbound), "updated": True}
    if hasattr(driver, "ex_create_firewall"):
        driver.ex_create_firewall(name, inbound_rules=inbound, outbound_rules=outbound, tags=[tag])
        return {"provider_ref": tag, "firewall": name, "rules_applied": len(inbound), "updated": False}
    raise NotImplementedError("this libcloud build has no DigitalOcean firewall methods")


# ── libcloud-backed DNS (DigitalOcean, GoDaddy, Namecheap) ──────────────────────────────────────────

_LC_DNS_MAP = {
    "digitalocean": "DIGITAL_OCEAN",
    "godaddy": "GODADDY",
    "namecheap": "NAMECHEAP",
}


class LibcloudDns(DnsDriver):
    """apache-libcloud DNS driver (DigitalOcean, GoDaddy, Namecheap).

    Backed by apache-libcloud (a hard dependency of this extension).
    Credentials: the host settings seam (``secrets=``) first, then
    REGISTRAR_<PROVIDER>_KEY / _SECRET for standalone.
    """

    def __init__(self, provider: str, secrets: dict | None = None):
        if not _LIBCLOUD_DNS:
            raise RuntimeError("apache-libcloud not installed (it is a hard dependency; run `uv sync`)")
        lc_name = _LC_DNS_MAP.get(provider)
        if lc_name is None:
            raise ValueError(f"unsupported libcloud DNS provider: {provider!r}")
        key = _provider_secret(provider, "key", secrets)
        secret = _provider_secret(provider, "secret", secrets)
        cls = _lc_dns_driver(getattr(_LC_DNS, lc_name))
        self._driver = cls(key, secret)
        self.name = provider

    def _zone(self, domain: str):
        for z in self._driver.list_zones():
            if z.domain.rstrip(".") == domain.rstrip("."):
                return z
        raise ValueError(f"zone {domain!r} not found in provider")

    def list_records(self, domain: str) -> list[dict]:
        zone = self._zone(domain)
        return [
            {"id": r.id, "rtype": r.type, "name": r.name, "value": r.data,
             "ttl": getattr(r, "ttl", 300)}
            for r in self._driver.list_records(zone)
        ]

    def upsert_record(self, domain: str, *, rtype: str, name: str, value: str, ttl: int = 300) -> dict:
        rtype, name = _record_key(rtype, name)
        zone = self._zone(domain)
        existing = [r for r in self._driver.list_records(zone)
                    if _record_key(r.type, r.name) == (rtype, name)]
        if existing:
            rec = self._driver.update_record(existing[0], name=name, type=rtype, data=value,
                                             extra={"ttl": ttl})
        else:
            rec = self._driver.create_record(name=name, zone=zone, type=rtype, data=value,
                                              extra={"ttl": ttl})
        return {"id": rec.id, "rtype": str(rec.type), "name": rec.name, "value": rec.data}

    def register_domain(self, name: str) -> dict:
        raise NotImplementedError("domain registration not supported via libcloud DNS driver")

    def delete_record(self, domain: str, record_id: str) -> bool:
        zone = self._zone(domain)
        for r in self._driver.list_records(zone):
            if r.id == record_id:
                return self._driver.delete_record(r)
        return False


# ── name.com REST DNS driver ─────────────────────────────────────────────────────────────────────────

class NameComDns(DnsDriver):
    """name.com DNS via their v4 REST API (https://www.name.com/api-docs).

    Env: REGISTRAR_NAMECOM_KEY (API token), REGISTRAR_NAMECOM_SECRET (username)
    """

    name: str = "namecom"
    _BASE = "api.name.com"

    def __init__(self):
        import base64
        username = os.environ.get("REGISTRAR_NAMECOM_SECRET", "")
        token = os.environ.get("REGISTRAR_NAMECOM_KEY", "")
        creds = f"{username}:{token}".encode()
        self._auth = "Basic " + base64.b64encode(creds).decode()

    def _req(self, method: str, path: str, body: dict | None = None) -> dict:
        conn = http.client.HTTPSConnection(self._BASE)
        headers = {"Authorization": self._auth, "Content-Type": "application/json"}
        conn.request(method, f"/v4/{path.lstrip('/')}", json.dumps(body) if body else None, headers)
        resp = conn.getresponse()
        if not 200 <= resp.status < 300:
            # Without this a refused write would read as done. The body stays out: it can echo the request.
            raise RuntimeError(f"name.com refused {method} with HTTP status {resp.status}")
        return json.loads(resp.read())

    def list_records(self, domain: str) -> list[dict]:
        data = self._req("GET", f"domains/{domain}/records")
        # name.com takes an empty host and "@" both as the apex. Show one name.
        return [
            {"id": str(r["id"]), "rtype": r["type"], "name": r.get("host") or "@", "value": r["answer"],
             "ttl": r.get("ttl", 300)}
            for r in data.get("records", [])
        ]

    def upsert_record(self, domain: str, *, rtype: str, name: str, value: str, ttl: int = 300) -> dict:
        rtype, name = _record_key(rtype, name)
        existing = [r for r in self.list_records(domain)
                    if _record_key(r["rtype"], r["name"]) == (rtype, name)]
        if existing:
            rec_id = existing[0]["id"]
            body = {"host": name, "type": rtype, "answer": value, "ttl": ttl}
            data = self._req("PUT", f"domains/{domain}/records/{rec_id}", body)
            return {"id": str(data.get("id", rec_id)), "rtype": rtype, "name": name, "value": value}
        body = {"host": name, "type": rtype, "answer": value, "ttl": ttl}
        data = self._req("POST", f"domains/{domain}/records", body)
        return {"id": str(data.get("id", "")), "rtype": rtype, "name": name, "value": value}

    def register_domain(self, name: str) -> dict:
        # name.com supports domain purchase via API but requires payment method on file.
        # ponytail: POST /v4/domains:purchase is the upgrade path; requires billing setup.
        raise NotImplementedError("domain registration requires billing configuration in name.com")

    def delete_record(self, domain: str, record_id: str) -> bool:
        resp = self._req("DELETE", f"domains/{domain}/records/{record_id}")
        return "error" not in resp


# ── registry ─────────────────────────────────────────────────────────────────────────────────────────

_COMPUTE: dict[str, type[ComputeDriver]] = {"null": NullCompute, "incus": IncusCompute}
_DNS: dict[str, type[DnsDriver]] = {"null": NullDns, "namecom": NameComDns}
_SMS: dict[str, type[SmsDriver]] = {"null": NullSms}

# Libcloud providers are resolved in get_compute / get_dns so the host secrets dict can be threaded
# in. They are intentionally NOT in these tables (a zero-arg factory cannot carry a secret).


def get_compute(provider: str = "null", secrets: dict | None = None) -> ComputeDriver:
    """Resolve a compute driver. ``secrets`` (host settings) is forwarded to drivers that take it.

    The null and incus backends ignore it. A libcloud backend reads its token from ``secrets`` first
    and falls back to the environment.
    """
    if provider in _LC_PROVIDER_MAP:
        return LibcloudCompute(provider, secrets=secrets)
    fac = _COMPUTE.get(provider, NullCompute)
    return fac() if callable(fac) else fac()


def can_rotate_ip(provider: str) -> bool:
    """Whether the backend :func:`get_compute` resolves for ``provider`` can rotate a public IP. Needs no
    credentials, so an approval can be refused before it is claimed."""
    if provider in _LC_PROVIDER_MAP:
        return provider in _LC_ROTATE_IP
    return _COMPUTE.get(provider, NullCompute).rotate_ip is not ComputeDriver.rotate_ip


def get_dns(provider: str = "null", secrets: dict | None = None) -> DnsDriver:
    """Resolve a DNS driver. ``secrets`` is forwarded to the libcloud backends, as in get_compute."""
    if provider in _LC_DNS_MAP:
        return LibcloudDns(provider, secrets=secrets)
    fac = _DNS.get(provider, NullDns)
    return fac() if callable(fac) else fac()


def dns_backend(provider: str) -> str:
    """The name of the backend :func:`get_dns` really uses: ``null`` (the dry run) for an unknown provider."""
    return provider if provider in _LC_DNS_MAP or provider in _DNS else "null"


def get_sms(provider: str = "null") -> SmsDriver:
    fac = _SMS.get(provider, NullSms)
    return fac() if callable(fac) else fac()


# The host RESOLVES a verb's tier and FAILS CLOSED (INV-EXT-03): an unknown verb is confirm-tier.
_ALL_VERBS: dict[str, Tier] = {**ComputeDriver.VERBS, **DnsDriver.VERBS, **SmsDriver.VERBS}


def tier_of(verb: str) -> Tier:
    return _ALL_VERBS.get(verb, Tier.confirm)
