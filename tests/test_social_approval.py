"""Approval, sending and idempotency for the social inbox.

The transport is a fake, so these tests assert the exact payload a platform
would receive without a network or a token.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from myUtils.social import approval, store
from myUtils.social.base import NeedsHumanAgent, NotApproved, RateLimited, Unsupported

NOW = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)


@pytest.fixture()
def conn(tmp_path):
    connection = store.connect(tmp_path / "social.db")
    connection.executescript(
        """
        CREATE TABLE accounts (
            id INTEGER PRIMARY KEY,
            profile_id INTEGER,
            platform TEXT,
            account_name TEXT,
            auth_type TEXT,
            config_json TEXT
        );
        """
    )
    store.ensure_schema(connection)
    yield connection
    connection.close()


def _account(conn: sqlite3.Connection, platform: str = "facebook", **extra) -> int:
    config = {"accessToken": "page-token", "pageId": "1251025951420035", "igUserId": "17841435684016598"}
    config.update(extra)
    cursor = conn.execute(
        "INSERT INTO accounts (profile_id, platform, account_name, auth_type, config_json) VALUES (1, ?, ?, 'oauth', ?)",
        (platform, f"{platform}-account", json.dumps(config)),
    )
    conn.commit()
    return int(cursor.lastrowid)


def _thread(conn: sqlite3.Connection, *, platform: str = "facebook", inbound_hours_ago: float | None = 1.0) -> int:
    account_id = _account(conn, platform)
    last_inbound = None
    if inbound_hours_ago is not None:
        last_inbound = store.now_iso(NOW - timedelta(hours=inbound_hours_ago))
    return store.upsert_thread(
        conn,
        profile_id=1,
        account_id=account_id,
        platform=platform,
        remote_thread_id=f"{platform}-thread-1",
        contact_id="psid-42",
        contact_name="Ada",
        last_inbound_at=last_inbound,
    )


def _draft(conn: sqlite3.Connection, thread_id: int, *, kind: str, platform: str, body: str = "hello there") -> int:
    draft = store.create_draft(
        conn,
        thread_id=thread_id,
        kind=kind,
        platform=platform,
        body=body,
        idempotency_key=f"{thread_id}:{kind}:{body}",
    )
    return int(draft["id"])


def test_nothing_is_sent_without_an_approver(conn):
    thread_id = _thread(conn)
    draft_id = _draft(conn, thread_id, kind="reply", platform="facebook")
    with pytest.raises(NotApproved):
        approval.send(conn, draft_id, transport=lambda *a, **k: pytest.fail("must not send"))
    assert store.get_draft(conn, draft_id)["state"] == "draft"


def test_approved_reply_is_sent_once_and_is_idempotent(conn):
    thread_id = _thread(conn)
    draft_id = _draft(conn, thread_id, kind="reply", platform="facebook", body="thanks for asking")
    calls = []

    def transport(url, payload, **kwargs):
        calls.append((url, payload, kwargs))
        return {"id": "comment-99"}

    result = approval.send(conn, draft_id, approved_by="willy", transport=transport, now=NOW)
    assert result["result"]["ok"] is True
    assert len(calls) == 1
    url, payload, _ = calls[0]
    assert url.endswith("/facebook-thread-1/comments")
    assert payload["message"] == "thanks for asking"
    assert payload["access_token"] == "page-token"

    sent = store.get_draft(conn, draft_id)
    assert sent["state"] == "sent" and sent["approved_by"] == "willy"

    again = approval.send(conn, draft_id, approved_by="willy", transport=transport, now=NOW)
    assert again["result"]["detail"]["idempotent"] is True
    assert len(calls) == 1, "a second send must not reach the platform"
    assert store.sent_today(conn, 1, "reply", now=NOW) == 1


def test_dm_inside_the_window_is_sent_as_a_response(conn):
    thread_id = _thread(conn, platform="instagram", inbound_hours_ago=2)
    draft_id = _draft(conn, thread_id, kind="dm", platform="instagram")
    seen = {}

    def transport(url, payload, **kwargs):
        seen.update(payload)
        seen["url"] = url
        return {"message_id": "mid.1"}

    approval.send(conn, draft_id, approved_by="willy", transport=transport, now=NOW)
    assert seen["messaging_type"] == "RESPONSE"
    assert seen["recipient"] == {"id": "psid-42"}
    assert "/17841435684016598/messages" in seen["url"]


def test_dm_after_the_window_is_refused_and_recorded(conn):
    thread_id = _thread(conn, platform="facebook", inbound_hours_ago=25)
    draft_id = _draft(conn, thread_id, kind="dm", platform="facebook")
    with pytest.raises(NeedsHumanAgent) as caught:
        approval.send(conn, draft_id, approved_by="willy", transport=lambda *a, **k: pytest.fail("must not send"), now=NOW)
    assert caught.value.detail["tag_hint"] == "human_agent"
    assert store.get_draft(conn, draft_id)["state"] == "blocked"


def test_human_agent_window_switches_the_tag_on(conn):
    thread_id = _thread(conn, platform="facebook", inbound_hours_ago=30)
    store.set_human_agent_window(conn, thread_id, NOW + timedelta(hours=6))
    draft_id = _draft(conn, thread_id, kind="dm", platform="facebook")
    seen = {}

    def transport(url, payload, **kwargs):
        seen.update(payload)
        return {"message_id": "mid.2"}

    approval.send(conn, draft_id, approved_by="willy", transport=transport, now=NOW)
    assert seen["messaging_type"] == "MESSAGE_TAG"
    assert seen["tag"] == "HUMAN_AGENT"


def test_threads_cannot_dm_even_with_an_approved_draft(conn):
    thread_id = _thread(conn, platform="threads")
    draft_id = _draft(conn, thread_id, kind="dm", platform="threads")
    with pytest.raises(Unsupported):
        approval.send(conn, draft_id, approved_by="willy", transport=lambda *a, **k: pytest.fail("must not send"), now=NOW)


def test_the_daily_allowance_stops_the_twenty_first_dm(conn, monkeypatch):
    monkeypatch.setenv("SAU_SOCIAL_DM_DAILY_CAP", "1")
    thread_id = _thread(conn, platform="facebook", inbound_hours_ago=1)
    first = _draft(conn, thread_id, kind="dm", platform="facebook", body="first")
    approval.send(conn, first, approved_by="willy", transport=lambda *a, **k: {"message_id": "1"}, now=NOW)

    second = _draft(conn, thread_id, kind="dm", platform="facebook", body="second")
    with pytest.raises(RateLimited) as caught:
        approval.send(conn, second, approved_by="willy", transport=lambda *a, **k: {"message_id": "2"}, now=NOW)
    assert caught.value.retry_after > 0


def test_claim_is_exclusive_so_two_workers_cannot_both_send(conn):
    thread_id = _thread(conn)
    draft_id = _draft(conn, thread_id, kind="reply", platform="facebook")
    store.approve_draft(conn, draft_id, "willy")
    assert store.claim_draft(conn, draft_id) is True
    assert store.claim_draft(conn, draft_id) is False
    assert store.get_draft(conn, draft_id)["state"] == "sending"


def test_a_draft_already_in_flight_is_refused_not_resent(conn):
    thread_id = _thread(conn)
    draft_id = _draft(conn, thread_id, kind="reply", platform="facebook")
    conn.execute(
        "UPDATE social_drafts SET state = 'sending', updated_at = ? WHERE id = ?",
        (store.now_iso(NOW), draft_id),
    )
    conn.commit()
    with pytest.raises(NotApproved):
        approval.send(
            conn,
            draft_id,
            approved_by="willy",
            transport=lambda *a, **k: pytest.fail("must not send while in flight"),
            now=NOW,
        )


def test_a_spent_allowance_leaves_the_draft_retryable(conn, monkeypatch):
    """A refusal before the claim must not leave the draft stuck in 'sending'."""

    monkeypatch.setenv("SAU_SOCIAL_DM_DAILY_CAP", "0")
    thread_id = _thread(conn, platform="facebook", inbound_hours_ago=1)
    draft_id = _draft(conn, thread_id, kind="dm", platform="facebook")
    with pytest.raises(RateLimited):
        approval.send(
            conn,
            draft_id,
            approved_by="willy",
            transport=lambda *a, **k: pytest.fail("must not send once the cap is spent"),
            now=NOW,
        )
    state = store.get_draft(conn, draft_id)["state"]
    assert state == "approved", f"a spent allowance must leave the draft retryable, not {state!r}"


def test_a_dead_claim_is_taken_over_but_a_fresh_one_is_not(conn):
    thread_id = _thread(conn)
    draft_id = _draft(conn, thread_id, kind="reply", platform="facebook")
    store.approve_draft(conn, draft_id, "willy")
    assert store.claim_draft(conn, draft_id, now=NOW) is True
    assert store.claim_draft(conn, draft_id, now=NOW) is False
    assert store.claim_draft(conn, draft_id, now=NOW + timedelta(minutes=11)) is True