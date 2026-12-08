"""Leases: the only way a publication becomes work for a worker.

``claim_next`` is one ``UPDATE ... RETURNING``. SQLite serialises writers, so of
N workers racing for the same due row exactly one sees it change; the rest get
an empty list. The returned token is the only proof of ownership that
:func:`sau.queue.write.transition` accepts, which is what fences a worker whose
lease expired and was reaped while it was still talking to a provider.
"""
from __future__ import annotations

import secrets
import sqlite3

from . import audit, db

#: Seconds a claim protects a publication; a slower worker is fenced out.
LEASE_SECONDS = db.LEASE_SECONDS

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
          AND d.enabled = 1
        ORDER BY p.due_at, p.id
        LIMIT :limit
 )
RETURNING *;
"""

_REAP = """
UPDATE publication
   SET state       = 'scheduled',
       lease_owner = NULL,
       lease_token = NULL,
       lease_until = NULL,
       updated_at  = :now
 WHERE state = 'claimed'
   AND (lease_until IS NULL OR lease_until < :now)
RETURNING *;
"""


def claim_next(
    conn: sqlite3.Connection, *, owner: str, limit: int = 1, now: str | None = None
) -> list[sqlite3.Row]:
    """Lease up to ``limit`` due publications to ``owner``.

    A row is claimable when it is ``scheduled``, due at or before ``now``, not
    covered by a live lease, and aimed at an enabled destination. Each claimed
    row gets ``attempts + 1`` and the new lease columns; the returned rows are the
    post-update rows, so ``row['lease_token']`` is what the caller must present.

    One token is minted per call and shared by the whole batch: a token identifies
    a claim, and a worker presents it for every row it took.
    """
    owner = str(owner or "").strip()
    if not owner:
        raise ValueError("a claim needs a non-empty owner")
    limit = int(limit)
    if limit < 1:
        raise ValueError("limit must be at least 1")
    current = now or db.now_iso()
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
    """Return expired ``claimed`` rows to ``scheduled`` and audit each one.

    A claim whose ``lease_until`` has passed, or which somehow carries no lease at
    all, cannot be moved by its holder any more (``write.transition`` will refuse
    its token), so the row is free to be claimed again. The prior owner and
    attempt count go into the ``schedule_audit`` row: after this call the lease
    columns are gone. ``attempts`` is deliberately not reset ??it is the history
    of tries, and it is the only signal a caller has for giving up.
    """
    current = now or db.now_iso()
    with db.transaction(conn):
        rows = conn.execute(_REAP, {"now": current}).fetchall()
        for row in rows:
            audit.record(
                conn,
                action="lease_expired",
                publication_id=row["id"],
                detail={
                    "owner": row["lease_owner"],
                    "lease_until": row["lease_until"],
                    "attempts": row["attempts"],
                },
                now=current,
            )
    return list(rows)
