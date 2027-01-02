"""Mounts Booking the way a host does, with host hooks a test can flip. Today is pinned to TODAY."""

from __future__ import annotations

import uuid
from datetime import date
from types import SimpleNamespace

import pytest
from flask import Flask
from sqlalchemy import create_engine, select

import booking
from booking import deps
from booking.models import Booking, Operator

TODAY = date(2030, 3, 15)


class Host:
    """The mounted app plus everything a test wants to change or read."""

    def __init__(self, tmp_path):
        self.app = Flask(__name__)
        self.cfg = booking.register(self.app, create_engine(f"sqlite:///{tmp_path / 'booking.db'}"))
        self.actor = SimpleNamespace(id=uuid.uuid7(), username="Robin", role="admin")
        self.audits: list[SimpleNamespace] = []
        self.cfg.extras.update(
            current_actor=lambda: self.actor,
            can_write=lambda: self.actor.role != "viewer",
            audit=self._audit,
        )
        self.client = self.app.test_client()

    def _audit(self, db, action, *, subject_type, subject_id, before, after):
        self.audits.append(SimpleNamespace(action=action, subject_id=subject_id, before=before, after=after))

    def db(self):
        return self.cfg.session_factory()

    def operator(self, name="Ana", capacity=2, **kw) -> Operator:
        with self.db() as db:
            op = Operator(name=name, capacity=capacity, **kw)
            db.add(op)
            db.commit()
            return op

    def book(self, op, start: str, end: str, status="confirmed", client_name="Acme", **kw):
        return self.client.post("/booking/bookings", data={
            "operator_id": str(op.id), "client_name": client_name, "start_date": start, "end_date": end,
            "status": status, **kw})

    def move(self, row, status: str):
        return self.client.post(f"/booking/bookings/{row.id}/status", data={"status": status})

    def bookings(self) -> list[Booking]:
        with self.db() as db:
            return list(db.scalars(select(Booking).order_by(Booking.id)))

    def log_in(self, role="operator") -> uuid.UUID:
        """Another account takes over the browser. Returns its id."""
        self.actor = SimpleNamespace(id=uuid.uuid7(), username="Sam", role=role)
        return self.actor.id

    def page(self, path="/booking/") -> str:
        resp = self.client.get(path)
        assert resp.status_code == 200, resp.status
        return resp.get_data(as_text=True)


@pytest.fixture
def host(tmp_path, monkeypatch):
    monkeypatch.setattr(deps, "today", lambda: TODAY)
    return Host(tmp_path)
