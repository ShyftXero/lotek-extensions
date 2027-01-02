"""The EC2 driver against libcloud's REAL EC2 client. Only the HTTP call is replaced, by a small in-memory
EC2 that reads the wire parameters, so a keyword libcloud does not know cannot pass unnoticed."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest

from registrar import service
from registrar.drivers import get_compute
from registrar.enums import ServerState
from registrar.models import Server
from registrar.service import approve, execute_self_serve, refresh_server_ip, stage

libcloud_ec2 = pytest.importorskip("libcloud.compute.drivers.ec2")
BaseHTTPError = pytest.importorskip("libcloud.common.exceptions").BaseHTTPError

ENG = f"eng-{uuid.UUID(int=5)}"
SSH = {"direction": "inbound", "protocol": "tcp", "port": 22, "source": "203.0.113.9"}
OPEN_OUT = {"direction": "outbound", "protocol": "tcp", "port": "all", "destination": "0.0.0.0/0"}


GROUP_CHANGES = ("CreateSecurityGroup", "AuthorizeSecurityGroupIngress", "RevokeSecurityGroupIngress",
                 "AuthorizeSecurityGroupEgress", "RevokeSecurityGroupEgress", "CreateTags")


class FakeEc2:
    def __init__(self):
        self.calls: list[dict] = []
        self.groups: dict[str, dict] = {}
        self.node: dict | None = None
        self.ip = "198.51.100.20"
        self.refuse_change: int | None = None  # which call that changes a group fails, once (0 = the first)

    def request(self, _path, params):
        self.calls.append(params)
        if params["Action"] in GROUP_CHANGES and self.refuse_change is not None:
            self.refuse_change -= 1
            if self.refuse_change < 0:
                self.refuse_change = None
                raise BaseHTTPError(403, "UnauthorizedOperation")
        body = getattr(self, params["Action"])(params)
        xml = f'<r xmlns="{libcloud_ec2.NAMESPACE}">{body}</r>'
        from xml.etree import ElementTree
        return type("Response", (), {"object": ElementTree.fromstring(xml)})()

    def actions(self):
        return [c["Action"] for c in self.calls]

    def DescribeImages(self, params):
        if "ImageId.1" in params:
            return f"<imagesSet><item><imageId>{params['ImageId.1']}</imageId></item></imagesSet>"
        return ("<imagesSet><item><imageId>ami-old</imageId><name>a</name>"
                "<creationDate>2026-01-01T00:00:00.000Z</creationDate></item><item><imageId>ami-new</imageId><name>b</name>"
                "<creationDate>2026-12-01T00:00:00.000Z</creationDate></item></imagesSet>")

    def _instances(self, state):
        ip = f"<ipAddress>{self.ip}</ipAddress>" if self.ip else ""
        return (f"<instancesSet><item><instanceId>i-1</instanceId><instanceState><name>{state}</name>"
                f"</instanceState><launchTime>2027-01-01T00:00:00Z</launchTime>{ip}</item></instancesSet>")

    def RunInstances(self, params):
        self.node = {"state": "running"}
        return self._instances("pending")

    def DescribeInstances(self, _params):
        if self.node is None:
            return "<reservationSet/>"
        return f"<reservationSet><item>{self._instances(self.node['state'])}</item></reservationSet>"

    def DescribeAddresses(self, _params):
        return "<addressesSet/>"

    def RebootInstances(self, _params):
        return "<return>true</return>"

    def StopInstances(self, _params):
        self.node["state"] = "stopping"  # EC2 still names the old address for a moment
        return "<instancesSet><item><currentState><name>stopping</name></currentState></item></instancesSet>"

    def StartInstances(self, _params):
        self.node["state"] = "running"
        return "<instancesSet><item><currentState><name>pending</name></currentState></item></instancesSet>"

    def TerminateInstances(self, _params):
        self.node["state"] = "terminated"
        return ("<instancesSet><item><currentState><name>shutting-down</name></currentState></item>"
                "</instancesSet>")

    def ImportKeyPair(self, params):
        return f"<keyName>{params['KeyName']}</keyName><keyFingerprint>aa:bb</keyFingerprint>"

    def CreateSecurityGroup(self, params):
        self.groups[params["GroupName"]] = {"id": "sg-1", "in": set(), "out": {("-1", -1, -1, "0.0.0.0/0")},
                                            "tags": {}}
        return "<groupId>sg-1</groupId>"

    def CreateTags(self, params):
        group = next(g for g in self.groups.values() if g["id"] == params["ResourceId.0"])
        group["tags"][params["Tag.0.Key"]] = params["Tag.0.Value"]
        return "<return>true</return>"

    def DescribeSecurityGroups(self, params):
        name = params["Filter.1.Value.1"]
        if name not in self.groups:
            return "<securityGroupInfo/>"
        group = self.groups[name]

        def rules(permissions):
            out = ""
            for proto, low, high, cidr in permissions:
                ports = "" if proto == "-1" else f"<fromPort>{low}</fromPort><toPort>{high}</toPort>"
                out += (f"<item><ipProtocol>{proto}</ipProtocol>{ports}<ipRanges><item><cidrIp>{cidr}"
                        "</cidrIp></item></ipRanges></item>")
            return out

        tags = "".join(f"<item><key>{k}</key><value>{v}</value></item>" for k, v in group["tags"].items())
        return (f"<securityGroupInfo><item><tagSet>{tags}</tagSet>"
                f"<groupId>{group['id']}</groupId><groupName>{name}</groupName>"
                f"<ipPermissions>{rules(group['in'])}</ipPermissions>"
                f"<ipPermissionsEgress>{rules(group['out'])}</ipPermissionsEgress></item>"
                "</securityGroupInfo>")

    def _permission(self, p):
        k = "IpPermissions.1."
        return p[k + "IpProtocol"], int(p[k + "FromPort"]), int(p[k + "ToPort"]), p[k + "IpRanges.1.CidrIp"]

    def _change(self, side, method):
        def run(params):
            for group in self.groups.values():
                getattr(group[side], method)(self._permission(params))
            return "<return>true</return>"
        return run

    def __getattr__(self, name):
        sides = {
            "AuthorizeSecurityGroupIngress": ("in", "add"),
            "RevokeSecurityGroupIngress": ("in", "remove"),
            "AuthorizeSecurityGroupEgress": ("out", "add"),
            "RevokeSecurityGroupEgress": ("out", "remove"),
        }
        if name not in sides:
            raise AttributeError(name)
        return self._change(*sides[name])


@pytest.fixture
def ec2(monkeypatch):
    fake = FakeEc2()
    monkeypatch.setattr(libcloud_ec2.EC2Connection, "request",
                        lambda _self, path, params=None, **_kw: fake.request(path, params))
    monkeypatch.setattr("registrar.aws._ADDRESS_WAIT_SECONDS", 0.05)
    monkeypatch.setattr("libcloud.compute.base.time.sleep", lambda _s: None)
    monkeypatch.setattr(service, "_configured_relay_ip", lambda: "203.0.113.1")
    return fake


@pytest.fixture
def driver(ec2):
    return get_compute("aws", secrets={"aws_key": "k", "aws_secret": "s"})


def _group(ec2):
    return ec2.groups[f"registrar-{ENG}"]


def test_launch_sends_size_newest_image_group_and_user_data(ec2, driver):
    driver.ensure_firewall(ENG, rules=[SSH])
    node = driver.create_node(name="edge", user_data="#cloud-config\n", tags=[ENG, "redirector"])
    run = next(c for c in ec2.calls if c["Action"] == "RunInstances")
    assert (run["InstanceType"], run["ImageId"]) == ("t3.micro", "ami-new")
    assert run["SecurityGroup.1"] == f"registrar-{ENG}"
    assert run["UserData"] == "I2Nsb3VkLWNvbmZpZwo="
    assert f"{ENG},redirector" in run.values()
    assert (node.provider_ref, node.ip, node.state) == ("i-1", "198.51.100.20", "running")


def test_an_engagement_server_never_launches_without_its_group(ec2, driver):
    with pytest.raises(RuntimeError, match="without a firewall"):
        driver.create_node(name="edge", tags=[ENG])
    assert "RunInstances" not in ec2.actions()


@pytest.mark.parametrize("wrong", [
    {"size": "s-1vcpu-1gb"}, {"size": "t4g.micro"}, {"image": "windows"}, {"region": "nyc1"},
])
def test_an_unknown_choice_is_refused_not_replaced(ec2, driver, wrong):
    """RED before: the first size of the region (an a1.2xlarge) was launched for a slug EC2 lacks."""
    with pytest.raises(ValueError):
        driver.create_node(name="edge", **wrong)
    assert "RunInstances" not in ec2.actions()


def test_an_ami_id_is_taken_as_it_is(ec2, driver):
    driver.create_node(name="edge", image="ami-0abc")
    assert next(c for c in ec2.calls if c["Action"] == "RunInstances")["ImageId"] == "ami-0abc"


def test_a_launch_without_an_address_still_reports_the_instance(ec2, driver):
    """It runs and bills. Losing its id would leave an orphan."""
    ec2.ip = None
    node = driver.create_node(name="edge")
    assert (node.provider_ref, node.ip) == ("i-1", None)


def test_reboot_and_destroy(ec2, driver):
    node = driver.create_node(name="edge")
    driver.restart_node(node.provider_ref)
    assert driver.destroy_node(node.provider_ref) is True
    assert driver.list_nodes() == []  # terminated, though EC2 still lists it
    assert ec2.actions().count("RebootInstances") == 1


def test_a_new_group_denies_egress_unless_a_rule_opens_it(ec2, driver):
    driver.set_firewall_rules(ENG, rules=[SSH])
    assert _group(ec2)["in"] == {("tcp", 22, 22, "203.0.113.9/32")}
    assert _group(ec2)["out"] == set()


def test_an_edit_replaces_inbound_and_keeps_egress_it_does_not_name(ec2, driver):
    driver.set_firewall_rules(ENG, rules=[SSH, OPEN_OUT])
    result = driver.set_firewall_rules(ENG, rules=[{**SSH, "port": "8000-8010"}])
    assert result["updated"] is True
    assert _group(ec2)["in"] == {("tcp", 8000, 8010, "203.0.113.9/32")}
    assert _group(ec2)["out"] == {("tcp", 0, 65535, "0.0.0.0/0")}
    # Added first, revoked after: an edit never cuts a source for a moment.
    edits = [a for a in ec2.actions() if a.endswith("Ingress")]
    assert edits[-2:] == ["AuthorizeSecurityGroupIngress", "RevokeSecurityGroupIngress"]


def test_ensure_firewall_leaves_an_edited_group_alone_and_repairs_an_empty_one(ec2, driver):
    driver.ensure_firewall(ENG, rules=[SSH])
    driver.ensure_firewall(ENG, rules=[{**SSH, "port": 9999}])
    assert _group(ec2)["in"] == {("tcp", 22, 22, "203.0.113.9/32")}
    _group(ec2)["in"].clear()
    driver.ensure_firewall(ENG, rules=[{**SSH, "port": 443}])
    assert _group(ec2)["in"] == {("tcp", 443, 443, "203.0.113.9/32")}


SEED = [SSH, {**SSH, "port": 443}]
SEEDED = {("tcp", 22, 22, "203.0.113.9/32"), ("tcp", 443, 443, "203.0.113.9/32")}


# Create, two inbound rules, the default egress rule, the mark.
@pytest.mark.parametrize("step", range(5))
def test_a_group_left_halfway_is_finished_before_a_server_joins_it(ec2, driver, step):
    """RED before: one inbound rule was enough to count as finished, so the retry launched with the rest
    of the rules missing and with EC2's default egress open."""
    ec2.refuse_change = step
    with pytest.raises(BaseHTTPError):
        driver.ensure_firewall(ENG, rules=SEED)
    with pytest.raises(RuntimeError, match="without a firewall"):
        driver.create_node(name="edge", tags=[ENG])
    driver.ensure_firewall(ENG, rules=SEED)
    driver.create_node(name="edge", tags=[ENG])
    assert (_group(ec2)["in"], _group(ec2)["out"]) == (SEEDED, set())


