"""Coverage guard for the blueprint-wide tenancy gate (`scribble/authz.py`).

This is the regression guard the systemic gap itself proves the need for: before this gate existed, ONLY
the report routes (`report_html_api.py`/`report_docx_api.py`) called `authorize_engagement_view` -- every
other engagement-scoped route on `bp`/`api_bp` (`engagement_ui.py`'s board/edit/delete/add-finding/
reorder, `artifacts_api.py`'s artifact CRUD, `checklists_api.py`'s assignment routes, `autosave_api.py`/
`collab/*`'s per-block routes) did a bare `db.get(...)` with no tenancy check at all -- any authenticated
actor could read AND write another client's engagement data by walking ids.

Three things below make that gap hard to reopen:

1. `test_every_scribble_route_is_classified` -- derives the FULL route list from `app.url_map` and
   asserts every route is either (a) declared non-engagement-scoped in `_NON_SCOPED_ENDPOINTS`
   (dashboard/list/create, or a route on a library-wide table -- `VulnerabilityTemplate`/
   `ChecklistTemplate`/`AssessmentType` -- that carries no engagement axis at all) or (b) carries a
   view-arg name `scribble.authz` already knows how to resolve to an engagement. A brand-new route with
   a brand-new id name that is neither FAILS this test -- forcing an explicit choice (extend the
   resolver map, or declare it non-scoped here) instead of silently shipping unguarded.
2. `test_every_scoped_route_denies_a_non_member` -- for every route classified as scoped, fires a REAL
   HTTP request as a wired-up non-member actor and asserts 404. This is the actual proof the gate is
   wired, not just "coverable in principle" -- see the module docstring's red/green note below.
3. `test_every_scoped_route_allows_a_member` -- the companion positive: the SAME routes, actor holding a
   real client grant, must NOT come back 404 -- proving the gate doesn't overblock a legitimate caller.
   (A business-logic 4xx from an intentionally-empty request body is fine and expected for some POST
   routes; only 404, the gate's specific refusal code, is asserted against.)

Plus explicit per-class ALLOW/DENY tests for the routes named in the audit (board/edit/delete/
add_finding/reorder/artifact_raw), in the same style as `test_scribble_report_authz.py`, and dedicated
coverage for the two BODY-scoped routes the view-arg gate structurally can't reach
(`create_artifact`/`templating_preview`), which got their own direct `can_view_engagement` call
instead -- see those modules' own comments.

Red -> green (recorded here since it's a one-time proof, not something worth wiring into CI as a
toggle): with `scribble.authz.register_gate`'s two `before_request` registrations commented out in
`scribble/__init__.py`, `test_every_scoped_route_denies_a_non_member` and every explicit DENY test below
fail (200/302 instead of 404) -- restoring the registration turns them green, with the rest of the suite
(and the ALLOW tests) unaffected either way, since the standalone/no-host and authorized-actor paths
never depended on it.
"""

from __future__ import annotations

import io
import uuid

from flask import url_for

import scribble.models as fm
from scribble.authz import _CHILD_RESOLVERS, _DIRECT_KEYS
from scribble.enums import ChecklistKind
from scribble.testing import store_evidence
from tests.conftest import StubUser, _StubRole

UI = "/scribble"
API = "/scribble/api"

# Scribble's own client PK is UUIDv7 since lotek#335. Where a test seeds `scribble_clients` and
# ALSO grants on the same id via the stub host, both halves must move together.
ACME = uuid.uuid7()          # the client under test
OTHER_CLIENT = uuid.uuid7()  # a client the actor holds no grant under

# Derived from the gate itself (not duplicated by hand) -- see scribble/authz.py.
_RECOGNIZED_KEYS = frozenset(_DIRECT_KEYS) | frozenset(_CHILD_RESOLVERS)

