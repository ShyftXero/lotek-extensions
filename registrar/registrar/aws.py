"""AWS EC2 compute driver (apache-libcloud). Additive: same ABC, its own answers where EC2 differs.

What differs from the DigitalOcean path, and how this maps it:

- **Firewall.** EC2 has no tag firewall. Each engagement gets ONE security group named
  ``registrar-eng-<id>``, attached to every instance at launch, so one edit still covers every box.
- **Image.** An AMI id differs per region and ages out. The catalog keeps the provider-neutral slugs
  (``ubuntu-22-04-x64``) and resolves the newest AMI of the publisher at launch. ``ami-...`` also works.
- **Region.** The driver talks to one region (the ``aws_region`` setting), because a later reboot or
  destroy only carries the instance id.
- **No silent substitutes.** An unknown size, image or region is refused. Falling back to "the first one"
  would bill for a machine nobody chose.

Credentials: ``aws_key`` / ``aws_secret`` / ``aws_region`` from the host settings, else
``REGISTRAR_AWS_KEY`` / ``_SECRET`` / ``_REGION``.
"""

from __future__ import annotations

import ipaddress
import logging
import time
from types import SimpleNamespace

from registrar.drivers import CatalogOption, LibcloudCompute, NodeInfo, _size_label

DEFAULT_SIZE = "t3.micro"
DEFAULT_IMAGE = "ubuntu-22-04-x64"

# slug -> (publisher's AWS account, AMI name pattern, label). Canonical and Debian publish these accounts.
_IMAGES: dict[str, tuple[str, str, str]] = {
    "ubuntu-22-04-x64": (
        "099720109477", "ubuntu/images/hvm-ssd*/ubuntu-jammy-22.04-amd64-server-*",
        "Ubuntu 22.04 (LTS) x64"),
    "ubuntu-24-04-x64": (
        "099720109477", "ubuntu/images/hvm-ssd*/ubuntu-noble-24.04-amd64-server-*",
        "Ubuntu 24.04 (LTS) x64"),
    "debian-12-x64": ("136693071363", "debian-12-amd64-*", "Debian 12 x64"),
}
# The families the picker offers. Any other x86 size of the region is still accepted by name.
_PICKER_FAMILIES = ("t3.", "t3a.", "m6i.", "c6i.", "r6i.")

# How long a launch waits for its public address. Without one the box has no remote session.
_ADDRESS_WAIT_SECONDS = 90

_log = logging.getLogger("registrar")


