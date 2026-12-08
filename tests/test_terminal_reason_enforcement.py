"""Terminal states must carry a reason (SAU-LAYOUT invariant #2).

857 of 861 review campaigns in production had ``last_error IS NULL``: the row
said "needs_review" and nobody could tell why. These tests pin the refusal at
the single writer, so a future caller cannot reintroduce the silent state.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from myUtils import publish_alert_outbox
from myUtils import jobs
from myUtils.terminal import (
    MissingFailureReason,
    REASON_POLICIES,
    TERMINAL_FAILURE_STATES,
    normalize_category,
    policy_for,
    require_failure_reason,
)

TARGETS_DDL = """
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
    lease_expires_at TEXT,
    UNIQUE(job_id, account_ref, file_ref)
)
"""


@pytest.fixture()
def db(tmp_path: Path) -> sqlite3.Connection:
    path = tmp_path / "queue.db"
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(TARGETS_DDL)
    conn.execute(
        "INSERT INTO publish_job_targets (job_id, account_ref, file_ref, status, lease_token)"
        " VALUES (1, 'acct', 'file', 'running', NULL)"
    )
    conn.commit()
    yield conn
    conn.close()


def _row(conn: sqlite3.Connection):
    return conn.execute("SELECT * FROM publish_job_targets WHERE id = 1").fetchone()


def test_needs_review_without_reason_is_refused():
    with pytest.raises(MissingFailureReason, match="needs_review"):
        require_failure_reason("needs_review")


def test_blocked_without_reason_is_refused():
    with pytest.raises(MissingFailureReason):
        require_failure_reason("blocked", error="   ", error_category="")


def test_category_alone_is_a_reason():
    assert require_failure_reason("needs_review", error_category="auth") == ("auth", "auth")


def test_text_alone_gets_the_unclassified_category():
    assert require_failure_reason("needs_review", error="drive token expired") == (
        "drive token expired",
        "unclassified",
    )


def test_category_is_normalised_across_legacy_prefixes():
    assert require_failure_reason("blocked", error_category="prerequisite_auth") == (
        "auth",
        "auth",
    )
    assert normalize_category("provider_quota") == "quota"


def test_non_terminal_states_pass_through():
    assert require_failure_reason("retrying", error=None) == (None, None)
    assert require_failure_reason("succeeded") == (None, None)


def test_review_states_are_covered_by_the_terminal_set():
    assert {"needs_review", "blocked", "failed"} <= TERMINAL_FAILURE_STATES
    assert "succeeded" not in TERMINAL_FAILURE_STATES


def test_policy_lookup_has_an_owner_for_every_known_category():
    for code in REASON_POLICIES:
        policy = policy_for(code)
        assert policy.owner, code
        assert isinstance(policy.retry_safe, bool), code
    assert policy_for("nonsense").owner == "queue"
    assert policy_for("prerequisite_auth").owner == "credential"


def test_writer_refuses_reasonless_needs_review(db):
    row = _row(db)
    with pytest.raises(MissingFailureReason):
        jobs._write_target_state(db, row, "needs_review")
    assert _row(db)["status"] == "running", "a refused write must not mutate the row"


def test_writer_persists_the_reason_and_alerts(db, monkeypatch):
    sent = []
    monkeypatch.setattr(
        publish_alert_outbox, "enqueue_publish_stop",
        lambda conn, target_id, max_attempts=None: sent.append(target_id) or 1,
    )
    assert jobs._write_target_state(db, _row(db), "needs_review", error="checksum mismatch") is True
    stored = _row(db)
    assert stored["status"] == "needs_review"
    assert stored["last_error"] == "checksum mismatch"
    assert stored["error_category"] == "unclassified"
    assert sent == [1], "a terminal review state must enqueue an operator alert"


def test_writer_keeps_the_machine_category_when_given(db, monkeypatch):
    monkeypatch.setattr(
        publish_alert_outbox, "enqueue_publish_stop",
        lambda conn, target_id, max_attempts=None: 1,
    )
    jobs._write_target_state(db, _row(db), "blocked", error_category="prerequisite_auth")
    stored = _row(db)
    assert stored["status"] == "blocked"
    assert stored["error_category"] == "auth"
    assert stored["last_error"] == "auth"
