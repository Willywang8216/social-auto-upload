"""The claim rules, executed rather than described.

The SQL is the definition of what runs when, so these tests query it directly
against a fixture database instead of asserting on strings. The one string
assertion at the end exists because ``publish_health`` builds a differently
shaped query (a read model with JSON extraction) that cannot call
:func:`claimable_clause`; its mirrored literals are pinned to the contract so
the two cannot drift apart silently.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from db.createTable import bootstrap
from myUtils import publish_health
from sau_core import contract

NOW = "2026-12-01T00:00:00"
PAST = "2026-11-30T00:00:00"
FUTURE = "2026-12-02T00:00:00"


@pytest.fixture()
def db(tmp_path: Path) -> sqlite3.Connection:
    path = tmp_path / "contract.db"
    bootstrap(path)
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=OFF")
    yield conn
    conn.close()


def _job(conn, job_id, status="pending"):
    conn.execute(
        "INSERT INTO publish_jobs (id, idempotency_key, platform, payload_json, status)"
        " VALUES (?,?,?,?,?)", (job_id, f"k{job_id}", "twitter", "{}", status))


def _target(conn, target_id, job_id, *, status="pending", schedule_at=PAST,
            next_attempt_at=None, file_ref="file.mp4"):
    conn.execute(
        "INSERT INTO publish_job_targets"
        " (id, job_id, account_ref, file_ref, status, attempts, checkpoint_json,"
        "  schedule_at, next_attempt_at)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        (target_id, job_id, f"account:{target_id}", file_ref, status, 1, "{}",
         schedule_at, next_attempt_at))


def _campaign_post(conn, post_id, status):
    conn.execute("INSERT INTO campaigns (id, profile_id, media_group_id, status) VALUES (?,1,1,?)",
                 (post_id, status))
    conn.execute(
        "INSERT INTO campaign_posts (id, campaign_id, platform, status) VALUES (?,?,?,?)",
        (post_id, post_id, "twitter", "queued"))
    return f"campaign_post:{post_id}"


def _claimable(conn) -> list[int]:
    sql, params = contract.claimable_clause(NOW)
    rows = conn.execute(
        f"SELECT id FROM publish_job_targets WHERE {sql} ORDER BY id", params)
    return [row[0] for row in rows]


def test_a_due_pending_target_under_a_live_job_is_claimable(db):
    _job(db, 1)
    _target(db, 1, 1)
    assert _claimable(db) == [1]


def test_a_future_schedule_is_not_claimable(db):
    _job(db, 2)
    _target(db, 2, 2, schedule_at=FUTURE)
    assert _claimable(db) == []


def test_a_terminal_parent_job_never_reopens(db):
    _job(db, 3, "cancelled")
    _target(db, 3, 3)
    assert _claimable(db) == []


def test_a_preparing_campaign_is_not_dispatchable(db):
    _job(db, 4)
    ref = _campaign_post(db, 4, "preparing")
    _target(db, 4, 4, file_ref=ref)
    assert _claimable(db) == []


@pytest.mark.parametrize("campaign_state", ["publishing", "published", "cancelled"])
def test_a_settled_campaign_does_not_block_the_target(db, campaign_state):
    _job(db, 5)
    ref = _campaign_post(db, 5, campaign_state)
    _target(db, 5, 5, file_ref=ref)
    assert _claimable(db) == [5]


def test_a_poll_bypasses_the_original_schedule(db):
    _job(db, 6)
    _target(db, 6, 6, status="awaiting_delivery", schedule_at=FUTURE)
    assert _claimable(db) == [6]


def test_backoff_gates_a_retry(db):
    _job(db, 7)
    _target(db, 7, 7, status="retrying", next_attempt_at=FUTURE)
    _target(db, 8, 7, status="retrying", next_attempt_at=PAST)
    assert _claimable(db) == [8]


def test_a_missing_schedule_counts_as_due(db):
    _job(db, 9)
    _target(db, 9, 9, schedule_at=None)
    assert _claimable(db) == [9]


def test_only_the_three_declared_states_are_candidates(db):
    _job(db, 10)
    for offset, status in enumerate(("running", "succeeded", "failed", "cancelled",
                                     "blocked", "needs_review"), start=1):
        _target(db, 10 + offset, 10, status=status)
    assert _claimable(db) == []


def test_publish_health_mirrors_the_contract_literals():
    # publish_health cannot call claimable_clause: it is a read model with JSON
    # extraction over the same rows. Pinning the literals makes drift loud.
    cte = publish_health._TARGET_CTE
    assert f"status IN ({contract.sql_in(contract.SUBMISSION_TARGET_STATES)})" in cte
    assert f"parent_status IN ({contract.sql_in(contract.LIVE_JOB_STATES)})" in cte
    assert (f"campaign_status NOT IN ({contract.sql_in(contract.BLOCKED_CAMPAIGN_STATES)})"
            in cte)


# --------------------------- vocabulary drift pins ---------------------------
# Three modules name the same queue vocabulary: ``sau_core.states`` is the
# statement of record, ``sau_core.contract`` carries the claim rule, and
# ``myUtils.jobs`` keeps named constants because the worker and the recovery
# tooling import them. A state added to one and not the others changes what the
# audit calls terminal versus what the worker will still claim -- so every
# duplicate is pinned here rather than trusted.


def test_jobs_claimable_matches_the_contract():
    from myUtils import jobs

    assert set(jobs.TARGET_CLAIMABLE) == set(contract.CLAIMABLE_TARGET_STATES)


def test_contract_claimable_is_live_targets_without_running():
    from sau_core import states

    assert set(contract.CLAIMABLE_TARGET_STATES) == set(states.LIVE_TARGETS) - {"running"}


def test_jobs_target_states_match_the_state_vocabulary():
    from myUtils import jobs
    from sau_core import states

    assert set(jobs.TARGET_STATES) == set(states.TARGET_STATES)


def test_jobs_terminal_matches_the_state_vocabulary():
    from myUtils import jobs
    from sau_core import states

    assert set(jobs.TARGET_TERMINAL) == set(states.TERMINAL_TARGETS)


def test_job_terminal_matches_the_target_terminals():
    from myUtils import jobs

    assert set(jobs.JOB_TERMINAL) == set(jobs.TARGET_TERMINAL)


def test_terminal_targets_are_never_claimable():
    from sau_core import states

    assert set(states.TERMINAL_TARGETS).isdisjoint(contract.CLAIMABLE_TARGET_STATES)
