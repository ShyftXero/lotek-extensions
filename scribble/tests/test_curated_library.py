"""The curated library + assessment-bucket checklists (``curated_vulnerabilities.json`` +
``seed/checklists/{bucket}.json``) and the bulk machine-import route.

Guards:
  * the merged library seeds (richer than FACTION: tags + references + CVSS carried through);
  * NO seeded template carries an unresolved ``{{token}}`` that isn't a known builtin — the whole-library
    jinja-safety property, since scribble jinja-renders content and one bad ``{{ }}`` blanks the block;
  * the seven assessment buckets seed as coverage checklists with items;
  * ``POST /machine/templates/bulk`` creates many, is idempotent by name, and marks rows machine-authored.
"""
from __future__ import annotations

import re

from scribble.enums import ChecklistKind, Severity
from scribble.models import ChecklistTemplate, VulnerabilityTemplate

M = "/scribble/machine"

# Valid double-brace tokens after seeding: the COMPANY_NAME builtin + the report-variable keys.
KNOWN_TOKENS = {
    "COMPANY_NAME", "AFFECTED", "DOMAIN", "TARGET_URL", "TARGET_HOST", "TARGET_PORT",
    "MAX_SEVERITY", "AFFECTED_COUNT", "ACCOUNTS", "OBJECTS",
}
_DB_RE = re.compile(r"\{\{\s*([^{}]*?)\s*\}\}")

# ext#313 Class A: scan-resolved author fill-ins that must NOT survive as single-brace literals.
_CLASS_A_PLACEHOLDERS = {
    "{url}", "{host}", "{hostname}", "{ip}", "{ip_address}", "{port}", "{domain}",
    "{company_name}", "{company}", "{customer}", "{organization}",
}

BUCKETS = {
    "external-network": "external",
    "internal-network-unauth": "internal",
    "internal-ceded-access": "internal",
    "webapp-unauth": "web-app",
    "webapp-auth": "web-app",
    "cloud-assessment": "cloud",
    "red-team-vapt": "red-team",
}


def test_merged_library_seeds_with_tags_and_references(session_factory):
    with session_factory() as db:
        # a representative merged entry exists and carries applicability tags
        tls = db.query(VulnerabilityTemplate).filter_by(name="Insecure SSL/TLS Configuration").one()
        tag_names = {t.name for t in tls.tags}
        assert {"scope:external", "scope:internal"} & tag_names, tag_names
        # a distinct root cause was NOT merged into the one above (true-variants-only policy)
        assert db.query(VulnerabilityTemplate).filter_by(
            name="Insecure SSL/TLS Certificate Configuration").count() == 1
        # the merged library is sizeable (sanity floor, not an exact pin — that lives in test_seed_content)
        assert db.query(VulnerabilityTemplate).count() >= 300


def test_no_seeded_template_has_an_unresolved_jinja_token(session_factory):
    """Every ``{{ }}`` in rendered content must be a known builtin; anything else blanks the block at
    report render. Covers the whole seeded library (FACTION + lotek + curated)."""
    offenders: list[tuple[str, str]] = []
    with session_factory() as db:
        for tmpl in db.query(VulnerabilityTemplate).all():
            blob = " ".join(str(v) for v in (tmpl.content_html or {}).values())
            for raw in _DB_RE.findall(blob):
                key = raw.split("|")[0].split()[0].strip() if raw.strip() else ""
                if key.upper() not in KNOWN_TOKENS:
                    offenders.append((tmpl.name, raw[:40]))
    assert offenders == [], f"unresolved jinja tokens in seeded templates: {offenders[:10]}"


def test_no_seeded_template_has_a_class_a_placeholder(session_factory):
    """ext#313: the scan-resolved fill-ins ({host}/{url}/{port}/{domain}/{company_name}/...) must render
    as resolver tokens, never as single-brace literals that print as junk in the report."""
    offenders: list[tuple[str, str]] = []
    with session_factory() as db:
        for tmpl in db.query(VulnerabilityTemplate).all():
            blob = " ".join(str(v) for v in (tmpl.content_html or {}).values())
            blob += " " + " ".join(str(v) for v in (tmpl.content_json or {}).values())
            for ph in _CLASS_A_PLACEHOLDERS:
                if ph in blob:
                    offenders.append((tmpl.name, ph))
    assert offenders == [], f"Class A placeholders survived seeding: {offenders[:10]}"


