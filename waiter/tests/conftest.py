"""A host, a REAL collector on a free port, and a fake ``interactsh-client`` under it.

Only the client is fake. Waiter talks HTTP to the collector code that the container runs.
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from flask import Blueprint, Flask
from sqlalchemy import create_engine

import waiter
from waiter import collect
from waiter.collector import collector as collector_module
from waiter.models import CaptureSession, Interaction

KIT_STATIC = Path(__file__).resolve().parents[2] / "kit" / "lotek_kit" / "static"


def record(**fields) -> str:
    base = {"protocol": "http", "unique-id": "abc", "full-id": "abc", "raw-request": "GET / HTTP/1.1\r\n\r\n",
            "raw-response": "HTTP/1.1 200 OK\r\n\r\n", "remote-address": "192.0.2.7",
            "timestamp": "2027-01-01T09:26:27.034509803-06:00"}
    return json.dumps(base | fields)


def wait_for(check, seconds: float = 10):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if value := check():
            return value
        time.sleep(0.02)
    raise AssertionError("timed out")


class FakeClient:
    def __init__(self, home: Path) -> None:
        self.home = home
        self.name("abc")

    def name(self, text: str) -> None:
        (self.home / "name").write_text(text)

    def _append(self, file: str, line: str) -> None:
        with (self.home / file).open("a") as out:
            out.write(line + "\n")

    def feed(self, line: str) -> None:
        self._append("feed", line)

    def error(self, line: str) -> None:
        self._append("errors", line)

    def flag(self, name: str, text: str = "") -> None:
        (self.home / name).write_text(text)

    def started(self) -> dict:
        path = self.home / "started"
        return wait_for(lambda: path.exists() and path.read_text() and json.loads(path.read_text()))


@pytest.fixture
def fake_client(tmp_path, monkeypatch):
    home = tmp_path / "fake-client"
    home.mkdir()
    monkeypatch.setenv("FAKE_DIR", str(home))
    monkeypatch.setattr(collector_module, "CLIENT", str(Path(__file__).with_name("fake_client.py")))
    monkeypatch.setattr(collector_module, "DRAIN_SECONDS", 0.3)
    monkeypatch.setattr(collector_module, "EXIT_SECONDS", 0.5)
    return FakeClient(home)


class CollectorBox:
    """The container: its URL, and a restart that loses everything in it."""

    def __init__(self) -> None:
        self.server = None
        self.restart()

    def restart(self) -> None:
        self.close()
        self.server = collector_module.make_server(("127.0.0.1", 0))
        threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()
        self.url: str | None = f"http://127.0.0.1:{self.server.server_port}"

    def close(self) -> None:
        if self.server is not None:
            held = self.server.RequestHandlerClass.collector
            for session in list(held._captures):
                held.forget(session)
            self.server.shutdown()
            self.server.server_close()


@pytest.fixture
def box(fake_client):
    box = CollectorBox()
    yield box
    box.close()


class Host:
    """Everything the host injects. A test changes one attribute and Waiter sees it at once."""

    def __init__(self, box: CollectorBox) -> None:
        self.user = SimpleNamespace(id=uuid.uuid7(), username="alice")
        self.operator = True
        self.settings: dict = {}
        self.audited: list[tuple] = []
        self.extras = {
            "current_actor": lambda: self.user,
            "can_write": lambda: self.operator,
            "extension_setting": lambda key, default=None: self.settings.get(key, default),
            "audit": self.audit,
            "shared_container_url": lambda name: box.url,
            "ensure_service_container": lambda name, image, port: {"status": "error: no image", "url": None},
        }

    def audit(self, db, action, *, subject_type, subject_id, before=None, after=None) -> None:
        self.audited.append((action, subject_type, subject_id, before, after))


@pytest.fixture
def host(box):
    return Host(box)


@pytest.fixture
def app(tmp_path, host):
    application = Flask(__name__, instance_path=str(tmp_path / "instance"))
    application.secret_key = "the persistent key of the host"
    engine = create_engine(f"sqlite:///{tmp_path / 'waiter.db'}")
    cfg = waiter.register(application, engine, drain=False)
    cfg.extras.update(host.extras)
    application.register_blueprint(
        Blueprint("lotek_kit", "lotek_kit", static_folder=str(KIT_STATIC), static_url_path=""),
        url_prefix="/_kit",
    )
    return application


@pytest.fixture
def cfg(app):
    return app.extensions["waiter"]


@pytest.fixture
def client(app):
    return app.test_client()


class Operator:
    """Drives one session as an operator does, and steps the collection by hand."""

    def __init__(self, client, cfg) -> None:
        self.client, self.cfg = client, cfg

    def start(self, server: str = "oast.me") -> uuid.UUID:
        reply = self.client.post("/waiter/sessions", data={"mode": "public", "server": server, "label": "x"})
        assert reply.status_code == 302, reply.text
        return uuid.UUID(reply.location.rsplit("/", 1)[1])

    def session(self, session_id) -> CaptureSession:
        with self.cfg.session_factory() as db:
            return db.get(CaptureSession, session_id)

    def until(self, session_id, check) -> CaptureSession:
        def step():
            collect.tick(self.cfg)
            row = self.session(session_id)
            return row if check(row) else None

        return wait_for(step)

    def collecting(self) -> uuid.UUID:
        session_id = self.start()
        self.until(session_id, lambda row: row.state == "collecting")
        return session_id

    def interactions(self, session_id) -> list[Interaction]:
        with self.cfg.session_factory() as db:
            return db.query(Interaction).filter_by(session_id=session_id).order_by(Interaction.seq).all()


@pytest.fixture
def operator(client, cfg):
    return Operator(client, cfg)
