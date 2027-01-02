"""Phase-3 slice 1 — settings accessors: self-serve deny-list, provision defaults, firewall defaults.

Settings arrive through the host seam (``extras['extension_setting']``); the conftest does not install it,
so a bare ``app`` sees every setting at its built-in default. ``_set_settings`` installs a controllable
hook the way lotek does, so a test drives one key and the accessor sees it immediately.
"""

from __future__ import annotations

from registrar.deps import firewall_defaults, operator_denied, provision_defaults


def _set_settings(app, **values):
    app.extensions["registrar"].extras["extension_setting"] = (
        lambda key, default=None: values.get(key, default)
    )


# --- deny-list -----------------------------------------------------------------

def test_operator_denied_false_when_no_denylist(app):
    with app.app_context():
        assert operator_denied("tester") is False
        assert operator_denied() is False  # current actor, no list configured


def test_operator_denied_matches_case_insensitive_comma_or_whitespace(app):
    _set_settings(app, provision_deny_operators="intern1, Contractor_Bob  carol")
    with app.app_context():
        assert operator_denied("intern1") is True
        assert operator_denied("contractor_bob") is True   # case-folded
        assert operator_denied("CAROL") is True            # whitespace-separated entry
        assert operator_denied("alice") is False


def test_operator_denied_defaults_to_current_actor(app):
    # conftest's default actor is FakeUser(username="tester").
    _set_settings(app, provision_deny_operators="tester")
    with app.app_context():
        assert operator_denied() is True


def test_operator_denied_fails_closed_without_actor(app, hooks):
    # Mounted (a deny-list IS configurable) but the actor cannot be resolved: fail closed — treat as
    # denied, so an unresolvable principal cannot self-serve past the deny-list on a lookup gap.
    hooks["actor"] = None
    _set_settings(app, provision_deny_operators="tester")
    with app.app_context():
        assert operator_denied() is True


def test_operator_denied_fails_closed_when_setting_hook_raises(app):
    # A mounted deny-list that cannot be read (the settings hook raises) fails closed (denied), so an
    # error reading the list can never silently grant self-serve.
    def _boom(key, default=None):
        raise RuntimeError("settings backend down")

    app.extensions["registrar"].extras["extension_setting"] = _boom
    with app.app_context():
        assert operator_denied("tester") is True


def test_operator_denied_false_standalone_without_settings_hook(app):
    # No settings hook at all (standalone / host without a settings seam): no deny-list is configurable,
    # so no one is denied — the single local user self-serves.
    app.extensions["registrar"].extras.pop("extension_setting", None)
    with app.app_context():
        assert operator_denied("tester") is False


# --- provision defaults --------------------------------------------------------

def test_provision_defaults_builtins(app):
    with app.app_context():
        assert provision_defaults() == {
            "provider": "digitalocean", "size": "s-1vcpu-1gb", "region": "nyc1",
            "image": "", "username": "operator",
        }


def test_provision_defaults_from_settings(app):
    _set_settings(app, default_provider="null", default_size="s-2vcpu-4gb", digitalocean_region="sfo3",
                  default_image="ubuntu-24-04-x64", default_username="redop")
    with app.app_context():
        assert provision_defaults() == {
            "provider": "null", "size": "s-2vcpu-4gb", "region": "sfo3",
            "image": "ubuntu-24-04-x64", "username": "redop",
        }


# --- firewall defaults ---------------------------------------------------------

def test_firewall_defaults_builtins(app):
    with app.app_context():
        d = firewall_defaults()
        assert d["relay_host"] == "lotek-pentest.com"
        assert d["allow_current_ip"] is False
        assert d["outbound_open"] is True
        assert d["inbound_rules"] == d["outbound_rules"] == ""


def test_firewall_defaults_from_settings_with_bool_coercion(app):
    _set_settings(app, fw_relay_host="relay.example.com",
                  fw_allow_current_ip="true", fw_outbound_open=False)
    with app.app_context():
        d = firewall_defaults()
        assert d["relay_host"] == "relay.example.com"
        assert d["allow_current_ip"] is True   # "true" string coerced
        assert d["outbound_open"] is False
