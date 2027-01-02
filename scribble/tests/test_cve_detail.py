"""CVE detail at promotion, the severity proposals it raises, and the CVE-keyed library (#430).

The host's ``cve_details_for`` hook is a hand-written fake in the fixed ``(details, health)`` contract.
The source, its cache and its egress belong to the extension that provides it, and are tested there.
"""
from __future__ import annotations

import html
import importlib.util
import json
import re
import uuid
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import inspect, select, text

from scribble import enrichment, findings_service
from scribble.content import schema
from scribble.content.render_html import render_block
from scribble.enums import Severity
from scribble.models import BoardFinding, ReportBoard, ScribbleVulnMap, VulnerabilityTemplate
from scribble.promote import promote_job, remap_job_findings
from scribble.reporting.context import build_report_context
from scribble.reporting.render_html import render_report_html
from scribble.templating import resolve_finding
from tests.conftest import FakeFindingDTO

XZ, LOG4J = "CVE-2024-3094", "CVE-2021-44228"


def _rec(**over):
    return {"description": "Backdoor in xz.", "remediation": "Update xz-utils to 5.6.1.",
            "references": ["https://vendor.example/adv"], "fixed_versions": ["xz-utils 5.6.1"],
            "cvss_score": 9.8, "source": "tridentstack", "retrieved_at": "2027-01-01T08:00:00+00:00",
            **over}


class Hook:
    def __init__(self, details=None, health=None):
        self.details, self.health, self.calls = details or {}, health or {"tridentstack": "ok"}, []

    def __call__(self, cves):
        self.calls.append(list(cves))
        return {c: self.details[c] for c in cves if c in self.details}, self.health


@pytest.fixture
def env(app, stub_host, session_factory, clean_vuln_map):
    """``promote(hook, *dtos)`` onto one consented external board; returns the finding ids in order."""
    extras = app.extensions["scribble"].extras
    anchor = uuid.uuid7()

    class Env:
        host, sessions = stub_host, session_factory

        def __init__(self):
            self.new_board()

        def new_board(self):
            """Go on with a fresh board of the same core engagement."""
            with session_factory() as db:
                board = ReportBoard(name="Acme", scope_type="external", core_engagement_id=anchor,
                                    threat_intel_egress_consent=True)
                db.add(board)
                db.commit()
                self.board = board.id

        def report(self):
            with app.app_context(), session_factory() as db:
                return render_report_html(build_report_context(db.get(ReportBoard, self.board)))

        def promote(self, hook, *dtos, kev=None):
            extras["cve_details_for"] = hook
            if kev:
                extras["verdicts_for_cves"] = lambda cves: (
                    {c: {"kev": True, "epss": None} for c in cves if c in kev}, {"kev": "ok"})
            with app.app_context(), session_factory() as db:
                out = promote_job(db, engagement=db.get(ReportBoard, self.board), findings=list(dtos),
                                  actor_username="op", job_engagement_id=anchor)
                db.commit()
                return [out["refs"][d.id] for d in dtos]

        def set_board(self, **values):
            with session_factory() as db:
                for key, value in values.items():
                    setattr(db.get(ReportBoard, self.board), key, value)
                db.commit()

    return Env()


def _dto(cve=XZ, **over):
    return FakeFindingDTO(**{"id": uuid.uuid7(), "title": "xz", "cve": cve, **over})


def _text(finding, block):
    return schema.plain_text((finding.content_json or {}).get(block))


# -- filling ----------------------------------------------------------------------------------------


def test_empty_blocks_and_references_are_filled_with_provenance(env):
    [fid] = env.promote(Hook({XZ: _rec()}), _dto())
    with env.sessions() as db:
        f = db.get(BoardFinding, fid)
        assert _text(f, "description") == "Backdoor in xz."
        assert _text(f, "remediation") == "Update xz-utils to 5.6.1."
        assert [(r["url"], r["source"]) for r in f.references] == [
            ("https://vendor.example/adv", "cve_detail")]
        assert f.cve_detail["cves"][XZ]["source"] == "tridentstack"
        assert f.cve_detail["cves"][XZ]["retrieved_at"] == "2027-01-01T08:00:00+00:00"


def test_text_and_references_that_are_there_stay(env):
    [fid] = env.promote(Hook({XZ: _rec()}), _dto(
        description="Seen on 10.0.0.5.", references=["https://scanner.example/x"]))
    with env.sessions() as db:
        f = db.get(BoardFinding, fid)
        assert _text(f, "description") == "Seen on 10.0.0.5."
        assert _text(f, "remediation") == "Update xz-utils to 5.6.1."  # that one was empty
        assert [r["url"] for r in f.references] == ["https://scanner.example/x"]


def test_several_cves_say_which_is_which(env):
    [fid] = env.promote(Hook({XZ: _rec(), LOG4J: _rec(description="Log4Shell.")}), _dto(f"{XZ} {LOG4J}"))
    with env.sessions() as db:
        assert _text(db.get(BoardFinding, fid), "description") == (
            f"{XZ}: Backdoor in xz.{LOG4J}: Log4Shell.")


def test_one_promotion_asks_once_for_each_cve_and_audits_what_was_sent(env):
    hook = Hook({XZ: _rec()})
    env.promote(hook, _dto(target_host="a", title="a"), _dto(target_host="b", title="b"),
                _dto(LOG4J, title="c"), _dto(None, title="d"))
    assert hook.calls == [[XZ, LOG4J]]
    [(_, kw)] = [c for c in env.host.audit_calls if c[0] == "ext:scribble:cve_detail_lookup"]
    assert kw["after"] == {"engagement_id": str(env.board), "cves": [XZ, LOG4J],
                           "health": {"tridentstack": "ok"}}


def _feed(app, answer, health):
    """Mount a KEV/EPSS feed that answers from ``answer``; returns the list of what it was asked."""
    calls = []

    def hook(cves):
        calls.append(list(cves))
        return {c: answer[c] for c in cves if c in answer}, health

    app.extensions["scribble"].extras["verdicts_for_cves"] = hook
    return calls


def _feed_audits(env):
    return [kw["after"] for action, kw in env.host.audit_calls
            if action == "ext:scribble:threat_intel_lookup"]


@pytest.mark.parametrize("card", [True, False])
def test_a_dead_feed_is_asked_once_for_forty_hosts(env, app, card):
    """Each call waits for the feed's timeout, and a CVE without an answer is in no cache."""
    if card:
        _template(env, cve_ids=[XZ])
    calls = _feed(app, {}, {"kev": "unavailable"})
    ids = env.promote(Hook(), *[_dto(target_host=f"h{n}.example") for n in range(40)])
    assert len(set(ids)) == 40 and calls == [[XZ]]
    assert _feed_audits(env) == [{"engagement_id": str(env.board), "driver": "exploiteer",
                                  "cves": [XZ], "cve_count": 1, "health": {"kev": "unavailable"}}]
    with env.sessions() as db:
        assert [db.get(BoardFinding, fid).threat_intel for fid in ids] == [None] * 40


def test_each_row_gets_its_own_part_of_the_one_feed_answer(env, app):
    answer = {XZ: {"kev": True}, LOG4J: {"kev": False, "epss": 0.5}}
    calls = _feed(app, answer, {"kev": "ok"})
    dtos = [_dto(title="a"), _dto(LOG4J, title="b"), _dto(f"{XZ} {LOG4J}", title="c"), _dto(None, title="d")]
    ids = env.promote(Hook(), *dtos)
    assert calls == [[XZ, LOG4J]]
    with env.sessions() as db:
        snaps = [db.get(BoardFinding, fid).threat_intel for fid in ids]
    assert [set(s["cves"]) if s else None for s in snaps] == [{XZ}, {LOG4J}, {XZ, LOG4J}, None]


def test_rows_that_got_another_cve_ask_the_feed_once_for_what_they_lack(env, app):
    calls = _feed(app, {XZ: {"kev": True}, PAN: {"kev": False, "epss": 0.5}}, {"kev": "ok"})
    dtos = [_dto(target_host=f"h{n}.example") for n in range(3)]
    ids = env.promote(Hook(), *dtos)
    for dto in dtos:
        dto.cve = f"{XZ},{PAN}"
    for _ in range(2):  # and the second time there is nothing new
        assert env.promote(Hook(), *dtos) == ids
    assert calls == [[XZ], [PAN]] and [a["cves"] for a in _feed_audits(env)] == calls
    with env.sessions() as db:
        assert all(set(db.get(BoardFinding, fid).threat_intel["cves"]) == {XZ, PAN} for fid in ids)


