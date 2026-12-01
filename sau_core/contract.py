"""The queue's claim rules, in one place, as testable statements.

"Which target may a worker claim right now?" was answered twice in this
codebase: once by ``jobs._claimable_clause`` (what the worker actually SELECTs)
and once by a CTE in ``publish_health`` that a comment described as *mirroring*
it. A mirror that only lives in a comment drifts, and this is the rule that
decides what gets published when -- the worst place for two opinions.

The rules, stated once:

1. Only ``pending``, ``retrying`` and ``awaiting_delivery`` targets are
   candidate work. ``awaiting_delivery`` is a receipt poll.
2. A target is due when it has no ``next_attempt_at``, or that time has passed.
3. Its parent job must still be live: ``pending``, ``running`` or
   ``awaiting_delivery``. Terminal and review parents never reopen.
4. Schedules gate submissions only. A poll bypasses the original schedule,
   because the post is already out and the schedule has no meaning any more.
5. A campaign still in ``preparing``, ``needs_review`` or ``draft`` is not
   dispatchable: its media may not exist yet, and claiming it burns an attempt
   on a guaranteed failure (11 targets, 2026-10-29).

This module owns the states and the clause. Consumers either use
:func:`claimable_clause` directly or build their own query from the same
constants -- never from a second literal list.
"""
from __future__ import annotations

__all__ = [
    "CLAIMABLE_TARGET_STATES", "SUBMISSION_TARGET_STATES", "POLL_TARGET_STATE",
    "LIVE_JOB_STATES", "BLOCKED_CAMPAIGN_STATES",
    "sql_in", "claimable_clause",
]

#: Statuses a worker may claim. ``awaiting_delivery`` is a receipt poll.
CLAIMABLE_TARGET_STATES = ("pending", "retrying", "awaiting_delivery")

#: The subset that is real submission work (gated by schedule and backoff).
SUBMISSION_TARGET_STATES = ("pending", "retrying")

#: A claimed target in this state is polling the provider, not publishing.
POLL_TARGET_STATE = "awaiting_delivery"

#: A target whose parent is not in one of these is not claimable.
LIVE_JOB_STATES = ("pending", "running", "awaiting_delivery")

#: Campaigns whose media is not ready to dispatch.
BLOCKED_CAMPAIGN_STATES = ("preparing", "needs_review", "draft")


def sql_in(values) -> str:
    """Render a tuple of literals as a SQL ``IN`` list.

    Values come from this module, never from user input; the quoting is a
    convenience so callers cannot accidentally interpolate arbitrary text into
    a CTE.
    """
    return ", ".join("'" + str(value).replace("'", "''") + "'" for value in values)


def claimable_clause(now: str) -> tuple[str, list]:
    """The SQL predicate the worker SELECTs against, and its parameters.

    ``now`` is a naive UTC ISO string, the queue's storage form. Invalid or
    offset-bearing legacy schedules are handled by julianday() and fail closed.
    """
    placeholders = ", ".join("?" * len(BLOCKED_CAMPAIGN_STATES))
    sql = (
        "status IN (?, ?, ?) "
        "AND (next_attempt_at IS NULL OR julianday(next_attempt_at) <= julianday(?)) "
        "AND EXISTS (SELECT 1 FROM publish_jobs j WHERE j.id = publish_job_targets.job_id "
        "  AND j.status IN (?, ?, ?)) "
        "AND (status = ? OR ("
        "  (schedule_at IS NULL OR schedule_at = '' OR julianday(schedule_at) <= julianday(?)) "
        "  AND NOT EXISTS ("
        "    SELECT 1 FROM campaign_posts cp JOIN campaigns c ON c.id = cp.campaign_id"
        "    WHERE ('campaign_post:' || cp.id) = publish_job_targets.file_ref"
        f"      AND c.status IN ({placeholders})"
        "  )))"
    )
    params = [
        *CLAIMABLE_TARGET_STATES, now,
        *LIVE_JOB_STATES, POLL_TARGET_STATE,
        now, *BLOCKED_CAMPAIGN_STATES,
    ]
    return sql, params
