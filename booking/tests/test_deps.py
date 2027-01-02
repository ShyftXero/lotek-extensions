"""One timezone decides what today is."""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest
from flask import Flask
from sqlalchemy import create_engine

import booking
from booking import deps


class _Clock:
    @staticmethod
    def now(tz):
        return datetime(2030, 3, 15, 2, 0, tzinfo=UTC).astimezone(tz)


@pytest.mark.parametrize(("zone", "day"), [
    ("UTC", 15), ("America/Chicago", 14), ("Pacific/Auckland", 15), ("", 15),
    ("Mars/Base", 15), ("../etc", 15),
])
def test_today_follows_the_setting_and_falls_back_to_utc(monkeypatch, zone, day):
    monkeypatch.setattr(deps, "datetime", _Clock)
    app = Flask(__name__)
    cfg = booking.register(app, create_engine("sqlite://"))
    cfg.extras["extension_setting"] = lambda key, default=None: {"timezone": zone}[key]
    with app.app_context():
        assert deps.today() == date(2030, 3, day)