@pytest.mark.parametrize("step", range(5))
def test_a_retried_first_edit_still_denies_egress(ec2, driver, step):
    """RED before: the retry took the group for an old one and left its default egress open."""
    ec2.refuse_change = step
    with pytest.raises(BaseHTTPError):
        driver.set_firewall_rules(ENG, rules=SEED)
    driver.set_firewall_rules(ENG, rules=SEED)
    assert (_group(ec2)["in"], _group(ec2)["out"]) == (SEEDED, set())


def test_a_launch_keeps_the_egress_an_operator_opened(ec2, driver):
    driver.ensure_firewall(ENG, rules=SEED)
    driver.set_firewall_rules(ENG, rules=[SSH, OPEN_OUT])
    driver.ensure_firewall(ENG, rules=SEED)
    assert _group(ec2)["in"] == {("tcp", 22, 22, "203.0.113.9/32")}
    assert _group(ec2)["out"] == {("tcp", 0, 65535, "0.0.0.0/0")}


@pytest.mark.parametrize("bad", [
    {"source": None}, {"source": "relay.example"}, {"source": "2001:db8::1"}, {"port": ""},
    {"port": "0-65536"}, {"port": "90-80"}, {"protocol": "gre"},
])
def test_a_bad_rule_changes_nothing(ec2, driver, bad):
    with pytest.raises(ValueError):
        driver.set_firewall_rules(ENG, rules=[SSH, {**SSH, **bad}])
    assert ec2.calls == []


