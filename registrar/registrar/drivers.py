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
import re
import socket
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
    own_firewall_tag: str | None = None  # set by a create that gave the box a provider firewall of its own


@dataclass(frozen=True)
class CatalogOption:
    """One selectable option for a provision dropdown: the provider slug the API wants (``id``) plus a
    human label for the picker (``label``). ``group`` is the heading it is listed under, if any."""
    id: str
    label: str
    group: str = ""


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
    price = (getattr(s, "extra", {}) or {}).get("price_monthly")
    if price:
        bits.append(f"${price:g}/month")
    return f"{sid} — {' / '.join(bits)}" if bits else sid


def _image_slug(i) -> str:
    """The stable name of an image. DigitalOcean's numeric id changes with each rebuild; its slug does not,
    and the slug is what the default-image setting holds. A snapshot has no slug, so it keeps its id."""
    return str((getattr(i, "extra", {}) or {}).get("slug") or i.id)


def _image_label(i) -> str:
    """DigitalOcean names an image without its distribution (``22.04 (LTS) x64``), so put that in front."""
    name = str(getattr(i, "name", None) or i.id)
    distro = str((getattr(i, "extra", {}) or {}).get("distribution") or "")
    return name if distro.lower() in name.lower() else f"{distro} {name}"


# The image of a create that names none, as the provider's exact slug.
DEFAULT_IMAGE = "ubuntu-22-04-x64"


def _offered(kind: str, wanted: str, options, provider: str, ids=lambda o: (str(o.id),)):
    """The option whose id is exactly ``wanted``, or ``ValueError``. Never the nearest or the first one:
    that is another price, another country, or a snapshot with another engagement's data."""
    for option in options:
        if wanted in ids(option):
            return option
    raise ValueError(f"{kind} {wanted!r} is not offered by {provider}")


def _region_label(loc) -> str:
    lid = str(getattr(loc, "id", "") or "")
    name = getattr(loc, "name", None)
    return f"{name} ({lid})" if name and name != lid else lid


