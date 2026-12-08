"""The fences the adversarial review asked for.

No duplicate delivery (``submitting``), no ABA writes, no anonymous move of an
unleased row, no infinite retries, and no timestamp drift from ``Z``/``+00:00``/
fractional caller input. ``db.transaction`` must also take the write lock up
front, because a deferred upgrade can fail after a provider already said yes.

Runs with ``PYTHONPATH=. python3 tests/test_queue_hardening.py`` on a host
without pytest, and under pytest.
"""
import os
import sqlite3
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

from sau.core import failure, transitions
from sau.queue import audit, claim, db, write


def _path():
    return os.path.join(tempfile.mkdtemp(prefix="sau-hardening-"), "queue.db")


def _seed(path, *, state="scheduled", attempts=0, due=None):
    conn = db.bootstrap(path)
    now = db.now_iso()
    with db.transaction(conn):
        account_id = conn.execute(
            "INSERT INTO account (platform, name) VALUES ('telegram', 'ops')"
        ).lastrowid
        content_id = conn.execute(
            "INSERT INTO content (language, rating, message, created_at)"
            " VALUES ('en', 'sfw', 'hello', ?)",
            (now,),
        ).lastrowid
        destination_id = conn.execute(
            "INSERT INTO destination (platform, account_id) VALUES ('telegram', ?)",
            (account_id,),
        ).lastrowid
        publication_id = conn.execute(
            "INSERT INTO publication"
            " (content_id, destination_id, state, due_at, attempts, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (content_id, destination_id, state, due or db.shift_iso(now, -60),
             attempts, now, now),
        ).lastrowid
    return conn, publication_id


def _row(conn, publication_id):
    return conn.execute(
        "SELECT * FROM publication WHERE id = ?", (publication_id,)
    ).fetchone()


def test_an_expired_submitting_lease_is_never_requeued():
    path = _path()
    conn, publication_id = _seed(path)
    try:
        now = db.now_iso()
        won = claim.claim_next(conn, owner="worker-a", now=now)
        token = won[0]["lease_token"]
        write.transition(conn, publication_id, "submitting", token=token)

        later = db.shift_iso(now, claim.LEASE_SECONDS + 1)
        moved = claim.reap_expired(conn, now=later)
        assert [(row["id"], row["state"]) for row in moved] == [
            (publication_id, "needs_review")
        ]

        row = _row(conn, publication_id)
        assert row["state"] == "needs_review"
        assert row["failure_detail"] == "provider call outcome unknown after lease expiry"
        assert row["failure_kind"] == "unknown"
        assert row["lease_owner"] is None
        assert row["lease_token"] is None
        assert row["lease_until"] is None

        # the post may already be live, so no worker may take it again
        assert claim.claim_next(conn, owner="worker-b", now=db.shift_iso(now, 10_000)) == []
        assert _row(conn, publication_id)["attempts"] == 1

        # an operator can still close it either way
        assert write.transition(conn, publication_id, "delivered")["state"] == "delivered"
    finally:
        conn.close()


def test_an_expired_claim_that_never_submitted_is_requeued():
    path = _path()
    conn, publication_id = _seed(path)
    try:
        now = db.now_iso()
        claim.claim_next(conn, owner="worker-a", now=now)
        moved = claim.reap_expired(conn, now=db.shift_iso(now, claim.LEASE_SECONDS + 1))
        assert [(row["id"], row["state"]) for row in moved] == [
            (publication_id, "scheduled")
        ]
        again = claim.claim_next(
            conn, owner="worker-b", now=db.shift_iso(now, claim.LEASE_SECONDS + 2)
        )
        assert len(again) == 1 and again[0]["attempts"] == 2
    finally:
        conn.close()


def test_a_stale_writer_cannot_touch_a_reclaimed_row():
    path = _path()
    conn, publication_id = _seed(path)
    try:
        now = db.now_iso()
        stale = claim.claim_next(conn, owner="worker-a", now=now)[0]["lease_token"]
        claim.reap_expired(conn, now=db.shift_iso(now, claim.LEASE_SECONDS + 1))
        fresh = claim.claim_next(
            conn, owner="worker-b", now=db.shift_iso(now, claim.LEASE_SECONDS + 2)
        )
        assert len(fresh) == 1

        with pytest.raises(transitions.TransitionRefused):
            write.transition(conn, publication_id, "submitting", token=stale)

        row = _row(conn, publication_id)
        assert row["state"] == "claimed"
        assert row["lease_owner"] == "worker-b"
        assert row["lease_token"] == fresh[0]["lease_token"]
        assert row["attempts"] == 2
    finally:
        conn.close()