def test_ssh_key_upload(driver):
    assert driver.upload_ssh_key(name="ops", public_key="ssh-ed25519 AAAA") == {"id": "ops", "name": "ops"}


def test_the_catalog_offers_x86_sizes_and_neutral_image_slugs(driver):
    sizes = [o.id for o in driver.list_sizes()]
    assert sizes[0] == "t3.micro" and not any(s.startswith("t4g") for s in sizes)
    assert "ubuntu-22-04-x64" in [o.id for o in driver.list_images()]
    assert [o.id for o in driver.list_regions()] == ["us-east-1"]


# ── through the gates ────────────────────────────────────────────────────────────────────────────────


def test_a_machine_staged_create_is_bound_and_firewalled_when_approved(ec2, session_factory):
    """The machine API names the engagement NEXT to the args. The node carries its tag and its firewall."""
    eng = uuid.UUID(int=5)
    with session_factory() as db:
        staged = stage(db, verb="create_node", provider="aws",
                       args={"name": "edge", "guacd_source": "198.51.100.7"},
                       initiator_id=uuid.uuid4(), engagement_id=eng)
        approve(db, staged, confirmer_id=uuid.uuid4(), confirmer_name="second", is_interactive=True,
                can_write=True, confirmer_denied=False, secrets={"aws_key": "k", "aws_secret": "s"})
    run = next(c for c in ec2.calls if c["Action"] == "RunInstances")
    assert run["SecurityGroup.1"] == f"registrar-{ENG}"
    assert {(p[1], p[3]) for p in _group(ec2)["in"]} == {
        (port, f"{ip}/32") for port in (22, 80, 443) for ip in ("203.0.113.1", "198.51.100.7")}


