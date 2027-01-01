"""Moves interactions from the collector container into the database, with no browser involved.

A thread in each web worker calls :func:`tick`. Workers need no leader: each reads the collector from the
stored cursor, and :func:`_apply` discards a reply whose cursor another worker already moved.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import func, select

from waiter import deps, service
from waiter.config import WaiterConfig
from waiter.db import utcnow
from waiter.models import (
    ACTIVE,
    COLLECTING,
    FAILED,
    INTERRUPTED,
    STARTING,
    STOPPED,
    STOPPING,
    CaptureSession,
    Interaction,
)

_log = logging.getLogger(__name__)

# Equal to [[service_containers]] in the manifest. A test checks it, and that the tag fits the image folder.
SERVICE = "waiter-collector"
IMAGE = "lotek-waiter-collector:d217fba86fdf"
PORT = 8080

TICK_SECONDS = 2.0
#: How often a worker that does not know the collector looks for it only to release captures.
LOOK_SECONDS = 60.0
#: The client polls every 5 s. Only a poll that the server accepted counts as contact.
CONTACT_GAP = timedelta(seconds=60)
#: The first start may build the image, which the host allows 5 minutes.
START_LIMIT = timedelta(minutes=10)
#: Longer than the collector's own drain and exit limits together.
STOP_LIMIT = timedelta(seconds=90)


class CollectorError(Exception):
    """The collector cannot be used now. The message is shown to operators."""


def _token(cfg: WaiterConfig) -> str:
    """The secret that claims the collector, kept in a 0600 file beside the instance."""
    path = Path(cfg.instance_path) / "waiter-collector.token"
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return path.read_text().strip()
    with os.fdopen(fd, "w") as file:
        token = secrets.token_urlsafe(32)
        file.write(token)
    return token


def _collector_url(cfg: WaiterConfig, *, create: bool) -> str:
    """Where the collector listens. ``create`` may build and start it, which is slow."""
    find = cfg.extras.get("shared_container_url")
    url = find(SERVICE) if find is not None else None
    if url:
        return url
    ensure = cfg.extras.get("ensure_service_container")
    if ensure is None:
        raise CollectorError("This host cannot run the collector container: Docker is not available.")
    if not create:
        raise CollectorError("The collector container is not running.")
    result = ensure(SERVICE, IMAGE, PORT) or {}
    if result.get("status") != "ok" or not result.get("url"):
        raise CollectorError(f"The collector container did not start: {result.get('status')}"[:500])
    return result["url"]


def _call(cfg: WaiterConfig, url: str, method: str, path: str, body: dict | None = None) -> dict | None:
    """One request to the collector. ``None`` means it does not know the session."""
    request = urllib.request.Request(
        url.rstrip("/") + path,
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {_token(cfg)}"},
    )
    # No proxy from the environment: this is loopback, and the request carries the token.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=10) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        try:
            detail = json.load(exc)["error"]
        except (ValueError, KeyError, TypeError):
            detail = f"HTTP {exc.code}"
        raise CollectorError(f"The collector refused: {detail}"[:500]) from exc
    except (OSError, ValueError) as exc:
        raise CollectorError(f"The collector does not answer: {exc}"[:500]) from exc


def tick(cfg: WaiterConfig) -> None:
    """Move every active session one step. One session's failure never stops the others."""
    held = _held(cfg)  # BEFORE the query: a session is committed before its capture starts
    with cfg.session_factory() as db:
        active = [
            (row.id, row.state, row.server, row.cursor)
            for row in db.scalars(select(CaptureSession).where(CaptureSession.state.in_(ACTIVE)))
        ]
    _release(cfg, held - {str(session_id) for session_id, *_ in active})
    for session_id, state, server, cursor in active:
        try:
            _advance(cfg, session_id, state, server, cursor)
        except CollectorError as exc:
            cfg.collector_url = None
            _unreachable(cfg, session_id, str(exc))
        except Exception:  # noqa: BLE001 - the thread must outlive one bad session
            _log.exception("waiter: session %s could not be advanced", session_id)


def _held(cfg: WaiterConfig) -> set[str]:
    """The sessions whose captures the collector holds. Empty when it cannot be asked now."""
    if cfg.collector_url is None:
        now = time.monotonic()
        if cfg.looked_at is not None and now - cfg.looked_at < LOOK_SECONDS:
            return set()
        cfg.looked_at = now
    try:
        cfg.collector_url = cfg.collector_url or _collector_url(cfg, create=False)
        reply = _call(cfg, cfg.collector_url, "GET", "/sessions")
    except CollectorError:
        cfg.collector_url = None  # an active session looks again at once, and shows the problem
        return set()
    return set(reply["sessions"]) if reply else set()