# Routes this GATE does not scope, because they carry no engagement id in their URL. Read the list
# carefully: "no engagement view arg" is a fact about the URL, NOT a claim that the route touches no
# engagement data, and conflating the two is precisely how `dashboard`/`engagements`/`engagement_new`
# sat here while enumerating every tenant's engagements and accepting any client id from the form. They
# are still gate-exempt (nothing for a view-arg resolver to resolve) and are now scoped by their own
# means -- the dashboard/list by `authz.filter_visible_engagements` (over the host's scoped
# `engagement_summaries`), and `import_board` by a direct `host.can_operate_on` on the supplied CORE id
# -- proven in `tests/test_scribble_list_tenancy.py`.
#
# The rest are genuinely tenant-free: every route on a library-wide table shared across all tenants
# (VulnerabilityTemplate/ChecklistTemplate/AssessmentType) rather than one engagement's data. Plus the
# two BODY-scoped routes fixed with a direct `can_view_engagement` call instead of this gate (the
# view-arg gate structurally can't reach a body field) -- see
# `test_artifact_upload_to_foreign_engagement_denied` /`test_templating_preview_denies_foreign_engagement`
# below for their own coverage.
_NON_SCOPED_ENDPOINTS = frozenset(
    {
        "scribble.static",
        "scribble.dashboard",
        "scribble.engagements",
        "scribble.engagement_new",
        # Import-to-Scribble (the one create path): POST carries a CORE engagement id in the body, not a
        # scribble board id, so the view-arg gate has nothing to resolve. Tenancy is a direct
        # `host.can_operate_on(core_id)` inside the route (every failure collapsed to one 404) — proven in
        # `tests/test_scribble_list_tenancy.py::test_import_refuses_an_engagement_the_actor_cannot_operate`.
        "scribble.import_board",
        # Reverse-link resolver: keyed on a CORE engagement id (core_id), authorized by the HOST seam
        # (host.can_operate_on) and collapsing every failure to one 404 — not scoped by a scribble
        # board id, so it is declared non-scoped here (lotek-extensions #227).
        "scribble.engagement_by_core",
        # One-click "Add to report" POST twin (#847): also keyed on a CORE engagement id + host.can_operate_on
        # (one 404 on failure) + host_can_write; the per-job tenancy is the shared #845 anchor inside
        # _adopt_job_onto_board, not a scribble board-id scope. Same non-scoped class as its GET resolver.
        "scribble.adopt_job_by_core",
        # Per-finding "Add selected to report" POST (#1323): same non-scoped class as adopt_job_by_core —
        # keyed on a CORE engagement id (core_id) + host.can_operate_on (one 404 on failure) +
        # host_can_write; the per-job tenancy is the shared #845 anchor inside promote_job, not a scribble
        # board-id scope.
        "scribble.promote_findings_by_core",
        "scribble.library",
        "scribble.library_new",
        "scribble.library_detail",
        "scribble.assessment_types",
        "scribble.checklists_library",
        "scribble_api.health",
        "scribble_api.create_template",
        "scribble_api.update_template",
        "scribble_api.duplicate_template",
        "scribble_api.delete_template",
        "scribble_api.save_template_block",
        "scribble_api.get_template_block",
        "scribble_api.create_assessment_type",
        "scribble_api.update_assessment_type",
        "scribble_api.delete_assessment_type",
        "scribble_api.list_checklist_templates",
        "scribble_api.suggest_checklist_templates",
        "scribble_api.create_checklist_template",
        "scribble_api.edit_checklist_template",
        "scribble_api.hide_checklist_template",
        "scribble_api.reset_checklist_template",
        "scribble_api.duplicate_checklist_template",
        "scribble_api.export_checklist_template",
        "scribble_api.create_artifact",  # body-scoped; direct call instead -- see artifacts_api.py
        "scribble_api.templating_preview",  # body-scoped; direct call instead -- see templating_api.py
        # ext#142 vuln-map: a library-wide (tenant-free) mapping table like the templates it points at,
        # so these carry no engagement axis. Write-gated by their own host_can_write check (library_ui).
        "scribble.vuln_map",
        "scribble.vuln_map_create",
        "scribble.vuln_map_delete",
        # ext#113 report Themes. Install-WIDE appearance configuration: which Themes exist and which one
        # every report inherits by default. There is no engagement axis to scope to -- a Theme is not
        # owned by an engagement, it is chosen BY one -- so the engagement gate structurally cannot
        # apply, exactly like the library-wide template routes above.
        #
        # Non-engagement-scoped is NOT ungated. Every mutating route here is admin-only via
        # `themes_api._require_admin` (cream's `current_actor_is_admin`, fail-closed when a host is
        # mounted and nobody is authenticated) and audited with before/after through the host seam;
        # `tests/test_theme_override_crud.py` enumerates the mutating routes and asserts a non-admin is
        # refused on each, so a new route added here without the gate breaks THAT test. The read routes
        # (`themes_library`, `list_themes`) expose Theme names, labels and palette values -- install
        # configuration, carrying no client or engagement data.
        "scribble.themes_library",
        "scribble_api.list_themes",
        "scribble_api.create_theme_override",
        "scribble_api.update_theme_override",
        "scribble_api.delete_theme_override",
        "scribble_api.set_default_theme",
        # Report-library routes (feat/scribble-report-asset-polish): none carries an engagement id in its
        # URL, so the view-arg gate has nothing to resolve — each is self-gated in engagement_ui.py /
        # themes_api.py. `upload_report_logo` additionally authorizes a BODY-supplied engagement via a
        # direct `can_view_engagement` call (the same body-scoped pattern as create_artifact /
        # templating_preview above) before touching its cover; the rest mutate an ORG-WIDE library
        # (cover-logo library, section presets) or install-wide settings and gate on `host_can_write()`.
        # A non-admin/viewer refusal on each mutating one is proven in `tests/test_report_authz_selfgate.py`.
        # The GET logo routes serve org-wide branding images (no client/engagement data), session-gated.
        "scribble.upload_report_logo",         # body-scoped: host_can_write + can_view_engagement(body eng)
        "scribble.report_logo_raw",            # GET: serve an org-wide library logo (raster-only, nosniff)
        "scribble.report_logo_default_raw",    # GET: serve the stock default mark
        "scribble.delete_section_preset",      # org-wide section-preset library delete (host_can_write)
        "scribble.save_report_fonts",          # install-wide report fonts (themes_api, admin-gated)
        "scribble_api.save_section_preset",    # org-wide section-preset library save (host_can_write)
        "scribble_api.rephrase_report_prose",  # AI-rephrase proxy: body prose, no eng axis (host_can_write)
    }
)

