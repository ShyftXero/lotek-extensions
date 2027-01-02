"""Booking rules, free of Flask: validation, the status machine, and the one derivation of load.

Load on a day = the operator's CONFIRMED bookings that cover it. Every view reads it from here.
"""

from __future__ import annotations

import calendar
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload

from booking.models import (
    CANCELLED,
    COMPLETED,
    CONFIRMED,
    DECLINED,
    MAX_NAME,
    REQUESTED,
    Booking,
    Operator,
)

#: What each status may become. A status that is no key here is final.
TRANSITIONS: dict[str, tuple[str, ...]] = {
    REQUESTED: (CONFIRMED, DECLINED, CANCELLED),
    CONFIRMED: (COMPLETED, CANCELLED),
}
MAX_CAPACITY = 20
MAX_DAYS = 366
#: Keeps date arithmetic away from ``date.max``, and catches a mistyped year.
YEARS = range(2000, 2101)


class Invalid(ValueError):
    """Input the user can correct. The message is shown to them."""


@dataclass(frozen=True)
class Viewer:
    """Who is asking. The one rule for who may see a booking and decide on it (see ``models.py``)."""

    account: uuid.UUID | None
    handles_all: bool

    def may_handle(self, booking: Booking) -> bool:
        if self.handles_all:
            return True
        # Without an id nobody matches: an empty column must not equal a missing account.
        return self.account is not None and self.account in (booking.created_by, booking.operator.user_id)


# ── load ──────────────────────────────────────────────────────────────────────

def load(bookings: Iterable[Booking], operator_id: uuid.UUID, day: date) -> int:
    return sum(b.operator_id == operator_id and b.status == CONFIRMED and b.covers(day) for b in bookings)


def level(operator: Operator, count: int) -> str:
    """The color of a load: yellow from half the capacity, red from all of it, gray when inactive."""
    if not operator.active:
        return "gray"
    if count >= operator.capacity:
        return "red"
    return "yellow" if count * 2 >= operator.capacity else "green"


@dataclass(frozen=True)
class Overload:
    days: int
    first: date
    peak: int


def overload(booking: Booking, bookings: Iterable[Booking]) -> Overload | None:
    """Where ``booking``, counted as confirmed, puts its operator OVER capacity. ``None`` if nowhere.

    It warns and never blocks: an operator may take on more than his number on purpose.
    """
    others = [b for b in bookings if b.operator_id == booking.operator_id and b.id != booking.id]
    over: list[tuple[date, int]] = []
    day = booking.start_date
    while day <= booking.end_date:
        count = load(others, booking.operator_id, day) + 1
        if count > booking.operator.capacity:
            over.append((day, count))
        day += timedelta(days=1)
    if not over:
        return None
    return Overload(days=len(over), first=over[0][0], peak=max(count for _, count in over))


# ── the month calendar ────────────────────────────────────────────────────────

def month_weeks(day: date) -> list[list[date]]:
    """The whole weeks, from Sunday, that show the month of ``day``."""
    return calendar.Calendar(calendar.SUNDAY).monthdatescalendar(day.year, day.month)


@dataclass(frozen=True)
class Bar:
    """The part of a booking that lies in one week. ``starts``, ``ends``: its real ends are in it."""

    booking: Booking
    span: int
    starts: bool
    ends: bool


def week_bars(week: Sequence[date], bookings: Iterable[Booking]) -> list[list[Bar | None]]:
    """For each day of ``week`` one slot per lane, with the bar that begins there or ``None``.

    Every day has the same number of slots, so a bar keeps its height across the days it spans.
    """
    parts = [(max(b.start_date, week[0]), min(b.end_date, week[-1]), b) for b in bookings]
    parts = [part for part in parts if part[0] <= part[1]]
    parts.sort(key=lambda part: (part[0], part[0] - part[1]))  # stable: by first day, then the longer one
    lanes: list[list[Bar | None]] = []
    taken: list[date] = []  # the last day that is taken in each lane
    for first, last, b in parts:
        lane = next((i for i, day in enumerate(taken) if day < first), len(lanes))
        if lane == len(lanes):
            lanes.append([None] * len(week))
            taken.append(last)
        taken[lane] = last
        lanes[lane][(first - week[0]).days] = Bar(
            b, (last - first).days + 1, first == b.start_date, last == b.end_date)
    return [[lane[column] for lane in lanes] for column in range(len(week))]


# ── reads ─────────────────────────────────────────────────────────────────────

def operators(db) -> list[Operator]:
    return list(db.scalars(select(Operator).order_by(Operator.name)))


def open_bookings(db) -> list[Booking]:
    """Requested and confirmed bookings. Enough for every view: a closed booking carries no load."""
    return list(db.scalars(
        select(Booking).options(joinedload(Booking.operator))
        .where(Booking.status.in_(TRANSITIONS)).order_by(Booking.start_date, Booking.id)
    ))


# ── input ─────────────────────────────────────────────────────────────────────

