"""The append-only trail, and the invariants an operator can check against it.

``schedule_audit`` is the only history the queue keeps: every lease, every state
change and every reap appends a row named after what happened. Nothing updates or
deletes from it.

:func:`invariants` is the read side: three queries that between them describe
every way the queue can currently be wrong. It reports, it never repairs.
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from ..core import policy
from . import db

#: A live publication that has sat untouched this long with nothing recorded
#: about it and nobody holding it is stuck.
STALE_SECONDS = 3_600

_TERMINAL = ("delivered", "failed", "cancelled")


def record(
    conn: sqlite3.Connection,
    *,
    action: str,
    publication_id: int | None = None,
    detail: Any = None,
    now: str | None = None,
) -> int:
    """Append one ``schedule_audit`` row and return its id.

    ``detail`` may be a string (stored as given) or any JSON-serialisable value
    (stored as sorted JSON) so a caller can attach structure without deciding
    the encoding.
    """
    if detail is not None and not isinstance(detail, str):
        detail = json.dumps(detail, sort_keys=True, ensure_ascii=False, default=str)
    cursor = conn.execute(
        "INSERT INTO schedule_audit (at, action, publication_id, detail)"
        " VALUES (?, ?, ?, ?)",
        (now or db.now_iso(), str(action), publication_id, detail),
    )
    return int(cursor.lastrowid or 0)


def invariants(
    conn: sqlite3.Connection, *, now: str | None = None
) -> list[dict[str, Any]]:
    """Every current invariant violation, as plain dicts, sorted and stable.

    Three kinds:

    ``stale_unclassified``
        a live publication untouched for over an hour with neither a
        ``failure_kind`` nor a lease owner: nobody is working on it and nothing
        recorded why. The age is measured from ``updated_at``, the last time the
        row moved, because that is when the clock on "nobody touched this"
        started.
    ``lease_overdue``
        a ``claimed`` or ``submitting`` publication whose lease is in the past, or
        which carries no lease at all: the worker that held it is gone, or never
        wrote one. A stuck ``submitting`` row is the dangerous one: the provider
        may already hold the post, so it is reported here until the reaper parks
        it in ``needs_review``.
    ``nsfw_on_restricted_platform``
        a publication whose content is rated ``nsfw`` aimed at a platform that
        forbids it. This is the ban rule; it must never be true, in any state,
        including a terminal one.
    """
    current = db.normalise_iso(now or db.now_iso())
    current_dt = db.parse_iso(current)
    stale_before = db.shift_iso(current, -STALE_SECONDS)
    found: list[dict[str, Any]] = []

    for row in conn.execute(
        "SELECT id, state, updated_at FROM publication"
        " WHERE state NOT IN (?, ?, ?)"
        "   AND failure_kind IS NULL"
        "   AND lease_owner IS NULL"
        "   AND updated_at < ?"
        " ORDER BY id",
        (*_TERMINAL, stale_before),
    ):
        age = int((current_dt - db.parse_iso(row["updated_at"])).total_seconds())
        found.append(
            {
                "kind": "stale_unclassified",
                "publication_id": row["id"],
                "state": row["state"],
                "updated_at": row["updated_at"],
                "age_seconds": age,
            }
        )

    for row in conn.execute(
        "SELECT id, state, lease_owner, lease_until FROM publication"
        " WHERE state IN ('claimed', 'submitting')"
        "   AND (lease_until IS NULL OR lease_until < ?)"
        " ORDER BY id",
        (current,),
    ):
        found.append(
            {
                "kind": "lease_overdue",
                "publication_id": row["id"],
                "state": row["state"],
                "lease_owner": row["lease_owner"],
                "lease_until": row["lease_until"],
            }
        )

    restricted = sorted(policy.RESTRICTED_PLATFORMS)
    placeholders = ", ".join("?" for _ in restricted)
    for row in conn.execute(
        "SELECT p.id, p.content_id, p.destination_id, p.state, d.platform"
        "  FROM publication AS p"
        "  JOIN content AS c ON c.id = p.content_id"
        "  JOIN destination AS d ON d.id = p.destination_id"
        " WHERE c.rating = 'nsfw'"
        f"   AND lower(trim(d.platform)) IN ({placeholders})"
        " ORDER BY p.id",
        restricted,
    ):
        found.append(
            {
                "kind": "nsfw_on_restricted_platform",
                "publication_id": row["id"],
                "content_id": row["content_id"],
                "destination_id": row["destination_id"],
                "platform": row["platform"],
                "state": row["state"],
            }
        )

    found.sort(key=lambda item: (item["kind"], item["publication_id"]))
    return found