def test_the_update_is_pinned_to_the_token_that_was_verified():
    """ABA: the same state, a different attempt.

    A worker loads the row (``claimed``, token A), is reaped and replaced by
    worker B (``claimed``, token B), and then applies its move. The state still
    reads ``claimed``, so only the token in the ``UPDATE`` predicate can tell the
    two attempts apart.
    """
    path = _path()
    conn, publication_id = _seed(path)
    try:
        now = db.now_iso()
        token_a = claim.claim_next(conn, owner="worker-a", now=now)[0]["lease_token"]
        snapshot = write._load(conn, publication_id)

        claim.reap_expired(conn, now=db.shift_iso(now, claim.LEASE_SECONDS + 1))
        fresh = claim.claim_next(
            conn, owner="worker-b", now=db.shift_iso(now, claim.LEASE_SECONDS + 2)
        )
        assert len(fresh) == 1
        token_b = fresh[0]["lease_token"]
        assert token_b != token_a

        with pytest.raises(transitions.TransitionRefused):
            write._move(conn, snapshot, "submitting", token=token_a)

        row = _row(conn, publication_id)
        assert row["state"] == "claimed"
        assert row["lease_token"] == token_b
        assert row["lease_owner"] == "worker-b"
        assert row["attempts"] == 2
    finally:
        conn.close()


def test_an_unleased_row_cannot_be_moved_by_an_anonymous_caller():
    path = _path()
    conn, publication_id = _seed(path, state="submitted")
    try:
        assert _row(conn, publication_id)["lease_token"] is None
        with pytest.raises(transitions.TransitionRefused):
            write.transition(conn, publication_id, "delivered")
        with pytest.raises(transitions.TransitionRefused):
            write.transition(conn, publication_id, "delivered", token="anything")
        assert _row(conn, publication_id)["state"] == "submitted"
    finally:
        conn.close()


def test_only_admitted_may_be_moved_without_a_token():
    path = _path()
    conn, publication_id = _seed(path, state="admitted")
    try:
        due = db.shift_iso(db.now_iso(), 600)
        assert write.schedule(conn, publication_id, due)["state"] == "scheduled"
        with pytest.raises(transitions.TransitionRefused):
            write.schedule(conn, publication_id, due)
    finally:
        conn.close()


def test_a_scheduled_row_is_operator_only():
    """A scheduled row holds no lease, so only an operator edge may move it."""
    path = _path()
    conn, publication_id = _seed(path)
    try:
        with pytest.raises(transitions.TransitionRefused):
            write.transition(conn, publication_id, "needs_review")
        cancelled = write.transition(conn, publication_id, "cancelled")
        assert cancelled["state"] == "cancelled"
    finally:
        conn.close()


def test_the_attempt_ceiling_stops_the_queue():
    assert claim.ATTEMPT_CEILING == max(
        rule.max_attempts for rule in failure.POLICY.values()
    )
    assert claim.ATTEMPT_CEILING == 8

    path = _path()
    conn, publication_id = _seed(path, attempts=claim.ATTEMPT_CEILING - 1)
    try:
        now = db.now_iso()
        won = claim.claim_next(conn, owner="worker-a", now=now)
        assert len(won) == 1
        assert won[0]["attempts"] == claim.ATTEMPT_CEILING

        conn.execute(
            "UPDATE publication SET state = 'scheduled', lease_owner = NULL,"
            " lease_token = NULL, lease_until = NULL WHERE id = ?",
            (publication_id,),
        )
        assert claim.claim_next(conn, owner="worker-b", now=now) == []
        assert _row(conn, publication_id)["state"] == "scheduled"
    finally:
        conn.close()