def _kev_outage(env, app, how, answer, health):
    """One medium finding, promoted while the KEV feed gives no answer. Returns ``(scan finding, row id)``."""
    if how == "card":
        _template(env, cve_ids=[XZ])
    _feed(app, answer, health)
    dto = _dto(target_host="h.example")
    [fid] = env.promote(Hook({XZ: MILD}), dto)
    return dto, fid


@pytest.mark.parametrize("how", ["flat", "card"])
@pytest.mark.parametrize("answer, health", [
    ({XZ: {"kev": False, "epss": 0.94}}, {"kev": "unavailable", "epss": "ok"}),
    ({XZ: {"kev": False, "epss": 0.94}}, {"kev": "stale", "epss": "ok"}),   # the catalogue may be older
    ({XZ: {"kev": False, "epss": 0.94}}, {"epss": "ok"}),                   # nobody spoke for KEV
    ({XZ: {"kev": False, "epss": None}}, {"kev": "off", "epss": "unavailable", "vulnx": "ok"}),
    ({}, {"kev": "unavailable", "epss": "unavailable"}),
])
def test_a_kev_outage_is_never_stored_as_not_in_kev_and_is_asked_again(env, app, client, how, answer, health):
    dto, fid = _kev_outage(env, app, how, answer, health)
    snap = client.get(f"/scribble/machine/findings/{fid}").get_json()["threat_intel"]
    assert snap is None or snap["cves"][XZ]["kev"] is None
    assert _pending(env) == []
    pages = [fid] if how == "flat" else [fid, _parent(env, fid).id]
    for page in pages:
        assert f"Not checked against CISA KEV: {XZ}." in _page(client, page)

    calls = _feed(app, {XZ: {"kev": True, "epss": 0.94}}, {"kev": "ok", "epss": "ok"})
    details = Hook({XZ: MILD})
    for _ in range(2):  # and the second time it is known
        assert env.promote(details, dto) == [fid]
    assert calls == [[XZ]] and details.calls == []
    [(_, suggested, reason, _)] = _pending(env)
    assert suggested is Severity.high and "CISA KEV" in reason
    for page in pages:
        assert "Not checked against CISA KEV" not in _page(client, page)


def test_another_scan_of_the_host_asks_again_too(env, app):
    _, fid = _kev_outage(env, app, "card", {}, {"kev": "unavailable"})
    calls = _feed(app, {XZ: {"kev": True}}, {"kev": "ok"})
    assert env.promote(Hook(), _dto(target_host="h.example")) == [fid]
    assert calls == [[XZ]] and [p[1] for p in _pending(env)] == [Severity.high]


def test_another_feed_that_knows_of_exploitation_counts_while_kev_is_down(env, app, client):
    _, fid = _kev_outage(env, app, "flat", {XZ: {"kev": True}}, {"kev": "unavailable", "vulnx": "ok"})
    assert [p[1] for p in _pending(env)] == [Severity.high]
    assert "Not checked against CISA KEV" not in _page(client, fid)


def test_a_cve_that_no_feed_lists_was_checked_when_kev_answered(env, app, client):
    dto, fid = _kev_outage(env, app, "flat", {}, {"kev": "ok", "epss": "unavailable"})
    assert "Not checked against CISA KEV" not in _page(client, fid)
    calls = _feed(app, {}, {"kev": "ok"})
    env.promote(Hook(), dto)
    assert calls == []


@pytest.mark.parametrize("epss_again, as_of", [(0.95, None), (None, "2026-01-01")])
def test_a_later_kev_answer_is_dated_by_the_oldest_fact_it_stands_with(env, app, epss_again, as_of):
    dto, fid = _kev_outage(env, app, "flat", {XZ: {"kev": False, "epss": 0.94}}, {"kev": "unavailable"})
    with env.sessions() as db:
        f = db.get(BoardFinding, fid)
        f.threat_intel = {**f.threat_intel, "as_of": "2026-01-01"}
        db.commit()
    _feed(app, {XZ: {"kev": True, "epss": epss_again}}, {"kev": "ok"})
    env.promote(Hook(), dto)
    with env.sessions() as db:
        snap = db.get(BoardFinding, fid).threat_intel
    assert snap["as_of"] == (as_of or enrichment._today())
    assert snap["cves"] == {XZ: {"kev": True, "epss": epss_again or 0.94}}


def test_the_page_says_nothing_about_kev_where_no_lookup_is_allowed(env, app, client):
    env.set_board(threat_intel_egress_consent=False)
    _, fid = _kev_outage(env, app, "flat", {}, {"kev": "unavailable"})
    assert "CISA KEV" not in _page(client, fid)


def test_a_re_promote_does_not_look_up_again(env):
    hook, dto = Hook({XZ: _rec()}), _dto()
    env.promote(hook, dto)
    env.promote(hook, dto)
    assert len(hook.calls) == 1


@pytest.mark.parametrize("board", [{"threat_intel_egress_consent": False}, {"scope_type": "internal"}])
def test_without_consent_nothing_leaves(env, board):
    env.set_board(**board)
    hook = Hook({XZ: _rec()})
    [fid] = env.promote(hook, _dto(), kev={XZ})
    assert hook.calls == [] and env.host.audit_calls == []
    with env.sessions() as db:
        assert db.get(BoardFinding, fid).cve_detail is None


def test_a_host_without_the_hook_changes_nothing(env):
    [fid] = env.promote(None, _dto())
    with env.sessions() as db:
        assert db.get(BoardFinding, fid).cve_detail is None


def test_a_single_promote_over_the_machine_api_is_enriched_too(env, app, client):
    dto = _dto(id=7)
    env.host.findings.add_job("job-1", dtos=[dto])
    app.extensions["scribble"].extras["cve_details_for"] = Hook({XZ: _rec()})
    r = client.post(f"/scribble/machine/engagements/{env.board}/findings",
                    json={"lotek_finding_id": 7})
    assert r.status_code == 201, r.get_json()
    body = client.get(f"/scribble/machine/findings/{r.get_json()['finding_id']}").get_json()
    assert body["cve_detail"]["cves"][XZ]["source"] == "tridentstack"


# -- the finding page -------------------------------------------------------------------------------


def _page(client, fid):
    return client.get(f"/scribble/findings/{fid}").get_data(as_text=True)


def test_the_page_shows_provenance_and_suggests_only_beside_other_text(env, client):
    [fid] = env.promote(Hook({XZ: _rec()}), _dto(description="Seen on 10.0.0.5."))
    page = _page(client, fid)
    assert f"{XZ}: from tridentstack, retrieved 2027-01-01." in page
    assert re.search(r'id="scribble-suggestion-description"[^>]*readonly>Backdoor in xz\.</textarea>', page)
    assert 'id="scribble-suggestion-remediation"' not in page  # the block already says exactly that


def test_an_outage_is_told_apart_from_an_unknown_cve(env, client):
    [down] = env.promote(Hook(health={"tridentstack": "rate_limited"}), _dto(title="a"))
    page = _page(client, down)
    assert "tridentstack is rate limited" in page and "do not mean that the CVE is harmless" in page
    [unknown] = env.promote(Hook(), _dto(title="b"))
    page = _page(client, unknown)
    assert "No details found on" in page and "harmless" not in page


# -- severity proposals -----------------------------------------------------------------------------


def _pending(env):
    with env.sessions() as db:
        return [(p.id, p.suggested_severity, p.reason, p.source) for p, _ in
                enrichment.pending_proposals(db, db.get(ReportBoard, env.board))]


def test_a_higher_cvss_is_proposed_and_never_applied(env):
    [fid] = env.promote(Hook({XZ: _rec()}), _dto(severity="medium"))
    [(_, suggested, reason, source)] = _pending(env)
    assert suggested is Severity.critical and source == "tridentstack"
    assert reason == f"{XZ} has CVSS 9.8 (critical)."
    with env.sessions() as db:
        assert db.get(BoardFinding, fid).severity is Severity.medium


@pytest.mark.parametrize("severity, score, kev, want", [
    ("critical", 5.0, True, None),           # never a demotion
    ("critical", 9.8, False, None),          # the same band is no news
    ("low", 5.0, True, Severity.high),       # KEV: at least high
    ("low", None, True, Severity.high),      # also without a score
    ("high", 5.0, True, None),               # the floor is already met
    ("low", None, False, None),              # nothing to argue with
])
def test_what_is_proposed(env, severity, score, kev, want):
    env.promote(Hook({XZ: _rec(cvss_score=score)}), _dto(severity=severity), kev={XZ} if kev else None)
    assert [p[1] for p in _pending(env)] == ([want] if want else [])


def _decide(client, fid, proposal_id, decision, **form):
    return client.post(f"/scribble/findings/{fid}/severity-proposal",
                       data={"proposal_id": str(proposal_id), "decision": decision, **form})


def _severity(env, fid):
    with env.sessions() as db:
        return db.get(BoardFinding, fid).severity


