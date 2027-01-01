"""The pages: the board (heatmap, in flight, open bookings, new booking) and the admin's operator roster."""

from __future__ import annotations

import uuid
from datetime import timedelta

from flask import Blueprint, abort, redirect, render_template, request, url_for

from booking import deps, service
from booking.models import CONFIRMED, MAX_NAME, REQUESTED

bp = Blueprint("booking", __name__, template_folder="templates")

WINDOW_DAYS = 28


@bp.before_request
def _staff_only():
    """The platform rule of ``models.py``. On the blueprint, so a new route cannot forget it."""
    if not deps.is_staff():
        abort(403)


@bp.context_processor
def _inject():
    return {"booking_base": deps.get_config().base_template, "booking_is_admin": deps.is_admin()}


def _board(db, *, error: str | None = None, form=None):
    today = deps.today()
    try:
        first = service.parse_day(request.args.get("from"), "From")
    except service.Invalid:
        first = today
    days = [first + timedelta(days=i) for i in range(WINDOW_DAYS)]
    bookings = service.open_bookings(db)
    viewer = deps.viewer()
    seen = [b for b in bookings if viewer.may_handle(b)]  # only these reach the page, the rest as numbers

    rows = []
    flying = set()
    for op in service.operators(db):
        in_flight = [b for b in bookings
                     if b.operator_id == op.id and b.status == CONFIRMED and b.covers(today)]
        flying.update(b.id for b in in_flight)
        cells = []
        for day in days:
            count = service.load(bookings, op.id, day)
            cells.append({"day": day, "load": count, "level": service.level(op, count)})
        rows.append({"op": op, "mine": viewer.account is not None and op.user_id == viewer.account,
                     "in_flight": [b for b in in_flight if b in seen], "count": len(in_flight),
                     "level": service.level(op, len(in_flight)), "cells": cells})
    rows.sort(key=lambda r: not r["mine"])  # stable: the viewer's own row first, then by name

    return render_template(
        "booking/board.html",
        today=today, days=days, rows=rows, error=error, form=form or {},
        earlier=first - timedelta(days=WINDOW_DAYS), later=first + timedelta(days=WINDOW_DAYS),
        others=[{"b": b, "over": service.overload(b, bookings)} for b in seen if b.id not in flying],
        saved=next(({"b": b, "over": service.overload(b, bookings)} for b in seen
                    if str(b.id) == request.args.get("saved")), None),
        handles_all=viewer.handles_all,
        link_id=None if any(r["mine"] for r in rows) else viewer.account,
        statuses=(REQUESTED, CONFIRMED), transitions=service.TRANSITIONS, max_name=MAX_NAME,
    )


@bp.get("/")
def board():
    with deps.get_config().session_factory() as db:
        return _board(db)


@bp.post("/bookings")
def create_booking():
    with deps.get_config().session_factory() as db:
        try:
            booking = service.create_booking(
                db, request.form, created_by=deps.actor_id(), audit=deps.host_audit())
        except service.Invalid as exc:
            return _board(db, error=str(exc), form=request.form), 400
        return _to_booking(booking)


@bp.post("/bookings/<uuid:booking_id>/status")
def set_status(booking_id: uuid.UUID):
    with deps.get_config().session_factory() as db:
        try:
            booking = service.set_status(
                db, booking_id, request.form.get("status"), viewer=deps.viewer(), audit=deps.host_audit())
        except service.Invalid as exc:
            return _board(db, error=str(exc)), 409
        if booking is None:
            abort(404)
        return _to_booking(booking) if booking.status == CONFIRMED else redirect(url_for("booking.board"))


def _to_booking(booking):
    """Back to the board at the booking's first day, which then says whether it overloads the operator."""
    return redirect(url_for("booking.board", **{"from": booking.start_date.isoformat(), "saved": booking.id}))


def _roster(db, error: str | None = None):
    return render_template("booking/operators.html", operators=service.operators(db), error=error,
                           account_login=deps.account_login,
                           max_capacity=service.MAX_CAPACITY, max_name=MAX_NAME)


@bp.get("/operators")
def operators():
    if not deps.is_admin():
        abort(403)
    with deps.get_config().session_factory() as db:
        return _roster(db)


@bp.post("/operators")
@bp.post("/operators/<uuid:operator_id>")
def save_operator(operator_id: uuid.UUID | None = None):
    if not deps.is_admin():
        abort(403)
    with deps.get_config().session_factory() as db:
        try:
            operator = service.save_operator(
                db, operator_id, request.form, identity=deps.host_identity(), audit=deps.host_audit())
        except service.Invalid as exc:
            return _roster(db, str(exc)), 400
        if operator is None:
            abort(404)
        return redirect(url_for("booking.operators"))