def test_an_approval_after_a_failed_one_launches_behind_the_whole_firewall(ec2, session_factory, monkeypatch):
    monkeypatch.setattr(service, "seed_firewall_rules", lambda _guacd=None: SEED)
    ec2.refuse_change = 3  # the default egress rule stays
    with session_factory() as db:
        for attempt in range(2):
            staged = stage(db, verb="create_node", provider="aws", args={"name": "edge"},
                           initiator_id=uuid.uuid4(), engagement_id=uuid.UUID(int=5))
            try:
                approve(db, staged, confirmer_id=uuid.uuid4(), confirmer_name="second", is_interactive=True,
                        can_write=True, confirmer_denied=False, secrets=SECRETS)
            except BaseHTTPError:
                assert attempt == 0 and "RunInstances" not in ec2.actions()
    assert ec2.actions().count("RunInstances") == 1
    assert (_group(ec2)["in"], _group(ec2)["out"]) == (SEEDED, set())


@pytest.mark.parametrize("args, flagged", [({"engagement_id": ENG[4:]}, False), ({}, True)])
def test_only_a_server_launched_without_its_group_is_flagged(ec2, session_factory, args, flagged):
    """The security group is there from the launch, so no ``set_firewall_rules`` has to follow."""
    with session_factory() as db:
        _run(db, "create_node", name="edge", **args)
        server = db.query(Server).one()
        later = datetime.now(UTC) + service.FIREWALL_GRACE
        assert service.firewall_overdue_ids(db, [server], now=later) == ({server.id} if flagged else set())


def test_a_loopback_guacd_never_becomes_a_rule():
    assert all(r.get("source") != "127.0.0.1" for r in service.seed_firewall_rules("127.0.0.1"))


def test_an_engagement_tag_stands_next_to_the_callers_tags():
    assert service.provision_args({"engagement_id": "x", "tags": ["c2"]})["tags"] == ["eng-x", "c2"]


