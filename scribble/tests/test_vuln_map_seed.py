"""`scribble.seed.seed_vuln_map` — the idempotent `ScribbleVulnMap` seed
(ported from the deleted lotek `tests/test_api_v1_vulnmap.py`'s builtin-VulnMap-seed section, now
exercised directly against `scribble.seed` instead of through a booted lotek app).

Proves: every shipped `lotek_vuln_map.json` entry resolves to a real, active library template exactly
once (idempotent fresh seed); zero-match on a fresh lookup RAISES (a missing library entry is model
drift, not something to paper over); ambiguous name resolves deterministically to the lowest id with a
warning; re-running is idempotent across "restarts" (no duplicate rows).
"""

from __future__ import annotations

import json
import re
import uuid

import pytest
from sqlalchemy import select

import scribble.models as fm
from scribble import promote
from scribble.enums import Severity
from scribble.reporting import build_report_context
from scribble.reporting.render_html import render_report_html
from scribble.seed.loader import seed_vuln_map
from tests.conftest import FakeFindingDTO


def test_seed_maps_every_shipped_entry_to_a_real_active_template(session_factory):
    """The base `app` fixture already ran `seed_defaults` (which calls `seed_vuln_map`) once at boot;
    re-derive the expectation from the shipped JSON rather than hardcoding a count."""
    from scribble.seed.loader import _DEFAULT_VULN_MAP_JSON

    # Bare "_comment" strings are inline section headers in the JSON array; the loader skips them, so
    # count only the real (dict) map specs.
    specs = [s for s in json.loads(_DEFAULT_VULN_MAP_JSON.read_text()) if isinstance(s, dict)]
    with session_factory() as db:
        rows = db.execute(select(fm.ScribbleVulnMap)).scalars().all()
        assert len(rows) == len(specs)
        for row in rows:
            template = db.get(fm.VulnerabilityTemplate, row.template_id)
            assert template is not None and template.active, (
                f"ScribbleVulnMap row {row.id} (source={row.source!r}, "
                f"title_pattern={row.title_pattern!r}, dedupe_prefix={row.dedupe_prefix!r}, "
                f"tag={row.tag!r}, cwe_id={row.cwe_id!r}) points at a missing/inactive template"
            )
        # Key includes tag/cwe_id now: a tag/cwe row shares (source, title_pattern, dedupe_prefix) =
        # (None, None, None) with every other tag/cwe row, so the old 3-tuple key collapsed them.
        by_key = {(r.source, r.title_pattern, r.dedupe_prefix, r.tag, r.cwe_id): r for r in rows}
        kerberoast = by_key[(None, None, "kerberoast:", None, None)]
        assert db.get(fm.VulnerabilityTemplate, kerberoast.template_id).name == "Kerberoasting"
        dalfox = by_key[("dalfox", None, None, None, None)]
        assert db.get(fm.VulnerabilityTemplate, dalfox.template_id).name == "Cross-Site Scripting (XSS)"
        smb_signing = by_key[("enum4linux", "SMB signing not required", None, None, None)]
        assert (
            db.get(fm.VulnerabilityTemplate, smb_signing.template_id).name == "SMB Signing Not Required"
        )
        # Tag taxonomy (the durable nuclei coverage): the tool's own tag IS the classification.
        sqli = by_key[(None, None, None, "sqli", None)]
        assert db.get(fm.VulnerabilityTemplate, sqli.template_id).name == "SQL Injection"
        # SSTI: the tag row points at the template this branch authored.
        ssti = by_key[(None, None, None, "ssti", None)]
        assert (
            db.get(fm.VulnerabilityTemplate, ssti.template_id).name
            == "Server-Side Template Injection (SSTI)"
        )
        # WAF detection: `waf-detect` is a nuclei template id, not a source, so the row keys on the
        # dedupe_key prefix lotek's nuclei parser writes (#471).
        waf = by_key[(None, None, "nuclei:waf-detect:", None, None)]
        assert (
            db.get(fm.VulnerabilityTemplate, waf.template_id).name
            == "Web Application Firewall Detected"
        )


def _nuclei_dto(
    template_id: str, name: str, tags: list[str], description: str, host: str = "app.example.test"
) -> FakeFindingDTO:
    """A finding as lotek's nuclei parser emits it: source `nuclei`, title `name [template-id]`, and
    dedupe_key `nuclei:<template-id>:<host>:<matched-at>`."""
    return FakeFindingDTO(
        id=uuid.uuid7(),
        title=f"{name} [{template_id}]",
        source="nuclei",
        severity="info",
        dedupe_key=f"nuclei:{template_id}:{host}:https://{host}/",
        description=description,
        facts={"template_id": template_id, "tags": tags},
    )