def test_accept_raises_the_finding_and_closes_the_proposal(env, client):
    [fid] = env.promote(Hook({XZ: _rec()}), _dto())
    page = _page(client, fid)
    assert "Set to critical" in page and f"{XZ} has CVSS 9.8" in page
    r = _decide(client, fid, _pending(env)[0][0], "accept")
    assert r.location.endswith(f"/findings/{fid}")
    assert _severity(env, fid) is Severity.critical and _pending(env) == []
    assert "Set to critical" not in _page(client, fid)


def test_dismiss_leaves_the_finding_and_goes_back_to_the_board(env, client):
    [fid] = env.promote(Hook({XZ: _rec()}), _dto())
    r = _decide(client, fid, _pending(env)[0][0], "dismiss", back="board")
    assert r.location.endswith(f"/engagements/{env.board}")
    assert _severity(env, fid) is Severity.medium and _pending(env) == []


def test_a_proposal_is_answered_only_through_its_own_finding(env, client):
    _, other = env.promote(Hook({XZ: _rec()}), _dto(title="a"), _dto(None, title="b"))
    _decide(client, other, _pending(env)[0][0], "accept")
    assert len(_pending(env)) == 1
    assert _decide(client, other, _pending(env)[0][0], "maybe").status_code == 400


def test_a_viewer_sees_the_proposal_but_cannot_answer_it(env, client):
    [fid] = env.promote(Hook({XZ: _rec()}), _dto())
    env.host.can_write_value = False
    page = _page(client, fid)
    assert "Severity may be too low" in page and "Set to critical" not in page
    assert _decide(client, fid, _pending(env)[0][0], "accept").status_code == 403


def test_accepting_an_overtaken_proposal_never_lowers_a_severity(env, app):
    [fid] = env.promote(Hook({XZ: _rec(cvss_score=7.5)}), _dto())
    with app.app_context(), env.sessions() as db:
        finding = db.get(BoardFinding, fid)
        [(proposal, _)] = enrichment.pending_proposals(db, finding.engagement)
        finding.severity = Severity.critical
        db.flush()
        assert enrichment.pending_proposals(db, finding.engagement) == []
        enrichment.decide(db, proposal, accept=True, decided_by=None)
        assert finding.severity is Severity.critical


def test_the_board_lists_proposals_and_outlines_the_parent_of_a_nested_host(env, client):
    template_id = _template(env, cve_ids=[XZ], default_severity=Severity.medium)
    [fid] = env.promote(Hook({XZ: _rec()}), _dto())
    board = client.get(f"/scribble/engagements/{env.board}").get_data(as_text=True)
    assert "Severity may be too low (1)" in board
    assert re.search(r'has-proposal"\s+title="Severity may be too low: CVE-2024-3094 has', board)
    _decide(client, fid, _pending(env)[0][0], "accept")
    with env.sessions() as db:
        parent = db.get(BoardFinding, db.get(BoardFinding, fid).parent_id)
        assert parent.template_id == template_id
        assert parent.severity is Severity.critical  # the report rates the card by this row


def _board(client, env):
    return client.get(f"/scribble/engagements/{env.board}").get_data(as_text=True)


def _entries(page):
    """The proposal entries of a page, each as its HTML."""
    box = re.search(r'<section class="card scribble-proposals".*?</section>', page, re.S)
    return re.findall(r'<li class="scribble-proposal">.*?(?=<li class="scribble-proposal">|</section>)',
                      box[0], re.S) if box else []


def _answer(client, entry, decision):
    """Press a button of ``entry``: post its form as a browser would."""
    return client.post(re.search(r'action="([^"]+)"', entry)[1], data={
        "proposal_id": re.findall(r'name="proposal_id" value="([^"]+)"', entry),
        "back": re.search(r'name="back" value="([^"]+)"', entry)[1], "decision": decision})


MANY = [f"10.0.0.{n}" for n in range(40)]


def _one_card_by_signature(env):
    _map_source(env, _template(env, "generic", default_severity=Severity.medium))


def _one_card_by_cve(env):
    _template(env, cve_ids=[XZ], default_severity=Severity.medium)


@pytest.mark.parametrize("decision, want", [("accept", Severity.critical), ("dismiss", Severity.medium)])
@pytest.mark.parametrize("library", [_one_card_by_signature, _one_card_by_cve, None])
def test_one_vulnerability_on_many_hosts_is_one_entry_with_one_answer(env, client, library, decision, want):
    if library:
        library(env)
    fids = _scan(env, *MANY, hook=Hook({XZ: _rec()}))
    assert len(_cards(env)) == (1 if library else 40)
    [entry] = _entries(_board(client, env))
    assert ("40 hosts" if library else "40 findings") in entry
    assert all(f"/findings/{fid}" in entry for fid in fids)  # each row stays one click away
    _answer(client, entry, decision)
    assert {_severity(env, fid) for fid in fids} == {want} and _pending(env) == []
    if library:
        assert _parent(env, fids[0]).severity is want
    assert "has-proposal\"" not in _board(client, env)


def test_the_page_of_an_outlined_card_shows_and_answers_its_entry(env, client):
    _one_card_by_cve(env)
    fids = _scan(env, *MANY[:3], hook=Hook({XZ: _rec()}))
    card = _parent(env, fids[0]).id
    [own] = _entries(_page(client, fids[1]))  # the page of a host is about that host alone
    assert _answer(client, own, "dismiss").location.endswith(f"/findings/{fids[1]}")
    assert len(_pending(env)) == 2
    [entry] = _entries(_page(client, card))
    assert "2 hosts" in entry
    assert _answer(client, entry, "accept").location.endswith(f"/findings/{card}")
    assert [_severity(env, f) for f in fids] == [Severity.critical, Severity.medium, Severity.critical]


def test_what_differs_is_asked_apart(env, client):
    _map_source(env, _template(env, "generic", default_severity=Severity.medium))
    hook = Hook({XZ: _rec(), LOG4J: _rec(cvss_score=7.5)})
    a, b = env.promote(hook, _dto(target_host="a"), _dto(LOG4J, target_host="b"))
    first, second = _entries(_board(client, env))
    assert "Set to critical" in first and "Set to high" in second  # worst first
    assert _answer(client, first, "dismiss").location.endswith("#scribble-proposals")  # back to what is left
    assert [p[1] for p in _pending(env)] == [Severity.high]


def test_an_answer_covers_only_the_hosts_that_were_shown(env, client):
    _one_card_by_cve(env)
    _scan(env, "a.example", hook=Hook({XZ: _rec()}))
    [entry] = _entries(_board(client, env))
    [late] = _scan(env, "late.example", hook=Hook({XZ: _rec()}))
    _answer(client, entry, "accept")
    assert len(_pending(env)) == 1 and _severity(env, late) is Severity.medium


def _delete_on_the_page(client, board, fid):
    return client.post(f"/scribble/engagements/{board}/findings/{fid}/delete")


def _delete_in_bulk(client, board, fid):
    return client.post(f"/scribble/api/engagements/{board}/findings/delete", json={"finding_ids": [str(fid)]})


def _delete_by_machine(client, board, fid):
    return client.delete(f"/scribble/machine/findings/{fid}")


def _delete_the_job(client, board, fid):
    return client.post(f"/scribble/engagements/{board}/unadopt-job/job-1/destroy")


@pytest.mark.parametrize("delete", [
    _delete_on_the_page, _delete_in_bulk, _delete_by_machine, _delete_the_job])
def test_a_finding_promoted_again_after_a_delete_is_proposed_from_fresh_evidence(env, client, delete):
    dto = _dto(severity="low")
    env.host.findings.add_job("job-1", owner_id=1, dtos=[dto])
    [fid] = env.promote(Hook({XZ: _rec(cvss_score=5.0)}), dto)
    assert [p[1] for p in _pending(env)] == [Severity.medium]
    assert delete(client, env.board, fid).status_code < 400
    with env.sessions() as db:
        assert db.get(BoardFinding, fid) is None
        assert db.scalars(select(enrichment.EnrichmentProposal)).all() == []
    env.promote(Hook({XZ: _rec()}), dto)
    [(_, suggested, reason, _)] = _pending(env)
    assert suggested is Severity.critical and "CVSS 9.8" in reason


def test_a_new_board_gets_its_own_proposal_after_the_old_one_is_deleted(env, client):
    dto = _dto()
    env.promote(Hook({XZ: _rec()}), dto)
    assert client.post(f"/scribble/engagements/{env.board}/delete").status_code == 302
    with env.sessions() as db:
        assert db.scalars(select(enrichment.EnrichmentProposal)).all() == []
    env.new_board()
    env.promote(Hook({XZ: _rec()}), dto)
    assert [p[1] for p in _pending(env)] == [Severity.critical]