class AwsCompute(LibcloudCompute):
    """EC2 behind the ``ComputeDriver`` ABC."""

    firewall_at_boot = True
    address_survives_stop = False

    def __init__(self, secrets: dict | None = None):
        super().__init__("aws", secrets=secrets)

    def list_nodes(self) -> list[NodeInfo]:
        # EC2 reports a terminated instance for about an hour. It is gone: the inventory must say so.
        return [n for n in super().list_nodes() if n.state != "terminated"]

    def create_node(self, *, name: str, size: str = DEFAULT_SIZE, region: str = "",
                    ssh_key_ids: list[str] | None = None, image: str | None = None,
                    user_data: str | None = None, tags: list[str] | None = None) -> NodeInfo:
        if region and region != self._region:
            raise ValueError(f"AWS region {region!r} is not the configured region {self._region!r}")
        sz = next((s for s in self._x86_sizes() if s.id == size), None)
        if sz is None:
            raise ValueError(f"unknown AWS x86 instance type {size!r} in {self._region}")
        kw: dict = {"ex_metadata": {"registrar-tags": ",".join(tags or [])[:256]}}
        tag = next((t for t in tags or [] if t.startswith("eng-")), None)
        if tag:
            if not _finished(self._group(tag)):
                raise RuntimeError(f"no finished security group for {tag}: not launching without a firewall")
            kw["ex_security_groups"] = [_group_name(tag)]
        if ssh_key_ids:
            kw["ex_keyname"] = ssh_key_ids[0]  # EC2 takes one key pair; cloud-init injects the operator's
        if user_data:
            kw["ex_userdata"] = user_data
        node = self._driver.create_node(name=name, size=sz, image=self._image(image), **kw)
        return self._with_address(node)

    def start_node(self, provider_ref: str) -> NodeInfo:
        node = self._by_ref(provider_ref)
        self._driver.start_node(node)
        return self._with_address(node)  # a stopped instance comes back with a NEW public address

    def upload_ssh_key(self, *, name: str, public_key: str) -> dict:
        key = self._driver.import_key_pair_from_string(name=name, key_material=public_key)
        return {"id": key.name, "name": key.name}

    def _with_address(self, node) -> NodeInfo:
        """Wait for the public address. The instance already runs and bills, so a failure here must
        never hide it: report what is known and let a later look fill the address in."""
        try:
            [(node, _ips)] = self._driver.wait_until_running(
                [node], wait_period=3, timeout=_ADDRESS_WAIT_SECONDS)
        except Exception:  # noqa: BLE001 - see above: never lose the reference of a running instance
            _log.warning("AWS instance %s has no public address yet", node.id, exc_info=True)
        return self._to_info(node)

    # ── catalog ──────────────────────────────────────────────────────────────────────────────────────

    def _x86_sizes(self) -> list:
        # Every image in the catalog is x86-64. An ARM type would be refused only after the launch call.
        return [s for s in self._driver.list_sizes()
                if "graviton" not in str(s.extra.get("physicalProcessor", "")).lower()]

    def _image(self, image: str | None):
        image = image or DEFAULT_IMAGE
        if image.startswith("ami-"):
            return self._driver.get_image(image)
        if image not in _IMAGES:
            raise ValueError(f"unknown AWS image {image!r}: use an AMI id or one of {', '.join(_IMAGES)}")
        owner, pattern, _label = _IMAGES[image]
        found = self._driver.list_images(
            ex_owner=owner, ex_filters={"name": pattern, "state": "available"})
        if not found:
            raise ValueError(f"no AMI found for {image!r} in {self._region}")
        return max(found, key=lambda i: str(i.extra.get("creation_date") or i.name))

    def list_sizes(self) -> list[CatalogOption]:
        sizes = [s for s in self._x86_sizes() if s.id.startswith(_PICKER_FAMILIES)]
        sizes.sort(key=lambda s: (s.id != DEFAULT_SIZE, s.ram, s.id))
        return [CatalogOption(s.id, _size_label(s)) for s in sizes]

    def list_images(self) -> list[CatalogOption]:
        return [CatalogOption(slug, label) for slug, (_owner, _pattern, label) in _IMAGES.items()]

    def list_regions(self) -> list[CatalogOption]:
        return [CatalogOption(self._region, self._region)]

    # ── engagement firewall (security group) ─────────────────────────────────────────────────────────

    def _group(self, tag: str):
        """The engagement's group, or None. A new group can take a moment to show up in EC2's answers."""
        found = self._driver.ex_get_security_groups(filters={"group-name": _group_name(tag)})
        return found[0] if found else None

    def ensure_firewall(self, tag: str, *, rules: list[dict]) -> None:
        group = self._group(tag)
        if _finished(group) and group.ingress_rules:
            return
        # No group, one an earlier try left halfway, or one without any inbound rule.
        self.set_firewall_rules(tag, rules=rules)
        for _ in range(10):
            if _finished(self._group(tag)):
                return
            time.sleep(2)

    def set_firewall_rules(self, provider_ref: str, *, rules: list[dict]) -> dict:
        """Make the engagement's security group match ``rules``. Same contract as the tag firewall:
        an address-less rule is refused, a new group without outbound rules denies egress, and an edit
        that names no outbound rule leaves egress as it is. Each rule is a call of its own, so a group
        counts as new until the last step has marked it finished."""
        # Everything is parsed before the first call, so a bad rule changes nothing.
        inbound = {_permission(r, "source") for r in rules if r.get("direction", "inbound") == "inbound"}
        outbound = {_permission(r, "destination") for r in rules if r.get("direction") == "outbound"}
        d = self._driver
        group = self._group(provider_ref)
        new = not _finished(group)
        if group is None:
            group_id = d.ex_create_security_group(
                _group_name(provider_ref), "Registrar engagement firewall")["group_id"]
            have_in, have_out = set(), {_ALL_TRAFFIC}  # what EC2 puts into every new group
        else:
            group_id = group.id
            have_in, have_out = _permissions(group.ingress_rules), _permissions(group.egress_rules)
        _sync(group_id, have_in, inbound,
              d.ex_authorize_security_group_ingress, d.ex_revoke_security_group_ingress)
        if outbound or new:
            _sync(group_id, have_out, outbound,
                  d.ex_authorize_security_group_egress, d.ex_revoke_security_group_egress)
        if new:
            d.ex_create_tags(SimpleNamespace(id=group_id), {_FINISHED_TAG: "yes"})
        return {"provider_ref": provider_ref, "firewall": _group_name(provider_ref),
                "rules_applied": len(inbound), "updated": not new}


