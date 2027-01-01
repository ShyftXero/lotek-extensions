"""The derivation of load, its colors and the overload warning."""

from __future__ import annotations

import uuid
from datetime import date

import pytest

from booking import service
from booking.models import Booking, Operator

D = date.fromisoformat


def _op(capacity=2, active=True):
    return Operator(id=uuid.uuid7(), name="Ana", capacity=capacity, active=active)


def _booking(op, start, end, status="confirmed"):
    return Booking(id=uuid.uuid7(), operator_id=op.id, operator=op, client_name="Acme",
                   start_date=D(start), end_date=D(end), status=status)


def test_load_counts_both_end_days_and_nothing_outside():
    op = _op()
    rows = [_booking(op, "2030-03-10", "2030-03-12")]
    counts = [service.load(rows, op.id, D(f"2030-03-{d:02}")) for d in (9, 10, 11, 12, 13)]
    assert counts == [0, 1, 1, 1, 0]


def test_load_counts_overlap_per_day_and_per_operator():
    op, other = _op(), _op()
    rows = [_booking(op, "2030-03-10", "2030-03-12"), _booking(op, "2030-03-12", "2030-03-14"),
            _booking(other, "2030-03-12", "2030-03-12")]
    assert [service.load(rows, op.id, D(f"2030-03-{d}")) for d in (11, 12, 13)] == [1, 2, 1]


@pytest.mark.parametrize("status", ["requested", "declined", "cancelled", "completed"])
def test_only_confirmed_bookings_count(status):
    op = _op()
    assert service.load([_booking(op, "2030-03-10", "2030-03-12", status)], op.id, D("2030-03-11")) == 0


@pytest.mark.parametrize(("capacity", "count", "color"), [
    (2, 0, "green"), (2, 1, "yellow"), (2, 2, "red"), (2, 3, "red"),
    (4, 1, "green"), (4, 2, "yellow"), (4, 3, "yellow"), (4, 4, "red"),
    (3, 1, "green"), (3, 2, "yellow"), (1, 0, "green"), (1, 1, "red"),
])
def test_yellow_starts_at_half_and_red_at_full(capacity, count, color):
    assert service.level(_op(capacity), count) == color


def test_an_inactive_operator_is_gray_whatever_his_load():
    assert service.level(_op(active=False), 2) == "gray"


def test_reaching_the_capacity_is_no_overload():
    op = _op(2)
    rows = [_booking(op, "2030-03-10", "2030-03-12"), _booking(op, "2030-03-10", "2030-03-12")]
    assert service.overload(rows[1], rows) is None


def test_overload_names_the_days_the_first_and_the_peak():
    op = _op(1)
    new = _booking(op, "2030-03-10", "2030-03-14", "requested")
    rows = [new, _booking(op, "2030-03-12", "2030-03-20"), _booking(op, "2030-03-13", "2030-03-13"),
            _booking(_op(1), "2030-03-10", "2030-03-14")]
    assert service.overload(new, rows) == service.Overload(days=3, first=D("2030-03-12"), peak=3)