class ComputeDriver(ABC):
    """Provision/track hosts.

    Read verbs (direct tier): ``list_nodes``, ``get_node``.
    Outward verbs (confirm tier, staged + human-approved): ``create_node``, ``destroy_node``,
    ``start_node``, ``stop_node``, ``restart_node``, ``upload_ssh_key``, ``set_firewall_rules``.
    """

    name = "null"
    VERBS: dict[str, Tier] = {
        "list_nodes": Tier.direct, "get_node": Tier.direct,
        "create_node": Tier.confirm, "destroy_node": Tier.confirm,
        "start_node": Tier.confirm, "stop_node": Tier.confirm, "restart_node": Tier.confirm,
        "upload_ssh_key": Tier.confirm, "set_firewall_rules": Tier.confirm,
    }
    # Whether ``create_node`` puts ``firewall_rules`` in force at the provider. False until a backend says so.
    has_provider_firewall = False

    @abstractmethod
    def list_nodes(self) -> list[NodeInfo]: ...
    @abstractmethod
    def create_node(self, *, name: str, size: str = "s-1vcpu-1gb", region: str = "nyc1",
                    ssh_key_ids: list[str] | None = None, image: str | None = None,
                    user_data: str | None = None, tags: list[str] | None = None,
                    firewall_rules: list[dict] | None = None) -> NodeInfo:
        """Create a host. A backend with ``has_provider_firewall`` puts ``firewall_rules`` in force before
        the host exists. One without it ignores them, so its caller must refuse the create unless the ufw in
        ``user_data`` carries the same rules (``service._dispatch`` does)."""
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

    # Catalog probes for the provision form's dropdowns (slice 3). Default empty so a backend that cannot
    # enumerate (e.g. Incus) simply contributes nothing; the null + libcloud backends override.
    def list_sizes(self) -> list[CatalogOption]:
        return []

    def list_images(self) -> list[CatalogOption]:
        return []

    def list_regions(self) -> list[CatalogOption]:
        return []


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
    has_provider_firewall = True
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
                    user_data: str | None = None, tags: list[str] | None = None,
                    firewall_rules: list[dict] | None = None) -> NodeInfo:
        ref = f"null-{uuid.uuid4().hex[:12]}"
        info = NodeInfo(provider_ref=ref, name=name, ip="203.0.113.10", state="active")
        self._nodes[ref] = info
        self.last_user_data = user_data
        self.last_tags = list(tags or [])
        if firewall_rules is not None:
            self.last_firewall = {"provider_ref": ref, "rules": list(firewall_rules)}
            info.own_firewall_tag = f"{BOX_TAG_PREFIX}{ref}"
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
            CatalogOption("ubuntu-22-04-x64", "Ubuntu 22.04 (LTS) x64", "Ubuntu"),
            CatalogOption("ubuntu-24-04-x64", "Ubuntu 24.04 (LTS) x64", "Ubuntu"),
            CatalogOption("debian-12-x64", "Debian 12 x64", "Debian"),
            CatalogOption("kali", "Kali Linux (marketplace)", "Kali"),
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
                    user_data: str | None = None, tags: list[str] | None = None,
                    firewall_rules: list[dict] | None = None) -> NodeInfo:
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
        # libcloud's DigitalOcean v2 driver refuses ANY secret, the empty string included.
        self._driver = cls(key) if provider == "digitalocean" else cls(key, secret, **kw)
        self.name = provider
        self._provider = provider
        self.has_provider_firewall = provider == "digitalocean"

    def _by_ref(self, provider_ref: str):
        for n in self._driver.list_nodes():
            if n.id == provider_ref:
                return n
        raise ValueError(f"node {provider_ref!r} not found")

    def _to_info(self, n) -> NodeInfo:
        ip = n.public_ips[0] if n.public_ips else None
        state = str(n.state).lower() if hasattr(n.state, "__str__") else "unknown"
        return NodeInfo(provider_ref=n.id, name=n.name, ip=ip, state=state)

    def list_nodes(self) -> list[NodeInfo]:
        return [self._to_info(n) for n in self._driver.list_nodes()]

    def create_node(self, *, name: str, size: str = "s-1vcpu-1gb", region: str = "nyc1",
                    ssh_key_ids: list[str] | None = None, image: str | None = None,
                    user_data: str | None = None, tags: list[str] | None = None,
                    firewall_rules: list[dict] | None = None) -> NodeInfo:
        sz = _offered("size", size, self._driver.list_sizes(), self._provider)
        loc = _offered("region", region, self._driver.list_locations(), self._provider)
        # This list also holds the account's snapshots and the marketplace apps, so a name proves nothing.
        img = _offered("image", image or DEFAULT_IMAGE, self._driver.list_images(), self._provider,
                       ids=lambda i: (str(i.id), _image_slug(i)))
        kw: dict = {}
        if ssh_key_ids:
            kw["ex_ssh_key_ids"] = ssh_key_ids
        if user_data:
            # DigitalOcean takes ex_user_data; EC2 takes ex_userdata. Pass the one the driver has.
            if self._provider == "aws":
                kw["ex_userdata"] = user_data
            else:
                kw["ex_user_data"] = user_data
        tags = list(tags or [])
        box_tag = None
        if self._provider == "digitalocean":
            if firewall_rules is not None:
                # One firewall per box, attached by a tag the box is born with. It is in force before the
                # box exists, so there is no open window, and a refused firewall means no box. It stays if
                # the create below fails: after a timeout the box may exist, and an unused one is harmless.
                box_tag = f"{BOX_TAG_PREFIX}{uuid.uuid4().hex[:12]}"
                apply_do_firewall(self._driver, tag=box_tag, rules=firewall_rules)
                tags.append(box_tag)
            if tags:
                kw["ex_create_attr"] = {"tags": tags}
        elif tags:
            kw["ex_tags"] = tags
        node = self._driver.create_node(name=name, size=sz, image=img, location=loc, **kw)
        info = self._to_info(node)
        info.own_firewall_tag = box_tag
        return info

    def destroy_node(self, provider_ref: str) -> bool:
        node = self._by_ref(provider_ref)
        destroyed = self._driver.destroy_node(node)
        if destroyed and self._provider == "digitalocean":
            for tag in (getattr(node, "extra", None) or {}).get("tags") or []:
                if _BOX_TAG_RE.fullmatch(tag):
                    _drop_do_firewall(self._driver, tag=tag)
        return destroyed

    def start_node(self, provider_ref: str) -> NodeInfo:
        node = self._by_ref(provider_ref)
        self._driver.start_node(node)
        return self._to_info(node)

    def stop_node(self, provider_ref: str) -> NodeInfo:
        node = self._by_ref(provider_ref)
        self._driver.stop_node(node)
        return self._to_info(node)

    def restart_node(self, provider_ref: str) -> NodeInfo:
        node = self._by_ref(provider_ref)
        self._driver.reboot_node(node)
        return self._to_info(node)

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
        if self._provider == "digitalocean":
            # DO returns distributions + marketplace apps + the account's snapshots; the picker wants
            # base distributions. libcloud drops the field that tells them apart, so let the API filter.
            found = self._driver.connection.request("/v2/images", params={"type": "distribution"}).object
            imgs = [self._driver._to_image(i) for i in found["images"]]
        else:
            imgs = self._driver.list_images()
        options = [CatalogOption(_image_slug(i), _image_label(i),
                                 str((getattr(i, "extra", {}) or {}).get("distribution") or ""))
                   for i in imgs]
        return sorted(options, key=lambda o: (o.group.lower(), o.label.lower()))

    def list_regions(self) -> list[CatalogOption]:
        return [CatalogOption(str(loc.id), _region_label(loc)) for loc in self._driver.list_locations()]