def test_the_reaper_parks_a_claimed_row_at_the_ceiling():
    path = _path()
    conn, publication_id = _seed(path, attempts=claim.ATTEMPT_CEILING - 1)
    try:
        now = db.now_iso()
        claim.claim_next(conn, owner="worker-a", now=now)
        moved = claim.reap_expired(conn, now=db.shift_iso(now, claim.LEASE_SECONDS + 1))
        assert [(row["id"], row["state"]) for row in moved] == [
            (publication_id, "needs_review")
        ]
        row = _row(conn, publication_id)
        assert row["failure_detail"] == claim.EXHAUSTED_DETAIL
        assert row["failure_kind"] == "unknown"
        assert claim.claim_next(conn, owner="worker-b", now=db.shift_iso(now, 10_000)) == []
    finally:
        conn.close()


def test_now_is_normalised_at_every_entry_point():
    for form in (
        "2026-12-08T09:00:00Z",
        "2026-12-08T09:00:00+00:00",
        "2026-12-08T10:00:00.987654+01:00",
    ):
        assert db.normalise_iso(form) == "2026-12-08T09:00:00"

    path = _path()
    conn, publication_id = _seed(path, due="2026-12-08T08:00:00")
    try:
        won = claim.claim_next(conn, owner="worker-a", now="2026-12-08T09:00:00Z")
        assert len(won) == 1
        assert won[0]["updated_at"] == "2026-12-08T09:00:00"
        assert won[0]["lease_until"] == "2026-12-08T09:03:00"

        # a fractional offset form compares correctly against the stored lease
        assert claim.reap_expired(conn, now="2026-12-08T09:02:59.500000+00:00") == []
        moved = claim.reap_expired(conn, now="2026-12-08T09:03:01+00:00")
        assert [row["id"] for row in moved] == [publication_id]
    finally:
        conn.close()

    admitted = _path()
    conn, publication_id = _seed(admitted, state="admitted")
    try:
        row = write.schedule(
            conn,
            publication_id,
            "2026-12-08T10:00:00Z",
            now="2026-12-08T09:00:00.424242+00:00",
        )
        assert row["updated_at"] == "2026-12-08T09:00:00"
        assert row["due_at"] == "2026-12-08T10:00:00"
    finally:
        conn.close()


def test_the_transaction_takes_the_write_lock_up_front():
    path = _path()
    conn, _ = _seed(path)
    other = db.connect(path)
    other.execute("PRAGMA busy_timeout=0")
    try:
        with db.transaction(conn):
            # BEGIN IMMEDIATE holds the write lock from the first statement; a
            # deferred begin would let this insert through and only fail at the
            # upgrade, which is how a completed provider success gets stranded.
            with pytest.raises(sqlite3.OperationalError):
                other.execute(
                    "INSERT INTO account (platform, name) VALUES ('telegram', 'intruder')"
                )
            assert conn.in_transaction
        assert not conn.in_transaction
        # the block committed, and the refused writer never landed
        conn.execute("INSERT INTO account (platform, name) VALUES ('telegram', 'after')")
        assert other.execute(
            "SELECT count(*) FROM account WHERE name = 'intruder'"
        ).fetchone()[0] == 0
    finally:
        other.close()
        conn.close()


def test_an_overdue_submitting_lease_is_visible_before_the_reaper_runs():
    path = _path()
    conn, publication_id = _seed(path)
    try:
        now = db.now_iso()
        token = claim.claim_next(conn, owner="worker-a", now=now)[0]["lease_token"]
        write.transition(conn, publication_id, "submitting", token=token)
        assert audit.invariants(conn, now=now) == []
        found = audit.invariants(conn, now=db.shift_iso(now, claim.LEASE_SECONDS + 1))
        assert [item["kind"] for item in found] == ["lease_overdue"]
        assert found[0]["publication_id"] == publication_id
        assert found[0]["state"] == "submitting"
    finally:
        conn.close()


def test_an_operator_may_cancel_a_submitting_row_without_a_token():
    path = _path()
    conn, publication_id = _seed(path)
    try:
        now = db.now_iso()
        token = claim.claim_next(conn, owner="worker-a", now=now)[0]["lease_token"]
        write.transition(conn, publication_id, "submitting", token=token)

        # submitting -> cancelled exists for a human who checked externally
        cancelled = write.transition(conn, publication_id, "cancelled")
        assert cancelled["state"] == "cancelled"
        assert cancelled["lease_token"] is None

        # the worker that was mid-call can no longer record its outcome
        with pytest.raises(transitions.TransitionRefused):
            write.transition(conn, publication_id, "submitted", token=token)
    finally:
        conn.close()


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print("queue hardening tests ok")