def test_deleting_one_finding_leaves_the_proposals_of_the_others(env, client):
    first, _ = env.promote(Hook({XZ: _rec()}), _dto(title="a"), _dto(title="b"))
    _delete_on_the_page(client, env.board, first)
    assert len(_pending(env)) == 1


# -- the looked-up text in the report, when a template made a parent card ---------------------------


def _parent(env, fid):
    with env.sessions() as db:
        return db.get(BoardFinding, db.get(BoardFinding, fid).parent_id)


def test_what_the_template_lacks_reaches_the_parent_and_the_report(env, client):
    _template(env, cve_ids=[XZ])  # a description, but no remediation and no references
    [fid] = env.promote(Hook({XZ: _rec()}), _dto())
    parent = _parent(env, fid)
    assert _text(parent, "description") == "xz write-up"  # the template's own text stays
    assert _text(parent, "remediation") == "Update xz-utils to 5.6.1."
    report = env.report()
    assert "Update xz-utils to 5.6.1." in report and "https://vendor.example/adv" in report
    assert "Backdoor in xz." not in report
    assert f"{XZ}: from tridentstack, retrieved 2027-01-01." in _page(client, parent.id)


def test_an_empty_description_is_filled_on_the_parent_too(env):
    _template(env, cve_ids=[XZ], content_json={})
    env.promote(Hook({XZ: _rec()}), _dto())
    assert "Backdoor in xz." in env.report()


def test_a_parent_over_several_cves_gets_the_text_of_each(env):
    _map_source(env, _template(env, "generic"))
    fid, _ = env.promote(Hook({XZ: _rec(), LOG4J: _rec(remediation="Update log4j.")}),
                         _dto(target_host="a"), _dto(LOG4J, target_host="b"))
    assert _text(_parent(env, fid), "remediation") == (
        f"{XZ}: Update xz-utils to 5.6.1.{LOG4J}: Update log4j.")


def test_a_parent_that_was_there_before_is_not_touched(env):
    _template(env, cve_ids=[XZ])
    [fid] = env.promote(None, _dto(target_host="a"))
    env.promote(Hook({XZ: _rec()}), _dto(target_host="b"))
    parent = _parent(env, fid)
    assert _text(parent, "remediation") == "" and parent.references == [] and parent.cve_detail is None


def test_mapping_a_job_again_keeps_the_looked_up_text_in_the_report(env, app):
    """Rows that stood alone move under a new card, and the report then prints the card."""
    dto = _dto()
    hook = Hook({XZ: _rec()})
    env.promote(hook, dto)
    assert "Update xz-utils to 5.6.1." in env.report()
    _template(env, cve_ids=[XZ])
    with app.app_context(), env.sessions() as db:
        out = remap_job_findings(db, engagement=db.get(ReportBoard, env.board), job_finding_ids=[dto.id])
        assert out == {"reparented": 1, "parents_created": 1}
        db.commit()
    assert "Update xz-utils to 5.6.1." in env.report()
    assert len(hook.calls) == 1  # from what is stored: nothing is asked again


# -- the CVE-keyed library --------------------------------------------------------------------------


def _template(env, name="xz write-up", **over):
    with env.sessions() as db:
        t = VulnerabilityTemplate(**{
            "name": name, "content_json": {"description": schema.doc_from_text(name)}, "content_html": {},
            **over})
        db.add(t)
        db.commit()
        return t.id


def _map_source(env, template_id):
    with env.sessions() as db:
        db.add(ScribbleVulnMap(source="autorecon", template_id=template_id))
        db.commit()


def _matched(env, **dto):
    [fid] = env.promote(None, _dto(**dto))
    with env.sessions() as db:
        return db.get(BoardFinding, fid).template_id


def test_a_cve_template_wins_over_the_signature_map(env):
    _map_source(env, _template(env, "generic"))
    keyed = _template(env, cve_ids=[LOG4J, XZ])
    assert _matched(env) == keyed


def test_the_signature_map_still_answers_for_other_cves(env):
    generic = _template(env, "generic")
    _map_source(env, generic)
    _template(env, cve_ids=[LOG4J])
    assert _matched(env) == generic


@pytest.mark.parametrize("flag", [{"machine_authored": True}, {"active": False}])
def test_a_machine_authored_or_retired_cve_template_is_not_matched(env, flag):
    generic = _template(env, "generic")
    _map_source(env, generic)
    _template(env, cve_ids=[XZ], **flag)
    assert _matched(env) == generic


def _save(client, fid, mode, name="xz backdoor"):
    return client.post(f"/scribble/findings/{fid}/save-to-library", data={"mode": mode, "name": name})


def test_a_person_names_the_template_and_the_scan_title_stays_behind(env, client):
    [fid] = env.promote(Hook({XZ: _rec()}), _dto(title="NSE check on 192.0.2.40:443"))
    page = _page(client, fid)
    assert re.search(rf'name="name"[^>]* value="{XZ}"', page)
    assert _save(client, fid, "new", name="  ").status_code == 400
    _save(client, fid, "new", name=XZ)
    with env.sessions() as db:
        t = db.get(VulnerabilityTemplate, db.get(BoardFinding, fid).template_id)
        assert t.name == XZ
    client.post(f"/scribble/engagements/{env.board}/delete")  # one board per core engagement
    env.new_board()
    env.promote(None, _dto(title="another scan"))
    report = env.report()
    assert XZ in report and "192.0.2.40" not in report


def test_save_to_library_makes_a_template_the_next_scan_uses(env, client):
    older = _template(env, "older", cve_ids=[XZ])
    with env.sessions() as db:
        db.get(VulnerabilityTemplate, older).active = False
        db.commit()
    [fid] = env.promote(Hook({XZ: _rec()}), _dto(facts={"curl_command": "curl http://10.0.0.5"}))
    with env.sessions() as db:
        db.get(VulnerabilityTemplate, older).active = True
        f = db.get(BoardFinding, fid)
        doc = f.content_json["description"]
        f.content_json = {**f.content_json, "details": schema.doc_from_text("host 10.0.0.5"),
                          "description": {**doc, "content": [
                              *doc["content"],
                              {"type": "figure", "attrs": {"artifactId": str(uuid.uuid7())}}]}}
        db.commit()
    r = _save(client, fid, "new")
    with env.sessions() as db:
        t = db.get(VulnerabilityTemplate, db.get(BoardFinding, fid).template_id)
        assert r.location.endswith(f"/library/{t.id}")
        assert t.cve_ids == [XZ] and t.machine_authored is False
        assert t.references == ["https://vendor.example/adv"]
        # this client's evidence and pictures stay behind
        assert set(t.content_json) == {"description", "remediation"}
        assert "figure" not in str(t.content_json) and "Backdoor in xz." in t.content_html["description"]
        saved = t.id
    assert _matched(env, title="next scan") == saved  # ahead of the older one
    assert "ext:scribble:save_to_library" in [a for a, _ in env.host.audit_calls]


def test_update_changes_the_text_and_keeps_the_rest(env, client):
    tid = _template(env, "generic", machine_authored=True, default_severity=Severity.low,
                    references=["https://a.example"],
                    content_json={"details": schema.doc_from_text("kept")})
    [fid] = env.promote(Hook({XZ: _rec()}), _dto())
    with env.sessions() as db:
        db.get(BoardFinding, fid).template_id = tid
        db.commit()
    _save(client, fid, "update")
    with env.sessions() as db:
        t = db.get(VulnerabilityTemplate, tid)
        assert (t.name, t.default_severity) == ("generic", Severity.low)  # not the name in the form
        assert _text(t, "details") == "kept" and _text(t, "description") == "Backdoor in xz."
        assert t.references == ["https://a.example", "https://vendor.example/adv"]
        assert t.cve_ids == [XZ]
        assert t.machine_authored is True  # saving does not make an agent's template match by itself


def _cards(env):
    """``{title: [hosts]}`` of the board, in order: a card with the rows under it, or a flat finding."""
    with env.sessions() as db:
        rows = db.scalars(select(BoardFinding).where(BoardFinding.engagement_id == env.board)
                          .order_by(BoardFinding.id)).all()
        return [(f.title, [c.target_host for c in rows if c.parent_id == f.id] or [f.target_host])
                for f in rows if f.parent_id is None]


def _scan(env, *hosts, hook=None, **over):
    return env.promote(hook, *[_dto(**{"target_host": h, **over}) for h in hosts])


HOSTS = ("a.example", "b.example")


