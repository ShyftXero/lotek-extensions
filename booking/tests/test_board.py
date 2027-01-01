"""The pages end to end: booking, deciding, the board, the roster, and who may do it."""

from __future__ import annotations

import re
import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, select

import booking
from booking.models import Booking, Operator


def _cells(html: str) -> list[tuple[str, str]]:
    return re.findall(r'<td class="(green|yellow|red|gray)"[^>]*>([^<]+)</td>', html)


def _flying(html: str) -> str:
    return html.split("In flight today")[1].split("Load per day")[0]


# ── the board ─────────────────────────────────────────────────────────────────

def test_an_empty_board_points_an_admin_to_the_roster(host):
    assert "/booking/operators" in host.page()
    host.actor.role = "operator"
    html = host.page()
    assert "An admin has to add operators" in html and "/booking/operators" not in html


def test_the_heatmap_shows_color_and_number_for_each_of_28_days(host):
    op = host.operator(capacity=2)
    host.book(op, "2030-03-16", "2030-03-17")
    host.book(op, "2030-03-17", "2030-03-18")
    cells = _cells(host.page())
    assert len(cells) == 28
    free, half, full = ("green", "0/2"), ("yellow", "1/2"), ("red", "2/2")
    assert cells[:5] == [free, half, full, half, free]


def test_an_inactive_operator_is_gray_and_cannot_be_picked(host):
    op = host.operator(active=False)
    html = host.page()
    assert set(_cells(html)) == {("gray", "off")}
    assert f'<option value="{op.id}"' not in html
    assert host.book(op, "2030-03-16", "2030-03-17").status_code == 400
    assert host.bookings() == []


def test_in_flight_holds_confirmed_bookings_that_cover_today(host):
    op = host.operator()
    for client, start, end, status in [
        ("LastDayToday", "2030-03-01", "2030-03-15", "confirmed"),
        ("FirstDayToday", "2030-03-15", "2030-03-20", "confirmed"),
        ("OverYesterday", "2030-03-01", "2030-03-14", "confirmed"),
        ("FromTomorrow", "2030-03-16", "2030-03-20", "confirmed"),
        ("OnlyAsked", "2030-03-01", "2030-03-20", "requested"),
    ]:
        host.book(op, start, end, status, client)
    html = host.page()
    flying = _flying(html)
    assert "2 of 2" in flying
    assert re.findall(r'<div class="name">(\w+)<', flying) == ["LastDayToday", "FirstDayToday"]
    rest = html.split("Other open bookings</h2>")[1]
    assert all(name in rest for name in ("OverYesterday", "FromTomorrow", "OnlyAsked"))
    assert "past its last day" in rest


def test_the_viewers_own_row_comes_first(host):
    host.operator("Ana")
    host.operator("Zoe", user_id=host.actor.id)
    flying = _flying(host.page())
    assert flying.index("Zoe (you)") < flying.index("Ana")
    assert "Ana (you)" not in flying


@pytest.mark.parametrize("raw", ["nonsense", "9999-12-31", "0001-01-01"])
def test_an_unusable_start_date_shows_today(host, raw):
    host.operator()
    assert 'aria-current="date"' in host.page(f"/booking/?from={raw}")


# ── booking ───────────────────────────────────────────────────────────────────

def test_a_booking_is_stored_with_who_entered_it_and_audited(host):
    op = host.operator()
    resp = host.book(op, "2030-03-16", "2030-03-16", "requested")
    [row] = host.bookings()
    assert resp.status_code == 302 and "from=2030-03-16" in resp.location
    assert (row.status, row.created_by, row.start_date) == ("requested", host.actor.id, row.end_date)
    [audit] = host.audits
    assert (audit.action, audit.subject_id, audit.before) == ("ext:booking:create_booking", str(row.id), None)
    assert audit.after["client_name"] == "Acme"


