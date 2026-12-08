"""Leases: the only way a publication becomes work for a worker.

``claim_next`` is one ``UPDATE ... RETURNING``. SQLite serialises writers, so of
N workers racing for the same due row exactly one sees it change; the rest get
an empty list. The returned token is the only proof of ownership that
:func:`sau.queue.write.transition` accepts, which is what fences a worker whose
lease expired and was reaped while it was still talking to a provider.

The reaper is where duplicate delivery used to hide, so it asks two different
questions and never merges them:

* an expired **``claimed``** row never reached the provider, so it is safe to
  return to ``scheduled`` (below the attempt ceiling) or to park in
  ``needs_review`` (at the ceiling, where retrying has stopped paying);
* an expired **``submitting``** row may already be live on the platform, so it
  only ever goes to ``needs_review`` with
  ``provider call outcome unknown after lease expiry``. Re-queueing it is the
  duplicate post.

The claim gate also refuses rows that have used up ``ATTEMPT_CEILING`` attempts:
a row that eight workers failed to deliver is an operator's problem, not a
ninth worker's.
"""
from __future__ import annotations

import secrets
import sqlite3

from ..core import failure
from . import audit, db

#: Seconds a claim protects a publication; a slower worker is fenced out.
LEASE_SECONDS = db.LEASE_SECONDS

#: Most attempts one publication may collect, taken from the failure policy so a
#: new kind with a larger cap cannot silently raise the queue's ceiling. The
#: maximum today is ``rate`` at 8.
ATTEMPT_CEILING = max(rule.max_attempts for rule in failure.POLICY.values())

#: Recorded on an expired ``claimed`` row that has no attempts left.
EXHAUSTED_DETAIL = "attempt cap reached without delivery"

#: Recorded on an expired ``submitting`` row: the post may be live.
SUBMITTING_DETAIL = "provider call outcome unknown after lease expiry"

_CLAIM = """
UPDATE publication
   SET state       = 'claimed',
       lease_owner = :owner,
       lease_token = :token,
       lease_until = :lease_until,
       attempts    = attempts + 1,
       updated_at  = :now
 WHERE id IN (
       SELECT p.id
         FROM publication AS p
         JOIN destination AS d ON d.id = p.destination_id
        WHERE p.state = 'scheduled'
          AND p.due_at <= :now
          AND (p.lease_until IS NULL OR p.lease_until < :now)
          AND p.attempts < :ceiling
          AND d.enabled = 1
        ORDER BY p.due_at, p.id
        LIMIT :limit
 )
RETURNING *;
"""

#: The provider call may already have happened: never re-queue.
_REAP_SUBMITTING = """
UPDATE publication
   SET state          = 'needs_review',
       lease_owner    = NULL,
       lease_token    = NULL,
       lease_until    = NULL,
       failure_kind   = 'unknown',
       failure_detail = :submitting_detail,
       updated_at     = :now
 WHERE state = 'submitting'
   AND (lease_until IS NULL OR lease_until < :now)
RETURNING *;
"""

#: Nothing was sent: the row is safe to hand to another worker.
_REAP_CLAIMED = """
UPDATE publication
   SET state       = 'scheduled',
       lease_owner = NULL,
       lease_token = NULL,
       lease_until = NULL,
       updated_at  = :now
 WHERE state = 'claimed'
   AND (lease_until IS NULL OR lease_until < :now)
   AND attempts < :ceiling
RETURNING *;
"""

#: Nothing was sent, but there have been too many tries: hand it to a human.
_REAP_EXHAUSTED = """
UPDATE publication
   SET state          = 'needs_review',
       lease_owner    = NULL,
       lease_token    = NULL,
       lease_until    = NULL,
       failure_kind   = COALESCE(failure_kind, 'unknown'),
       failure_detail = :exhausted_detail,
       updated_at     = :now
 WHERE state = 'claimed'
   AND (lease_until IS NULL OR lease_until < :now)
   AND attempts >= :ceiling
RETURNING *;
"""


def claim_next(
    conn: sqlite3.Connection, *, owner: str, limit: int = 1, now: str | None = None
) -> list[sqlite3.Row]:
    """Lease up to ``limit`` due publications to ``owner``.

    A row is claimable when it is ``scheduled``, due at or before ``now``, not
    covered by a live lease, under ``ATTEMPT_CEILING`` attempts, and aimed at an
    enabled destination. Each claimed row gets ``attempts + 1`` and the new lease
    columns; the returned rows are the post-update rows, so
    ``row['lease_token']`` is what the caller must present.

    One token is minted per call and shared by the whole batch: a token identifies
    a claim, and a worker presents it for every row it took.
    """
    owner = str(owner or "").strip()
    if not owner:
        raise ValueError("a claim needs a non-empty owner")
    limit = int(limit)
    if limit < 1:
        raise ValueError("limit must be at least 1")
    current = db.normalise_iso(now or db.now_iso())
    lease_until = db.shift_iso(current, LEASE_SECONDS)
    token = secrets.token_urlsafe(24)
    with db.transaction(conn):
        rows = conn.execute(
            _CLAIM,
            {
                "owner": owner,
                "token": token,
                "lease_until": lease_until,
                "now": current,
                "limit": limit,
                "ceiling": ATTEMPT_CEILING,
            },
        ).fetchall()
        for row in rows:
            audit.record(
                conn,
                action="lease_acquired",
                publication_id=row["id"],
                detail={
                    "owner": owner,
                    "lease_until": lease_until,
                    "attempt": row["attempts"],
                },
                now=current,
            )
    return list(rows)


def reap_expired(
    conn: sqlite3.Connection, *, now: str | None = None
) -> list[sqlite3.Row]:
    """Move every expired lease off its worker, in one transaction.

    Three disjoint groups, applied in this order and returned in it:

    ``submitting`` -> ``needs_review``
        the provider call may have been accepted; ``failure_kind='unknown'`` and
        ``failure_detail='provider call outcome unknown after lease expiry'``.
    ``claimed`` at ``ATTEMPT_CEILING`` -> ``needs_review``
        nothing was sent, but there is nothing left to try: the previous
        ``failure_kind`` is kept and the detail names the cap.
    ``claimed`` below the ceiling -> ``scheduled``
        nothing was sent, so another worker may safely have it.

    Each moved row appends a ``schedule_audit`` row with action ``lease_expired``
    and the state it went to, so the split is visible without reading the rows.
    """
    current = db.normalise_iso(now or db.now_iso())
    params = {
        "now": current,
        "ceiling": ATTEMPT_CEILING,
        "submitting_detail": SUBMITTING_DETAIL,
        "exhausted_detail": EXHAUSTED_DETAIL,
    }
    moved: list[sqlite3.Row] = []
    with db.transaction(conn):
        for statement, reason in (
            (_REAP_SUBMITTING, "provider_call_outcome_unknown"),
            (_REAP_EXHAUSTED, "attempt_ceiling_reached"),
            (_REAP_CLAIMED, "not_submitted"),
        ):
            rows = conn.execute(statement, params).fetchall()
            for row in rows:
                audit.record(
                    conn,
                    action="lease_expired",
                    publication_id=row["id"],
                    detail={
                        "owner": row["lease_owner"],
                        "lease_until": row["lease_until"],
                        "attempts": row["attempts"],
                        "to": row["state"],
                        "reason": reason,
                    },
                    now=current,
                )
            moved.extend(rows)
    return moved
