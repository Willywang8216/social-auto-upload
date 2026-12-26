"""Social inbox API: capabilities, threads, drafts, replies and DMs.

Auth is the application's global bearer gate plus the area table in
``sau_app/security/authorization.py``: every route here lives under
``/api/social`` and resolves to ``social:read`` or ``social:write``.  Sending a
DM additionally needs ``social:dm``, checked in the handler because the area
table only knows read/write.

Nothing in this blueprint sends on its own initiative.  ``POST /reply`` and
``POST /dm`` require ``approved_by`` and go through
:func:`myUtils.social.approval.send`, which is the only writer of ``sent``.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from flask import Blueprint, jsonify, request

from myUtils.social import approval, audit, pacing, store
from myUtils.social.base import RateLimited, SocialError
from myUtils.social.capabilities import capability_for, dm_platforms, platform_matrix, reply_platforms

social_bp = Blueprint("sau_social", __name__)

_SCHEMA_READY = False


def _db_path() -> Path:
    """The live database, resolved the way every other blueprint resolves it."""

    try:
        from sau_app.legacy_bridge import legacy

        return Path(legacy("_current_db_path")())
    except Exception:
        return store.db_path()


def _connect():
    global _SCHEMA_READY
    conn = store.connect(_db_path())
    if not _SCHEMA_READY:
        store.ensure_schema(conn)
        _SCHEMA_READY = True
    return conn


def _ok(data: Any, status: int = 200):
    return jsonify({"code": 0, "msg": "success", "data": data}), status


def _fail(status: int, code: str, msg: str, detail: dict | None = None):
    payload = {"code": code, "msg": msg, "detail": detail or {}}
    return jsonify({"code": status, "msg": msg, "data": payload}), status


def _body() -> dict:
    if not request.data:
        return {}
    parsed = request.get_json(silent=True)
    return parsed if isinstance(parsed, dict) else {}


def _int_arg(name: str, default: int | None = None) -> int | None:
    raw = request.args.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        return int(str(raw).strip())
    except ValueError:
        return default


def _profile_id() -> int | None:
    raw = [v for key in ('profile_id', 'profileId', 'profile') for v in request.args.getlist(key)]
    if not raw:
        return None
    if len(raw) != 1 or not raw[0].strip():
        raise ValueError('choose one valid profile or omit the filter')
    is_slug = 'profile' in request.args
    if not is_slug and not raw[0].isdecimal():
        raise ValueError('invalid profile id')
    conn = _connect()
    try:
        row = conn.execute('SELECT id FROM profiles WHERE slug=?' if is_slug else
                           'SELECT id FROM profiles WHERE id=?', (raw[0].strip(),)).fetchone()
        if not row:
            raise LookupError('unknown profile')
        return int(row['id'])
    finally:
        conn.close()


def _require(permission: str | None):
    """Enforce a permission the area table cannot express (``social:dm``)."""

    if not permission:
        return None
    try:
        from sau_app.tenancy.context import current_auth

        ctx = current_auth()
    except Exception:  # pragma: no cover - tenancy absent in a bare install
        return None
    if not getattr(ctx, "authenticated", False):
        return None  # the global bearer gate already trusted this caller
    if ctx.has_permission(permission):
        return None
    return _fail(403, "FORBIDDEN", f"missing permission: {permission}")


def _translate(exc: Exception):
    if isinstance(exc, SocialError):
        response = jsonify({"code": exc.http_status, "msg": str(exc), "data": exc.to_dict()})
        if isinstance(exc, RateLimited):
            response.headers["Retry-After"] = str(exc.retry_after)
        return response, exc.http_status
    if isinstance(exc, LookupError):
        return _fail(404, "NOT_FOUND", str(exc))
    if isinstance(exc, ValueError):
        return _fail(400, "BAD_REQUEST", str(exc))
    return _fail(500, "ERROR", "unexpected failure")


@social_bp.route("/api/social/capabilities", methods=["GET"])
def social_capabilities():
    from myUtils.social.adapters import registered

    return _ok(
        {
            "platforms": platform_matrix(),
            "reply_platforms": reply_platforms(),
            "dm_platforms": dm_platforms(),
            "adapters": registered(),
            "daily_caps": {
                "dm": pacing.daily_cap(pacing.KIND_DM),
                "reply": pacing.daily_cap(pacing.KIND_REPLY),
            },
        }
    )


@social_bp.route("/api/social/accounts", methods=["GET"])
def social_accounts():
    try:
        profile_id = _profile_id()
    except (ValueError, LookupError) as exc:
        return _translate(exc)
    conn = _connect()
    try:
        rows = store.list_accounts(conn, profile_id=profile_id)
        for row in rows:
            capability = capability_for(row.get("platform"))
            row["reply_kind"] = capability.reply_kind
            row["can_reply"] = capability.reply
            row["can_dm"] = capability.dm
            row["dm_status"] = capability.dm_status
            row["dm_window_hours"] = capability.dm_window_hours
            row["note"] = capability.note
        return _ok({"accounts": rows, "count": len(rows)})
    finally:
        conn.close()


@social_bp.route("/api/social/inbox", methods=["GET"])
def social_inbox():
    try:
        profile_id = _profile_id()
    except (ValueError, LookupError) as exc:
        return _translate(exc)
    platform = request.args.get("platform") or None
    limit = _int_arg("limit", 50) or 50
    conn = _connect()
    try:
        threads = store.list_inbox(conn, profile_id=profile_id, platform=platform, limit=limit)
        for thread in threads:
            capability = capability_for(thread.get("platform"))
            if capability.dm and capability.dm_window_hours:
                thread["window"] = store.window_state(
                    conn, int(thread["id"]), hours=capability.dm_window_hours
                )
        return _ok({"threads": threads, "count": len(threads)})
    finally:
        conn.close()


@social_bp.route("/api/social/threads/<int:thread_id>/messages", methods=["GET"])
def social_thread_messages(thread_id: int):
    limit = _int_arg("limit", 100) or 100
    conn = _connect()
    try:
        thread = store.get_thread(conn, thread_id)
        if thread is None:
            return _fail(404, "NOT_FOUND", f"unknown thread {thread_id}")
        return _ok({"thread": thread, "messages": store.list_messages(conn, thread_id, limit=limit)})
    finally:
        conn.close()


@social_bp.route("/api/social/threads", methods=["POST"])
def social_thread_upsert():
    payload = _body()
    required = ("profile_id", "account_id", "platform", "remote_thread_id")
    missing = [key for key in required if payload.get(key) in (None, "")]
    if missing:
        return _fail(400, "BAD_REQUEST", "missing fields: " + ", ".join(missing))
    conn = _connect()
    try:
        thread_id = store.upsert_thread(
            conn,
            profile_id=int(payload["profile_id"]),
            account_id=int(payload["account_id"]),
            platform=str(payload["platform"]),
            remote_thread_id=str(payload["remote_thread_id"]),
            contact_id=payload.get("contact_id"),
            contact_name=payload.get("contact_name"),
            last_inbound_at=payload.get("last_inbound_at"),
        )
        body = payload.get("body")
        if body:
            store.record_message(
                conn,
                thread_id,
                direction="inbound",
                kind=str(payload.get("kind") or "dm"),
                body=str(body),
                remote_id=payload.get("remote_id"),
            )
        return _ok({"thread": store.get_thread(conn, thread_id)}, 201)
    except (ValueError, LookupError) as exc:
        return _translate(exc)
    finally:
        conn.close()


@social_bp.route("/api/social/draft", methods=["POST"])
def social_draft():
    payload = _body()
    thread_id = payload.get("thread_id")
    body = str(payload.get("body") or "").strip()
    kind = str(payload.get("kind") or "reply").strip()
    if thread_id in (None, ""):
        return _fail(400, "BAD_REQUEST", "thread_id is required")
    if not body:
        return _fail(400, "BAD_REQUEST", "body is required")
    if kind not in {"reply", "dm"}:
        return _fail(400, "BAD_REQUEST", "kind must be 'reply' or 'dm'")
    conn = _connect()
    try:
        thread = store.get_thread(conn, int(thread_id))
        if thread is None:
            return _fail(404, "NOT_FOUND", f"unknown thread {thread_id}")
        capability = capability_for(thread["platform"])
        if kind == "dm" and not capability.dm:
            return _fail(
                422,
                "UNSUPPORTED",
                f"{capability.platform} has no DM interface",
                {"platform": capability.platform, "reason": capability.note},
            )
        if kind == "reply" and not capability.reply:
            return _fail(
                422,
                "UNSUPPORTED",
                f"{capability.platform} cannot reply",
                {"platform": capability.platform, "reason": capability.note},
            )
        key = str(payload.get("idempotency_key") or "").strip() or (
            f"{thread_id}:{kind}:{store.sha256_text(body)[:32]}"
        )
        draft = store.create_draft(
            conn,
            thread_id=int(thread_id),
            kind=kind,
            platform=capability.platform,
            body=body,
            idempotency_key=key,
        )
        return _ok({"draft": draft}, 201)
    except (ValueError, LookupError) as exc:
        return _translate(exc)
    finally:
        conn.close()


def _send(kind: str, permission: str | None):
    payload = _body()
    draft_id = payload.get("draft_id")
    if draft_id in (None, ""):
        return _fail(400, "BAD_REQUEST", "draft_id is required")
    denied = _require(permission)
    if denied:
        return denied
    conn = _connect()
    try:
        draft = store.get_draft(conn, int(draft_id))
        if draft is None:
            return _fail(404, "NOT_FOUND", f"unknown draft {draft_id}")
        if draft["kind"] != kind:
            return _fail(400, "BAD_REQUEST", f"draft {draft_id} is a {draft['kind']}, not a {kind}")
        expected = {k: v for k, v in payload.items() if k.startswith('expected_')}
        result = approval.send(conn, int(draft_id), approved_by=payload.get('approved_by'),
                               expected=expected, expected_kind=kind)
        return _ok(result)
    except Exception as exc:  # noqa: BLE001 - translated to a status code
        return _translate(exc)
    finally:
        conn.close()


@social_bp.route("/api/social/reply", methods=["POST"])
def social_reply():
    return _send("reply", None)


@social_bp.route("/api/social/dm", methods=["POST"])
def social_dm():
    try:
        from sau_app.auth import permissions as perms

        permission = perms.SOCIAL_DM
    except Exception:  # pragma: no cover - the permissions module is always present
        permission = None
    return _send("dm", permission)


@social_bp.route("/api/social/audit", methods=["GET"])
def social_audit():
    limit = _int_arg("limit", 100) or 100
    return _ok({"events": audit.read_events(limit)})