"""The only writer of ``sent``.

``draft -> approved -> sent`` is enforced here and nowhere else: the API can
create a draft and an operator can approve it, but only :func:`send` may record
that a message left the building.  A refusal (unsupported platform, closed
messaging window, spent allowance) is written to the draft as ``blocked`` so the
next person can see why, and re-raised so the HTTP layer answers honestly.

Nothing here caches a credential.  The account row is read per send, the few
fields an adapter needs are copied into the request, and the row itself never
reaches a log line.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Any

from myUtils.social import audit, pacing, store
from myUtils.social.base import (
    NeedsAppReview,
    NeedsHumanAgent,
    NotApproved,
    RateLimited,
    SendRequest,
    SocialResult,
    TransportError,
    Unsupported,
)
from myUtils.social.capabilities import WINDOWED, capability_for

__all__ = ["preflight", "send"]

_ALLOWED_STATES = {"draft", "approved"}


def _credentials_for(platform: str, account: dict, *, messaging_tag: str | None = None) -> dict:
    """Copy only the fields an adapter needs out of the account row."""

    config = account.get("config") or {}
    if isinstance(config, str):  # pragma: no cover - defensive: callers pass json
        import json

        try:
            config = json.loads(config)
        except ValueError:
            config = {}
    token = config.get("accessToken") or config.get("access_token") or config.get("pageAccessToken")
    credentials: dict[str, Any] = {"access_token": token}
    for key in ("pageId", "igUserId", "instagramUserName"):
        if config.get(key):
            credentials[key] = config[key]
    for key in ("X_API_KEY", "X_API_KEY_SECRET", "X_ACCESS_TOKEN", "X_ACCESS_TOKEN_SECRET"):
        import os

        if os.environ.get(key):
            credentials[key] = os.environ[key]
    if messaging_tag:
        credentials["messaging_tag"] = messaging_tag
    return credentials


def _account_row(conn: sqlite3.Connection, account_id: int) -> dict:
    row = conn.execute(
        "SELECT id, profile_id, platform, account_name, auth_type, config_json FROM accounts WHERE id = ?",
        (int(account_id),),
    ).fetchone()
    if row is None:
        raise LookupError(f"unknown account {account_id}")
    record = dict(row)
    import json

    raw = record.pop("config_json", None)
    try:
        record["config"] = json.loads(raw) if raw else {}
    except ValueError:
        record["config"] = {}
    return record


def preflight(
    conn: sqlite3.Connection,
    draft: dict,
    *,
    account_id: int,
    now: datetime | None = None,
) -> dict:
    """Decide whether this draft may be sent, without sending it.

    Returns the window state (or ``{}``), raises the specific refusal otherwise.
    """

    capability = capability_for(draft.get("platform"))
    kind = str(draft.get("kind") or "")
    if kind == "dm":
        if not capability.dm:
            raise Unsupported(
                f"{capability.platform} has no DM interface",
                detail={"platform": capability.platform, "reason": capability.note},
            )
    elif kind == "reply":
        if not capability.reply:
            raise Unsupported(
                f"{capability.platform} cannot reply",
                detail={"platform": capability.platform, "reason": capability.note},
            )
    else:
        raise ValueError(f"unknown kind {kind!r}; expected 'reply' or 'dm'")

    window: dict = {}
    if kind == "dm" and capability.dm_status == WINDOWED:
        window = store.window_state(
            conn, int(draft["thread_id"]), hours=capability.dm_window_hours, now=now
        )
        if not window.get("open"):
            raise NeedsHumanAgent(
                "the messaging window is closed; a human must answer",
                detail={
                    "platform": capability.platform,
                    "window_closed_at": window.get("expires_at"),
                    "last_inbound_at": window.get("last_inbound_at"),
                    "tag_hint": capability.dm_window_tag,
                },
            )

    pacing.check_capacity(store.sent_today(conn, account_id, kind, now=now), kind, now=now)
    return window


def send(
    conn: sqlite3.Connection,
    draft_id: int,
    *,
    approved_by: str | None = None,
    transport=None,
    now: datetime | None = None,
) -> dict:
    """Approve (when needed) and send one draft.  Idempotent on ``sent``."""

    draft = store.get_draft(conn, draft_id)
    if draft is None:
        raise LookupError(f"unknown draft {draft_id}")

    if draft["state"] == "sent":
        return {
            "draft": draft,
            "result": {
                "ok": True,
                "code": draft.get("result_code") or "SENT",
                "platform": draft["platform"],
                "detail": {"idempotent": True},
            },
        }

    approver = str(approved_by or "").strip()
    if draft["state"] == "draft":
        if not approver:
            raise NotApproved("approved_by is required before anything is sent")
        draft = store.approve_draft(conn, draft_id, approver)
    elif draft["state"] not in _ALLOWED_STATES:
        raise NotApproved(f"draft {draft_id} is {draft['state']}, not sendable")

    thread = store.get_thread(conn, int(draft["thread_id"]))
    if thread is None:
        raise LookupError(f"unknown thread {draft['thread_id']}")

    account = _account_row(conn, int(thread["account_id"]))
    # Preflight is a decision, not a claim: it runs before the draft leaves
    # 'approved', so a spent allowance leaves a retryable draft instead of one
    # stranded in 'sending'.
    try:
        window = preflight(conn, draft, account_id=int(account["id"]), now=now)
    except (Unsupported, NeedsHumanAgent, NeedsAppReview) as exc:
        _record_blocked(conn, draft, int(account["id"]), exc, draft_id)
        raise

    if not store.claim_draft(conn, draft_id, now=now):
        # Another worker took it between the state check and now. Re-read: if it
        # already went out, answer with that result instead of sending twice.
        current = store.get_draft(conn, draft_id) or draft
        if current["state"] == "sent":
            return {
                "draft": current,
                "result": {
                    "ok": True,
                    "code": current.get("result_code") or "SENT",
                    "platform": current["platform"],
                    "detail": {"idempotent": True, "claimed_elsewhere": True},
                },
            }
        raise NotApproved(f"draft {draft_id} is already being sent")

    capability = capability_for(draft["platform"])
    tag = capability.dm_window_tag if window.get("reason") == "human_agent" else None
    target = thread.get("contact_id") if draft["kind"] == "dm" else thread["remote_thread_id"]
    if not target:
        raise Unsupported(
            "the thread has no contact id to address",
            detail={"thread_id": thread["id"], "kind": draft["kind"]},
        )

    request = SendRequest(
        platform=capability.platform,
        kind=draft["kind"],
        target_id=str(target),
        text=draft["body"],
        credentials=_credentials_for(capability.platform, account, messaging_tag=tag),
        account_id=int(account["id"]),
        thread_id=int(thread["id"]),
        idempotency_key=draft["idempotency_key"],
    )

    from myUtils.social.adapters import adapter_for

    adapter = adapter_for(capability.platform, draft["kind"])
    try:
        result = adapter.send(request, transport=transport)
    except (Unsupported, NeedsHumanAgent, NeedsAppReview) as exc:
        _record_blocked(conn, draft, int(account["id"]), exc, draft_id)
        raise
    except Exception as exc:  # noqa: BLE001 - the provider failed; say so plainly
        store.mark_draft(conn, draft_id, "failed", code="TRANSPORT_ERROR", detail=str(exc))
        store.log_send(
            conn,
            account_id=int(account["id"]),
            platform=capability.platform,
            kind=draft["kind"],
            action=draft["kind"],
            outcome="error",
            draft_id=draft_id,
            code="TRANSPORT_ERROR",
        )
        audit.write_event(
            audit.summarise(
                action=draft["kind"],
                platform=capability.platform,
                kind=draft["kind"],
                outcome="error",
                code="TRANSPORT_ERROR",
                text=draft["body"],
                draft_id=draft_id,
                account_id=int(account["id"]),
                detail={"error": str(exc)[:200]},
            )
        )
        raise TransportError(str(exc), detail={"platform": capability.platform}) from exc

    store.mark_draft(conn, draft_id, "sent", code=result.code)
    store.record_message(
        conn,
        int(thread["id"]),
        direction="outbound",
        kind=draft["kind"],
        body=draft["body"],
        remote_id=str(result.detail.get("remote_id") or "") or None,
    )
    store.log_send(
        conn,
        account_id=int(account["id"]),
        platform=capability.platform,
        kind=draft["kind"],
        action=draft["kind"],
        outcome="sent",
        draft_id=draft_id,
        code=result.code,
    )
    audit.write_event(
        audit.summarise(
            action=draft["kind"],
            platform=capability.platform,
            kind=draft["kind"],
            outcome="sent",
            code=result.code,
            text=draft["body"],
            draft_id=draft_id,
            account_id=int(account["id"]),
            detail=result.detail,
        )
    )
    return {"draft": store.get_draft(conn, draft_id), "result": result.to_dict()}


def _record_blocked(
    conn: sqlite3.Connection,
    draft: dict,
    account_id: int,
    exc,
    draft_id: int,
) -> None:
    """Record a refusal the operator must see: blocked, logged, audited.

    A refusal is a decision, not a crash: the draft keeps the reason, the send
    log counts it (so the daily allowance is not inflated by attempts that never
    left), and the audit line carries the code without the full body.
    """

    store.mark_draft(conn, draft_id, "blocked", code=getattr(exc, "code", "ERROR"), detail=str(exc))
    store.log_send(
        conn,
        account_id=account_id,
        platform=draft["platform"],
        kind=draft["kind"],
        action=draft["kind"],
        outcome="blocked",
        draft_id=draft_id,
        code=getattr(exc, "code", "ERROR"),
    )
    audit.write_event(
        audit.summarise(
            action=draft["kind"],
            platform=draft["platform"],
            kind=draft["kind"],
            outcome="blocked",
            code=getattr(exc, "code", "ERROR"),
            text=draft["body"],
            draft_id=draft_id,
            account_id=account_id,
            detail=getattr(exc, "detail", {}),
        )
    )