def parse_day(raw: str | None, label: str) -> date:
    try:
        day = date.fromisoformat((raw or "").strip())
    except ValueError:
        raise Invalid(f"{label} is not a date.") from None
    if day.year not in YEARS:
        raise Invalid(f"{label} must be between {YEARS[0]} and {YEARS[-1]}.")
    return day


def _required(raw: str | None, label: str) -> str:
    value = (raw or "").strip()
    if len(value) > MAX_NAME:
        raise Invalid(f"{label} is longer than {MAX_NAME} characters.")
    if not value:
        raise Invalid(f"{label} is missing.")
    return value


def _account_id(raw: str | None) -> uuid.UUID | None:
    value = (raw or "").strip()
    try:
        return uuid.UUID(value) if value else None
    except ValueError:
        raise Invalid("The account ID is not valid. Operators find theirs on the bookings page.") from None


def _capacity(raw: str | None) -> int:
    try:
        value = int(raw or "")
    except ValueError:
        value = 0
    if not 1 <= value <= MAX_CAPACITY:
        raise Invalid(f"Capacity must be a whole number from 1 to {MAX_CAPACITY}.")
    return value


# ── writes ────────────────────────────────────────────────────────────────────
#
# ``audit`` is the host's audited write, or None standalone. It runs in the same transaction as the change
# and its failure is not caught, so no change is kept without its record (INV-AUDIT-03).

def _booking_state(b: Booking) -> dict:
    return {
        "operator_id": str(b.operator_id), "client_name": b.client_name, "status": b.status,
        "start_date": b.start_date.isoformat(), "end_date": b.end_date.isoformat(),
    }


def create_booking(db, form, *, created_by: uuid.UUID | None, audit=None) -> Booking:
    client_name = _required(form.get("client_name"), "Client")
    start = parse_day(form.get("start_date"), "First day")
    end = parse_day(form.get("end_date"), "Last day")
    if end < start:
        raise Invalid("The last day is before the first day.")
    if (end - start).days >= MAX_DAYS:
        raise Invalid(f"A booking can span at most {MAX_DAYS} days.")
    status = form.get("status")
    if status not in TRANSITIONS:
        raise Invalid("A new booking is either requested or confirmed.")
    try:
        operator = db.get(Operator, uuid.UUID(form.get("operator_id") or ""))
    except ValueError:
        operator = None
    if operator is None or not operator.active:
        raise Invalid("Pick an active operator.")

    booking = Booking(operator=operator, client_name=client_name, start_date=start, end_date=end,
                      status=status, created_by=created_by)
    db.add(booking)
    db.flush()
    if audit is not None:
        audit(db, "ext:booking:create_booking", subject_type="booking", subject_id=str(booking.id),
              before=None, after=_booking_state(booking))
    db.commit()
    return booking


def set_status(
    db, booking_id: uuid.UUID, status: str | None, *, viewer: Viewer, audit=None,
) -> Booking | None:
    """Move a booking along :data:`TRANSITIONS`. ``None`` when there is none that ``viewer`` may handle."""
    # The row lock makes the second of two people deciding at once see the first one's decision.
    booking = db.get(Booking, booking_id, with_for_update=True)
    if booking is None or not viewer.may_handle(booking):
        return None
    if status not in TRANSITIONS.get(booking.status, ()):
        raise Invalid(f"This booking is {booking.status} and cannot become {status or 'nothing'}.")
    if status == CONFIRMED and not booking.operator.active:
        raise Invalid(f"{booking.operator.name} is inactive and cannot take the booking.")
    before = _booking_state(booking)
    booking.status = status
    db.flush()
    if audit is not None:
        audit(db, "ext:booking:set_status", subject_type="booking", subject_id=str(booking.id),
              before=before, after=_booking_state(booking))
    db.commit()
    return booking


def _operator_state(o: Operator) -> dict:
    return {"name": o.name, "user_id": str(o.user_id) if o.user_id else None, "capacity": o.capacity,
            "active": o.active}


def save_operator(db, operator_id: uuid.UUID | None, form, *, identity=None, audit=None) -> Operator | None:
    """Add an operator (``operator_id`` None) or change one. ``None`` when there is no such operator.

    ``identity`` is the host's lookup of an account by id. With it, a newly linked account must exist.
    """
    operator = Operator() if operator_id is None else db.get(Operator, operator_id)
    if operator is None:
        return None
    before = None if operator_id is None else _operator_state(operator)
    name = _required(form.get("name"), "Name")
    user_id = _account_id(form.get("user_id"))
    if user_id and user_id != operator.user_id and identity is not None and identity(user_id) is None:
        raise Invalid("There is no account with this ID.")
    capacity = _capacity(form.get("capacity"))
    operator.name, operator.user_id, operator.capacity = name, user_id, capacity
    operator.active = form.get("active") == "1"
    db.add(operator)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise Invalid(f"There is already an operator named {name}.") from None
    if audit is not None:
        audit(db, "ext:booking:save_operator", subject_type="booking_operator", subject_id=str(operator.id),
              before=before, after=_operator_state(operator))
    db.commit()
    return operator