@pytest.mark.parametrize("save_from", ["card", "row"])
@pytest.mark.parametrize("title", ["xz", "another scanner's title"])
def test_a_repeat_scan_after_a_save_finds_the_same_card(env, client, save_from, title):
    _map_source(env, _template(env, "generic"))
    fid, _ = _scan(env, *HOSTS)
    card = _parent(env, fid).id
    assert _save(client, card if save_from == "card" else fid, "new", name="better").status_code == 302
    printed = env.report().count("a.example")
    assert _scan(env, *HOSTS, title=title)[0] == fid
    assert _cards(env) == [("generic", list(HOSTS))]
    assert env.report().count("a.example") == printed


def test_a_host_that_is_new_after_a_save_joins_the_card_of_its_cve(env, client):
    _map_source(env, _template(env, "generic"))
    fid, _ = _scan(env, *HOSTS)
    card = _parent(env, fid).id
    client.post(f"/scribble/findings/{card}/hosts", data={"target_host": "byhand.example"})
    _save(client, card, "new", name="better")
    _scan(env, *HOSTS, "byhand.example", "c.example")
    assert [(t, sorted(h)) for t, h in _cards(env)] == [
        ("generic", ["a.example", "b.example", "byhand.example", "c.example"])]


def test_two_templates_on_one_card_both_count_in_its_summary(env, client):
    _map_source(env, _template(env, "generic"))
    fid, *_ = _scan(env, *HOSTS)
    _save(client, _parent(env, fid).id, "new", name="better")
    env.promote(None, _dto(LOG4J, target_host="c.example"), _dto(target_host="d.example"))
    assert [t for t, _ in _cards(env)] == ["generic"]
    assert all(h in str(_parent(env, fid).variables) for h in (*HOSTS, "c.example", "d.example"))


def test_a_repeat_scan_after_saving_a_flat_finding_stays_flat(env, client):
    [fid] = _scan(env, "a.example", hook=Hook({XZ: _rec()}))
    _save(client, fid, "new", name="better")
    assert _scan(env, "a.example") == [fid]
    assert _cards(env) == [("xz", ["a.example"])]


def test_a_rule_added_or_retired_between_two_scans_doubles_nothing(env):
    [fid] = _scan(env, "a.example", cve=None)
    template = _template(env, "generic")
    _map_source(env, template)
    assert _scan(env, "a.example", cve=None) == [fid]
    [nested] = _scan(env, "b.example", cve=None)
    with env.sessions() as db:
        db.get(VulnerabilityTemplate, template).active = False
        db.commit()
    assert _scan(env, "a.example", "b.example", cve=None) == [fid, nested]
    assert _cards(env) == [("xz", ["a.example"]), ("generic", ["b.example"])]


def test_what_only_looks_alike_still_gets_its_own_row(env):
    """The same title with another CVE, and the same CVE on another host, are not the same finding."""
    _scan(env, "a.example")
    _template(env, "xz write-up", cve_ids=[XZ])
    _template(env, "log4j write-up", cve_ids=[LOG4J])
    _scan(env, "a.example", cve=LOG4J)
    _scan(env, "b.example")
    assert _cards(env) == [("xz", ["a.example"]), ("log4j write-up", ["a.example"]),
                           ("xz write-up", ["b.example"])]


LOG4J_2 = "CVE-2021-45046"


@pytest.fixture
def two_cve_template(env):
    """A board whose card 'old' holds a LOG4J host, and a newer template 'both' keyed to two CVEs."""
    _template(env, "old", cve_ids=[LOG4J])
    _scan(env, "a.example", cve=LOG4J)
    _template(env, "both", cve_ids=[LOG4J, LOG4J_2])


SPLIT = {"old": ["a.example", "first.example"], "both": ["second.example"]}


@pytest.mark.parametrize("step", [1, -1])
def test_each_cve_of_a_template_finds_its_own_card_in_any_order(env, two_cve_template, step):
    new = [_dto(LOG4J, target_host="first.example"), _dto(LOG4J_2, target_host="second.example")]
    env.promote(None, *new[::step])
    assert dict(_cards(env)) == SPLIT
    _scan(env, "third.example", cve=LOG4J)  # 'both' has a card now, and still does not split the CVE
    assert dict(_cards(env)) == {**SPLIT, "old": [*SPLIT["old"], "third.example"]}


@pytest.mark.parametrize("step", [1, -1])
def test_mapping_a_job_again_finds_the_card_of_each_cve_in_any_order(env, app, step):
    new = [_dto(LOG4J, target_host="first.example"), _dto(LOG4J_2, target_host="second.example")]
    env.promote(None, *new[::step])  # flat: no template yet
    _template(env, "old", cve_ids=[LOG4J])
    _scan(env, "a.example", cve=LOG4J)
    _template(env, "both", cve_ids=[LOG4J, LOG4J_2])
    with app.app_context(), env.sessions() as db:
        remap_job_findings(db, engagement=db.get(ReportBoard, env.board),
                           job_finding_ids=[d.id for d in new])
        db.commit()
    assert {title: sorted(hosts) for title, hosts in _cards(env)} == SPLIT


def test_two_cves_in_either_order_share_one_card(env):
    _template(env, "log4j", cve_ids=[LOG4J])
    _template(env, "log4j again", cve_ids=[LOG4J_2])
    env.promote(None, _dto(f"{LOG4J},{LOG4J_2}", target_host="a.example"),
                _dto(f"{LOG4J_2},{LOG4J}", target_host="b.example"))
    assert _cards(env) == [("log4j", ["a.example", "b.example"])]


# One row can stand for several scan findings: two that resolve to one template on one host share it.


def _pair(*titles, step=1, **over):
    """Two findings on one host, with a CVE each, as one scan reports them."""
    first, second = titles or ("xz backdoor detected", "Log4Shell detected")
    return [_dto(XZ, title=first, target_host="a.example", **over),
            _dto(LOG4J, title=second, target_host="a.example", **over)][::step]


def _key_in_the_library(client, template_id, *cves):
    client.post(f"/scribble/api/templates/{template_id}", json={"cve_ids": list(cves)})


@pytest.fixture(params=["one scan", "other order", "two scans"])
def shared_row(env, request):
    """The one row two findings share under the card 'generic', however they came to share it."""
    _map_source(env, _template(env, "generic"))
    step = -1 if request.param == "other order" else 1
    batches = [[d] for d in _pair()] if request.param == "two scans" else [_pair(step=step)]
    rows = {fid for batch in batches for fid in env.promote(None, *batch)}
    assert len(rows) == 1
    return rows.pop()


@pytest.mark.parametrize("save_from", ["card", "row"])
@pytest.mark.parametrize("ticked", [[XZ], [LOG4J], [XZ, LOG4J]])
def test_a_repeat_scan_after_a_save_finds_a_row_that_two_findings_share(
        env, client, shared_row, save_from, ticked):
    fid = _parent(env, shared_row).id if save_from == "card" else shared_row
    offered = re.findall(r'type="checkbox" name="cve_ids" value="([^"]+)"', _page(client, fid))
    assert sorted(offered) == sorted([XZ, LOG4J])
    client.post(f"/scribble/findings/{fid}/save-to-library",
                data={"mode": "new", "name": "better", "cve_ids": ticked})
    printed = env.report().count("a.example")
    assert set(env.promote(None, *_pair())) == {shared_row}
    assert _cards(env) == [("generic", ["a.example"])]
    assert env.report().count("a.example") == printed
    _scan(env, "new.example", cve=ticked[0])  # and the card still holds that CVE for a new host
    assert _cards(env) == [("generic", ["a.example", "new.example"])]


@pytest.mark.parametrize("cve", [XZ, LOG4J, LOG4J_2])
def test_a_cve_typed_in_the_library_finds_every_finding_a_row_stands_for(env, client, shared_row, cve):
    third = _dto(LOG4J_2, title="Log4j again", target_host="a.example")
    env.promote(None, third)  # the row now stands for three, and the middle one is neither first nor last
    _key_in_the_library(client, _template(env, "better"), cve)
    assert set(env.promote(None, *_pair(), _dto(LOG4J_2, title="Log4j again", target_host="a.example"))) \
        == {shared_row}
    assert _cards(env) == [("generic", ["a.example"])]


@pytest.mark.parametrize("cves", [(XZ, LOG4J), (None, None)])
def test_a_rule_pointed_at_another_template_doubles_no_shared_row(env, cves):
    def pair():
        return [_dto(c, title=t, target_host="a.example") for c, t in zip(cves, "AB", strict=True)]

    _map_source(env, _template(env, "generic"))
    [fid] = set(env.promote(None, *pair()))
    other = _template(env, "other")
    with env.sessions() as db:
        db.scalars(select(ScribbleVulnMap)).one().template_id = other
        db.commit()
    assert set(env.promote(None, *pair())) == {fid}
    assert _cards(env) == [("generic", ["a.example"])]


