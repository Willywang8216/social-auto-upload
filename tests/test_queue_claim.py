"""A publication is leased by exactly one worker, and only that worker may move it.

Runs with ``PYTHONPATH=. python3 tests/test_queue_claim.py`` on a host without
pytest, and under pytest.
"""
import os
import tempfile

try:
    import pytest
except ImportError:  # pragma: no cover - pytest-free host smoke run
    class _Raises:
        def __init__(self, exc):
            self.exc = exc

        def __enter__(self):
            return self

        def __exit__(self, et, ev, tb):
            if et is None:
                raise AssertionError("expected %s" % self.exc.__name__)
            return issubclass(et, self.exc)

    class _Pytest:
        raises = _Raises

    pytest = _Pytest()

from sau.core import transitions
from sau.queue import claim, db, write


def _path():
    return os.path.join(tempfile.mkdtemp(prefix="sau-claim-"), "queue.db")


def _seed(path, *, platform="telegram", state="scheduled"):
    """One account, content, destination and due publication."""
    conn = db.bootstrap(path)
    now = db.now_iso()
    with db.transaction(conn):
        account_id = conn.execute(
            "INSERT INTO account (platform, name) VALUES (?, 'ops')", (platform,)
        ).lastrowid
        content_id = conn.execute(
            "INSERT INTO content (language, rating, message, created_at)"
            " VALUES ('en', 'sfw', 'hello', ?)",
            (now,),
        ).lastrowid
        destination_id = conn.execute(
            "INSERT INTO destination (platform, account_id) VALUES (?, ?)",
            (platform, account_id),
        ).lastrowid
        publication_id = conn.execute(
            "INSERT INTO publication"
            " (content_id, destination_id, state, due_at, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (content_id, destination_id, state, db.shift_iso(now, -60), now, now),
        ).lastrowid
    return conn, publication_id


def _row(conn, publication_id):
    return conn.execute(
        "SELECT * FROM publication WHERE id = ?", (publication_id,)
    ).fetchone()


def _actions(conn, publication_id):
    return [
        row["action"]
        for row in conn.execute(
            "SELECT action FROM schedule_audit WHERE publication_id = ? ORDER BY id",
            (publication_id,),
        )
    ]


def test_exactly_one_claim_wins():
    path = _path()
    first, publication_id = _seed(path)
    second = db.connect(path)
    try:
        won = claim.claim_next(first, owner="worker-a")
        assert len(won) == 1, won
        row = won[0]
        assert row["id"] == publication_id
        assert row["state"] == "claimed"
        assert row["lease_owner"] == "worker-a"
        assert row["attempts"] == 1
        assert row["lease_token"] and len(row["lease_token"]) >= 24
        assert row["lease_until"] > row["updated_at"]

        # a second worker, on its own connection, finds nothing to take
        assert claim.claim_next(second, owner="worker-b") == []
        still = _row(second, publication_id)
        assert still["state"] == "claimed"
        assert still["lease_owner"] == "worker-a"
        assert still["attempts"] == 1

        # and the winner cannot take it twice
        assert claim.claim_next(first, owner="worker-a") == []
    finally:
        first.close()
        second.close()


def test_a_publication_that_is_not_due_is_not_claimed():
    path = _path()
    conn, publication_id = _seed(path)
    try:
        now = db.now_iso()
        conn.execute(
            "UPDATE publication SET due_at = ? WHERE id = ?",
            (db.shift_iso(now, 3600), publication_id),
        )
        assert claim.claim_next(conn, owner="worker-a", now=now) == []
        assert _row(conn, publication_id)["state"] == "scheduled"
    finally:
        conn.close()


def test_reap_expired_returns_the_row_and_audits_it():
    path = _path()
    conn, publication_id = _seed(path)
    try:
        now = db.now_iso()
        won = claim.claim_next(conn, owner="worker-a", now=now)
        assert len(won) == 1
        token = won[0]["lease_token"]

        # a live lease is left alone
        assert claim.reap_expired(conn, now=db.shift_iso(now, claim.LEASE_SECONDS - 1)) == []

        reaped = claim.reap_expired(conn, now=db.shift_iso(now, claim.LEASE_SECONDS + 1))
        assert [row["id"] for row in reaped] == [publication_id]
        assert reaped[0]["state"] == "scheduled"
        assert reaped[0]["lease_owner"] is None
        assert reaped[0]["lease_token"] is None
        assert reaped[0]["lease_until"] is None
        assert reaped[0]["attempts"] == 1

        audited = conn.execute(
            "SELECT action, publication_id FROM schedule_audit WHERE action = 'lease_expired'"
        ).fetchall()
        assert [(row["action"], row["publication_id"]) for row in audited] == [
            ("lease_expired", publication_id)
        ]

        # the reclaimed row is claimable again, under a new token
        again = claim.claim_next(
            conn, owner="worker-b", now=db.shift_iso(now, claim.LEASE_SECONDS + 2)
        )
        assert len(again) == 1
        assert again[0]["attempts"] == 2
        assert again[0]["lease_owner"] == "worker-b"
        assert again[0]["lease_token"] != token

        # the old holder is fenced out for good
        with pytest.raises(transitions.TransitionRefused):
            write.transition(conn, publication_id, "submitted", token=token)
        assert _row(conn, publication_id)["state"] == "claimed"
    finally:
        conn.close()


