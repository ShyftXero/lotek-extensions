"""Single source of truth for the ext#313 Class A placeholder -> resolver-token map.

Class A is the scan-resolved subset of legacy FACTION single-brace fill-ins. ``resolver.build_context``
populates every target, so each maps to a real value at report render. Two consumers import this one map
so they can never drift:

  * ``scribble/migrations/versions/a3f1c9d4e072_...`` backfills a pre-existing deployment.
  * ``scripts/build_vuln_library.py`` emits the resolver form at seed-regen time (path-loads this file so
    the standalone builder keeps its stdlib-only, ``python3 -I`` operation).

Each key ends in ``}`` so a literal replace never matches a longer token (``{ip}`` never hits
``{ip_address}``). Keep this module dependency-free: the builder imports it without the scribble package.
"""
from __future__ import annotations

CLASS_A_RESOLVER: dict[str, str] = {
    "{url}": "{{TARGET_URL}}",
    "{host}": "{{TARGET_HOST}}",
    "{hostname}": "{{TARGET_HOST}}",
    "{ip}": "{{TARGET_HOST}}",
    "{ip_address}": "{{TARGET_HOST}}",
    "{port}": "{{TARGET_PORT}}",
    "{domain}": "{{DOMAIN}}",
    "{company_name}": "{{COMPANY_NAME}}",
    "{company}": "{{COMPANY_NAME}}",
    "{customer}": "{{COMPANY_NAME}}",
    "{organization}": "{{COMPANY_NAME}}",
}