def _release(cfg: WaiterConfig, orphans: set[str]) -> None:
    """End captures that no active session owns: the session ended, or was deleted, while the collector was
    out of reach. Such a client would go on capturing unseen and keep its place."""
    for session in orphans:
        try:
            if cfg.collector_url:
                _call(cfg, cfg.collector_url, "DELETE", f"/sessions/{session}")
        except CollectorError as exc:
            _log.warning("waiter: capture %s is not released yet: %s", session, exc)


def _advance(cfg: WaiterConfig, session_id: uuid.UUID, state: str, server: str, cursor: int) -> None:
    url = cfg.collector_url or _collector_url(cfg, create=state == STARTING)
    cfg.collector_url = url
    path = f"/sessions/{session_id}"
    if state == STARTING:
        _call(cfg, url, "PUT", path, {"server": server})
    elif state == STOPPING:
        _call(cfg, url, "POST", f"{path}/stop")
    while True:
        reply = _call(cfg, url, "GET", f"{path}?after={cursor}")
        stored = _apply(cfg, session_id, cursor, reply)
        if stored is None:
            _call(cfg, url, "DELETE", path)
            return
        if reply is None or not reply["more"]:
            return
        cursor = stored  # a read acknowledges, so it may only name what is committed


def _apply(cfg: WaiterConfig, session_id: uuid.UUID, cursor: int, reply: dict | None) -> int | None:
    """Store one reply in one transaction. Returns the COMMITTED cursor, which another worker may have moved.
    ``None``: the collector may forget this session."""
    with cfg.session_factory() as db:
        row = db.get(CaptureSession, session_id, with_for_update=True)
        if row is None or row.state not in ACTIVE:
            return None
        if row.cursor != cursor:
            return row.cursor  # another worker stored first: this reply is discarded
        if reply is None:
            _end_lost(row)
            db.commit()
            return None
        row.error = None
        _store(db, cfg, row, reply["records"])
        _note_contact(row, reply)
        address = reply["address"]
        if address and row.address is None and address.endswith("." + row.server):
            row.address = address
        if address != row.address:
            # Another server, or a second registration under one session: never swap the address.
            _gap(row, "The address changed. Interactions that were not handed over yet are lost.")
            _end(row, INTERRUPTED if row.address else FAILED,
                 "The collector reported a different address. Start a new session.")
        elif reply["state"] == "exited" and not reply["more"]:
            _end_exited(row, reply)
        elif row.address and row.state == STARTING:
            row.state = COLLECTING
        db.commit()
        return row.cursor if row.state in ACTIVE else None


def _store(db, cfg: WaiterConfig, row: CaptureSession, records: list[dict]) -> None:
    if not records:
        return
    session_cap = deps.limit(cfg, "max_session_mb") * 1024 * 1024
    total_cap = deps.limit(cfg, "max_total_mb") * 1024 * 1024
    total = db.scalar(select(func.coalesce(func.sum(CaptureSession.stored_bytes), 0)))
    for record in records:
        raw = record["raw"]
        size = len(raw.encode("utf-8", "replace"))
        row.cursor = record["seq"]
        if row.stored_bytes + size > session_cap or total + size > total_cap:
            which = "session" if row.stored_bytes + size > session_cap else "total"
            row.rejected_count += 1
            row.rejected_reason = f"The {which} storage limit is reached. New interactions are not stored."
            continue
        db.add(_interaction(row, record, size))
        row.stored_count += 1
        row.stored_bytes += size
        total += size
        if record["truncated"]:
            _gap(row, "An interaction was larger than 4 MiB. Its end is missing.")


def _interaction(row: CaptureSession, record: dict, size: int) -> Interaction:
    data = service.parse_raw(record["raw"]) or {}
    try:
        occurred = datetime.fromisoformat(data["timestamp"]).astimezone(UTC).replace(tzinfo=None)
    except (KeyError, TypeError, ValueError, OverflowError):
        occurred = None
    return Interaction(
        session_id=row.id,
        seq=record["seq"],
        occurred_at=occurred,
        protocol=service.clean(data.get("protocol"), 32),
        q_type=service.clean(data.get("q-type"), 32),
        remote_address=service.clean(data.get("remote-address"), 255),
        full_id=service.clean(data.get("full-id"), 500),
        unique_id=service.clean(data.get("unique-id"), 255),
        smtp_from=service.clean(data.get("smtp-from"), 500),
        size=size,
        truncated=record["truncated"],
        raw=record["raw"].replace("\x00", "\ufffd"),
    )