# The real websocket route can't be exercised through the plain Flask test client: a plain request
# without a websocket Upgrade header 400s at Werkzeug's routing layer (WebsocketMismatch) before it
# would ever reach a before_request hook -- verified empirically, and the same reason
# `collab/crdt.py::collab_ws` itself is `# pragma: no cover - needs a real socket`. It shares its
# `finding_id` resolution with `collab_status` below (identical view arg, identical resolver), which IS
# exercised, so this is a gap in "real HTTP request" coverage, not in the gate's classification logic
# (it's still required to appear in `_RECOGNIZED_KEYS`, and does, via `finding_id`).
# `tests/test_collab_ws_authz.py` covers the route itself, over a real socket.
_UNTESTABLE_VIA_HTTP = frozenset({"scribble.collab_ws"})


def _scribble_rules(app):
    return sorted(
        (r for r in app.url_map.iter_rules() if r.endpoint.split(".")[0] in ("scribble", "scribble_api")),
        key=lambda r: r.endpoint,
    )


def _http_methods(rule) -> list[str]:
    return sorted((rule.methods or set()) - {"HEAD", "OPTIONS"})


def _make_tree(session_factory, app, client_id: uuid.UUID) -> dict[str, uuid.UUID | str]:
    """One fully-linked engagement + one child row of every kind the gate resolves, all under
    `client_id`. Returns ``{view_arg_name: id}``.

    Callers doing a MUTATING request (delete/unassign) must call this fresh per request -- the tree is
    not safe to share across a mutation and a later read of the same rows.
    """
    with session_factory() as db:
        eng = fm.ReportBoard(name="Tenancy Gate Target", client_id=client_id)
        db.add(eng)
        db.commit()

        tmpl = fm.VulnerabilityTemplate(name="Gate Target Template", content_json={}, content_html={})
        db.add(tmpl)
        db.commit()

        finding = fm.BoardFinding.from_template(tmpl, engagement_id=eng.id, order_index=0)
        db.add(finding)
        group = fm.FindingGroup(engagement_id=eng.id, name="Group", order_index=0)
        db.add(group)
        db.commit()

        storage_path, sha256, size = store_evidence(app, "evidence.txt", b"evidence")
        artifact = fm.Artifact(
            engagement_id=eng.id,
            filename="evidence.txt",
            content_type="text/plain",
            storage_path=storage_path,
            byte_size=size,
            sha256=sha256,
        )
        db.add(artifact)

        checklist = fm.EngagementChecklist(
            engagement_id=eng.id, name="Checklist", kind=ChecklistKind.coverage
        )
        db.add(checklist)
        db.commit()
        item = fm.EngagementChecklistItem(engagement_checklist_id=checklist.id, text="Item one")
        db.add(item)

        diagram = fm.EngagementDiagram(
            engagement_id=eng.id, embed_html="<p>gate</p>", caption="gate", order_index=0
        )
        db.add(diagram)
        db.commit()

        return {
            "engagement_id": eng.id,
            "eid": eng.id,
            "finding_id": finding.id,
            "group_id": group.id,
            "artifact_id": artifact.id,
            "diagram_id": diagram.id,
            "cid": checklist.id,
            "iid": item.id,
            # A secondary path arg on `adopt_job` (#630): NOT an engagement-scoping key, just a value so
            # the sweep can build the URL. Left unregistered in the stub host's findings on purpose —
            # `adopt_job` then no-ops (redirect), which is the correct posture for an unknown job and is
            # NOT the gate's 404 denial signal the member/non-member sweeps key on.
            "job_id": "gate-job",
        }