def test_migration_rewrite_is_boundary_safe_and_idempotent():
    """ext#313 data migration: {ip} must not match inside {ip_address}, and a second pass is a no-op."""
    import importlib.util
    from pathlib import Path

    mig = Path(__file__).parent.parent / "scribble" / "migrations" / "versions" / \
        "a3f1c9d4e072_vuln_template_class_a_resolver_vars.py"
    spec = importlib.util.spec_from_file_location("_mig_313", mig)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    doc = {"d": {"t": "x {ip} y {ip_address} z {port} {company} {organization}"}}
    new, changed = mod._rewrite(doc)
    assert changed is True
    assert new["d"]["t"] == "x {{TARGET_HOST}} y {{TARGET_HOST}} z {{TARGET_PORT}} {{COMPANY_NAME}} {{COMPANY_NAME}}"
    # string-typed JSON column (sqlite) round-trips as a string
    s_new, s_changed = mod._rewrite('{"t": "a {url} b"}')
    assert s_changed and s_new == '{"t": "a {{TARGET_URL}} b"}'
    # idempotent: a converted doc has nothing left to change
    assert mod._rewrite(new) == (new, False)
    assert mod._rewrite(None) == (None, False)


def test_builder_normalize_braces_emits_resolver_not_class_a():
    """ext#313 drift-guard: ``build_vuln_library.normalize_braces`` must emit the resolver token for every
    Class A placeholder, so a seed REGEN reproduces the fix instead of silently reverting it to a
    single-brace ``{host}`` literal. Red against a builder that still emits single-brace."""
    import importlib.util
    from pathlib import Path

    bvl = Path(__file__).parent.parent.parent / "scripts" / "build_vuln_library.py"
    spec = importlib.util.spec_from_file_location("_bvl_313", bvl)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    assert "TARGET_PORT" in mod.KNOWN_TOKENS

    # every Class A fill-in, single-brace AND double-brace source form, must come out as a resolver token
    expected = {
        "{url}": "{{TARGET_URL}}", "{host}": "{{TARGET_HOST}}", "{hostname}": "{{TARGET_HOST}}",
        "{ip}": "{{TARGET_HOST}}", "{ip_address}": "{{TARGET_HOST}}", "{port}": "{{TARGET_PORT}}",
        "{domain}": "{{DOMAIN}}", "{company_name}": "{{COMPANY_NAME}}", "{company}": "{{COMPANY_NAME}}",
        "{customer}": "{{COMPANY_NAME}}", "{organization}": "{{COMPANY_NAME}}",
    }
    for ph, tok in expected.items():
        inner = ph.strip("{}")
        out = mod.normalize_braces(f"the {ph} thing and {{{{{inner}}}}} too")
        assert ph not in out, f"single-brace {ph} survived builder: {out}"
        assert out == f"the {tok} thing and {tok} too", out

    # boundary-safe: {ip} must not match inside {ip_address}
    assert mod.normalize_braces("a {ip} b {ip_address} c") == "a {{TARGET_HOST}} b {{TARGET_HOST}} c"
    # a literal {{TARGET_PORT}} in the source survives as a resolver token (not downgraded to {target_port})
    assert mod.normalize_braces("p {{TARGET_PORT}} q") == "p {{TARGET_PORT}} q"


def test_builder_and_migration_share_one_class_a_map():
    """ext#313 single-source-of-truth: the builder and the migration load the SAME Class A map, so they
    can never drift (the bug this guards is two hand-maintained copies going out of sync)."""
    import importlib.util
    from pathlib import Path

    canon = Path(__file__).parent.parent / "scribble" / "seed" / "class_a_tokens.py"
    spec = importlib.util.spec_from_file_location("_ca_313", canon)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    bvl = Path(__file__).parent.parent.parent / "scripts" / "build_vuln_library.py"
    bspec = importlib.util.spec_from_file_location("_bvl_map_313", bvl)
    bmod = importlib.util.module_from_spec(bspec)
    bspec.loader.exec_module(bmod)

    from scribble.seed.class_a_tokens import CLASS_A_RESOLVER
    assert bmod._CLASS_A_RESOLVER == CLASS_A_RESOLVER == mod.CLASS_A_RESOLVER


