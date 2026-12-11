"""The outcome SLO is the check that would have paged on 2026-12-03."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from myUtils import publish_slo

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)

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
CREATE TABLE publish_dependency_states (
    scope_key TEXT PRIMARY KEY, status TEXT, reason TEXT, updated_at TEXT);
"""


def _db(tmp_path: Path) -> Path:
    path = tmp_path / "database.db"
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    conn.execute("INSERT INTO publish_jobs (id, status) VALUES (1, 'pending')")
    conn.commit()
    conn.close()
    return path


def _target(path: Path, tid: int, *, status="pending", hours_ago=1, job=1,
            category=None, finished=None):
    conn = sqlite3.connect(path)
    schedule = (NOW - timedelta(hours=hours_ago)).replace(tzinfo=None).isoformat(timespec="seconds")
    conn.execute(
        "INSERT INTO publish_job_targets (id, job_id, schedule_at, status, error_category, finished_at) "
        "VALUES (?,?,?,?,?,?)",
        (tid, job, schedule, status, category,
         finished.replace(tzinfo=None).isoformat(timespec="seconds") if finished else None),
    )
    conn.commit()
    conn.close()


def _succeeded(path: Path, start: int, count: int):
    for offset in range(count):
        _target(path, start + offset, status="succeeded", finished=NOW - timedelta(minutes=5))


def test_zero_publish_window_alerts_once(tmp_path):
    path = _db(tmp_path)
    for tid in range(1, 6):
        _target(path, tid)
    snap = publish_slo.snapshot(path, now=NOW)
    assert snap["due"] == 5
    assert snap["published_6h"] == 0
    assert any("nothing published" in item for item in publish_slo.problems(snap))

    alerts: list[str] = []
    first = publish_slo.check(path, now=NOW, alert=lambda s, b: alerts.append(s))
    assert first["alerted"] is True and len(alerts) == 1
    second = publish_slo.check(path, now=NOW + timedelta(minutes=15),
                               alert=lambda s, b: alerts.append(s))
    assert second["alerted"] is False and len(alerts) == 1


def test_successes_make_the_window_healthy(tmp_path):
    path = _db(tmp_path)
    for tid in range(1, 6):
        _target(path, tid)
    _succeeded(path, 10, 3)
    snap = publish_slo.snapshot(path, now=NOW)
    assert snap["published_6h"] == 3
    assert publish_slo.problems(snap) == []


def test_a_transient_probe_is_not_a_dependency_problem(tmp_path):
    path = _db(tmp_path)
    conn = sqlite3.connect(path)
    conn.execute("INSERT INTO publish_dependency_states (scope_key, status, reason) "
                 "VALUES ('rclone:probing', 'probing', NULL)")
    conn.execute("INSERT INTO publish_dependency_states (scope_key, status, reason) "
                 "VALUES ('rclone:dead', 'blocked', 'auth')")
    conn.commit()
    conn.close()
    snap = publish_slo.snapshot(path, now=NOW)
    assert [row["scope"] for row in snap["dependency_scopes"]] == ["rclone:dead"]


def test_a_horizon_beyond_the_limit_is_a_problem(tmp_path):
    path = _db(tmp_path)
    _target(path, 30, hours_ago=-24 * 400)  # 400 days in the future
    snap = publish_slo.snapshot(path, now=NOW)
    assert snap["horizon_days"] >= 399
    assert any("queue horizon" in item for item in publish_slo.problems(snap))


def test_an_empty_calendar_is_not_an_outage(tmp_path):
    path = _db(tmp_path)
    assert publish_slo.problems(publish_slo.snapshot(path, now=NOW)) == []


def test_due_but_unclaimable_is_reported(tmp_path):
    path = _db(tmp_path)
    conn = sqlite3.connect(path)
    conn.execute("INSERT INTO publish_jobs (id, status) VALUES (2, 'needs_review')")
    conn.commit()
    conn.close()
    _target(path, 7, hours_ago=2, job=2)
    snap = publish_slo.snapshot(path, now=NOW)
    assert snap["unclaimable"] == 1
    assert snap["oldest_unclaimable_hours"] == 2.0
    assert any("cannot be claimed" in item for item in publish_slo.problems(snap))