def _build_url(app, rule, ids: dict[str, uuid.UUID | str]) -> str:
    values = {}
    for arg in rule.arguments:
        if arg in ids:
            values[arg] = ids[arg]
        elif arg == "block":
            values[arg] = "description"
        else:  # pragma: no cover - fails loudly rather than guessing a value
            raise AssertionError(f"{rule.endpoint} has an unrecognized view arg {arg!r}")
    with app.test_request_context():
        return url_for(rule.endpoint, **values)


# ── 1. every route must be classified ────────────────────────────────────────────────────────────────


def test_every_scribble_route_is_classified(app):
    """Every `bp`/`api_bp` route is either declared non-scoped or carries a recognized engagement id.

    Fails on a brand-new route that introduces a brand-new id name (e.g. `variable_value_id`) -- exactly
    the class of change that must NOT be able to slip through unguarded and unnoticed.
    """
    unclassified = [
        (rule.endpoint, rule.rule, sorted(rule.arguments))
        for rule in _scribble_rules(app)
        if rule.endpoint not in _NON_SCOPED_ENDPOINTS and not (set(rule.arguments) & _RECOGNIZED_KEYS)
    ]
    assert unclassified == [], (
        "route(s) with no recognized engagement-scoping id and not declared non-scoped -- classify "
        "them (extend scribble.authz's _DIRECT_KEYS/_CHILD_RESOLVERS, or add to _NON_SCOPED_ENDPOINTS "
        f"in this file): {unclassified}"
    )


# ── 2. every scoped route denies a non-member ────────────────────────────────────────────────────────