@pytest.mark.parametrize(("change", "message"), [
    ({"end_date": "2030-03-15"}, "before the first day"),
    ({"end_date": "2031-03-17"}, "at most 366 days"),
    ({"start_date": ""}, "First day is not a date"),
    ({"end_date": "9999-12-31"}, "must be between"),
    ({"client_name": "  "}, "Client is missing"),
    ({"client_name": "x" * 121}, "longer than 120"),
    ({"status": "completed"}, "either requested or confirmed"),
    ({"operator_id": "nobody"}, "Pick an active operator"),
    ({"operator_id": str(uuid.uuid7())}, "Pick an active operator"),
])
def test_bad_input_is_refused_and_what_was_typed_stays(host, change, message):
    op = host.operator()
    resp = host.client.post("/booking/bookings", data={
        "operator_id": str(op.id), "client_name": "Acme", "start_date": "2030-03-16",
        "end_date": "2030-03-17", "status": "confirmed"} | change)
    html = resp.get_data(as_text=True)
    assert resp.status_code == 400 and message in html
    assert f'value="{change.get("end_date", "2030-03-17")}"' in html
    assert host.bookings() == [] and host.audits == []


def test_the_longest_booking_is_366_days(host):
    assert host.book(host.operator(), "2030-03-16", "2031-03-16").status_code == 302


def test_going_over_capacity_warns_and_does_not_block(host):
    op = host.operator(capacity=1)
    first = host.book(op, "2030-03-20", "2030-03-25")
    assert "over capacity" not in host.page(first.location)
    second = host.book(op, "2030-03-24", "2030-03-30")
    assert len(host.bookings()) == 2
    warning = "Ana is over capacity on 2 days of it, from 2030-03-24: up to 2 of 1."
    assert warning in host.page(second.location)


def test_a_request_says_beforehand_that_it_would_overload(host):
    op = host.operator(capacity=1)
    host.book(op, "2030-03-20", "2030-03-25")
    host.book(op, "2030-03-25", "2030-03-30", "requested")
    assert "Ana would be over capacity on 1 day of it" in host.page()


def test_names_are_escaped(host):
    host.book(host.operator("<b>Ana</b>"), "2030-03-15", "2030-03-16", client_name="<script>x</script>")
    html = host.page()
    assert "<script>x" not in html and "<b>Ana" not in html


# ── deciding ──────────────────────────────────────────────────────────────────

ALL = {"requested", "confirmed", "declined", "cancelled", "completed"}


@pytest.mark.parametrize(("path", "allowed"), [
    (["requested"], {"confirmed", "declined", "cancelled"}),
    (["confirmed"], {"completed", "cancelled"}),
    (["requested", "declined"], set()),
    (["confirmed", "cancelled"], set()),
    (["confirmed", "completed"], set()),
])
def test_a_status_moves_only_along_its_transitions(host, path, allowed):
    op = host.operator()
    for target in sorted(ALL):
        host.book(op, "2030-03-16", "2030-03-17", path[0])
        row = host.bookings()[-1]
        for step in path[1:]:
            assert host.move(row, step).status_code == 302
        done = len(host.audits)
        assert host.move(row, target).status_code == (302 if target in allowed else 409)
        assert host.bookings()[-1].status == (target if target in allowed else path[-1])
        assert len(host.audits) - done == (target in allowed)


def test_a_status_change_is_audited_with_before_and_after(host):
    host.book(host.operator(), "2030-03-16", "2030-03-17", "requested")
    host.move(host.bookings()[0], "confirmed")
    audit = host.audits[-1]
    assert audit.action == "ext:booking:set_status"
    assert (audit.before["status"], audit.after["status"]) == ("requested", "confirmed")


def test_a_request_for_an_operator_who_became_inactive_cannot_be_confirmed(host):
    op = host.operator()
    host.book(op, "2030-03-16", "2030-03-17", "requested")
    host.client.post(f"/booking/operators/{op.id}", data={"name": "Ana", "capacity": "2"})
    assert host.move(host.bookings()[0], "confirmed").status_code == 409
    assert host.move(host.bookings()[0], "declined").status_code == 302


def test_an_unknown_booking_is_404(host):
    path = f"/booking/bookings/{uuid.uuid7()}/status"
    assert host.client.post(path, data={"status": "confirmed"}).status_code == 404