def test_the_form_provisions_on_aws_then_reboots_and_destroys(ec2, client, app, session_factory, hooks):
    from tests.conftest import install_setting
    install_setting(app, aws_key="k", aws_secret="s", fw_relay_host="203.0.113.1")
    page = client.get("/registrar/provision?provider=aws").get_data(as_text=True)
    assert "t3.micro" in page and "s-1vcpu-1gb" not in page
    made = client.post("/registrar/provision", data={
        "name": "edge", "provider": "aws", "size": "t3.small", "region": "us-east-1",
        "ssh_public_key": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIexample"})
    assert made.status_code == 302, made.get_data(as_text=True)[:2000]
    with session_factory() as db:
        server = db.query(Server).one()
        assert (server.provider, server.provider_ref, server.ip) == ("aws", "i-1", "198.51.100.20")
        server_id = server.id
    assert "notice=" in client.post(f"/registrar/server/{server_id}/reboot").location
    assert "RebootInstances" in ec2.actions()
    assert "notice=" in client.post(f"/registrar/server/{server_id}/destroy").location
    with session_factory() as db:
        assert db.get(Server, server_id).state.value == "destroyed"
    assert client.post(f"/registrar/server/{server_id}/destroy").status_code == 409


@pytest.fixture
def aws_server(ec2, session_factory):
    """A running EC2 server in the inventory, with the address it was launched with."""
    with session_factory() as db:
        _run(db, "create_node", name="edge")
        return db.query(Server).one().id


SECRETS = {"aws_key": "k", "aws_secret": "s"}


def _run(db, verb, **args):
    execute_self_serve(db, verb=verb, provider="aws", args=args or {"provider_ref": "i-1"},
                       is_interactive=True, can_write=True, is_admin=True, secrets=SECRETS)


def test_a_stopped_server_has_no_address_until_it_runs_again(ec2, session_factory, aws_server):
    with session_factory() as db:
        server = db.get(Server, aws_server)
        assert server.ip == "198.51.100.20"
        _run(db, "stop_node")
        assert server.ip is None
        refresh_server_ip(db, server, secrets=SECRETS)  # "stopping" still names the old address
        assert server.ip is None
        ec2.ip = "198.51.100.77"
        _run(db, "start_node")
        assert server.ip == "198.51.100.77"


def test_a_start_that_gets_no_address_in_time_leaves_none(ec2, session_factory, aws_server):
    with session_factory() as db:
        server = db.get(Server, aws_server)
        ec2.ip = None
        _run(db, "start_node")
        assert server.ip is None
        ec2.ip = "198.51.100.77"
        refresh_server_ip(db, server, secrets=SECRETS)
        assert server.ip == "198.51.100.77"


def test_a_reboot_keeps_the_address(session_factory, aws_server):
    with session_factory() as db:
        _run(db, "restart_node")
        assert db.get(Server, aws_server).ip == "198.51.100.20"


@pytest.mark.parametrize("state, now", [("running", "198.51.100.77"), ("stopped", None)])
def test_a_change_made_outside_lotek_is_noticed(ec2, session_factory, aws_server, state, now):
    ec2.node["state"], ec2.ip = state, now
    with session_factory() as db:
        server = db.get(Server, aws_server)
        refresh_server_ip(db, server, secrets=SECRETS)
        assert server.ip == now


def test_a_server_the_provider_lost_has_no_address(ec2, session_factory, aws_server):
    ec2.node["state"] = "terminated"
    with session_factory() as db:
        server = db.get(Server, aws_server)
        server.state = ServerState.missing  # what the reconcile makes of it
        refresh_server_ip(db, server, secrets=SECRETS)
        assert server.ip is None


def test_a_provider_that_does_not_answer_leaves_the_address(ec2, session_factory, aws_server, monkeypatch):
    monkeypatch.setattr(ec2, "request", lambda *_a: 1 / 0)
    with session_factory() as db:
        server = db.get(Server, aws_server)
        refresh_server_ip(db, server, secrets=SECRETS)
        assert server.ip == "198.51.100.20"


@pytest.mark.parametrize("provider, survives", [
    ("vultr", True), ("null", True), ("aws", False), ("incus", False),
])
def test_which_address_survives_a_stop(provider, survives):
    secrets = {f"{provider}_key": "k", f"{provider}_secret": "s"}
    assert get_compute(provider, secrets=secrets).address_survives_stop is survives


def test_execute_self_serve_reports_a_refused_size(ec2, session_factory):
    with session_factory() as db, pytest.raises(ValueError, match="instance type"):
        execute_self_serve(db, verb="create_node", provider="aws", args={"name": "edge", "size": "nope"},
                           is_interactive=True, can_write=True, is_admin=True)