def test_every_scoped_route_denies_a_non_member(app, stub_host, session_factory):
    stub_host.current_user = StubUser(id=91, username="outsider", role=_StubRole("operator"))
    stub_host.viewable_client_ids = set()  # holds no grant anywhere

    # Nothing here ever mutates (the gate blocks before any view function runs), so one tree is safe to
    # reuse across every rule/method.
    ids = _make_tree(session_factory, app, ACME)
    client = app.test_client()

    allowed_when_it_should_not_be = []
    for rule in _scribble_rules(app):
        if rule.endpoint in _NON_SCOPED_ENDPOINTS or rule.endpoint in _UNTESTABLE_VIA_HTTP:
            continue
        if not (set(rule.arguments) & _RECOGNIZED_KEYS):
            continue
        url = _build_url(app, rule, ids)
        for method in _http_methods(rule):
            resp = client.open(url, method=method)
            if resp.status_code != 404:
                allowed_when_it_should_not_be.append((rule.endpoint, method, url, resp.status_code))

    assert allowed_when_it_should_not_be == [], (
        f"non-member was NOT denied on: {allowed_when_it_should_not_be}"
    )


# ── 3. every scoped route still allows a member (no over-block) ─────────────────────────────────────


def test_every_scoped_route_allows_a_member(app, stub_host, session_factory):
    """The companion positive to #2: an authorized actor (admin, so this isn't re-testing the grant
    predicate itself -- that's `test_scribble_report_authz.py`'s job) must never see the GATE's 404. A
    business 4xx from an intentionally empty request body is fine; only 404 is a gate failure here."""
    stub_host.current_user = StubUser(id=1, username="admin-member", role=_StubRole("admin"))

    overblocked = []
    server_errors = []
    for rule in _scribble_rules(app):
        if rule.endpoint in _NON_SCOPED_ENDPOINTS or rule.endpoint in _UNTESTABLE_VIA_HTTP:
            continue
        if not (set(rule.arguments) & _RECOGNIZED_KEYS):
            continue
        # Fresh tree per rule: some of these routes are mutating (delete/unassign), and a rule earlier
        # in the loop must never corrupt a later rule's fixtures.
        ids = _make_tree(session_factory, app, ACME)
        url = _build_url(app, rule, ids)
        client = app.test_client()
        for method in _http_methods(rule):
            resp = client.open(url, method=method, json={})
            if resp.status_code == 404:
                overblocked.append((rule.endpoint, method, url))
            elif resp.status_code >= 500:
                # Flask's test client (TESTING not set on this app) turns an unhandled view exception
                # into a 500 response rather than propagating it -- an assertion that only checked for
                # 404 would silently pass through a masked crash here. Surfaced as its own category so
                # a future regression can't hide behind "well, it wasn't a 404".
                server_errors.append((rule.endpoint, method, url, resp.status_code))

    assert overblocked == [], f"authorized member was WRONGLY denied (404) on: {overblocked}"
    assert server_errors == [], f"authorized member hit a server error (not a gate failure): {server_errors}"


# ── 4. the WRITE axis: a viewer who may SEE an engagement still may not MUTATE it ────────────────────


def test_every_scoped_route_write_blocks_a_writeless_viewer(app, stub_host, session_factory):
    """A caller who may VIEW an engagement but has no write capability must not be able to MUTATE it.

    Until the `_gate` write check, every mutating scribble route on a scoped URL relied only on the VIEW
    gate plus the UI-only `scribble_can_write` flag (which hides buttons, not POSTs) — so a viewer, or a
    global operator holding a read-only membership, could mutate a report board by posting the form's
    URL. This asserts the whole class at once: for a can-view / cannot-write caller, every non-GET method
    on a scoped route is 403, while GET stays allowed (viewing is unaffected).

    Removing the `_gate` write check turns the mutating 403s into 2xx/3xx/business-4xx -> RED.
    """
    stub_host.current_user = StubUser(id=71, username="viewer-member", role=_StubRole("viewer"))
    stub_host.viewable_client_ids = {ACME}  # may VIEW ACME's engagements...
    stub_host.can_write_value = False        # ...but has no write capability

    not_write_blocked = []
    view_wrongly_blocked = []
    for rule in _scribble_rules(app):
        if rule.endpoint in _NON_SCOPED_ENDPOINTS or rule.endpoint in _UNTESTABLE_VIA_HTTP:
            continue
        if not (set(rule.arguments) & _RECOGNIZED_KEYS):
            continue
        ids = _make_tree(session_factory, app, ACME)
        url = _build_url(app, rule, ids)
        client = app.test_client()
        for method in _http_methods(rule):
            resp = client.open(url, method=method, json={})
            if method in ("GET", "HEAD", "OPTIONS"):
                if resp.status_code == 403:
                    view_wrongly_blocked.append((rule.endpoint, method, url))
            elif resp.status_code != 403:
                not_write_blocked.append((rule.endpoint, method, url, resp.status_code))

    assert not_write_blocked == [], (
        f"a writeless viewer was NOT blocked (403) on mutating routes: {not_write_blocked}"
    )
    assert view_wrongly_blocked == [], (
        f"the write gate wrongly blocked a VIEW (GET) for a viewer: {view_wrongly_blocked}"
    )


