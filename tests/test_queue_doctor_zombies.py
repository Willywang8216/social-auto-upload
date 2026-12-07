"""Targets under a not-ready campaign must not sit pending forever."""
from __future__ import annotations

import sqlite3
from pathlib import Path

from myUtils import queue_doctor

SCHEMA = """
CREATE TABLE publish_jobs (
    id INTEGER PRIMARY KEY, status TEXT, finished_at TEXT,
    total_targets INTEGER, completed_targets INTEGER, failed_targets INTEGER);
CREATE TABLE publish_job_targets (
    id INTEGER PRIMARY KEY, job_id INTEGER, account_ref TEXT, file_ref TEXT,
    schedule_at TEXT, status TEXT, attempts INTEGER DEFAULT 0, last_error TEXT,
    started_at TEXT, finished_at TEXT, workspace_id TEXT, lease_owner TEXT,
    lease_token TEXT, lease_expires_at TEXT, next_attempt_at TEXT,
    error_category TEXT, checkpoint_json TEXT, delivery_state TEXT);
CREATE TABLE campaign_posts (
    id INTEGER PRIMARY KEY, campaign_id INTEGER, status TEXT, last_published_job_id INTEGER);
CREATE TABLE campaigns (id INTEGER PRIMARY KEY, status TEXT, last_error TEXT);
"""


def _db(tmp_path: Path) -> Path:
    path = tmp_path / "database.db"
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    conn.execute("INSERT INTO publish_jobs (id, status) VALUES (5, 'pending')")
    conn.execute("INSERT INTO campaigns (id, status) VALUES (10, 'needs_review')")
    conn.execute("INSERT INTO campaign_posts (id, campaign_id, status) VALUES (20, 10, 'ready')")
    conn.execute(
        "INSERT INTO publish_job_targets (id, job_id, account_ref, file_ref, schedule_at, status) "
        "VALUES (100, 5, 'account:1', 'campaign_post:20', '2026-12-02 01:00:00', 'pending')"
    )
    conn.commit()
    conn.close()
    return path


def test_a_pending_target_under_review_is_planned(tmp_path):
    path = _db(tmp_path)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        changes = queue_doctor.plan_zombie_repairs(conn, "2026-12-08 12:00:00")
    finally:
        conn.close()
    assert len(changes) == 1
    assert changes[0]["campaign_status"] == "needs_review"
    assert changes[0]["to"] == "needs_review"


def test_apply_settles_it_with_a_reason_and_is_idempotent(tmp_path):
    path = _db(tmp_path)
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        applied = queue_doctor.apply_repairs(conn, journal_dir=tmp_path / "journal", dry_run=False)
        assert applied["campaign_not_ready"]["applied"] == 1
        row = conn.execute(
            "SELECT status, error_category, last_error FROM publish_job_targets WHERE id=100"
        ).fetchone()
        assert row["status"] == "needs_review"
        assert row["error_category"] == "campaign_not_ready"
        assert "needs_review" in row["last_error"]
        again = queue_doctor.plan_zombie_repairs(conn, "2026-12-08 12:00:00")
        assert again == []
    finally:
        conn.close()