"""PAT-scoped MACHINE API — mounted at ``<url_prefix>/machine`` on its OWN blueprint.

How an AGENT drives sshim: list its running pivots, RE-FETCH a session's full plan (both legs, every
applicable renderer — the same ``render_plan`` output the browser shows), mint a new pivot, kill one.
Bearer token + scope RBAC, the contract lotek's ``/api/v1`` and the sibling extensions use.

TENANCY: a machine request has no session, so identity comes from the PAT principal (``host.actor()``)
and is fed into the SAME ``sshim.service`` functions the browser surface uses — the visibility rule has
exactly one implementation. A session a token may not see is **404, never 403** (INV-TENANCY-01).

The pivot's secret (a password, or a relay's private key) is returned in exactly two places, never in a
list:

* ``POST /sessions`` (the mint response) — the identity was just generated for this caller;
* ``GET /sessions/<id>`` (the owner's/admin's re-fetch) — where ``service.plan_for`` unseals it.

``service.session_to_dict`` (what ``GET /sessions`` serialises) has no key for either secret, so
the wide list surface cannot leak a credential it was never handed.
"""

from __future__ import annotations

import logging
import uuid

from flask import Blueprint, jsonify, request

from sshim import host
from sshim.deps import (
    exclusive_container_acquire,
    exclusive_container_release,
    get_config,
    host_audit,
    is_standalone,
    max_ttl_minutes,
    secret_key_path,
)
from sshim.service import (
    Denied,
    Invalid,
    SessionDead,
    give_back_relay,
    kill_many,
    kill_session,
    load_visible,
    mint_session,
    now_utc,
    parse_kill_at,
    plan_for,
    plan_to_dict,
    profile_from_fields,
    session_to_dict,
    visible_sessions,
)

machine_bp = Blueprint("sshim_machine", __name__)
_log = logging.getLogger(__name__)

machine_bp.before_request(host.authenticate)


def _principal() -> tuple[uuid.UUID | None, bool]:
    """(id, is_admin) for the token's user. A non-UUID id is treated as no identity: the owner filter
    then matches nothing, which is the fail-closed direction."""
    actor = host.actor()
    ident = getattr(actor, "id", None)
    if not isinstance(ident, uuid.UUID):
        ident = None
    is_admin = actor is not None and str(getattr(actor, "role", "")).lower() == "admin"
    return ident, is_admin


def _body() -> dict:
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def _not_found():
    return jsonify({"error": "not_found", "detail": "no such session"}), 404


@machine_bp.get("/sessions")
@host.require_scope("read")
def list_sessions():
    """The running-pivots list for this token's user (or all, for an admin)."""
    actor_id, is_admin = _principal()
    now = now_utc()
    with get_config().session_factory() as db:
        rows = visible_sessions(db, owner_id=actor_id, is_admin=is_admin, now=now)
        return jsonify(sessions=[session_to_dict(r, now=now) for r in rows])


@machine_bp.get("/sessions/<uuid:session_id>")
@host.require_scope("read")
def get_session(session_id: uuid.UUID):
    """RE-FETCH one pivot's FULL plan — both legs, every applicable renderer, regenerated from storage."""
    actor_id, is_admin = _principal()
    with get_config().session_factory() as db:
        row = load_visible(db, session_id, owner_id=actor_id, is_admin=is_admin)
        if row is None:
            return _not_found()
        try:
            plan = plan_for(row, secret_key_path=secret_key_path())
        except SessionDead as exc:
            # Killed (including a reached kill_at): the commands are no longer served. 409, not 404 —
            # the caller may see the row, it is the PLAN that is refused.
            return jsonify({"error": "session_dead", "detail": str(exc)}), 409
        return jsonify(session=session_to_dict(row), plan=plan_to_dict(plan))