# ── explicit per-class DENY/ALLOW tests (the named routes from the audit) ───────────────────────────


def _make_engagement(session_factory, *, client_id) -> uuid.UUID:
    with session_factory() as db:
        eng = fm.ReportBoard(name="Named-route target", client_id=client_id)
        db.add(eng)
        db.commit()
        return eng.id


def _outsider(stub_host) -> None:
    stub_host.current_user = StubUser(id=61, username="outsider2", role=_StubRole("operator"))
    stub_host.viewable_client_ids = set()


def _member(stub_host) -> None:
    stub_host.current_user = StubUser(id=62, username="member2", role=_StubRole("operator"))
    stub_host.viewable_client_ids = {ACME}


def test_engagement_board_denied_then_allowed(client, stub_host, session_factory):
    eid = _make_engagement(session_factory, client_id=ACME)
    _outsider(stub_host)
    assert client.get(f"{UI}/engagements/{eid}").status_code == 404
    _member(stub_host)
    assert client.get(f"{UI}/engagements/{eid}").status_code == 200


def test_engagement_edit_denied_then_allowed(client, stub_host, session_factory):
    eid = _make_engagement(session_factory, client_id=ACME)
    _outsider(stub_host)
    assert client.get(f"{UI}/engagements/{eid}/edit").status_code == 404
    assert client.post(f"{UI}/engagements/{eid}/edit", data={"name": "x"}).status_code == 404
    _member(stub_host)
    assert client.get(f"{UI}/engagements/{eid}/edit").status_code == 200
    # The form must keep naming a client the member holds: an edit that drops it would leave the
    # engagement openable by nobody, and one that names a foreign client is a hand-off to another tenant
    # -- both refused by `engagement_ui._resolve_client` (see tests/test_scribble_list_tenancy.py).
    edit = client.post(f"{UI}/engagements/{eid}/edit", data={"name": "Renamed", "client_id": str(ACME)})
    assert edit.status_code == 302


def test_engagement_delete_denied_then_allowed(client, stub_host, session_factory):
    denied_eid = _make_engagement(session_factory, client_id=ACME)
    _outsider(stub_host)
    assert client.post(f"{UI}/engagements/{denied_eid}/delete").status_code == 404
    with session_factory() as db:
        assert db.get(fm.ReportBoard, denied_eid) is not None  # never touched

    allowed_eid = _make_engagement(session_factory, client_id=ACME)
    _member(stub_host)
    assert client.post(f"{UI}/engagements/{allowed_eid}/delete").status_code == 302
    with session_factory() as db:
        assert db.get(fm.ReportBoard, allowed_eid) is None


