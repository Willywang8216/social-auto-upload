"""Admission records every refusal and only ever queues what it accepted.

Runs with ``PYTHONPATH=. python3 tests/test_admission.py`` on a host without
pytest, and under pytest.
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

from sau.core import policy
from sau.queue import admission, db


def _fixture(
    *,
    platform="telegram",
    audience_language=None,
    language="en",
    rating="sfw",
    message="hello",
):
    path = os.path.join(tempfile.mkdtemp(prefix="sau-admission-"), "queue.db")
    conn = db.bootstrap(path)
    now = db.now_iso()
    with db.transaction(conn):
        account_id = conn.execute(
            "INSERT INTO account (platform, name) VALUES (?, 'ops')", (platform,)
        ).lastrowid
        content_id = conn.execute(
            "INSERT INTO content (language, rating, message, created_at)"
            " VALUES (?, ?, ?, ?)",
            (language, rating, message, now),
        ).lastrowid
        destination_id = conn.execute(
            "INSERT INTO destination (platform, account_id, audience_language)"
            " VALUES (?, ?, ?)",
            (platform, account_id, audience_language),
        ).lastrowid
    content = {"id": content_id, "language": language, "message": message, "rating": rating}
    destination = {
        "id": destination_id,
        "platform": platform,
        "audience_language": audience_language,
    }
    return conn, content, destination


def _submit(conn, content, destination, **overrides):
    """Submit; return ``(publication_id, admission_id, admission_row, publications)``."""
    kwargs = {
        "content": content,
        "destination": destination,
        "due_at": db.shift_iso(db.now_iso(), 3600),
        "media_names": ["sfw_clip.mp4"],
        "has_sha": True,
    }
    kwargs.update(overrides)
    publication_id, admission_id = admission.submit(conn, **kwargs)
    admissions = conn.execute("SELECT * FROM admission ORDER BY id").fetchall()
    publications = conn.execute("SELECT * FROM publication ORDER BY id").fetchall()
    return publication_id, admission_id, admissions[-1], publications


def test_each_refusal_reason_is_recorded_and_queues_nothing():
    now = db.now_iso()
    cases = [
        ("nsfw_platform", {"platform": "instagram"}, {"media_names": ["clip__nsfw.mp4"]}),
        ("language_mismatch", {"audience_language": "zh-Hant"}, {}),
        ("media_incomplete", {}, {"has_sha": False}),
        ("horizon_exceeded", {}, {"due_at": db.shift_iso(now, 14 * 24 * 3600 + 1)}),
        ("copy_too_long", {"platform": "twitter", "message": "x" * 281}, {}),
    ]
    for reason, fixture, overrides in cases:
        assert reason in admission.REASONS, reason
        conn, content, destination = _fixture(**fixture)
        try:
            publication_id, admission_id, row, publications = _submit(
                conn, content, destination, **overrides
            )
            assert publication_id is None, reason
            assert admission_id is not None, reason
            assert row["reason"] == reason, (reason, dict(row))
            assert row["accepted"] == 0, reason
            assert row["detail"], reason
            assert row["content_id"] == content["id"], reason
            assert row["destination_id"] == destination["id"], reason
            assert publications == [], reason
        finally:
            conn.close()


def test_an_accepted_submit_creates_one_scheduled_publication():
    conn, content, destination = _fixture()
    try:
        due_at = db.shift_iso(db.now_iso(), 3600)
        publication_id, admission_id, row, publications = _submit(
            conn, content, destination, due_at=due_at
        )
        assert admission_id is not None
        assert row["accepted"] == 1
        assert row["reason"] is None
        assert publication_id is not None
        assert len(publications) == 1, [dict(p) for p in publications]

        publication = publications[0]
        assert publication["id"] == publication_id
        assert publication["state"] == "scheduled"
        assert publication["due_at"] == due_at
        assert publication["attempts"] == 0
        assert publication["lease_owner"] is None
        assert publication["lease_token"] is None
        assert publication["lease_until"] is None
        assert publication["failure_kind"] is None
        assert publication["content_id"] == content["id"]
        assert publication["destination_id"] == destination["id"]
    finally:
        conn.close()


def test_nsfw_is_refused_on_instagram_and_accepted_on_telegram():
    refusal_conn, refusal_content, refusal_destination = _fixture(
        platform="instagram", rating="nsfw"
    )
    try:
        assert (
            policy.may_send(
                policy.rating(["clip__nsfw.mp4"]), refusal_destination["platform"]
            )
            is False
        )
        publication_id, _, row, publications = _submit(
            refusal_conn,
            refusal_content,
            refusal_destination,
            media_names=["clip__nsfw.mp4"],
        )
        assert publication_id is None
        assert row["reason"] == "nsfw_platform"
        assert publications == []
    finally:
        refusal_conn.close()

    accept_conn, accept_content, accept_destination = _fixture(
        platform="telegram", rating="nsfw"
    )
    try:
        publication_id, _, row, publications = _submit(
            accept_conn,
            accept_content,
            accept_destination,
            media_names=["clip__nsfw.mp4"],
        )
        assert publication_id is not None
        assert row["accepted"] == 1
        assert row["reason"] is None
        assert len(publications) == 1
        assert publications[0]["state"] == "scheduled"
    finally:
        accept_conn.close()


def test_sfw_reaches_a_restricted_platform():
    conn, content, destination = _fixture(platform="instagram")
    try:
        publication_id, _, row, publications = _submit(
            conn, content, destination, media_names=["sfw_clip.mp4"]
        )
        assert publication_id is not None
        assert row["accepted"] == 1
        assert len(publications) == 1
    finally:
        conn.close()


def test_the_horizon_boundary_is_inclusive():
    conn, content, destination = _fixture()
    try:
        due_at = db.shift_iso(db.now_iso(), 14 * 24 * 3600)
        publication_id, _, row, publications = _submit(
            conn, content, destination, due_at=due_at
        )
        assert publication_id is not None
        assert row["accepted"] == 1
        assert publications[0]["due_at"] == due_at
    finally:
        conn.close()


def test_a_duplicate_submission_rolls_back_whole():
    conn, content, destination = _fixture()
    try:
        due_at = db.shift_iso(db.now_iso(), 3600)
        first, _, _, _ = _submit(conn, content, destination, due_at=due_at)
        assert first is not None
        with pytest.raises(sqlite3.IntegrityError):
            _submit(conn, content, destination, due_at=due_at)
        assert len(conn.execute("SELECT * FROM publication").fetchall()) == 1
        # the acceptance recorded for the losing attempt rolled back with it:
        # a refused submission leaves no trail claiming it was admitted
        assert len(conn.execute("SELECT * FROM admission").fetchall()) == 1
    finally:
        conn.close()


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print("admission tests ok")