def test_a_repeat_scan_after_saving_a_flat_row_two_findings_share_stays_flat(env, client):
    [fid] = set(env.promote(None, *_pair("same", "same")))
    client.post(f"/scribble/findings/{fid}/save-to-library",
                data={"mode": "new", "name": "better", "cve_ids": [XZ, LOG4J]})
    assert set(env.promote(None, *_pair("same", "same"))) == {fid}
    assert _cards(env) == [("same", ["a.example"])]


@pytest.mark.parametrize("title", ["xz", "another scanner's title"])
@pytest.mark.parametrize("before, after", [(XZ, f"{XZ},{LOG4J}"), (f"{LOG4J},{XZ}", XZ)])
def test_a_finding_whose_cve_list_changed_after_a_save_is_the_same(env, client, before, after, title):
    _map_source(env, _template(env, "generic"))
    [fid] = _scan(env, "a.example", cve=before)
    _save(client, fid, "new", name="better")
    assert _scan(env, "a.example", cve=after, title=title) == [fid]
    _scan(env, "b.example", cve=after)
    assert _cards(env) == [("generic", ["a.example", "b.example"])]


def test_the_card_with_exactly_these_cves_comes_before_one_that_only_mentions_them(env):
    _map_source(env, _template(env, "broad"))
    _scan(env, "a.example", cve=f"{LOG4J},{XZ}")
    with env.sessions() as db:
        db.query(ScribbleVulnMap).delete()
        db.commit()
    _map_source(env, _template(env, "narrow"))
    _scan(env, "b.example")
    _template(env, "better", cve_ids=[XZ])
    _scan(env, "c.example")
    assert _cards(env) == [("broad", ["a.example"]), ("narrow", ["b.example", "c.example"])]


@pytest.mark.parametrize("step", [1, -1])
def test_a_card_from_before_the_scan_is_chosen_in_any_order(env, step):
    """Equal CVEs in another order reach another template, whose CVE no card on the board holds."""
    _template(env, "old", cve_ids=[XZ])
    _scan(env, "a.example")
    _template(env, "log4j", cve_ids=[LOG4J])
    env.promote(None, *[_dto(f"{XZ},{LOG4J}", target_host="first.example"),
                        _dto(f"{LOG4J},{XZ}", target_host="second.example")][::step])
    assert dict(_cards(env)) == {"old": ["a.example", "first.example"], "log4j": ["second.example"]}


@pytest.mark.parametrize("cve", [XZ, LOG4J])
def test_mapping_a_job_again_moves_a_flat_row_for_each_cve_it_stands_for(env, app, cve):
    first, second = _pair("same", "same")
    env.promote(None, first, second)
    _template(env, "better", cve_ids=[cve])
    with app.app_context(), env.sessions() as db:
        remap_job_findings(db, engagement=db.get(ReportBoard, env.board), job_finding_ids=[first.id])
        db.commit()
    assert _cards(env) == [("better", ["a.example"])]


def test_a_host_added_by_hand_keeps_what_a_scan_saw_on_it(env, client):
    _map_source(env, _template(env, "generic"))
    [a] = _scan(env, "a.example", cve=LOG4J)
    card = _parent(env, a).id
    client.post(f"/scribble/findings/{card}/hosts", data={"target_host": "byhand.example"})
    _scan(env, "byhand.example")
    _key_in_the_library(client, _template(env, "better"), XZ)
    _scan(env, "byhand.example")
    assert _cards(env) == [("generic", ["a.example", "byhand.example"])]


def test_a_row_from_before_the_memory_is_known_by_its_ids_and_its_last_scan(env, client, shared_row):
    with env.sessions() as db:
        db.get(BoardFinding, shared_row).observed_as = None
        db.commit()
    _key_in_the_library(client, _template(env, "better"), XZ, LOG4J)
    for _ in range(2):  # the second time from what the first one wrote down
        assert set(env.promote(None, *_pair())) == {shared_row}
    assert _cards(env) == [("generic", ["a.example"])]


def test_a_corrected_cve_is_the_one_a_save_offers(env, client):
    [fid] = _scan(env, "a.example")
    with env.sessions() as db:
        db.get(BoardFinding, fid).cve_ids = [LOG4J]
        db.commit()
    page = _page(client, fid)
    assert f"New scan findings with {LOG4J} will use it." in page
    _save(client, fid, "new", name="better")
    assert _scan(env, "a.example", cve=LOG4J) == [fid]  # the row is known by what a person typed, too


def test_a_finding_written_by_hand_keeps_its_host_after_a_save_and_a_scan(env, client):
    made = client.post(f"/scribble/machine/engagements/{env.board}/findings",
                       json={"title": XZ, "severity": "high", "target_host": "hand.example"})
    assert made.status_code == 201, made.get_json()
    fid = uuid.UUID(made.get_json()["finding_id"])
    with env.sessions() as db:
        f = db.get(BoardFinding, fid)
        f.cve_ids, f.variables = [XZ], {"NOTE": "typed by hand"}
        db.commit()
    _save(client, fid, "new", name=XZ)
    _scan(env, "scan.example")
    with env.sessions() as db:
        f = db.get(BoardFinding, fid)
        assert (f.target_host, f.variables) == ("hand.example", {"NOTE": "typed by hand"})
    assert _cards(env) == [(XZ, ["hand.example"]), (XZ, ["scan.example"])]
    assert all(h in env.report() for h in ("hand.example", "scan.example"))


@pytest.mark.parametrize("keep_template", [True, False])
def test_a_card_named_like_the_scan_finding_still_takes_new_hosts(env, client, keep_template):
    fid = _scan(env, "a.example")[0]
    _save(client, fid, "new", name="xz")
    [b] = _scan(env, "b.example")
    client.post(f"/scribble/findings/{_parent(env, b).id}/hosts", data={"target_host": "byhand.example"})
    if not keep_template:  # as after the template was deleted from the library
        with env.sessions() as db:
            for f in db.scalars(select(BoardFinding)):
                f.template_id = None
            db.commit()
    _scan(env, "c.example")
    assert _cards(env) == [("xz", ["a.example"]), ("xz", ["b.example", "byhand.example", "c.example"])]


def test_a_row_from_before_scan_ids_is_still_found_by_its_title(env):
    with env.sessions() as db:
        db.add(BoardFinding(engagement_id=env.board, title="xz"))
        db.commit()
    with pytest.raises(KeyError):  # skipped, and no row to point at
        _scan(env, "a.example")
    assert _cards(env) == [("xz", [None])]


@pytest.mark.parametrize("mode", ["new", "update"])
def test_a_save_from_a_card_is_keyed_to_the_cve_of_its_rows(env, client, mode):
    generic = _template(env, "generic")
    _map_source(env, generic)
    fid, _ = _scan(env, *HOSTS)
    card = _parent(env, fid).id
    page = _page(client, card)
    assert f"New scan findings with {XZ} will use it." in page and "has no CVE" not in page
    assert re.search(rf'name="name"[^>]* value="{XZ}"', page)
    saved = uuid.UUID(_save(client, card, mode).location.rsplit("/", 1)[1])
    with env.sessions() as db:
        assert db.get(VulnerabilityTemplate, saved).cve_ids == [XZ]
        db.query(ScribbleVulnMap).delete()
        db.commit()
    client.post(f"/scribble/engagements/{env.board}/delete")
    env.new_board()
    assert _matched(env) == saved


@pytest.mark.parametrize("other", [LOG4J, None])
def test_a_card_over_several_kinds_of_row_asks_which_cve_is_meant(env, client, other):
    _map_source(env, _template(env, "generic"))
    fid, _ = env.promote(None, _dto(target_host="a"), _dto(other, target_host="b"))
    card = _parent(env, fid).id
    page = _page(client, card)
    offered = re.findall(r'type="checkbox" name="cve_ids" value="([^"]+)"', page)
    assert offered == [c for c in (XZ, other) if c]
    assert re.search(r'name="name"[^>]* value=""', page)

    def saved(**form):
        r = client.post(f"/scribble/findings/{card}/save-to-library",
                        data={"mode": "new", "name": "better", **form})
        with env.sessions() as db:
            return db.get(VulnerabilityTemplate, uuid.UUID(r.location.rsplit("/", 1)[1])).cve_ids

    assert saved() == []
    assert saved(cve_ids=[XZ, "CVE-1999-0001"]) == [XZ]  # only what the rows name


def test_a_viewer_cannot_save_to_the_library(env, client):
    [fid] = env.promote(None, _dto())
    env.host.can_write_value = False
    assert _save(client, fid, "new").status_code == 403


