"""The status columns must refuse values outside the declared vocabulary."""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from db.createTable import bootstrap


@pytest.fixture()
def db(tmp_path: Path) -> sqlite3.Connection:
    path = tmp_path / "guards.db"
    bootstrap(path)
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=OFF")
    yield conn
    conn.close()


def _job(conn, job_id: int, status: str) -> None:
    conn.execute(
        "INSERT INTO publish_jobs (id, idempotency_key, platform, payload_json, status)"
        " VALUES (?,?,?,?,?)", (job_id, f"k{job_id}", "twitter", "{}", status))


def _target(conn, target_id: int, job_id: int, status: str) -> None:
    conn.execute(
        "INSERT INTO publish_job_targets"
        " (id, job_id, account_ref, file_ref, status, attempts, checkpoint_json)"
        " VALUES (?,?,?,?,?,?,?)",
        (target_id, job_id, f"account:{target_id}", "f.mp4", status, 1, "{}"))


def test_the_triggers_exist(db):
    names = {
        row[0] for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE '%_status_guard_%'")
    }
    assert len(names) == 6
    for table in ("publish_job_targets", "publish_jobs", "campaign_posts"):
        assert f"{table}_status_guard_insert" in names
        assert f"{table}_status_guard_update" in names


def test_an_unknown_job_status_is_refused(db):
    with pytest.raises(sqlite3.IntegrityError, match="outside the legal vocabulary"):
        _job(db, 1, "weird")


def test_an_unknown_target_status_is_refused_on_insert(db):
    _job(db, 2, "pending")
    with pytest.raises(sqlite3.IntegrityError, match="outside the legal vocabulary"):
        _target(db, 2, 2, "weird")


def test_an_unknown_target_status_is_refused_on_update(db):
    _job(db, 3, "pending")
    _target(db, 3, 3, "pending")
    with pytest.raises(sqlite3.IntegrityError, match="outside the legal vocabulary"):
        db.execute("UPDATE publish_job_targets SET status='weird' WHERE id=3")


def test_an_unknown_post_status_is_refused(db):
    db.execute("INSERT INTO campaigns (id, profile_id, media_group_id, status) VALUES (4,1,1,'publishing')")
    db.execute(
        "INSERT INTO campaign_posts (id, campaign_id, platform, status) VALUES (4,4,'twitter','queued')")
    with pytest.raises(sqlite3.IntegrityError, match="outside the legal vocabulary"):
        db.execute("UPDATE campaign_posts SET status='weird' WHERE id=4")


@pytest.mark.parametrize("status", ["pending", "running", "succeeded", "awaiting_delivery", "needs_review"])
def test_every_declared_target_status_is_accepted(db, status):
    _job(db, 5, "pending")
    _target(db, 5, 5, status)
    assert db.execute("SELECT status FROM publish_job_targets WHERE id=5").fetchone()[0] == status


def test_a_legal_update_still_works(db):
    _job(db, 6, "pending")
    _target(db, 6, 6, "pending")
    db.execute("UPDATE publish_job_targets SET status='running' WHERE id=6")
    assert db.execute("SELECT status FROM publish_job_targets WHERE id=6").fetchone()[0] == "running"
