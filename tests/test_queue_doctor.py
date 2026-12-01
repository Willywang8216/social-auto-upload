"""Tests for the operator reconciler.

The schema comes from ``db.createTable.bootstrap`` so the SQL in
``myUtils.queue_doctor`` is exercised against the real columns. Foreign keys
are disabled on the test connection so each case can insert only the rows it
is about, instead of a chain of profile/media-group parents.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from db.createTable import bootstrap
from myUtils import queue_doctor


@pytest.fixture()
def db(tmp_path: Path) -> sqlite3.Connection:
    path = tmp_path / "doctor.db"
    bootstrap(path)
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=OFF")
    yield conn
    conn.close()


def _job(conn, job_id: int, status: str) -> None:
    conn.execute(
        "INSERT INTO publish_jobs (id, idempotency_key, platform, payload_json, status)"
        " VALUES (?,?,?,?,?)",
        (job_id, f"key-{job_id}", "twitter", "{}", status),
    )


def _target(conn, target_id: int, job_id: int, status: str, *, exhausted: bool = False) -> None:
    checkpoint = None
    if exhausted:
        checkpoint = json.dumps({"prerequisites": {"exhausted": True, "category": "capacity"}})
    conn.execute(
        "INSERT INTO publish_job_targets"
        " (id, job_id, account_ref, file_ref, status, attempts, schedule_at, checkpoint_json)"
        " VALUES (?,?,?,?,?,?,?,?)",
        (target_id, job_id, f"account:{target_id}", "file.mp4", status, 8, "2026-11-30 01:00:00",
         checkpoint or "{}"),
    )


def _campaign(conn, campaign_id: int, status: str) -> None:
    conn.execute(
        "INSERT INTO campaigns (id, profile_id, media_group_id, status) VALUES (?,?,?,?)",
        (campaign_id, 1, 1, status),
    )


def _post(conn, post_id: int, campaign_id: int, status: str, job_id: int | None) -> None:
    conn.execute(
        "INSERT INTO campaign_posts (id, campaign_id, platform, status, last_published_job_id)"
        " VALUES (?,?,?,?,?)",
        (post_id, campaign_id, "twitter", status, job_id),
    )


def test_exhausted_pending_target_is_demoted_and_idempotent(db, tmp_path):
    _job(db, 1, "pending")
    _target(db, 1, 1, "pending", exhausted=True)

    first = queue_doctor.apply_repairs(db, journal_dir=tmp_path / "j", dry_run=False)
    assert first["applied"]["targets"] == 1

    row = db.execute(
        "SELECT status, error_category FROM publish_job_targets WHERE id=1"
    ).fetchone()
    assert row["status"] == "needs_review"
    assert row["error_category"] == "prerequisite_exhausted"

    second = queue_doctor.apply_repairs(db, journal_dir=tmp_path / "j", dry_run=False)
    assert second["applied"]["targets"] == 0
    assert second["planned"]["targets"] == 0


def test_post_of_succeeded_job_is_published(db, tmp_path):
    _job(db, 2, "succeeded")
    _target(db, 2, 2, "succeeded")
    _campaign(db, 2, "publishing")
    _post(db, 2, 2, "queued", 2)

    result = queue_doctor.apply_repairs(db, journal_dir=tmp_path / "j", dry_run=False)

    assert result["applied"]["posts"] == 1
    assert db.execute("SELECT status FROM campaign_posts WHERE id=2").fetchone()[0] == "published"
    assert db.execute("SELECT status FROM campaigns WHERE id=2").fetchone()[0] == "published"


def test_post_of_cancelled_job_is_cancelled(db, tmp_path):
    _job(db, 3, "cancelled")
    _target(db, 3, 3, "cancelled")
    _campaign(db, 3, "publishing")
    _post(db, 3, 3, "queued", 3)

    queue_doctor.apply_repairs(db, journal_dir=tmp_path / "j", dry_run=False)

    assert db.execute("SELECT status FROM campaign_posts WHERE id=3").fetchone()[0] == "cancelled"
    assert db.execute("SELECT status FROM campaigns WHERE id=3").fetchone()[0] == "cancelled"


def test_published_post_is_never_rewritten(db, tmp_path):
    _job(db, 4, "failed")
    _target(db, 4, 4, "failed")
    _campaign(db, 4, "published")
    _post(db, 4, 4, "published", 4)

    plan = queue_doctor.plan_post_repairs(db)
    assert plan == []

    result = queue_doctor.apply_repairs(db, journal_dir=tmp_path / "j", dry_run=False)
    assert result["applied"]["posts"] == 0
    assert db.execute("SELECT status FROM campaign_posts WHERE id=4").fetchone()[0] == "published"


def test_live_target_keeps_post_queued(db, tmp_path):
    _job(db, 5, "pending")
    _target(db, 5, 5, "pending")
    _campaign(db, 5, "publishing")
    _post(db, 5, 5, "queued", 5)

    queue_doctor.apply_repairs(db, journal_dir=tmp_path / "j", dry_run=False)

    assert db.execute("SELECT status FROM campaign_posts WHERE id=5").fetchone()[0] == "queued"
    assert db.execute("SELECT status FROM campaigns WHERE id=5").fetchone()[0] == "publishing"


def test_partial_delivery_requires_review(db, tmp_path):
    _job(db, 6, "failed")
    _target(db, 6, 6, "succeeded")
    _target(db, 7, 6, "failed")
    _campaign(db, 6, "publishing")
    _post(db, 6, 6, "queued", 6)

    queue_doctor.apply_repairs(db, journal_dir=tmp_path / "j", dry_run=False)

    assert db.execute("SELECT status FROM campaign_posts WHERE id=6").fetchone()[0] == "needs_review"


def test_campaign_without_posts_is_left_alone(db, tmp_path):
    _campaign(db, 7, "publishing")

    assert queue_doctor.plan_campaign_repairs(db) == []


def test_dry_run_writes_no_rows(db, tmp_path):
    _job(db, 8, "cancelled")
    _target(db, 8, 8, "cancelled")
    _campaign(db, 8, "publishing")
    _post(db, 8, 8, "queued", 8)

    result = queue_doctor.apply_repairs(db, journal_dir=tmp_path / "j", dry_run=True)

    assert result["applied"] == {"targets": 0, "jobs": 0, "posts": 0, "campaigns": 0}
    assert result["planned"]["posts"] == 1
    assert db.execute("SELECT status FROM campaign_posts WHERE id=8").fetchone()[0] == "queued"
    assert Path(result["journal"]).exists()


def test_report_explains_unclaimable_target(db):
    _job(db, 9, "succeeded")
    _target(db, 9, 9, "pending")
    payload = queue_doctor.report(db, "2026-12-01T00:00:00")
    entry = next(item for item in payload["unclaimable_due"] if item["target_id"] == 9)
    assert any("job is succeeded" in reason for reason in entry["reasons"])


def test_pending_job_with_only_terminal_targets_is_settled(db, tmp_path):
    # The worker rewrites a pending job's post to "queued" on every recount, so
    # the projection cannot settle until the job itself is finalised.
    _job(db, 20, "pending")
    _target(db, 20, 20, "needs_review")
    _campaign(db, 20, "publishing")
    _post(db, 20, 20, "queued", 20)

    result = queue_doctor.apply_repairs(db, journal_dir=tmp_path / "j", dry_run=False)
    assert result["applied"]["jobs"] == 1

    assert db.execute("SELECT status FROM publish_jobs WHERE id=20").fetchone()[0] == "needs_review"
    assert db.execute("SELECT status FROM campaign_posts WHERE id=20").fetchone()[0] == "needs_review"
    assert db.execute("SELECT status FROM campaigns WHERE id=20").fetchone()[0] == "needs_review"

    second = queue_doctor.apply_repairs(db, journal_dir=tmp_path / "j", dry_run=False)
    assert second["planned"] == {"targets": 0, "jobs": 0, "posts": 0, "campaigns": 0}


def test_job_with_a_live_target_is_not_settled(db):
    _job(db, 21, "pending")
    _target(db, 21, 21, "pending")
    assert queue_doctor.plan_job_repairs(db) == []


def test_campaign_with_never_submitted_post_is_left_alone(db):
    # sync_campaign_delivery ignores a campaign whose posts were never
    # submitted; proposing a change for it can never apply.
    _campaign(db, 30, "cancelled")
    db.execute(
        "INSERT INTO campaign_posts (id, campaign_id, platform, status)"
        " VALUES (?,?,?,?)", (30, 30, "twitter", "ready"))
    assert queue_doctor.plan_campaign_repairs(db) == []


def test_ready_post_linked_to_a_job_is_settled(db, tmp_path):
    # A post that already points at a job is no longer merely "ready"; the
    # audit reports it and the reconciler should settle it from the job.
    _job(db, 40, "succeeded")
    _target(db, 40, 40, "succeeded")
    _campaign(db, 40, "publishing")
    _post(db, 40, 40, "ready", 40)

    result = queue_doctor.apply_repairs(db, journal_dir=tmp_path / "j", dry_run=False)
    assert result["applied"]["posts"] == 1
    assert db.execute("SELECT status FROM campaign_posts WHERE id=40").fetchone()[0] == "published"