def _gap(row: CaptureSession, reason: str) -> None:
    row.gap_count += 1
    row.gap_at, row.gap_reason = utcnow(), reason[:500]


def _note_contact(row: CaptureSession, reply: dict) -> None:
    if reply["contact_at"]:
        row.contact_at = datetime.fromtimestamp(reply["contact_at"], UTC).replace(tzinfo=None, microsecond=0)
    lost = service.elapsed(row.contact_at, CONTACT_GAP)
    if lost and not row.out_of_contact:
        why = f" {reply['contact_error']}." if reply["contact_error"] else ""
        _gap(row, f"The collector lost contact with the interaction server.{why}")
    row.out_of_contact = lost
    if reply["errors"] > row.client_errors:
        _gap(row, f"interactsh-client reported: {reply['error']}")
        row.client_errors = reply["errors"]
    if reply["dropped"] > row.client_dropped:
        row.rejected_count += reply["dropped"] - row.client_dropped
        row.rejected_reason = "Interactions arrived faster than they could be stored."
        row.client_dropped = reply["dropped"]
    if reply["contact_error"]:
        row.error = reply["contact_error"]


def _end(row: CaptureSession, state: str, outcome: str) -> None:
    row.state, row.outcome, row.ended_at, row.error = state, outcome[:1000], utcnow(), None


def _end_exited(row: CaptureSession, reply: dict) -> None:
    """The client is gone and every record it wrote is handled."""
    if row.state == STOPPING and reply["outcome"] == "drained" and reply["contact_error"]:
        _gap(row, f"The final drain failed. {reply['contact_error']}.")
        _end(row, STOPPED, f"Stopped, but the final drain failed: {reply['contact_error']}.")
    elif row.state == STOPPING and reply["outcome"] == "drained":
        _end(row, STOPPED, "Stopped after a final drain. The address no longer captures.")
    elif row.state == STOPPING and reply["outcome"] == "killed":
        _gap(row, "The client did not end by itself after the final drain.")
        _end(row, STOPPED, "Stopped. The client was killed and may not have deregistered.")
    else:
        why = reply["error"] or reply["contact_error"] or "no reason given"
        if row.address is None:
            _end(row, FAILED, f"No address was received from {row.server}: {why}")
        else:
            _gap(row, "The client ended before a stop was complete.")
            _end(row, INTERRUPTED, f"The client ended: {why}. Start a new session for a new address.")


def _end_lost(row: CaptureSession) -> None:
    if row.address is None:
        state = STOPPED if row.state == STOPPING else FAILED
        _end(row, state, "The collector lost this session before it had an address.")
        return
    _gap(row, "The collector restarted. Interactions it had not handed over are lost.")
    _end(row, INTERRUPTED, "The collector restarted and the address no longer captures. Start a new session.")


def _unreachable(cfg: WaiterConfig, session_id: uuid.UUID, why: str) -> None:
    """Show the problem and try again, until the start or the stop has taken too long."""
    with cfg.session_factory() as db:
        row = db.get(CaptureSession, session_id, with_for_update=True)
        if row is None or row.state not in ACTIVE:
            return
        row.error = why
        if row.state == STARTING and service.elapsed(row.created_at, START_LIMIT):
            _end(row, FAILED, why)
        elif row.state == STOPPING and service.elapsed(row.stop_requested_at, STOP_LIMIT):
            _gap(row, "The final drain did not happen.")
            _end(row, STOPPED, f"Stopped without a final drain. {why}")
        db.commit()


class Drainer:
    """The collection thread of one process."""

    def __init__(self, cfg: WaiterConfig) -> None:
        self._cfg = cfg
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def ensure_running(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            with self._lock:
                if self._thread is None or not self._thread.is_alive():
                    self._thread = threading.Thread(target=self._run, name="waiter-drain", daemon=True)
                    self._thread.start()

    def _run(self) -> None:
        wait = threading.Event()
        while True:
            try:
                tick(self._cfg)
            except Exception:  # noqa: BLE001 - a database outage must not end collection for good
                _log.exception("waiter: collection failed and will be tried again")
            wait.wait(TICK_SECONDS)