def test_add_finding_denied_then_allowed(client, stub_host, session_factory):
    eid = _make_engagement(session_factory, client_id=ACME)
    with session_factory() as db:
        tmpl = fm.VulnerabilityTemplate(name="T", content_json={}, content_html={})
        db.add(tmpl)
        db.commit()
        tmpl_id = tmpl.id

    _outsider(stub_host)
    resp = client.post(f"{UI}/engagements/{eid}/findings", data={"template_id": str(tmpl_id)})
    assert resp.status_code == 404
    with session_factory() as db:
        assert db.get(fm.ReportBoard, eid).findings == []  # never touched

    _member(stub_host)
    resp = client.post(f"{UI}/engagements/{eid}/findings", data={"template_id": str(tmpl_id)})
    assert resp.status_code == 302
    with session_factory() as db:
        assert len(db.get(fm.ReportBoard, eid).findings) == 1


def test_groups_reorder_denied_then_allowed(client, stub_host, session_factory):
    eid = _make_engagement(session_factory, client_id=ACME)
    with session_factory() as db:
        g = fm.FindingGroup(engagement_id=eid, name="G", order_index=0)
        db.add(g)
        db.commit()

    _outsider(stub_host)
    resp = client.post(f"{API}/engagements/{eid}/groups/reorder", json={"order": []})
    assert resp.status_code == 404

    _member(stub_host)
    resp = client.post(f"{API}/engagements/{eid}/groups/reorder", json={"order": []})
    assert resp.status_code == 200


def test_artifact_raw_denied_then_allowed(client, stub_host, session_factory, app):
    eid = _make_engagement(session_factory, client_id=ACME)
    storage_path, sha256, size = store_evidence(app, "evidence.png", b"pngbytes")
    with session_factory() as db:
        artifact = fm.Artifact(
            engagement_id=eid,
            filename="evidence.png",
            content_type="image/png",
            storage_path=storage_path,
            byte_size=size,
            sha256=sha256,
        )
        db.add(artifact)
        db.commit()
        aid = artifact.id

    _outsider(stub_host)
    assert client.get(f"{API}/artifacts/{aid}/raw").status_code == 404

    _member(stub_host)
    resp = client.get(f"{API}/artifacts/{aid}/raw")
    assert resp.status_code == 200
    assert resp.get_data() == b"pngbytes"


# ── the two body-scoped routes (direct can_view_engagement calls, not this gate) ────────────────────