def test_the_library_page_edits_cve_ids_and_a_copy_does_not_take_them(env, client):
    tid = _template(env)
    client.post(f"/scribble/api/templates/{tid}", json={"cve_ids": [f" {XZ.lower()}", "", "nonsense"]})
    page = client.get(f"/scribble/library/{tid}").get_data(as_text=True)
    assert f'name="cve_ids" value="{XZ}"' in page
    assert f'var TEMPLATE_ID = "{tid}";' in page  # unquoted, a UUID is a syntax error that kills the page
    copy = client.post(f"/scribble/api/templates/{tid}/duplicate").get_json()["id"]
    with env.sessions() as db:
        assert db.get(VulnerabilityTemplate, uuid.UUID(copy)).cve_ids in (None, [])


def test_pictures_alone_do_not_overwrite_a_template(env):
    """A block that is empty once its pictures are out must not blank the library's text."""
    with env.sessions() as db:
        t = VulnerabilityTemplate(name="t", content_json={"description": schema.doc_from_text("kept")},
                                  content_html={})
        db.add(t)
        db.flush()
        f = BoardFinding(engagement_id=env.board, title="f", template_id=t.id, severity=Severity.low,
                         content_json={"description": {"type": "doc", "content": [{"type": "figure"}]}})
        db.add(f)
        db.flush()
        findings_service.save_to_library(db, f, update=True)
        assert _text(t, "description") == "kept"


def _doc(*blocks):
    return {"type": "doc", "content": list(blocks)}


def _p(*inline):
    return {"type": "paragraph", "content": list(inline)}


def _t(words, *marks):
    return {"type": "text", "text": words, **({"marks": list(marks)} if marks else {})}


def _link(href):
    return _doc(_p(_t("Ask "), _t("the vendor", {"type": "link", "attrs": {"href": href}})))


HOST_VARIABLE = {"type": "variable", "attrs": {"key": "TARGET_HOST"}}
QUOTE = {"type": "blockquote", "content": [_p(_t("As the vendor says."))]}
EDITOR_WRITES = {
    "variable in a sentence": _doc(_p(_t("Seen on "), HOST_VARIABLE, _t(" today."))),
    "only a variable": _doc(_p(HOST_VARIABLE)),
    "variable in a list in a quote": _doc({"type": "blockquote", "content": [
        {"type": "bulletList", "content": [{"type": "listItem", "content": [_p(HOST_VARIABLE)]}]}]}),
    "quote after a paragraph": _doc(_p(_t("Read this:")), QUOTE),
    "only a quote": _doc(QUOTE),
    "marks": _doc(_p(*(_t(m, {"type": m}) for m in ("bold", "italic", "code", "underline", "strike")),
                     _t("both", {"type": "strike"}, {"type": "underline"}))),
    "blocks": _doc({"type": "heading", "attrs": {"level": 3}, "content": [_t("Fix")]},
                   {"type": "orderedList", "content": [{"type": "listItem", "content": [_p(_t("one"))]}]},
                   {"type": "codeBlock", "content": [_t("apt upgrade")]},
                   _p(_t("a"), {"type": "hardBreak"}, _t("{{TARGET_HOST}}"))),
    "web link": _link("https://vendor.example/a"),
    "mail link": _link("mailto:security@vendor.example"),
    "relative link": _link("/docs/patching#steps"),
}


def _save_text(env, client, doc, mode, kind="flat"):
    """Save a finding whose description is ``doc``; return the template's description, JSON and HTML."""
    if kind != "flat":
        _map_source(env, _template(env, "generic"))
    fid, _ = _scan(env, *HOSTS)
    if kind == "card":
        fid = _parent(env, fid).id
    old = _template(env, "old", content_json={"description": schema.doc_from_text("kept")},
                    content_html={"description": "<p>kept</p>"})
    with env.sessions() as db:
        f = db.get(BoardFinding, fid)
        f.template_id, f.content_json = old, {"description": doc}
        db.commit()
    r = _save(client, fid, mode)
    with env.sessions() as db:
        t = db.get(VulnerabilityTemplate, uuid.UUID(r.location.rsplit("/", 1)[1]))
        assert (t.id == old) == (mode == "update")
        return t.content_json.get("description"), t.content_html.get("description")


@pytest.mark.parametrize("mode", ["new", "update"])
@pytest.mark.parametrize("doc", EDITOR_WRITES.values(), ids=EDITOR_WRITES)
def test_what_the_finding_editor_writes_is_saved_unchanged(env, client, doc, mode):
    assert _save_text(env, client, doc, mode) == (doc, render_block(doc))


@pytest.mark.parametrize("mode", ["new", "update"])
@pytest.mark.parametrize("kind", ["card", "row"])
def test_a_card_and_its_rows_are_saved_unchanged_too(env, client, kind, mode):
    doc = EDITOR_WRITES["variable in a sentence"]
    assert _save_text(env, client, doc, mode, kind)[0] == doc


@pytest.mark.parametrize("nothing", [
    {"type": "figure", "attrs": {"caption": "Acme's login"}, "content": []},
    _p({"type": "inlineImage", "attrs": {"artifactId": "1"}}),
    {"type": "blockquote", "content": [{"type": "image", "attrs": {"src": "https://a.example/x.png"}}]},
    {"type": "rawHtml", "content": [_t("<script>")]},
    _p({"type": "variable", "attrs": {"key": {"not": "a name"}}}),
    _p({"type": "variable"}),
], ids=["figure", "inline image", "image in a quote", "unknown node", "bad variable", "no variable"])
def test_a_block_that_is_empty_after_cleaning_replaces_nothing(env, client, nothing):
    assert _save_text(env, client, _doc(nothing), "update") == (
        schema.doc_from_text("kept"), "<p>kept</p>")


@pytest.mark.parametrize("href", [
    "javascript:alert(1)", "java\tscript:alert(1)", " javascript:alert(1)", "data:text/html,x",
    "//evil.example", "/\\evil.example", "", None, 7])
def test_an_unsafe_link_is_saved_as_its_text(env, client, href):
    saved, _ = _save_text(env, client, _link(href), "new")
    assert saved == _doc(_p(_t("Ask "), _t("the vendor")))


def test_every_seeded_template_survives_an_update(env):
    """A finding made from a template has the template's text, so Update must write the same back."""
    with env.sessions() as db:
        seeded = db.scalars(select(VulnerabilityTemplate)).all()
        assert len(seeded) > 300
        before = {t.name: t.content_json for t in seeded}
        for t in seeded:
            findings_service.save_to_library(db, BoardFinding(
                engagement_id=env.board, title=t.name, template=t, content_json=t.content_json), update=True)
        assert [t.name for t in seeded if t.content_json != before[t.name]] == []


# -- the migration ----------------------------------------------------------------------------------


# -- a row that stands for several scan findings: each of their CVEs counts -------------------------


PAN = "CVE-2024-3400"
MILD, WORST = _rec(cvss_score=5.0), _rec(cvss_score=10.0, description="Command injection.")


def _shared(env, how, cve):
    """A finding on one host, made so that the next one there shares its row."""
    if how == "nested":
        _map_source(env, _template(env, "generic", content_json={}))
    return _dto(cve, target_host="h.example", title="same" if how == "flat" else cve)


@pytest.mark.parametrize("how", ["nested", "flat"])
@pytest.mark.parametrize("scans", ["one scan", "two scans"])
@pytest.mark.parametrize("step", [1, -1])
def test_the_worst_cve_of_a_shared_row_is_proposed_in_any_order(env, how, scans, step):
    # Two flat findings with the same title and host share a row within one scan only.
    hook = Hook({XZ: MILD, PAN: WORST})
    first = _shared(env, how, [XZ, PAN][::step][0])
    second = _dto([XZ, PAN][::step][1], target_host="h.example", title=first.title)
    batches = [[first, second]] if scans == "one scan" else [[first], [second]]
    if scans == "two scans" and how == "flat":
        second.cve = f"{XZ},{PAN}"
    rows = {fid for batch in batches for fid in env.promote(hook, *batch, kev={PAN})}
    assert len(rows) == 1
    fid = rows.pop()
    assert sorted(cve for call in hook.calls for cve in call) == sorted([XZ, PAN])  # each one once
    [(_, suggested, reason, _)] = _pending(env)
    assert suggested is Severity.critical
    assert f"{PAN} has CVSS 10.0" in reason and "CISA KEV" in reason
    with env.sessions() as db:
        f = db.get(BoardFinding, fid)
        assert set(f.cve_detail["cves"]) == {XZ, PAN}
        assert f.threat_intel["cves"][PAN]["kev"] is True
    if how == "nested" and scans == "one scan":
        parent = _parent(env, fid)
        assert set(parent.cve_detail["cves"]) == {XZ, PAN}
        assert "Command injection." in _text(parent, "description")


