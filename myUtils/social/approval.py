"""The only writer of ``sent``.

``draft -> approved -> sent`` is enforced here and nowhere else: the API can
create a draft and an operator can approve it, but only :func:`send` may record
that a message left the building. Refusals are blocked, exhausted quotas
remain retryable, and uncertain provider outcomes require reconciliation.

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
    for key in ("pageId", "igUserId", "instagramUserName", "authMode"):
        if config.get(key):
            credentials[key] = config[key]
    if platform == "instagram":
        credentials["apiRoot"] = (
            "https://graph.instagram.com/v25.0"
            if str(config.get("authMode") or "").strip().lower() == "instagram_login"
            else "https://graph.facebook.com/v25.0"
        )
    for key in ("X_API_KEY", "X_API_KEY_SECRET", "X_ACCESS_TOKEN", "X_ACCESS_TOKEN_SECRET"):
        import os

        if os.environ.get(key):
            credentials[key] = os.environ[key]
    if messaging_tag:
        credentials["messaging_tag"] = messaging_tag
    return credentials


def _account_row(conn: sqlite3.Connection, account_id: int) -> dict:
    row = conn.execute(
        'SELECT * FROM accounts WHERE id = ?',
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


def _validate_snapshot(draft, thread, expected, expected_kind):
    snapshot = dict(expected_thread_id=thread['id'], expected_account_id=thread['account_id'],
                    expected_profile_id=thread['profile_id'], expected_body_sha256=store.sha256_text(draft['body']))
    if (draft['body_sha256'] != snapshot['expected_body_sha256'] or
            (expected_kind is not None and draft['kind'] != expected_kind) or
            (expected is not None and (expected != snapshot or any(
                type(expected[k]) is not type(v) for k, v in snapshot.items())))):
        raise NotApproved('Reopen the conversation and confirm the saved draft and recipient')


def _audit(draft, account_id, outcome, code):
    audit.write_event(audit.summarise(action=draft['kind'], platform=draft['platform'],
                      kind=draft['kind'], outcome=outcome, code=code, text=draft['body'],
                      draft_id=draft['id'], account_id=account_id))


def send(conn: sqlite3.Connection, draft_id: int, *, approved_by: str | None = None,
         transport=None, now: datetime | None = None, expected: dict | None = None,
         expected_kind: str | None = None) -> dict:
    """Reserve once, call outside the lock, then atomically settle the attempt."""
    from myUtils.social.adapters import adapter_for

    refusal = None
    with store.transaction(conn):
        draft = store.get_draft(conn, draft_id)
        if draft is None:
            raise LookupError(f'unknown draft {draft_id}')
        thread = store.get_thread(conn, draft['thread_id'])
        if not thread:
            raise LookupError('unknown thread')
        _validate_snapshot(draft, thread, expected, expected_kind)
        if draft['state'] == 'sent':
            return {'draft': draft, 'result': {'ok': True, 'code': draft['result_code'] or 'SENT',
                    'platform': draft['platform'], 'detail': {'idempotent': True}}}
        if draft['state'] not in _ALLOWED_STATES:
            raise NotApproved(f"draft {draft_id} is {draft['state']}, not sendable")
        if not isinstance(approved_by, str) or not approved_by.strip():
            raise NotApproved('approved_by is required before anything is sent')
        account_id = thread['account_id']
        account = _account_row(conn, account_id)
        kind = draft['kind']
        platform = draft['platform']
        if (not account.get('enabled', True) or account['profile_id'] != thread['profile_id']
                or thread['state'] != 'open' or not platform == account['platform'] == thread['platform']
                or account['config'].get('_needsReconnect') in (True, 1, 'true', '1')):
            raise NotApproved('Check the conversation, profile and account connection')
        if conn.execute("SELECT 1 FROM social_drafts WHERE thread_id=? AND kind=? AND body_sha256=? "
                        "AND state IN ('sending','unknown') LIMIT 1",
                        (thread['id'], kind, draft['body_sha256'])).fetchone():
            raise NotApproved('An earlier attempt needs delivery reconciliation')
        if draft['state'] == 'draft':
            draft = store.approve_draft(conn, draft_id, approved_by, now=now, commit=False)
        log = dict(account_id=account_id, platform=platform, kind=kind, action=kind,
                   draft_id=draft_id, now=now, commit=False)
        try:
            window = preflight(conn, draft, account_id=account_id, now=now)
            target = thread['contact_id'] if kind == 'dm' else thread['remote_thread_id']
            if not str(target or '').strip():
                raise Unsupported('the thread has no recipient')
            adapter = adapter_for(platform, kind)
        except RateLimited as exc:
            refusal = exc  # keep the approval, but do not reserve capacity
        except (Unsupported, NeedsHumanAgent, NeedsAppReview) as exc:
            store.mark_draft(conn, draft_id, 'blocked', code=exc.code, detail=str(exc),
                             expected='approved', now=now)
            store.log_send(conn, **log, outcome='blocked', code=exc.code)
            refusal = exc
        else:
            tag = capability_for(platform).dm_window_tag if window.get('reason') == 'human_agent' else None
            request = SendRequest(platform=platform, kind=kind, target_id=str(target), text=draft['body'],
                                  credentials=_credentials_for(platform, account, messaging_tag=tag),
                                  account_id=account_id, thread_id=thread['id'],
                                  idempotency_key=draft['idempotency_key'])
            if not store.claim_draft(conn, draft_id, now=now, commit=False):
                raise NotApproved('Another worker already claimed this draft')
            attempt = store.log_send(conn, **log, outcome='sending')

    if refusal is not None:
        _audit(draft, account_id, 'limited' if isinstance(refusal, RateLimited) else 'blocked', refusal.code)
        raise refusal

    try:
        result = adapter.send(request, transport=transport)
        remote_id = str(result.detail.get('remote_id') or '').strip()
        if not result.ok or not remote_id:
            raise TransportError('Missing delivery confirmation')
        outcome, code = 'sent', result.code
    except (Unsupported, NeedsHumanAgent, NeedsAppReview) as exc:
        outcome, code, refusal = 'blocked', exc.code, exc
    except Exception:
        # Never expose provider exception strings or advise a blind retry.
        outcome, code = 'unknown', 'DELIVERY_UNKNOWN'
        refusal = TransportError('Delivery not confirmed; check the platform before any new attempt',
                                 detail={'platform': platform, 'delivery': 'unknown'})

    with store.transaction(conn):
        updated = conn.execute("UPDATE social_send_log SET outcome=?, code=? WHERE id=? "
                               "AND draft_id=? AND outcome='sending'", (outcome, code, attempt, draft_id))
        if updated.rowcount != 1:
            raise NotApproved('Send attempt changed; reconcile before continuing')
        store.mark_draft(conn, draft_id, outcome, code=code, detail=str(refusal or ''), now=now)
        if outcome == 'sent':
            store.record_message(conn, thread['id'], direction='outbound', kind=kind,
                                 body=draft['body'], remote_id=remote_id, now=now, commit=False)
    _audit(draft, account_id, outcome, code)
    if refusal is not None:
        raise refusal
    return {'draft': store.get_draft(conn, draft_id), 'result': result.to_dict()}