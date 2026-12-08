"""The reconciler must expose the backlog decision, not hide it in a new script.

``queue_doctor`` already owns "fix what is inconsistent". Settling targets that
are past the queue horizon belongs there too, behind ``--settle-backlog`` and
``--dry-run``, so an operator does not have to learn a second tool.
"""

from __future__ import annotations

import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest

from myUtils import queue_doctor
from tests.test_admission_gate import NOW

SCHEMA = """
CREATE TABLE campaigns (id INTEGER PRIMARY KEY, status TEXT);
CREATE TABLE campaign_posts (id INTEGER PRIMARY KEY, campaign_id INTEGER);
CREATE TABLE publish_job_targets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL,
    account_ref TEXT NOT NULL,
    file_ref TEXT NOT NULL,
    schedule_at DATETIME,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    started_at DATETIME,
    finished_at DATETIME,
    error_category TEXT,
    next_attempt_at TEXT,
    checkpoint_json TEXT,
    delivery_state TEXT,
    lease_owner TEXT,
    lease_token TEXT,
    lease_expires_at TEXT
);
"""


def _iso(moment) -> str:
    return moment.replace(microsecond=0).isoformat(sep=" ")


@pytest.fixture()
def conn(tmp_path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(tmp_path / "doctor.db")
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    db.execute("INSERT INTO campaigns (id, status) VALUES (1, 'ready'), (2, 'draft')")
    db.execute("INSERT INTO campaign_posts (id, campaign_id) VALUES (10, 1), (20, 2)")
    db.executemany(
        "INSERT INTO publish_job_targets (job_id, account_ref, file_ref, schedule_at, status)"
        " VALUES (1, 'acct', ?, ?, 'pending')",
        [("campaign_post:10", _iso(NOW + timedelta(days=60))),
         ("campaign_post:20", _iso(NOW + timedelta(days=1)))],
    )
    db.commit()
    yield db
    db.close()


def _rows(conn):
    return list(conn.execute("SELECT id, status, schedule_at, error_category FROM publish_job_targets ORDER BY id"))


def test_dry_run_reports_the_plan_and_writes_nothing(conn):
    before = _rows(conn)
    payload = queue_doctor.settle_backlog(conn, now=_iso(NOW), dry_run=True)
    assert payload["dry_run"] is True
    assert payload["planned"] == {"keep": 0, "defer": 1, "cancel": 0, "review": 1}
    assert payload["applied"] is None
    assert _rows(conn) == before


def test_apply_moves_the_far_target_and_reviews_the_draft_campaign(conn):
    payload = queue_doctor.settle_backlog(conn, now=_iso(NOW), dry_run=False)
    assert payload["applied"] == {"keep": 0, "defer": 1, "cancel": 0, "review": 1}
    rows = _rows(conn)
    assert rows[0]["status"] == "pending"
    assert rows[0]["schedule_at"] != _iso(NOW + timedelta(days=60))
    assert rows[1]["status"] == "needs_review"
    assert rows[1]["error_category"] == "campaign_not_ready"


def test_running_it_twice_changes_nothing_the_second_time(conn):
    queue_doctor.settle_backlog(conn, now=_iso(NOW), dry_run=False)
    after_first = _rows(conn)
    second = queue_doctor.settle_backlog(conn, now=_iso(NOW), dry_run=False)
    assert second["applied"] == {"keep": 0, "defer": 0, "cancel": 0, "review": 0}
    assert _rows(conn) == after_first


def test_the_cli_exposes_the_flag():
    source = Path(queue_doctor.__file__).read_text(encoding="utf-8")
    assert "--settle-backlog" in source
    assert "settle_backlog(conn" in source