def test_artifact_upload_to_foreign_engagement_denied(client, stub_host, session_factory):
    """`POST /artifacts` takes its `engagement_id` from the body, not the URL -- the view-arg gate
    can't reach it, so `artifacts_api.create_artifact` calls `can_view_engagement` directly (the
    predicate, not the aborting wrapper, so a foreign engagement gets this route's own JSON 404 rather
    than Flask's default error page). This proves that call, and that it runs BEFORE any byte is
    written to disk."""
    eid = _make_engagement(session_factory, client_id=ACME)
    _outsider(stub_host)
    resp = client.post(
        f"{API}/artifacts",
        data={"engagement_id": str(eid), "file": (io.BytesIO(b"x"), "f.txt")},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 404
    with session_factory() as db:
        assert db.get(fm.ReportBoard, eid).artifacts == []  # nothing written


def test_artifact_upload_to_own_client_engagement_allowed(client, stub_host, session_factory):
    eid = _make_engagement(session_factory, client_id=ACME)
    _member(stub_host)
    resp = client.post(
        f"{API}/artifacts",
        data={"engagement_id": str(eid), "file": (io.BytesIO(b"x"), "f.txt")},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 201


def test_templating_preview_denies_foreign_engagement(client, stub_host, session_factory):
    """`POST /preview` is the same body-scoped shape -- same direct-call fix in `templating_api.py`."""
    eid = _make_engagement(session_factory, client_id=ACME)
    _outsider(stub_host)
    resp = client.post(f"{API}/preview", json={"engagement_id": eid, "text": "hello {{TARGET_HOST}}"})
    assert resp.status_code == 404


def test_templating_preview_allows_own_client_engagement(client, stub_host, session_factory):
    eid = _make_engagement(session_factory, client_id=ACME)
    _member(stub_host)
    resp = client.post(f"{API}/preview", json={"engagement_id": eid, "text": "hello"})
    assert resp.status_code == 200


# ── existence-oracle consistency (adversarial review, #256) ────────────────────────────────────────
#
# Both body-scoped routes used to answer "engagement not found" with this route's own JSON 404 but
# "engagement exists, you may not view it" with Flask's default HTML 404 page (the aborting
# `authorize_engagement_view`) -- a distinguishable body/content-type for the identical status code,
# i.e. a minor existence oracle. Both cases now fall through the SAME `jsonify(...), 404` return.


def test_artifact_upload_not_found_and_forbidden_are_byte_identical(client, stub_host, session_factory):
    """`create_artifact`'s refusal message names no id, so a nonexistent engagement and a real one the
    actor cannot view must come back as the literal same response -- not just the same status code."""
    real_eid = _make_engagement(session_factory, client_id=ACME)
    # A UUID cannot be made "nearby but absent" by arithmetic the way an int could — mint a fresh
    # one instead. It is not in the table, which is the only property this test needs.
    missing_eid = uuid.uuid7()  # not a real row
    _outsider(stub_host)

    forbidden = client.post(
        f"{API}/artifacts",
        data={"engagement_id": str(real_eid), "file": (io.BytesIO(b"x"), "f.txt")},
        content_type="multipart/form-data",
    )
    not_found = client.post(
        f"{API}/artifacts",
        data={"engagement_id": str(missing_eid), "file": (io.BytesIO(b"x"), "f.txt")},
        content_type="multipart/form-data",
    )
    assert forbidden.status_code == not_found.status_code == 404
    assert forbidden.content_type == not_found.content_type
    assert forbidden.get_data() == not_found.get_data()
    assert forbidden.get_json() == {"error": "engagement not found"}


def test_templating_preview_not_found_and_forbidden_share_the_same_shape(
    client, stub_host, session_factory
):
    """`templating_preview`'s refusal echoes the caller-supplied id (information the caller already
    has, not a leak), so this asserts same status/content-type/JSON-shape rather than byte equality --
    the regression this guards against is a reappearance of Flask's default HTML 404 for the forbidden
    case, which would fail `.get_json()` entirely."""
    real_eid = _make_engagement(session_factory, client_id=ACME)
    # A UUID cannot be made "nearby but absent" by arithmetic the way an int could — mint a fresh
    # one instead. It is not in the table, which is the only property this test needs.
    missing_eid = uuid.uuid7()  # not a real row
    _outsider(stub_host)

    forbidden = client.post(f"{API}/preview", json={"engagement_id": real_eid, "text": "hello"})
    not_found = client.post(f"{API}/preview", json={"engagement_id": missing_eid, "text": "hello"})
    assert forbidden.status_code == not_found.status_code == 404
    assert forbidden.content_type == not_found.content_type
    assert forbidden.get_json() == {"error": f"engagement {real_eid} not found"}
    assert not_found.get_json() == {"error": f"engagement {missing_eid} not found"}


# ── standalone must still work (no host bundle -> no tenancy model to apply) ────────────────────────


def test_standalone_board_and_artifact_raw_unaffected(client, session_factory, app):
    """No `stub_host` fixture here -- `cfg.extras['host']` is absent, so `authorize_engagement_view`
    (and therefore the gate) fails OPEN, exactly like the report routes already did. Mirrors
    `test_scribble_report_authz.py::test_standalone_no_host_applies_no_authorization`."""
    eid = _make_engagement(session_factory, client_id=ACME)
    assert client.get(f"{UI}/engagements/{eid}").status_code == 200

    storage_path, sha256, size = store_evidence(app, "e.txt", b"y")
    with session_factory() as db:
        artifact = fm.Artifact(
            engagement_id=eid, filename="e.txt", content_type="text/plain",
            storage_path=storage_path, byte_size=size, sha256=sha256,
        )
        db.add(artifact)
        db.commit()
        aid = artifact.id
    assert client.get(f"{API}/artifacts/{aid}/raw").status_code == 200
