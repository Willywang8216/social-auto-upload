"""Invariant regression suite (WP-A16).

The review found that CI being green did not mean the operating invariants were
being held: several tests actually asserted the wrong behaviour as a contract.
This module pins the invariants that *are* enforceable today, one test per
failure mode, so a regression fails loudly here instead of quietly in
production.

Rule for this file: a test may be skipped with a reason when an invariant is
not enforceable yet. It may never assert broken behaviour as if it were correct.
Known gaps are listed in the module docstring of ``decision log`` below and in
``docs/architecture/wp1-terminal-and-outcome.md``.

Known gaps (deliberately not faked here):
  * queue horizon <= 14 days (LAYOUT#4) — the decision is implemented and pinned
    in ``tests/test_admission_gate.py``, and rows already queued are settled by
    ``backlog_doctor``. The claim clause deliberately does *not* filter on the
    horizon: a target beyond it is simply not due yet. The remaining gap is that
    production has not run the doctor.
  * campaign -> target projection (LAYOUT#3) — needs a reconciler (WP7).
  * duplicate-post guard is fail-open on a query error (WP-A16 / WP2 follow-up);
    exercising it needs a broken connection fixture the worker owns.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from myUtils import content_rating, jobs, terminal
from myUtils.terminal import REVIEW_STATES, TERMINAL_FAILURE_STATES

RESTRICTED = ("instagram", "facebook", "threads", "youtube", "tiktok")
PERMISSIVE = ("x", "twitter", "telegram", "bluesky", "reddit")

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


# --------------------------------------------------------------------------
# Content safety: a non-sfw rating never reaches a platform whose terms forbid it
# --------------------------------------------------------------------------
@pytest.mark.parametrize("rating", ["nsfw", "", "unknown", "NSFW", None, "explicit"])
@pytest.mark.parametrize("platform", RESTRICTED)
def test_non_sfw_rating_is_blocked_on_restricted_platforms(platform, rating):
    assert jobs._nsfw_platform_blocked(platform, rating) is True


@pytest.mark.parametrize("platform", RESTRICTED)
def test_explicit_sfw_is_allowed(platform):
    assert jobs._nsfw_platform_blocked(platform, content_rating.RATING_SFW) is False


@pytest.mark.parametrize("platform", PERMISSIVE)
def test_permissive_platforms_are_not_blocked_by_this_gate(platform):
    # These platforms are allowed to carry adult content; the NSFW gate is about
    # terms of service, not taste. Blocking them would be a different policy.
    assert jobs._nsfw_platform_blocked(platform, "nsfw") is False


def test_restricted_platform_set_matches_the_audited_contract():
    assert jobs.NSFW_RESTRICTED_PLATFORMS == frozenset(RESTRICTED), (
        "changing the restricted set is a policy decision; update the audit report first"
    )


def test_gate_is_fail_closed_on_an_unknown_rating():
    # The cost of a false positive is one skipped post; the cost of a false
    # negative is a banned account. Unknown must therefore be treated as NSFW.
    assert jobs._nsfw_platform_blocked("instagram", "definitely-not-sfw") is True


# --------------------------------------------------------------------------
# LAYOUT#2: a review state always carries a reason
# --------------------------------------------------------------------------
def test_jobs_and_terminal_agree_on_which_states_are_review_states():
    assert jobs.TARGET_NEEDS_REVIEW == "needs_review"
    assert jobs.TARGET_BLOCKED == "blocked"
    assert jobs.TARGET_NEEDS_REVIEW in REVIEW_STATES
    assert jobs.TARGET_BLOCKED in REVIEW_STATES
    assert {jobs.TARGET_NEEDS_REVIEW, jobs.TARGET_BLOCKED, jobs.TARGET_FAILED} <= TERMINAL_FAILURE_STATES


def test_the_single_writer_still_calls_the_reason_guard():
    source = Path(jobs.__file__).read_text(encoding="utf-8")
    assert "require_failure_reason(" in source, (
        "the reason guard was removed from the only target-status writer; "
        "LAYOUT#2 is unenforced again"
    )


def test_terminal_policies_cover_every_state_that_can_be_written():
    for state in TERMINAL_FAILURE_STATES:
        assert state in jobs.TARGET_STATES, f"{state} is not a writable target state"


# --------------------------------------------------------------------------
# Claim/lease/fence: a stale generation cannot complete someone else's claim
# --------------------------------------------------------------------------
@pytest.fixture()
def stale_claim(tmp_path: Path) -> tuple[sqlite3.Connection, dict]:
    path = tmp_path / "fence.db"
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(TARGETS_DDL)
    conn.execute(
        "INSERT INTO publish_job_targets"
        " (job_id, account_ref, file_ref, status, lease_token)"
        " VALUES (1, 'acct', 'file', 'running', 'new-generation')"
    )
    conn.commit()
    stale_row = {
        "id": 1,
        "status": "running",
        "lease_token": "old-generation",
        "checkpoint_json": None,
        "lease_expires_at": None,
        "lease_owner": "worker-a",
    }
    yield conn, stale_row
    conn.close()


def test_stale_generation_cannot_complete_the_target(stale_claim):
    conn, stale_row = stale_claim
    assert jobs._write_target_state(conn, stale_row, "succeeded") is False
    stored = conn.execute("SELECT status, lease_token FROM publish_job_targets WHERE id = 1").fetchone()
    assert stored["status"] == "running"
    assert stored["lease_token"] == "new-generation"


def test_current_generation_can_complete_the_target(tmp_path: Path):
    path = tmp_path / "fence2.db"
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(TARGETS_DDL)
    conn.execute(
        "INSERT INTO publish_job_targets (job_id, account_ref, file_ref, status, lease_token)"
        " VALUES (1, 'acct', 'file', 'running', 'gen-1')"
    )
    conn.commit()
    row = dict(conn.execute("SELECT * FROM publish_job_targets WHERE id = 1").fetchone())
    assert jobs._write_target_state(conn, row, "succeeded") is True
    assert conn.execute("SELECT status FROM publish_job_targets WHERE id = 1").fetchone()["status"] == "succeeded"
    conn.close()