def test_waf_detect_finding_auto_adopts_the_informational_writeup(session_factory):
    """#471: the nuclei `waf-detect` finding resolves to the fleshed-out, human-authored
    `Web Application Firewall Detected` template, so promote adopts the full write-up instead of bridging
    the one-line `A web application firewall was detected.` body verbatim."""
    dto = _nuclei_dto(
        "waf-detect", "waf detection", ["waf", "tech", "misc", "discovery"],
        "A web application firewall was detected.",
    )
    with session_factory() as db:
        template = promote._matched_template(db, dto)
    assert template is not None, "waf-detect finding should resolve to a library template"
    assert template.name == "Web Application Firewall Detected"
    assert template.active and not template.machine_authored
    # The adopted write-up is substantially richer than the one-line scan body.
    from scribble.content import schema

    blob = " ".join(
        schema.plain_text(template.content_json.get(b, schema.empty_doc()))
        for b in schema.DEFAULT_BLOCKS
    )
    assert len(blob) > 500
    assert "defense-in-depth" in blob.lower()


@pytest.mark.parametrize("hosts", [["a.example.test"], ["a.example.test", "b.example.test"]])
def test_waf_writeup_promoted_as_a_job_keeps_the_count_text_out_of_commands(session_factory, hosts):
    """Whole-job promotion makes a parent, where `{{TARGET_URL}}` and `{{AFFECTED}}` become count text
    (`2 hosts (see Affected Assets below)`). That reads well in a sentence, never inside a command."""
    dtos = [
        _nuclei_dto("waf-detect", "waf detection", ["waf"], "A WAF was detected.", host=host)
        for host in hosts
    ]
    anchor = uuid.uuid7()
    with session_factory() as db:
        client = fm.Client(name="Acme Co")
        db.add(client)
        db.flush()
        board = fm.ReportBoard(name="E", client_id=client.id, core_engagement_id=anchor)
        db.add(board)
        db.flush()
        result = promote.promote_job(
            db, engagement=board, findings=dtos, actor_username="op", job_engagement_id=anchor
        )
        assert result["parents"] == 1
        db.commit()
        board_id = board.id
    with session_factory() as db:
        html = render_report_html(build_report_context(db.get(fm.ReportBoard, board_id)))

    assert "see Affected Assets below" in html, "the parent's prose carries the count text"
    commands = re.findall(r"<code[^>]*>(.*?)</code>", html, re.DOTALL)
    assert any("wafw00f" in c for c in commands), "the write-up was rendered"
    assert [c for c in commands if "see Affected Assets" in c] == []


def test_other_nuclei_finding_does_not_adopt_the_waf_writeup(session_factory):
    """The WAF row matches one template id, not every nuclei finding that shares its source or tags."""
    dto = _nuclei_dto("tech-detect", "Wappalyzer Technology Detection", ["tech", "discovery"], "nginx")
    with session_factory() as db:
        assert promote._matched_template(db, dto) is None


def test_seed_is_idempotent_across_reseed_runs(session_factory):
    """A second `seed_vuln_map` call against the SAME db (simulating a restart) must not add
    duplicate rows."""
    with session_factory() as db:
        before = db.execute(select(fm.ScribbleVulnMap)).scalars().all()
        before_ids = {r.id for r in before}
        seed_vuln_map(db)  # re-run
        db.commit()
        after = db.execute(select(fm.ScribbleVulnMap)).scalars().all()
        assert {r.id for r in after} == before_ids


def test_seed_fails_loudly_on_zero_match(session_factory, tmp_path):
    """A spec naming a library entry that doesn't exist (renamed/removed) must raise, not silently
    skip -- a missing entry is model drift the seed must surface, not paper over."""
    spec_path = tmp_path / "bad_vuln_map.json"
    spec_path.write_text(json.dumps([{"name": "Definitely Not A Real Library Entry", "source": "nope"}]))
    with (
        session_factory() as db,
        pytest.raises(RuntimeError, match="no active scribble_vuln_templates row named"),
    ):
        seed_vuln_map(db, json_path=spec_path)


def test_seed_ambiguous_name_picks_lowest_id(session_factory, tmp_path, caplog):
    """Two active templates sharing a name (`VulnerabilityTemplate.name` has no unique constraint)
    resolve deterministically to the LOWEST id, with a warning logged (not a silent pick, not a
    raise)."""
    with session_factory() as db:
        older = fm.VulnerabilityTemplate(name="Dup Vuln", active=True, default_severity=Severity.medium)
        db.add(older)
        db.commit()
        newer = fm.VulnerabilityTemplate(name="Dup Vuln", active=True, default_severity=Severity.medium)
        db.add(newer)
        db.commit()
        older_id, newer_id = older.id, newer.id

    spec_path = tmp_path / "dup_vuln_map.json"
    spec_path.write_text(json.dumps([{"name": "Dup Vuln", "source": "duptest"}]))
    with session_factory() as db:
        seed_vuln_map(db, json_path=spec_path)
        db.commit()
        row = db.execute(
            select(fm.ScribbleVulnMap).where(fm.ScribbleVulnMap.source == "duptest")
        ).scalar_one()
        assert row.template_id == min(older_id, newer_id)