# Marks the tag that ties one box to its own firewall. Reserved: a caller may not set such a tag
# (service._authorize_target), or destroying their box would remove another box's firewall.
BOX_TAG_PREFIX = "box-"
# The exact form that create_node makes. Any other tag with the prefix is somebody else's.
_BOX_TAG_RE = re.compile(rf"{BOX_TAG_PREFIX}[0-9a-f]{{12}}")


def _do_ports(rule: dict) -> str:
    """DigitalOcean writes "every port" as ``0``, and wants the field on an icmp rule too."""
    port = str(rule.get("port", "all"))
    return "0" if port == "all" or rule.get("protocol") == "icmp" else port


def _do_inbound(rules: list[dict]) -> list[dict]:
    """Map Registrar rule dicts to the DigitalOcean inbound firewall shape.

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
            "ports": _do_ports(rule),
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
        out.append({
            "protocol": rule.get("protocol", "tcp"),
            "ports": _do_ports(rule),
            "destinations": {"addresses": [destination]},
        })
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
    existing = _find_do_firewall(driver, name)
    body = {"name": name, "inbound_rules": inbound, "outbound_rules": outbound, "tags": [tag]}
    if existing is not None:
        # Don't let an inbound-only edit wipe egress: keep the existing outbound rules when none are named.
        # A PUT replaces the whole firewall, so the droplets attached by id go back in as well.
        body["outbound_rules"] = outbound or existing.get("outbound_rules") or []
        body["droplet_ids"] = existing.get("droplet_ids") or []
        _do_send(driver, "PUT", f"/v2/firewalls/{existing['id']}", body)
    else:
        try:
            # A firewall can only name a tag that exists.
            _do_send(driver, "POST", "/v2/tags", {"name": tag})
        except Exception:  # noqa: BLE001 - it may exist already; if it does not, the next call fails loudly
            pass
        _do_send(driver, "POST", "/v2/firewalls", body)
    return {"provider_ref": tag, "firewall": name, "rules_applied": len(inbound),
            "updated": existing is not None}


# libcloud has no DigitalOcean firewall methods, so these go through its authenticated connection, which
# raises on a refused request.
def _do_send(driver, method: str, path: str, body: dict | None = None) -> None:
    driver.connection.request(path, method=method, data=json.dumps(body) if body else None)


def _find_do_firewall(driver, name: str) -> dict | None:
    return next((fw for fw in driver._paginated_request("/v2/firewalls", "firewalls")
                 if fw["name"] == name), None)


def _drop_do_firewall(driver, *, tag: str) -> None:
    """Remove a destroyed box's own firewall and tag. Best effort: the box is gone either way, and a
    failure here must not report the destroy as failed.

    Without that firewall the tag stays. It may not be ours, and deleting a tag takes it off every server
    of the account, along with any firewall attached by it."""
    try:
        firewall = _find_do_firewall(driver, f"registrar-{tag}")
        if firewall is not None:
            _do_send(driver, "DELETE", f"/v2/firewalls/{firewall['id']}")
            _do_send(driver, "DELETE", f"/v2/tags/{tag}")
    except Exception:  # noqa: BLE001
        logging.getLogger("registrar").warning("could not remove the firewall of tag %s", tag)


# ── libcloud-backed DNS (DigitalOcean, GoDaddy, Namecheap) ──────────────────────────────────────────

_LC_DNS_MAP = {
    "digitalocean": "DIGITALOCEAN",
    "godaddy": "GODADDY",
    "namecheap": "NAMECHEAP",
}


class LibcloudDns(DnsDriver):
    """apache-libcloud DNS driver (DigitalOcean, GoDaddy, Namecheap).

    Backed by apache-libcloud (a hard dependency of this extension).
    Env: REGISTRAR_<PROVIDER>_KEY, REGISTRAR_<PROVIDER>_SECRET
    """

    def __init__(self, provider: str):
        if not _LIBCLOUD_DNS:
            raise RuntimeError("apache-libcloud not installed (it is a hard dependency; run `uv sync`)")
        lc_name = _LC_DNS_MAP.get(provider)
        if lc_name is None:
            raise ValueError(f"unsupported libcloud DNS provider: {provider!r}")
        key = os.environ.get(f"REGISTRAR_{provider.upper()}_KEY", "")
        secret = os.environ.get(f"REGISTRAR_{provider.upper()}_SECRET", "")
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
        zone = self._zone(domain)
        existing = [r for r in self._driver.list_records(zone)
                    if r.name == name and str(r.type) == rtype]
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
        return json.loads(resp.read())

    def list_records(self, domain: str) -> list[dict]:
        data = self._req("GET", f"domains/{domain}/records")
        return [
            {"id": str(r["id"]), "rtype": r["type"], "name": r["host"], "value": r["answer"],
             "ttl": r.get("ttl", 300)}
            for r in data.get("records", [])
        ]

    def upsert_record(self, domain: str, *, rtype: str, name: str, value: str, ttl: int = 300) -> dict:
        existing = [r for r in self.list_records(domain) if r["rtype"] == rtype and r["name"] == name]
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

# Libcloud compute providers are resolved in get_compute so the host secrets dict can be threaded
# in. They are intentionally NOT in _COMPUTE (a zero-arg factory cannot carry a secret).
for _p in ("godaddy", "namecheap"):
    _DNS[_p] = lambda p=_p: LibcloudDns(p)  # type: ignore[assignment]
_DNS["digitalocean"] = lambda: LibcloudDns("digitalocean")  # type: ignore[assignment]


def get_compute(provider: str = "null", secrets: dict | None = None) -> ComputeDriver:
    """Resolve a compute driver. ``secrets`` (host settings) is forwarded to drivers that take it.

    The null and incus backends ignore it. A libcloud backend reads its token from ``secrets`` first
    and falls back to the environment.
    """
    if provider in _LC_PROVIDER_MAP:
        return LibcloudCompute(provider, secrets=secrets)
    fac = _COMPUTE.get(provider, NullCompute)
    return fac() if callable(fac) else fac()


def get_dns(provider: str = "null") -> DnsDriver:
    fac = _DNS.get(provider, NullDns)
    return fac() if callable(fac) else fac()


def get_sms(provider: str = "null") -> SmsDriver:
    fac = _SMS.get(provider, NullSms)
    return fac() if callable(fac) else fac()


# The host RESOLVES a verb's tier and FAILS CLOSED (INV-EXT-03): an unknown verb is confirm-tier.
_ALL_VERBS: dict[str, Tier] = {**ComputeDriver.VERBS, **DnsDriver.VERBS, **SmsDriver.VERBS}


def tier_of(verb: str) -> Tier:
    return _ALL_VERBS.get(verb, Tier.confirm)
