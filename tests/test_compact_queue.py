"""Compaction must leave alone anything a provider may already have seen."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from scripts import compact_queue

NOW = datetime(2026, 12, 11, tzinfo=timezone.utc)

SCHEMA = """
CREATE TABLE publish_job_targets (
    id INTEGER PRIMARY KEY, job_id INTEGER, account_ref TEXT, file_ref TEXT,
    schedule_at TEXT, status TEXT, attempts INTEGER DEFAULT 0, delivery_state TEXT,
    checkpoint_json TEXT, error_category TEXT, last_error TEXT, finished_at TEXT,
    next_attempt_at TEXT, lease_owner TEXT, lease_token TEXT, lease_expires_at TEXT,
    started_at TEXT, workspace_id TEXT);
CREATE TABLE campaign_posts (id INTEGER PRIMARY KEY, campaign_id INTEGER);
CREATE TABLE campaigns (id INTEGER PRIMARY KEY, status TEXT);
"""


def _db(tmp_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(tmp_path / "database.db")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


def _target(conn, tid: int, *, days: int, state: str = "", checkpoint: str = "{}") -> None:
    schedule = (NOW + timedelta(days=days)).replace(tzinfo=None).isoformat(sep=" ")
    conn.execute(
        "INSERT INTO publish_job_targets (id, job_id, account_ref, schedule_at, status, "
        "delivery_state, checkpoint_json) VALUES (?,?,?,?,?,?,?)",
        (tid, tid, "account:1", schedule, "pending", state, checkpoint),
    )
    conn.commit()


def test_plan_cancels_only_beyond_the_horizon_without_evidence(tmp_path):
    conn = _db(tmp_path)
    _target(conn, 1, days=400, state="failed")                       # stale failure: cancellable
    _target(conn, 2, days=400)                                        # never attempted: cancellable
    _target(conn, 3, days=400, state="awaiting_delivery")             # may be live: keep
    _target(conn, 4, days=400, checkpoint='{"provider_receipt": {"id": 9}}')  # keep
    _target(conn, 5, days=10)                                         # inside horizon: keep
    changes, skipped = compact_queue.plan(conn, max_days=90, now=NOW)
    conn.close()
    assert [change["target_id"] for change in changes] == [1, 2]
    assert skipped == 2


def test_an_unreadable_checkpoint_fails_closed(tmp_path):
    conn = _db(tmp_path)
    _target(conn, 1, days=400, checkpoint="{not json")
    changes, skipped = compact_queue.plan(conn, max_days=90, now=NOW)
    conn.close()
    assert changes == [] and skipped == 1