"""The status vocabulary and the audit must agree with the real schema."""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from db.createTable import bootstrap
from sau_core import states


@pytest.fixture()
def db(tmp_path: Path) -> sqlite3.Connection:
    path = tmp_path / "states.db"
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


def _target(conn, target_id: int, job_id: int, status: str, lease: str | None = None) -> None:
    conn.execute(
        "INSERT INTO publish_job_targets"
        " (id, job_id, account_ref, file_ref, status, attempts, checkpoint_json, lease_token)"
        " VALUES (?,?,?,?,?,?,?,?)",
        (target_id, job_id, f"account:{target_id}", "f.mp4", status, 1, "{}", lease))


def test_vocabulary_matches_the_code():
    assert states.TARGET_STATES == {
        "pending", "running", "succeeded", "retrying",
        "failed", "cancelled", "blocked", "awaiting_delivery", "needs_review",
    }
    assert states.TERMINAL_TARGETS <= states.TARGET_STATES
    assert states.LIVE_TARGETS <= states.TARGET_STATES
    assert not (states.TERMINAL_TARGETS & states.LIVE_TARGETS)


@pytest.mark.parametrize("source,destination", [
    ("pending", "running"),
    ("running", "succeeded"),
    ("running", "awaiting_delivery"),
    ("failed", "pending"),
    ("blocked", "pending"),
    ("running", "cancelled"),   # cancel_job cancels leased work
])
def test_declared_transitions_are_legal(source, destination):
    assert states.illegal_transition(source, destination) is False


@pytest.mark.parametrize("source,destination", [
    ("succeeded", "pending"),
    ("cancelled", "pending"),
    ("needs_review", "running"),
    ("pending", "succeeded"),
])
def test_undeclared_transitions_are_illegal(source, destination):
    assert states.illegal_transition(source, destination) is True


def test_unknown_source_is_illegal():
    assert states.illegal_transition("nonsense", "pending") is True


def test_clean_database_has_no_violations(db):
    _job(db, 1, "pending")
    _target(db, 1, 1, "running", lease="tok")
    assert states.audit(db) == []
    assert states.summary(db)["ok"] is True


def test_unknown_status_is_reported(db):
    _job(db, 2, "pending")
    _target(db, 2, 2, "pending")
    db.execute("UPDATE publish_job_targets SET status='weird' WHERE id=2")
    findings = states.audit(db)
    assert any(f["table"] == "publish_job_targets" and f["value"] == "weird" for f in findings)
    assert states.summary(db)["ok"] is False


def test_running_without_a_lease_is_reported(db):
    _job(db, 3, "pending")
    _target(db, 3, 3, "running", lease=None)
    findings = states.audit(db)
    assert any("lease" in f["check"] for f in findings)


def test_audit_never_writes(db):
    _job(db, 4, "pending")
    _target(db, 4, 4, "pending")
    before = db.total_changes
    states.audit(db)
    assert db.total_changes == before


def test_cancelled_target_with_a_receipt_is_reported(db):
    _job(db, 5, "cancelled")
    _target(db, 5, 5, "cancelled")
    db.execute(
        "UPDATE publish_job_targets SET checkpoint_json=? WHERE id=5",
        ('{"provider_receipt": {"id": "abc"}}',))
    findings = states.audit(db)
    assert any("provider evidence" in f["check"] for f in findings)


def test_ready_post_linked_to_a_job_is_reported(db):
    db.execute("INSERT INTO campaigns (id, profile_id, media_group_id, status) VALUES (6,1,1,'publishing')")
    db.execute(
        "INSERT INTO campaign_posts (id, campaign_id, platform, status, last_published_job_id)"
        " VALUES (6,6,'twitter','ready',6)")
    findings = states.audit(db)
    assert any("ready post" in f["check"] for f in findings)


def test_the_two_vocabularies_are_the_same():
    """jobs.py keeps its own literal set; it must not drift from sau_core."""
    from myUtils import jobs

    assert set(jobs.TARGET_STATES) == set(states.TARGET_STATES)


def test_write_target_state_refuses_an_unknown_status():
    from myUtils import jobs

    with pytest.raises(ValueError, match="unknown target status"):
        jobs._write_target_state(db, {"id": 1, "lease_token": None, "checkpoint_json": "{}"}, "weird")