def test_a_repeat_scan_that_lists_another_cve_asks_for_that_one_alone(env):
    hook, dto = Hook({XZ: MILD, PAN: WORST}), _dto(description="Seen.")
    [fid] = env.promote(hook, dto)
    with env.sessions() as db:
        db.get(BoardFinding, fid).content_json = {}  # emptied on purpose
        db.commit()
    dto.cve = f"{XZ},{PAN}"
    for _ in range(2):  # and the second time there is nothing new
        assert env.promote(hook, dto) == [fid]
    assert hook.calls == [[XZ], [PAN]]
    assert [p[1] for p in _pending(env)] == [Severity.critical]
    with env.sessions() as db:
        assert _text(db.get(BoardFinding, fid), "description") == ""


@pytest.mark.parametrize("feed", [lambda cves: ({}, {"kev": "unavailable"}), None])
def test_a_repeat_scan_keeps_what_was_known_when_the_feed_is_down(env, app, feed):
    hook, dto = Hook({XZ: MILD}), _dto(severity="high")
    [fid] = env.promote(hook, dto, kev={XZ})
    dto.cve = f"{XZ},{PAN}"
    hook.health = {"tridentstack": "unavailable"}
    app.extensions["scribble"].extras["verdicts_for_cves"] = feed
    env.promote(hook, dto)
    with env.sessions() as db:
        f = db.get(BoardFinding, fid)
        assert f.threat_intel["cves"][XZ]["kev"] is True and set(f.cve_detail["cves"]) == {XZ}
        assert enrichment.failed_sources(f.cve_detail) == {"tridentstack": "unavailable"}


def test_without_consent_a_second_cve_on_a_row_is_not_sent_either(env):
    env.set_board(threat_intel_egress_consent=False)
    hook, dto = Hook({XZ: MILD}), _dto()
    env.promote(hook, dto)
    dto.cve = f"{XZ},{PAN}"
    env.promote(hook, dto, kev={PAN})
    assert hook.calls == [] and env.host.audit_calls == []


def test_a_dismissed_reason_does_not_come_back_with_another_cve(env, client):
    hook, dto = Hook({XZ: _rec(), PAN: _rec(cvss_score=7.5)}), _dto()
    [fid] = env.promote(hook, dto)
    _decide(client, fid, _pending(env)[0][0], "dismiss")
    dto.cve = f"{XZ},{PAN}"
    env.promote(hook, dto)
    [(_, suggested, reason, _)] = _pending(env)
    assert suggested is Severity.high and reason == f"{PAN} has CVSS 7.5 (high)."


def test_a_milder_cve_does_not_weaken_an_open_proposal(env):
    hook, dto = Hook({XZ: WORST, PAN: _rec(cvss_score=7.5)}), _dto()
    env.promote(hook, dto)
    dto.cve = f"{XZ},{PAN}"
    env.promote(hook, dto)
    assert [p[1] for p in _pending(env)] == [Severity.critical]


def test_a_host_added_by_hand_gets_a_proposal_once_a_scan_sees_it(env, client):
    _map_source(env, _template(env, "generic"))
    [a] = _scan(env, "a.example", cve=None)
    card = _parent(env, a).id
    client.post(f"/scribble/findings/{card}/hosts", data={"target_host": "byhand.example"})
    [fid] = _scan(env, "byhand.example", cve=PAN, hook=Hook({PAN: WORST}))
    [(proposal, suggested, _, _)] = _pending(env)
    assert suggested is Severity.critical
    _decide(client, fid, proposal, "accept")
    assert _severity(env, fid) is Severity.critical and _pending(env) == []
    assert _parent(env, fid).severity is Severity.critical


# -- looked-up text is text, never a template -------------------------------------------------------


HOSTILE = ["Payload {{7/0}} end", "{{''+1}}", "Payload {{7*7}} end", "{{'ab'*40}}", "{{{7*7}}}",
           "At {{COMPANY_NAME}}", "a {{TODAY}} {% set x = 1 %} {# note #} b"]


def _visible(text):
    return text.replace("\u200b", "")


@pytest.mark.parametrize("payload", HOSTILE)
def test_looked_up_text_is_printed_and_never_evaluated(env, app, client, payload):
    hook = Hook({XZ: _rec(description=payload, remediation=payload)})
    [fid] = env.promote(hook, _dto())
    with app.app_context(), env.sessions() as db:
        out = resolve_finding(db, db.get(BoardFinding, fid))
    for block in enrichment.DETAIL_BLOCKS:
        assert html.unescape(_visible(out[block])) == f"<p>{payload}</p>"
    for path in ("report", "report.docx", "report/export?format=json"):
        assert client.get(f"/scribble/engagements/{env.board}/{path}").status_code == 200, path
    # A template saved from it, and a card that the template leaves to the lookup, print the same.
    _save(client, fid, "new")
    client.post(f"/scribble/engagements/{env.board}/delete")
    env.new_board()
    [fid] = env.promote(None, _dto())
    with app.app_context(), env.sessions() as db:
        out = resolve_finding(db, db.get(BoardFinding, _parent(env, fid).id))
    assert html.unescape(_visible(out["description"])) == f"<p>{payload}</p>"


def test_a_new_card_and_the_copy_box_hold_text_that_is_not_evaluated(env, client):
    _template(env, cve_ids=[XZ], content_json={})
    [fid] = env.promote(Hook({XZ: _rec(description="Payload {{7*7}} end")}), _dto())
    assert "Payload {{7*7}} end" in _visible(env.report())
    client.post(f"/scribble/engagements/{env.board}/delete")
    env.new_board()
    [fid] = env.promote(Hook({XZ: _rec(description="Payload {{7*7}} end")}), _dto(description="Own."))
    with env.sessions() as db:
        db.get(BoardFinding, fid).content_json = {"description": schema.doc_from_text("Own.")}
        db.commit()
    box = re.search(r'id="scribble-suggestion-description"[^>]*>([^<]*)<', _page(client, fid)).group(1)
    assert "{{" not in box and _visible(box) == "Payload {{7*7}} end"


# -- an answer that a database or a renderer cannot take --------------------------------------------


HALF = "bad \ud83d end"  # half an emoji: json.loads accepts it, UTF-8 does not


@pytest.mark.parametrize("how", ["flat", "card", "beside own text"])
def test_half_a_character_from_a_source_breaks_no_page_or_report(env, client, how):
    if how == "card":
        _template(env, cve_ids=[XZ], content_json={})
    hook = Hook({XZ: _rec(description=HALF, remediation=HALF, references=[f"https://a.example/{HALF}"],
                          fixed_versions=[HALF], source=HALF)}, health={HALF: "ok"})
    [fid] = env.promote(hook, _dto(description="Own." if how == "beside own text" else None))
    for path in ("report", "report.docx", "report/export?format=json"):
        assert client.get(f"/scribble/engagements/{env.board}/{path}").status_code == 200, path
    assert client.get(f"/scribble/findings/{fid}").status_code == 200
    assert client.get(f"/scribble/engagements/{env.board}").status_code == 200
    assert "bad  end" in env.report()
    assert _save(client, fid, "new").status_code == 302


@pytest.mark.parametrize("score", [float("inf"), float("-inf"), float("nan")])
def test_a_number_that_json_does_not_have_is_not_stored(env, app, score):
    """Postgres refuses it, and the promotion of the whole scan would fail with it."""
    app.extensions["scribble"].extras["verdicts_for_cves"] = lambda cves: (
        {c: {"kev": False, "epss": score, "epss_percentile": 0.5} for c in cves}, {"kev": "ok", "epss": "ok"})
    [fid] = env.promote(Hook({XZ: _rec(cvss_score=score)}), _dto())
    with env.sessions() as db:
        f = db.get(BoardFinding, fid)
        json.dumps([f.cve_detail, f.threat_intel], allow_nan=False)  # raises on such a number
        assert _text(f, "description") == "Backdoor in xz."
        assert f.threat_intel["cves"][XZ] == {"kev": False, "epss_percentile": 0.5}
    assert _pending(env) == []


def test_the_migration_adds_its_columns_to_an_existing_database(app, session_factory):
    path = (Path(__file__).resolve().parents[1]
            / "scribble/migrations/versions/c4e8a2d6f195_cve_detail_and_template_cve_ids.py")
    spec = importlib.util.spec_from_file_location("m430", path)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    with session_factory() as db:
        engine = db.get_bind()

    def present():
        return [c in {x["name"] for x in inspect(engine).get_columns(t)} for t, c in migration._COLUMNS]

    with engine.begin() as conn:
        for table, column in migration._COLUMNS:
            conn.execute(text(f"ALTER TABLE {table} DROP COLUMN {column}"))
    assert present() == [False] * 3
    for _ in range(2):  # idempotent
        with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
            migration.upgrade()
        assert present() == [True] * 3
