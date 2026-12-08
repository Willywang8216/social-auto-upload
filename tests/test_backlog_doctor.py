"""Applying the backlog policy must be idempotent and must carry a reason.

These tests run against a real SQLite file with the four tables the query
touches, so the join and the UPDATEs are exercised rather than mocked.
"""

from __future__ import annotations

import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest

from myUtils import backlog_doctor, backlog_policy
from sau_core import contract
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
    db = sqlite3.connect(tmp_path / "backlog.db")
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    db.execute("INSERT INTO campaigns (id, status) VALUES (1, 'ready'), (2, 'needs_review')")
    db.execute("INSERT INTO campaign_posts (id, campaign_id) VALUES (10, 1), (20, 2)")
    rows = [
        # inside the horizon, healthy
        ("campaign_post:10", _iso(NOW + timedelta(days=2))),
        # 40 days out: defer
        ("campaign_post:10", _iso(NOW + timedelta(days=40))),
        # no schedule: cancel
        ("campaign_post:10", None),
        # campaign not ready: review
        ("campaign_post:20", _iso(NOW + timedelta(days=1))),
    ]
    for file_ref, schedule in rows:
        db.execute(
            "INSERT INTO publish_job_targets (job_id, account_ref, file_ref, schedule_at, status)"
            " VALUES (1, 'acct', ?, ?, 'pending')",
            (file_ref, schedule),
        )
    db.commit()
    yield db
    db.close()


def _statuses(conn) -> dict[int, tuple]:
    return {
        row["id"]: (row["status"], row["schedule_at"], row["error_category"])
        for row in conn.execute("SELECT * FROM publish_job_targets ORDER BY id")
    }


def test_plan_counts_every_row_but_only_carries_the_ones_that_change(conn):
    result = backlog_doctor.plan(conn, now=NOW)
    assert result.counts == {"keep": 1, "defer": 1, "cancel": 1, "review": 1}
    assert len(result) == 3
    assert result.dry_run is True


def test_planning_writes_nothing(conn):
    before = _statuses(conn)
    backlog_doctor.plan(conn, now=NOW)
    assert _statuses(conn) == before


def test_apply_defers_cancels_and_reviews_without_deleting(conn):
    changed = backlog_doctor.apply(conn, backlog_doctor.plan(conn, now=NOW), now=NOW)
    assert changed == {"keep": 0, "defer": 1, "cancel": 1, "review": 1}
    rows = _statuses(conn)
    assert len(rows) == 4, "nothing may be deleted"
    deferred = rows[2]
    assert deferred[0] == "pending", "a deferral keeps the target claimable"
    assert deferred[1] is not None and deferred[1] != _iso(NOW + timedelta(days=40))
    assert rows[3][0] == "cancelled" and rows[3][2] == backlog_policy.SCHEDULE_MISSING
    assert rows[4][0] == "needs_review" and rows[4][2] == backlog_policy.CAMPAIGN_NOT_READY


def test_a_second_run_is_a_no_op(conn):
    backlog_doctor.apply(conn, backlog_doctor.plan(conn, now=NOW), now=NOW)
    after_first = _statuses(conn)
    second = backlog_doctor.apply(conn, backlog_doctor.plan(conn, now=NOW), now=NOW)
    assert second == {"keep": 0, "defer": 0, "cancel": 0, "review": 0}
    assert _statuses(conn) == after_first


def test_deferrals_land_inside_the_horizon(conn):
    backlog_doctor.apply(conn, backlog_doctor.plan(conn, now=NOW), now=NOW)
    moved = conn.execute("SELECT schedule_at FROM publish_job_targets WHERE id = 2").fetchone()[0]
    assert contract.within_horizon(moved, NOW)


def test_deferrals_are_spread_so_one_day_does_not_get_everything(tmp_path: Path):
    db = sqlite3.connect(tmp_path / "spread.db")
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    db.execute("INSERT INTO campaigns (id, status) VALUES (1, 'ready')")
    db.execute("INSERT INTO campaign_posts (id, campaign_id) VALUES (10, 1)")
    for _ in range(3):
        db.execute(
            "INSERT INTO publish_job_targets (job_id, account_ref, file_ref, schedule_at, status)"
            " VALUES (1, 'acct', 'campaign_post:10', ?, 'pending')",
            (_iso(NOW + timedelta(days=200)),),
        )
    db.commit()
    backlog_doctor.apply(db, backlog_doctor.plan(db, now=NOW), now=NOW)
    dates = [r[0] for r in db.execute("SELECT schedule_at FROM publish_job_targets ORDER BY id")]
    assert len(set(dates)) == 3, "each deferral must get its own day"
    db.close()


def test_apply_on_an_empty_plan_does_nothing(conn):
    assert backlog_doctor.apply(conn, None, now=NOW) == {"keep": 0, "defer": 0, "cancel": 0, "review": 0}