def _group_name(tag: str) -> str:
    return f"registrar-{tag}"[:255]


# The AWS tag a security group gets once all its first rules are in place.
_FINISHED_TAG = "registrar-finished"


def _finished(group) -> bool:
    return group is not None and _FINISHED_TAG in group.extra["tags"]


# One permission as EC2 compares it: (protocol, from port, to port, CIDR).
_Permission = tuple[str, int, int, str]
_ALL_TRAFFIC: _Permission = ("-1", -1, -1, "0.0.0.0/0")


def _permission(rule: dict, address_key: str) -> _Permission:
    address = rule.get(address_key)
    if not address:
        raise ValueError(f"firewall rule has no {address_key} (refusing to default to world-open)")
    try:
        network = ipaddress.ip_network(str(address), strict=False)
    except ValueError:
        raise ValueError(f"firewall {address_key} {address!r} is not an IP address or CIDR") from None
    if network.version != 4:
        raise ValueError(f"firewall {address_key} {address!r}: the AWS driver supports IPv4 only")
    protocol = str(rule.get("protocol", "tcp"))
    if protocol == "icmp":
        return protocol, -1, -1, str(network)
    if protocol not in ("tcp", "udp"):
        raise ValueError(f"unsupported firewall protocol {protocol!r}")
    port = str(rule.get("port") or "")
    if port == "all":
        return protocol, 0, 65535, str(network)
    low, _, high = port.partition("-")
    try:
        first, last = int(low), int(high or low)
    except ValueError:
        raise ValueError(f"firewall port {port!r} is not a port, a range or 'all'") from None
    if not 0 <= first <= last <= 65535:
        raise ValueError(f"firewall port {port!r} is out of range")
    return protocol, first, last, str(network)


def _permissions(rules: list[dict]) -> set[_Permission]:
    """EC2's own rules in the same form. It leaves the ports out of an all-traffic rule."""
    def port(value: str | None) -> int:
        return -1 if value is None else int(value)

    return {(r["protocol"], port(r["from_port"]), port(r["to_port"]), cidr)
            for r in rules for cidr in r["cidr_ips"]}


def _sync(group_id: str, have: set[_Permission], wanted: set[_Permission], authorize, revoke) -> None:
    """Add what is missing, THEN revoke what is extra, so an edit never cuts a source it keeps."""
    for protocol, first, last, cidr in sorted(wanted - have):
        authorize(group_id, first, last, cidr_ips=[cidr], protocol=protocol)
    for protocol, first, last, cidr in sorted(have - wanted):
        revoke(group_id, first, last, cidr_ips=[cidr], protocol=protocol)
