"""The operator pages, the live stream and the downloads. Every route sits behind :func:`gate`."""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Iterator

from flask import Blueprint, Response, abort, jsonify, redirect, render_template, request, url_for

from waiter import deps, service
from waiter.config import WaiterConfig
from waiter.models import CaptureSession, Interaction

bp = Blueprint("waiter", __name__, template_folder="templates", static_folder="static")

BATCH = 200
#: A stream ends after this long and the browser reconnects. A signed-out operator loses it by then.
STREAM_SECONDS = 60.0
STREAM_POLL_SECONDS = 1.0


@bp.before_request
def gate() -> None:
    """The platform rule of ``waiter.models``, in its one place: operators reach everything, and nobody else
    reaches anything. It covers reads too, because evidence is as sensitive as the controls."""
    cfg = deps.get_config()
    if deps.current_actor(cfg) is None:
        abort(401)
    if not deps.is_operator(cfg):
        abort(403)


@bp.after_request
def no_store(response: Response) -> Response:
    if request.endpoint != "waiter.static":
        response.headers["Cache-Control"] = "no-store"
    return response


@bp.context_processor
def _base() -> dict:
    return {"waiter_base": deps.get_config().base_template}


def _index(error: str | None = None, status: int = 200):
    return render_template(
        "waiter/index.html",
        error=error,
        servers=service.PUBLIC_SERVERS,
        private_reason=deps.private_mode_block_reason(),
        form=request.form,
    ), status


@bp.get("/")
def index():
    return _index()


@bp.get("/sessions.json")
def sessions():
    with deps.get_config().session_factory() as db:
        rows = [service.session_json(row) for row in service.all_sessions(db)]
    for row in rows:
        row["url"] = url_for("waiter.session", session_id=row["id"])
    return jsonify(rows)


@bp.post("/sessions")
def start():
    cfg = deps.get_config()
    with cfg.session_factory() as db:
        try:
            row = service.start_session(
                db, cfg,
                actor=deps.current_actor(cfg),
                mode=request.form.get("mode", ""),
                server=request.form.get("server", ""),
                label=request.form.get("label", ""),
            )
        except service.Refused as exc:
            return _index(str(exc), 409)
        return redirect(url_for("waiter.session", session_id=row.id))


def _session_page(session_id: uuid.UUID, error: str | None = None, status: int = 200):
    with deps.get_config().session_factory() as db:
        row = db.get(CaptureSession, session_id)
        if row is None:
            abort(404)
        return render_template("waiter/session.html", session=service.session_json(row), error=error), status


@bp.get("/sessions/<uuid:session_id>")
def session(session_id: uuid.UUID):
    return _session_page(session_id)


@bp.post("/sessions/<uuid:session_id>/stop")
def stop(session_id: uuid.UUID):
    cfg = deps.get_config()
    with cfg.session_factory() as db:
        if not service.stop_session(db, cfg, session_id):
            abort(404)
    return redirect(url_for("waiter.session", session_id=session_id))


@bp.post("/sessions/<uuid:session_id>/delete")
def delete(session_id: uuid.UUID):
    cfg = deps.get_config()
    with cfg.session_factory() as db:
        try:
            found = service.delete_session(db, cfg, session_id)
        except service.Refused as exc:
            return _session_page(session_id, str(exc), 409)
    if not found:
        abort(404)
    return redirect(url_for("waiter.index"))


@bp.get("/sessions/<uuid:session_id>/stream")
def stream(session_id: uuid.UUID):
    """Server-sent events: the status when it changes, and every stored interaction after the cursor. The
    browser sends the last id it saw when it reconnects, so a dropped connection loses nothing stored."""
    cursor = request.headers.get("Last-Event-ID", "0")
    if not cursor.isdecimal():
        abort(400)
    with deps.get_config().session_factory() as db:
        if db.get(CaptureSession, session_id) is None:
            abort(404)
    return Response(
        _events(deps.get_config(), session_id, int(cursor)),
        mimetype="text/event-stream",
        headers={"X-Accel-Buffering": "no"},
    )


def _events(cfg: WaiterConfig, session_id: uuid.UUID, cursor: int) -> Iterator[str]:
    """Holds no database connection while it waits."""
    deadline = time.monotonic() + STREAM_SECONDS
    sent: dict | None = None
    yield "retry: 2000\n\n"
    while True:
        with cfg.session_factory() as db:
            row = db.get(CaptureSession, session_id)
            status = service.session_json(row) if row is not None else None
            rows = service.interactions_after(db, session_id, cursor, BATCH, with_raw=False)
            batch = [service.interaction_json(item) for item in rows]
        if status is not None and status != sent:
            yield f"event: status\ndata: {json.dumps(status)}\n\n"
            sent = status
        if batch:
            cursor = batch[-1]["seq"]
            yield f"event: interactions\nid: {cursor}\ndata: {json.dumps(batch)}\n\n"
        if len(batch) == BATCH:
            continue
        if status is None or not status["active"]:
            yield "event: end\ndata: {}\n\n"  # nothing more can arrive: the browser closes the stream
            return
        if time.monotonic() >= deadline:
            return
        if not batch:
            # How the server notices that the browser left, and the page that the connection is alive.
            yield "event: waiting\ndata: {}\n\n"
        time.sleep(STREAM_POLL_SECONDS)


def _download(body: str | Iterator[str], name: str, mimetype: str) -> Response:
    """Captured bytes leave only as an attachment that no browser will render or run."""
    return Response(body, mimetype=mimetype, headers={
        "Content-Disposition": f'attachment; filename="{name}"',
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "sandbox",
    })


@bp.get("/sessions/<uuid:session_id>/evidence.jsonl")
def evidence(session_id: uuid.UUID):
    cfg = deps.get_config()
    with cfg.session_factory() as db:
        if db.get(CaptureSession, session_id) is None:
            abort(404)

    def lines() -> Iterator[str]:
        cursor = 0
        while True:
            with cfg.session_factory() as db:
                # Few at a time: one interaction may hold 4 MiB.
                rows = service.interactions_after(db, session_id, cursor, 10, with_raw=True)
                text = "".join(service.export_line(row) for row in rows)
            if not rows:
                return
            cursor = rows[-1].seq
            yield text

    return _download(lines(), f"waiter-{session_id}.jsonl", "application/x-ndjson")


def _load_interaction(db, interaction_id: uuid.UUID) -> Interaction:
    row = db.get(Interaction, interaction_id)
    if row is None:
        abort(404)
    return row


@bp.get("/interactions/<uuid:interaction_id>")
def interaction(interaction_id: uuid.UUID):
    with deps.get_config().session_factory() as db:
        row = _load_interaction(db, interaction_id)
        data = service.parse_raw(row.raw)
        return render_template(
            "waiter/interaction.html",
            session_id=row.session_id,
            item=service.interaction_json(row),
            request_text=service.clean((data or {}).get("raw-request")),
            response_text=service.clean((data or {}).get("raw-response")),
            record=json.dumps(data, indent=2) if data is not None else row.raw,
        )


@bp.get("/interactions/<uuid:interaction_id>/raw")
def raw(interaction_id: uuid.UUID):
    with deps.get_config().session_factory() as db:
        row = _load_interaction(db, interaction_id)
        return _download(row.raw, f"interaction-{interaction_id}.json", "application/json")
