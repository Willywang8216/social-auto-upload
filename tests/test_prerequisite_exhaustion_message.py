"""A spent prerequisite budget must keep the cause, not replace it."""
from __future__ import annotations

import sqlite3
from pathlib import Path

from myUtils import jobs

SCHEMA = """
CREATE TABLE publish_jobs (
    id INTEGER PRIMARY KEY, idempotency_key TEXT, profile_id INTEGER, platform TEXT,
    payload_json TEXT, status TEXT, total_targets INTEGER, completed_targets INTEGER,
    failed_targets INTEGER, created_at TEXT, started_at TEXT, finished_at TEXT);
CREATE TABLE accounts (id INTEGER PRIMARY KEY, account_name TEXT, nickname TEXT);
CREATE TABLE publish_alert_outbox (
    id INTEGER PRIMARY KEY, event_key TEXT UNIQUE, subject TEXT, body TEXT, state TEXT,
    attempts INTEGER DEFAULT 0, next_attempt_at TEXT, lease_token TEXT,
    lease_expires_at TEXT, created_at TEXT, sent_at TEXT, last_error TEXT);
CREATE TABLE publish_job_targets (
    id INTEGER PRIMARY KEY, job_id INTEGER, account_ref TEXT, file_ref TEXT,
    schedule_at TEXT, status TEXT, attempts INTEGER DEFAULT 0, last_error TEXT,
    started_at TEXT, finished_at TEXT, workspace_id TEXT, lease_owner TEXT,
    lease_token TEXT, lease_expires_at TEXT, next_attempt_at TEXT,
    error_category TEXT, checkpoint_json TEXT, delivery_state TEXT);
CREATE TABLE campaign_posts (
    id INTEGER PRIMARY KEY, campaign_id INTEGER, status TEXT, last_published_job_id INTEGER);
"""


def _db(tmp_path: Path) -> Path:
    path = tmp_path / "database.db"
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    conn.execute(
        "INSERT INTO publish_jobs (id, status, total_targets) VALUES (9, 'running', 1)")
    conn.execute(
        "INSERT INTO publish_job_targets "
        "(id, job_id, account_ref, file_ref, status, attempts, lease_token, lease_expires_at, "
        "checkpoint_json) "
        "VALUES (90, 9, 'account:1', 'f.mp4', 'running', 7, 'tok', '2099-01-01T00:00:00', ?)",
        ('{"prerequisites": {"attempts": 7, "max_attempts": 8}}',),
    )
    conn.commit()
    conn.close()
    return path


def test_exhaustion_message_keeps_the_category(tmp_path):
    path = _db(tmp_path)
    changed = jobs.defer_target_prerequisite(
        90, "media prerequisite unavailable: auth", lease_token="tok", category="auth",
        max_attempts=8, db_path=path)
    assert changed is True
    conn = sqlite3.connect(path)
    try:
        status, error, category = conn.execute(
            "SELECT status, last_error, error_category FROM publish_job_targets WHERE id=90"
        ).fetchone()
    finally:
        conn.close()
    assert status == "blocked"
    assert category == "prerequisite_auth"
    assert error.startswith("prerequisite_exhausted: auth - ")
    assert "media prerequisite unavailable: auth" in error