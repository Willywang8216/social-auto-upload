"""The queue's status vocabulary and its legal transitions, as data.

Today this knowledge exists only as constants in ``jobs.py`` and as the allowed
``WHERE status=...`` clauses of twenty separate writers. Nothing in the schema
constrains the column (there is no ``CHECK`` anywhere), so an illegal state is
always representable and only ever discovered afterwards -- a target left
``pending`` with exhausted prerequisites, a job whose targets are all cancelled
but which still reads ``blocked``.

This module does two things:

* it states the vocabulary and the transitions once, so a reviewer (or a future
  enforcement layer) has a single answer; and
* it audits the live database for states the code says cannot happen.

The audit is history-free: it only reads current rows, so it is cheap, safe to
run on production, and cannot produce a false positive by disagreeing with an
interpretation of the past.
"""
from __future__ import annotations

import sqlite3

__all__ = [
    "TARGET_STATES", "JOB_STATES", "POST_STATES", "TERMINAL_TARGETS", "LIVE_TARGETS",
    "LEGAL_TARGET_TRANSITIONS", "illegal_transition", "audit",
]

#: Every value ``publish_job_targets.status`` may hold (jobs.py:63-71).
TARGET_STATES = frozenset({
    "pending", "running", "succeeded", "retrying",
    "failed", "cancelled", "blocked", "awaiting_delivery", "needs_review",
})

#: Statuses that still owe the queue work.
LIVE_TARGETS = frozenset({"pending", "retrying", "running", "awaiting_delivery"})

#: Statuses a target never leaves on its own.
TERMINAL_TARGETS = frozenset({"succeeded", "failed", "cancelled"})

#: Every value ``publish_jobs.status`` may hold (jobs.py:51-58).
JOB_STATES = frozenset({
    "pending", "running", "succeeded", "failed",
    "cancelled", "blocked", "awaiting_delivery", "needs_review",
})

#: ``campaign_posts.status`` is deliberately wider than the campaign constants:
#: ``campaign_delivery.sync_job_delivery`` passes the *job* vocabulary straight
#: through. Naming the union here is the first step to narrowing it; until then
#: this set is what the column legitimately contains.
POST_STATES = frozenset({
    "draft", "ready", "queued", "published", "pending", "running", "retrying",
    "awaiting_delivery", "blocked", "needs_review", "failed", "cancelled",
})

#: Legal target transitions, reconstructed from every writer of the column.
#: ``running`` is the only state with provider-facing exits; everything else is
#: a scheduling decision. ``succeeded`` and ``cancelled`` are final.
LEGAL_TARGET_TRANSITIONS = {
    "pending": frozenset({"running", "cancelled", "blocked"}),
    "retrying": frozenset({"running", "cancelled"}),
    "awaiting_delivery": frozenset({"running", "cancelled"}),
    "running": frozenset({
        "succeeded", "retrying", "failed", "blocked", "needs_review",
        "awaiting_delivery", "pending", "cancelled",
    }),
    "failed": frozenset({"pending", "cancelled"}),
    "blocked": frozenset({"pending", "cancelled"}),
    "needs_review": frozenset({"cancelled"}),
    "succeeded": frozenset(),
    "cancelled": frozenset(),
}


def illegal_transition(source: str, destination: str) -> bool:
    """Whether ``source -> destination`` is outside the declared machine."""
    if source not in LEGAL_TARGET_TRANSITIONS:
        return True
    return destination not in LEGAL_TARGET_TRANSITIONS[source]


#: (table, column, allowed, description) triples the audit checks.
_CHECKS = (
    ("publish_job_targets", "status", TARGET_STATES, "target status outside the vocabulary"),
    ("publish_jobs", "status", JOB_STATES, "job status outside the vocabulary"),
    ("campaign_posts", "status", POST_STATES, "post status outside the vocabulary"),
)


def audit(conn: sqlite3.Connection) -> list[dict]:
    """Report current-state violations. Never writes, never raises on data."""
    findings: list[dict] = []
    for table, column, allowed, description in _CHECKS:
        placeholders = ",".join("?" * len(allowed))
        try:
            rows = conn.execute(
                f"SELECT {column} AS value, COUNT(*) AS n FROM {table} "
                f"WHERE {column} IS NOT NULL AND {column} NOT IN ({placeholders}) "
                f"GROUP BY {column}",
                tuple(allowed),
            ).fetchall()
        except sqlite3.Error:
            continue
        for row in rows:
            findings.append({
                "check": description,
                "table": table,
                "value": row[0],
                "rows": row[1],
            })

    # A claimed row must carry the lease that fences it: a 'running' target
    # without one can be re-claimed by a second worker.
    try:
        n = conn.execute(
            "SELECT COUNT(*) FROM publish_job_targets "
            "WHERE status='running' AND (lease_token IS NULL OR lease_token='')"
        ).fetchone()[0]
        if n:
            findings.append({
                "check": "running target without a lease token",
                "table": "publish_job_targets",
                "value": "running",
                "rows": n,
            })
    except sqlite3.Error:
        pass

    # A cancelled target that still carries provider evidence may already be
    # live on the platform: cancelling is a scheduling decision, not proof of
    # non-delivery. Live data holds rows in exactly this shape.
    try:
        n = conn.execute(
            "SELECT COUNT(*) FROM publish_job_targets "
            "WHERE status='cancelled' AND checkpoint_json IS NOT NULL "
            "AND json_valid(checkpoint_json) "
            "AND (json_extract(checkpoint_json,'$.provider_receipt') IS NOT NULL "
            "     OR json_extract(checkpoint_json,'$.completed_operations') IS NOT NULL)"
        ).fetchone()[0]
        if n:
            findings.append({
                "check": "cancelled target carries provider evidence",
                "table": "publish_job_targets",
                "value": "cancelled",
                "rows": n,
            })
    except sqlite3.Error:
        pass

    # A post that is merely 'ready' but already points at a job contradicts
    # itself: it either has not been submitted, or it has.
    try:
        n = conn.execute(
            "SELECT COUNT(*) FROM campaign_posts "
            "WHERE status='ready' AND last_published_job_id IS NOT NULL"
        ).fetchone()[0]
        if n:
            findings.append({
                "check": "ready post already linked to a job",
                "table": "campaign_posts",
                "value": "ready",
                "rows": n,
            })
    except sqlite3.Error:
        pass
    return findings


def summary(conn: sqlite3.Connection) -> dict:
    """Compact, journal-friendly form of :func:`audit`."""
    findings = audit(conn)
    return {
        "ok": not findings,
        "violations": len(findings),
        "findings": findings,
    }