def test_the_fence_rejects_a_wrong_token():
    path = _path()
    conn, publication_id = _seed(path)
    try:
        won = claim.claim_next(conn, owner="worker-a")
        token = won[0]["lease_token"]

        # until the worker commits provider_call_started the row is not submittable
        with pytest.raises(transitions.TransitionRefused):
            write.transition(conn, publication_id, "submitted", token=token)
        with pytest.raises(transitions.TransitionRefused):
            write.transition(conn, publication_id, "submitting", token="not-the-token")
        with pytest.raises(transitions.TransitionRefused):
            write.transition(conn, publication_id, "submitting")
        assert _row(conn, publication_id)["state"] == "claimed"

        started = write.transition(conn, publication_id, "submitting", token=token)
        assert started["state"] == "submitting"
        assert started["lease_token"] == token

        moved = write.transition(
            conn,
            publication_id,
            "submitted",
            token=token,
            receipt={"id": "provider-1"},
            has_submission_evidence=True,
        )
        assert moved["state"] == "submitted"
        assert moved["lease_token"] == token
        assert moved["receipt_json"] == '{"id": "provider-1"}'

        # the provider accepted it: no retry, and no delivery without the token
        with pytest.raises(transitions.TransitionRefused):
            write.transition(
                conn, publication_id, "failed", token=token, failure_kind="transport"
            )
        with pytest.raises(transitions.TransitionRefused):
            write.transition(conn, publication_id, "delivered")

        delivered = write.transition(conn, publication_id, "delivered", token=token)
        assert delivered["state"] == "delivered"
        assert delivered["lease_owner"] is None
        assert delivered["lease_token"] is None
        assert delivered["lease_until"] is None
        assert _actions(conn, publication_id) == [
            "lease_acquired",
            "provider_call_started",
            "provider_accepted",
            "receipt_confirmed",
        ]
    finally:
        conn.close()


def test_operator_states_need_no_token_and_requeue_clean():
    path = _path()
    conn, publication_id = _seed(path)
    try:
        won = claim.claim_next(conn, owner="worker-a")
        token = won[0]["lease_token"]

        with pytest.raises(transitions.TransitionRefused):
            write.transition(conn, publication_id, "blocked")

        blocked = write.transition(
            conn, publication_id, "blocked", token=token, detail="platform refused the file"
        )
        assert blocked["state"] == "blocked"
        assert blocked["failure_detail"] == "platform refused the file"

        # an operator owns a blocked row: no lease, so no token
        released = write.transition(conn, publication_id, "scheduled")
        assert released["state"] == "scheduled"
        assert released["failure_kind"] is None
        assert released["failure_detail"] is None
        assert _actions(conn, publication_id)[-2:] == ["policy_refused", "operator_released"]
    finally:
        conn.close()


def test_failed_requires_a_definitive_kind():
    path = _path()
    conn, publication_id = _seed(path)
    try:
        won = claim.claim_next(conn, owner="worker-a")
        token = won[0]["lease_token"]

        with pytest.raises(transitions.TransitionRefused):
            write.transition(conn, publication_id, "failed", token=token)
        with pytest.raises(transitions.TransitionRefused):
            write.transition(conn, publication_id, "failed", token=token, failure_kind="transport")
        with pytest.raises(transitions.TransitionRefused):
            write.transition(conn, publication_id, "failed", token=token, failure_kind="nonsense")
        assert _row(conn, publication_id)["state"] == "claimed"

        failed = write.transition(
            conn, publication_id, "failed", token=token, failure_kind="auth"
        )
        assert failed["state"] == "failed"
        assert failed["failure_kind"] == "auth"
        assert failed["failure_detail"]
    finally:
        conn.close()


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print("queue claim tests ok")