def test_a_failing_audit_keeps_no_change(host):
    op = host.operator()

    def broken(*_a, **_kw):
        raise RuntimeError("audit is down")

    host.cfg.extras["audit"] = broken
    with pytest.raises(RuntimeError):
        host.app.testing = True
        host.book(op, "2030-03-16", "2030-03-17")
    assert host.bookings() == []


# ── the roster ────────────────────────────────────────────────────────────────

def _save(host, path="/booking/operators", **data):
    return host.client.post(path, data={"name": "Ana", "capacity": "2", "active": "1"} | data)


def _roster(host) -> list[Operator]:
    with host.db() as db:
        return list(db.scalars(select(Operator)))


def test_an_admin_adds_an_operator_and_changes_the_capacity(host):
    assert _save(host).status_code == 302
    [op] = _roster(host)
    assert _save(host, f"/booking/operators/{op.id}", capacity="4").status_code == 302
    assert [o.capacity for o in _roster(host)] == [4]
    added, changed = host.audits
    assert added.before is None and added.after["capacity"] == 2
    assert (changed.before["capacity"], changed.after["capacity"]) == (2, 4)


@pytest.mark.parametrize(("capacity", "code"), [
    ("0", 400), ("1", 302), ("20", 302), ("21", 400), ("two", 400), ("", 400),
])
def test_capacity_is_a_number_from_1_to_20(host, capacity, code):
    assert _save(host, capacity=capacity).status_code == code
    assert len(_roster(host)) == (code == 302)


def test_two_operators_cannot_share_a_name(host):
    _save(host)
    resp = _save(host)
    assert resp.status_code == 400 and "already an operator named Ana" in resp.get_data(as_text=True)
    assert len(_roster(host)) == 1 and len(host.audits) == 1


def test_an_unknown_operator_is_404(host):
    assert _save(host, f"/booking/operators/{uuid.uuid7()}").status_code == 404


# ── who may do it ─────────────────────────────────────────────────────────────

def _every_route(host):
    for rule in host.app.url_map.iter_rules():
        if rule.endpoint.startswith("booking."):
            path = re.sub(r"<[^>]+>", str(uuid.uuid7()), rule.rule)
            for method in (rule.methods or set()) & {"GET", "POST"}:
                yield method, path


def _raise():
    raise RuntimeError("host hook is broken")


def _deny(host, how):
    if how == "viewer":
        host.actor.role = "viewer"
    elif how == "nobody logged in":
        host.cfg.extras["current_actor"] = lambda: None
    elif how == "no write hook":
        del host.cfg.extras["can_write"]
    else:
        host.cfg.extras[how] = _raise


@pytest.mark.parametrize("how", ["viewer", "nobody logged in", "no write hook", "can_write", "current_actor"])
def test_only_staff_reach_any_route(host, how):
    _deny(host, how)
    routes = list(_every_route(host))
    assert len(routes) == 6
    assert {host.client.open(path, method=method).status_code for method, path in routes} == {403}


@pytest.mark.parametrize("role", ["operator", "manager"])
def test_other_staff_book_for_anyone_but_do_not_touch_the_roster(host, role):
    op = host.operator()
    host.actor.role = role
    assert host.book(op, "2030-03-16", "2030-03-17").status_code == 302
    assert host.client.get("/booking/operators").status_code == 403
    assert _save(host, f"/booking/operators/{op.id}", capacity="9").status_code == 403
    assert [o.capacity for o in _roster(host)] == [2]


def _secret(host, **operator):
    """An admin's bookings on Ana: one in flight, one requested. Ana's row may carry an account."""
    op = host.operator(**operator)
    host.book(op, "2030-03-15", "2030-03-16", client_name="SecretFlying")
    host.book(op, "2030-03-20", "2030-03-21", "requested", client_name="SecretAsked")
    return op


def test_other_operators_see_the_load_but_no_client_and_no_button(host):
    _secret(host)
    saved = host.bookings()[0].id
    host.log_in()
    for path in ("/booking/", f"/booking/?saved={saved}"):
        html = host.page(path)
        assert "Secret" not in html and "/status" not in html
        assert "1 of 2" in _flying(html) and "1 not shown to you" in _flying(html)
        assert _cells(html)[:2] == [("yellow", "1/2")] * 2