@machine_bp.post("/sessions")
@host.require_scope("write")
def create_session():
    """Mint a pivot. Returns this session's OWN identity + its secret, which is sealed at rest."""
    actor_id, _is_admin = _principal()
    body = _body()
    with get_config().session_factory() as db:
        try:
            prof = profile_from_fields(
                name=body.get("name") or body.get("rendezvous_host") or "pivot",
                topology=body.get("topology"),
                rendezvous_host=body.get("rendezvous_host"),
                rendezvous_port=body.get("rendezvous_port", 22),
                rendezvous_user=body.get("rendezvous_user"),
                anchor_host=body.get("anchor_host"),
                anchor_port=body.get("anchor_port", 22),
                anchor_user=body.get("anchor_user"),
                cidr=body.get("cidr", ""),
            )
            row, _secret = mint_session(
                db, prof,
                owner_id=actor_id, standalone=is_standalone(),
                ttl_minutes=int(body.get("ttl_minutes", 30) or 30),
                max_ttl=max_ttl_minutes(),
                secret_key_path=secret_key_path(),
                kill_at=parse_kill_at(body.get("kill_at")),
                host_audit=host_audit(),
                # The MACHINE api mints through the SAME seam as the dashboard form: an agent-minted
                # pivot must ride the container exactly like a UI-minted one. Omitting this is how the
                # integration run silently took the Phase-1 fallback while the UI path worked.
                acquire=exclusive_container_acquire(),
            )
        except Invalid as exc:
            return jsonify({"error": "bad_request", "detail": str(exc)}), 400
        except Denied as exc:
            return jsonify({"error": "forbidden", "detail": str(exc)}), 403
        except (TypeError, ValueError):
            return jsonify({"error": "bad_request", "detail": "invalid request"}), 400
        plan = plan_to_dict(plan_for(row, secret_key_path=secret_key_path()))
        return jsonify(
            session=session_to_dict(row),
            plan=plan,
            ssh_user=row.ssh_user,
            ssh_password=plan["ssh_password"],
            ssh_private_key=plan["ssh_private_key"],
            secret_note=(
                "Stored sealed on this instance so its owner can re-fetch it from another box. It is "
                "never on the command line: paste a password at the ssh prompt, or save a private key "
                "as plan.key_file with mode 0600."
            ),
        ), 201


@machine_bp.post("/sessions/<uuid:session_id>/kill")
@host.require_scope("write")
def kill_session_api(session_id: uuid.UUID):
    actor_id, is_admin = _principal()
    with get_config().session_factory() as db:
        row = load_visible(db, session_id, owner_id=actor_id, is_admin=is_admin)
        if row is None:
            return _not_found()
        try:
            kill_session(db, row, owner_id=actor_id, is_admin=is_admin, host_audit=host_audit())
        except Denied as exc:
            return jsonify({"error": "forbidden", "detail": str(exc)}), 403
        # Give the container back — an agent-killed pivot must reap exactly like a UI-killed one.
        give_back_relay(row, exclusive_container_release())
        return jsonify(status="killed", id=str(session_id))


@machine_bp.post("/sessions/bulk-kill")
@host.require_scope("write")
def bulk_kill_sessions():
    """Kill a list of pivots, per-id authorized, with a per-id result.

    The browser twin is ``POST /sshim/sessions/bulk-kill``; both call ``service.kill_many`` so the
    tenancy rule, the per-pivot audit entry and the container teardown have one implementation. An
    unknown id (or one this token may not see) is reported as ``not_found`` inside a 200 — the same
    answer as a malformed uuid, so the batch result cannot be used as an existence oracle. A partial
    failure is a 200 with the failed ids named, never a 500 and never a silent skip.
    """
    actor_id, is_admin = _principal()
    body = _body()
    raw = body.get("ids")
    if isinstance(raw, str):
        raw = [part.strip() for part in raw.split(",") if part.strip()]
    elif not isinstance(raw, list):
        raw = []
    with get_config().session_factory() as db:
        results = kill_many(
            db, [str(i) for i in raw],
            owner_id=actor_id, is_admin=is_admin,
            host_audit=host_audit(), release=exclusive_container_release(),
        )
    killed = sum(1 for r in results if r["status"] == "killed")
    return jsonify(results=results, killed=killed, failed=len(results) - killed)
