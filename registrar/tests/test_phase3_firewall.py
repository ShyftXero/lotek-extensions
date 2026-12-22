"""Phase-3 slice 5 — the firewall engine: compose the default engagement rule set, resolve the lotek relay
host, and GUARANTEE lotek keeps SSH/RDP reach (the relay rule is re-asserted on every edit).
"""

from __future__ import annotations

from registrar import service
from registrar.cloudinit import compose_firewall_rules, ensure_relay_reach


def _inbound(rules):
    return [(r["protocol"], r["port"], r["source"]) for r in rules if r.get("direction") == "inbound"]


def _outbound(rules):
    return [r for r in rules if r.get("direction") == "outbound"]


# --- compose ------------------------------------------------------------------

def test_compose_relay_always_gets_ssh_and_service_ports():
    inbound = _inbound(compose_firewall_rules(relay_ip="10.1.1.1"))
    assert ("tcp", 22, "10.1.1.1") in inbound  # lotek-always-in
    assert ("tcp", 80, "10.1.1.1") in inbound and ("tcp", 443, "10.1.1.1") in inbound


def test_compose_outbound_open_by_default():
    assert [r["protocol"] for r in _outbound(compose_firewall_rules(relay_ip="10.1.1.1"))] == \
        ["tcp", "udp", "icmp"]


def test_compose_outbound_closed_when_opted_out():
    assert _outbound(compose_firewall_rules(relay_ip="10.1.1.1", outbound_open=False)) == []


def test_compose_operator_ip_opt_in_gets_service_ports():
    inbound = _inbound(compose_firewall_rules(relay_ip="10.1.1.1", operator_ip="203.0.113.9"))
    assert ("tcp", 22, "203.0.113.9") in inbound


def test_compose_windows_opens_rdp_only_to_known_sources():
    inbound = _inbound(compose_firewall_rules(relay_ip="10.1.1.1", operator_ip="203.0.113.9",
                                              is_windows=True))
    assert ("tcp", 3389, "10.1.1.1") in inbound      # lotek keeps RDP reach
    assert ("tcp", 3389, "203.0.113.9") in inbound   # the operator keeps RDP reach
    assert not any(p == 3389 and src in ("0.0.0.0/0", "::/0") for _, p, src in inbound)  # never world-open


def test_compose_no_sources_is_inbound_fail_closed():
    rules = compose_firewall_rules(relay_ip=None)
    assert _inbound(rules) == []   # nothing inbound at all -> never world-open by default
    assert _outbound(rules)        # egress still composed


# --- ensure_relay_reach (re-assert on edit) -----------------------------------

def test_ensure_relay_reach_readds_a_dropped_relay_ssh_rule():
    edited = [{"direction": "inbound", "protocol": "tcp", "port": 80, "source": "9.9.9.9"}]
    out = ensure_relay_reach(edited, relay_ip="10.1.1.1")
    assert ("tcp", 22, "10.1.1.1") in _inbound(out)
    assert len(ensure_relay_reach(out, relay_ip="10.1.1.1")) == len(out)  # idempotent


def test_ensure_relay_reach_is_a_noop_without_a_relay_ip():
    edited = [{"direction": "inbound", "protocol": "tcp", "port": 80, "source": "9.9.9.9"}]
    assert ensure_relay_reach(edited, relay_ip=None) == edited


# --- resolve + build ----------------------------------------------------------

def test_resolve_relay_ip_passes_through_a_literal_and_rejects_blank():
    assert service.resolve_relay_ip("203.0.113.5") == "203.0.113.5"
    assert service.resolve_relay_ip("") is None


def test_resolve_relay_ip_resolves_a_hostname(monkeypatch):
    monkeypatch.setattr("registrar.service.socket.gethostbyname", lambda h: "198.51.100.7")
    assert service.resolve_relay_ip("lotek-pentest.com") == "198.51.100.7"


def test_resolve_relay_ip_returns_none_on_failure(monkeypatch):
    def boom(h):
        raise OSError("nxdomain")

    monkeypatch.setattr("registrar.service.socket.gethostbyname", boom)
    assert service.resolve_relay_ip("nope.invalid") is None


def test_build_engagement_firewall_composes_with_the_resolved_relay():
    out = service.build_engagement_firewall(relay_host="lotek-pentest.com",
                                            resolve=lambda h: "198.51.100.7")
    assert out["relay_ip"] == "198.51.100.7"
    assert ("tcp", 22, "198.51.100.7") in _inbound(out["rules"])


def test_build_engagement_firewall_flags_an_unresolved_relay():
    out = service.build_engagement_firewall(relay_host="nope.invalid", resolve=lambda h: None)
    assert out["relay_ip"] is None  # the caller must refuse to provision a box lotek cannot reach


# --- chokepoint: set_firewall_rules re-asserts the relay on every edit ---------

def test_set_firewall_rules_dispatch_reasserts_relay_reach():
    res = service._dispatch("set_firewall_rules", "null", {
        "provider_ref": "eng-1",
        "rules": [{"direction": "inbound", "protocol": "tcp", "port": 80, "source": "9.9.9.9"}],
        "relay_ip": "10.1.1.1",
    })
    applied = res["firewall"]["rules"]
    assert any(r.get("direction", "inbound") == "inbound" and r["port"] == 22 and r["source"] == "10.1.1.1"
               for r in applied)


def test_set_firewall_rules_dispatch_reasserts_relay_from_config_without_an_arg(monkeypatch):
    """The guarantee must NOT depend on a caller threading relay_ip: with NO relay_ip in args, _dispatch
    resolves the relay from the configured fw_relay_host and still prepends the non-removable relay rule.
    (The prior test injected relay_ip by hand, which was vacuous — a real surface, e.g. the JSON API,
    never sets it.)"""
    monkeypatch.setattr(service, "_configured_relay_ip", lambda: "10.1.1.1")
    res = service._dispatch("set_firewall_rules", "null", {
        "provider_ref": "eng-1",
        "rules": [{"direction": "inbound", "protocol": "tcp", "port": 80, "source": "9.9.9.9"}],
    })
    applied = res["firewall"]["rules"]
    assert any(r.get("direction", "inbound") == "inbound" and r["port"] == 22 and r["source"] == "10.1.1.1"
               for r in applied)