@pytest.mark.parametrize("target", sorted(ALL))
def test_other_operators_cannot_decide_nor_learn_that_a_booking_exists(host, target):
    _secret(host)
    row, done = host.bookings()[0], len(host.audits)
    host.log_in()
    refused = host.move(row, target)
    unknown = host.client.post(f"/booking/bookings/{uuid.uuid7()}/status", data={"status": target})
    assert refused.status_code == unknown.status_code == 404 and refused.data == unknown.data
    assert host.bookings()[0].status == "confirmed" and len(host.audits) == done


def test_a_refused_entry_shows_no_other_client(host):
    op = _secret(host)
    host.log_in()
    resp = host.book(op, "2030-03-16", "2030-03-01")
    assert resp.status_code == 400 and b"Secret" not in resp.data


@pytest.mark.parametrize("who", ["booked operator", "who entered it", "manager", "admin"])
def test_who_sees_a_booking_also_decides_on_it(host, who):
    op = host.operator()
    if who == "who entered it":
        host.log_in()
    host.book(op, "2030-03-15", "2030-03-16", client_name="SecretFlying")
    host.book(op, "2030-03-20", "2030-03-21", "requested", client_name="SecretAsked")
    if who == "booked operator":
        account = uuid.uuid7()
        _save(host, f"/booking/operators/{op.id}", user_id=str(account))
        host.log_in()
        host.actor.id = account
    elif who in ("manager", "admin"):
        host.log_in(who)
    html = host.page()
    assert "SecretFlying" in html and "SecretAsked" in html and "not shown to you" not in html
    assert host.move(host.bookings()[1], "confirmed").status_code == 302


def test_a_username_or_a_missing_id_grants_nothing(host):
    """Names can be given to a new account, and no id must not match an empty column."""
    _secret(host, name="Sam")
    with host.db() as db:
        for row in db.scalars(select(Booking)):
            row.created_by = None
        db.commit()
    host.log_in()
    assert "Secret" not in host.page()
    host.actor.id = None
    assert "Secret" not in host.page()
    assert host.move(host.bookings()[0], "cancelled").status_code == 404


def test_an_account_id_reaches_the_roster(host):
    host.operator()
    me = host.log_in()
    assert str(me) in host.page()
    host.log_in("admin")
    host.cfg.extras["display_identity"] = lambda uid: SimpleNamespace(login="sam") if uid == me else None
    [op] = _roster(host)
    assert _save(host, f"/booking/operators/{op.id}", user_id="sam").status_code == 400
    assert _save(host, f"/booking/operators/{op.id}", user_id=str(uuid.uuid7())).status_code == 400
    assert _save(host, f"/booking/operators/{op.id}", user_id=f" {me} ").status_code == 302
    assert host.audits[-1].after["user_id"] == str(me)
    assert "linked to sam" in host.page("/booking/operators")
    host.actor = SimpleNamespace(id=me, username="sam", role="operator")
    html = host.page()
    assert "Ana (you)" in html and str(me) not in html


def test_standalone_the_local_user_may_do_everything(host):
    host.cfg.extras.clear()
    assert _save(host).status_code == 302
    assert host.book(_roster(host)[0], "2030-03-16", "2030-03-17").status_code == 302


def test_a_host_csrf_token_is_in_every_form(host):
    host.book(host.operator(), "2030-03-15", "2030-03-16")
    host.app.jinja_env.globals["csrf_token"] = lambda: "tok"
    for path in ("/booking/", "/booking/operators"):
        html = host.page(path)
        assert html.count('name="csrf_token" value="tok"') == html.count('method="post"') > 0


def test_mounting_twice_on_one_database_is_safe(tmp_path):
    from flask import Flask

    engine = create_engine(f"sqlite:///{tmp_path / 'b.db'}")
    for _ in range(2):
        booking.register(Flask(__name__), engine)