def test_assessment_bucket_checklists_seed(session_factory):
    with session_factory() as db:
        for slug, category in BUCKETS.items():
            tmpl = db.query(ChecklistTemplate).filter_by(slug=slug).one()
            assert tmpl.builtin is True
            assert tmpl.kind == ChecklistKind.coverage
            assert tmpl.category == category
            assert len(tmpl.items) > 0, f"{slug} has no items"


def test_bulk_create_templates_is_idempotent_and_machine_authored(client, stub_host, session_factory):
    payload = {"templates": [
        {"name": "Bulk Alpha", "severity": "high", "tags": ["scope:external"],
         "Description": "# Description\n<p>Alpha body for {{COMPANY_NAME}}.</p>", "Recommendation": "<p>Fix.</p>"},
        {"name": "Bulk Beta", "severity": "low", "references": ["https://example.test/beta"]},
    ]}
    r = client.post(f"{M}/templates/bulk", json=payload)
    assert r.status_code == 201, r.get_json()
    body = r.get_json()
    assert body["created"] == 2 and body["skipped"] == 0 and len(body["ids"]) == 2

    # idempotent by name: a replayed body creates nothing new
    r2 = client.post(f"{M}/templates/bulk", json=payload)
    assert r2.status_code == 201, r2.get_json()
    assert r2.get_json()["created"] == 0 and r2.get_json()["skipped"] == 2

    with session_factory() as db:
        alpha = db.query(VulnerabilityTemplate).filter_by(name="Bulk Alpha").one()
        assert alpha.machine_authored is True
        assert alpha.default_severity == Severity.high
        assert {t.name for t in alpha.tags} == {"scope:external"}


def test_bulk_create_templates_rejects_bad_input(client, stub_host):
    assert client.post(f"{M}/templates/bulk", json={}).status_code == 400
    assert client.post(f"{M}/templates/bulk", json={"templates": "nope"}).status_code == 400
    assert client.post(f"{M}/templates/bulk", json={"templates": [{"category": "x"}]}).status_code == 400
    too_many = {"templates": [{"name": f"T{i}"} for i in range(1001)]}
    assert client.post(f"{M}/templates/bulk", json=too_many).status_code == 413


def test_bulk_create_templates_validates_widths_and_types(client, stub_host):
    """A bulk record must fail-closed on an over-wide column, a bad severity, or a wrong-typed field —
    a 400 up front, not a Postgres truncation/500 (or a silently defaulted severity) behind a 201."""
    def one(extra):
        return client.post(f"{M}/templates/bulk", json={"templates": [{"name": "Bad", **extra}]}).status_code
    assert one({"category": "x" * 256}) == 400
    assert one({"cvss_vector": "x" * 256}) == 400
    assert one({"severity": "spicy"}) == 400
    assert one({"cvss_score": "high"}) == 400
    assert one({"references": "nope"}) == 400
    assert one({"tags": "nope"}) == 400
    # a well-formed record still succeeds
    assert one({"severity": "high", "cvss_score": 7.5, "category": "Web", "tags": ["scope:webapp"]}) == 201
    # sibling-gate parity: too many content_json blocks / references -> 400
    assert one({"content_json": {f"b{n}": {"type": "doc", "content": []} for n in range(65)}}) == 400
    assert one({"references": [f"r{n}" for n in range(501)]}) == 400
    # persistent-DoS bound: an oversized single record -> 413 (bulk multiplies it x1000)
    assert one({"Description": "x" * (300 * 1024)}) == 413


def test_bulk_create_templates_sanitizes_content_json(client, stub_host, session_factory):
    """Stored-XSS gate: a bulk caller supplying raw content_json cannot persist executable markup —
    the ProseMirror sanitizer strips it, same as the single-create route."""
    malicious = {"description": {"type": "doc", "content": [
        {"type": "paragraph", "content": [{"type": "text", "text": "safe"}]},
        {"type": "evil_script", "attrs": {"onerror": "alert(1)"}},
    ]}}
    r = client.post(f"{M}/templates/bulk",
                    json={"templates": [{"name": "XSS Probe", "content_json": malicious}]})
    assert r.status_code == 201, r.get_json()
    with session_factory() as db:
        t = db.query(VulnerabilityTemplate).filter_by(name="XSS Probe").one()
        blob = str(t.content_json) + str(t.content_html)
        assert "evil_script" not in blob and "onerror" not in blob
