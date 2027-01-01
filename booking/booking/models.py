"""Booking data model: who can be booked (``booking_operators``) and the bookings (``booking_bookings``).

Load and saturation are derived in ``service.py`` and never stored.

Access: a booking has no engagement yet, so INV-TENANCY-06 asks for an explicit platform rule:

- Every page needs the host's write capability, and the roster needs a host admin. One ``before_request`` in
  ``blueprint.py`` enforces the first. All staff see the operators and their load as numbers.
- A booking itself (client, days, decisions) is only for a manager or admin, the account that entered it and
  the booked operator's account. ``service.Viewer.may_handle`` is the one place that decides it.

No role is stored here; core owns those.
"""

from __future__ import annotations

import uuid
from datetime import date

from sqlalchemy import Boolean, Date, ForeignKey, Integer, String, Uuid
from sqlalchemy.orm import Mapped, mapped_column, relationship

from booking.db import Base, TimestampMixin, UuidPk

MAX_NAME = 120

REQUESTED = "requested"
CONFIRMED = "confirmed"
DECLINED = "declined"
CANCELLED = "cancelled"
COMPLETED = "completed"


class Operator(Base, UuidPk, TimestampMixin):
    """One bookable person. Deactivate, never delete: old bookings keep pointing here."""

    __tablename__ = "booking_operators"

    name: Mapped[str] = mapped_column(String(MAX_NAME), unique=True)
    # Soft reference to the operator's core account. It lets that account handle the bookings of this row, so
    # it is the id and never the username: a deleted account's username can be given to somebody else.
    user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    capacity: Mapped[int] = mapped_column(Integer)
    active: Mapped[bool] = mapped_column(Boolean, default=True)


class Booking(Base, UuidPk, TimestampMixin):
    """A span of days, both ends included, reserved on one operator for one client."""

    __tablename__ = "booking_bookings"

    operator_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("booking_operators.id"), index=True)
    client_name: Mapped[str] = mapped_column(String(MAX_NAME))
    start_date: Mapped[date] = mapped_column(Date)
    end_date: Mapped[date] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(16), index=True)
    # Soft reference to the core user who entered it. NULL only standalone.
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)

    operator: Mapped[Operator] = relationship()

    def covers(self, day: date) -> bool:
        return self.start_date <= day <= self.end_date
