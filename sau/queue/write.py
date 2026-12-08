"""The only module that changes a publication's state.

One helper, :func:`transition`, and one special case, :func:`schedule`. Every move
is fenced three ways:

1. **The lease token.** A row that is not in an operator state is owned by the
   worker that claimed it, and only that worker may move it. ``blocked`` and
   ``needs_review`` are the two states a human owns, so they need no token; that
   is exactly the exemption that lets an operator release or abandon a row whose
   worker is long gone.
2. **The state machine.** :func:`sau.core.transitions.check` decides whether the
   edge exists at all, and refuses ``-> failed`` without a kind that proves the
   provider never took the content, and any move away from a state carrying
   submission evidence except ``needs_review`` or ``delivered``.
3. **The state the row was read in.** The ``UPDATE`` is conditional on it, so a
   concurrent change between read and write refuses instead of overwriting.

Every accepted move appends a ``schedule_audit`` row named after the transition's
guard (``provider_accepted``, ``lease_expired``, ``operator_released``, ...), so
the trail reads as the same vocabulary the state machine is written in.

Failure kinds are enum members here, never free strings: an unclassified failure
is a bug, and :func:`sau.core.failure.policy_for` raises rather than letting one
reach the database.
"""
from __future__ import annotations

import hmac
import json
import sqlite3
from typing import Any

from ..core import failure, transitions
from . import audit, db

#: States a human owns. No lease is held, so no token can be demanded.
OPERATOR_STATES = frozenset({"blocked", "needs_review"})


def _load(conn: sqlite3.Connection, publication_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM publication WHERE id = ?", (int(publication_id),)
    ).fetchone()
    if row is None:
        raise transitions.TransitionRefused(
            "publication %r does not exist" % (publication_id,)
        )
    return row


def _kind(value: failure.FailureKind | str | None) -> failure.FailureKind | None:
    if value is None:
        return None
    if isinstance(value, failure.FailureKind):
        return value
    try:
        return failure.FailureKind(str(value))
    except ValueError:
        raise transitions.TransitionRefused(
            "unknown failure kind %r" % (value,)
        ) from None


def _token_matches(expected: str | None, supplied: str | None) -> bool:
    if expected is None or supplied is None:
        return expected is None and supplied is None
    return hmac.compare_digest(str(expected), str(supplied))


def _receipt_json(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)


def _move(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    to_state: str,
    *,
    token: str | None = None,
    failure_kind: failure.FailureKind | str | None = None,
    receipt: Any = None,
    has_submission_evidence: bool = False,
    detail: str | None = None,
    due_at: str | None = None,
    now: str | None = None,
) -> sqlite3.Row:
    """Apply one already-loaded move. The caller owns the transaction."""
    current = now or db.now_iso()
    from_state = row["state"]
    operator = from_state in OPERATOR_STATES

    if not operator and not _token_matches(row["lease_token"], token):
        raise transitions.TransitionRefused(
            "publication %s: %s -> %s needs the lease token of the claimer"
            % (row["id"], from_state, to_state)
        )

    kind = _kind(failure_kind)
    if to_state == "failed" and kind is None:
        raise transitions.TransitionRefused(
            "publication %s: failed needs a failure_kind" % (row["id"],)
        )
    transitions.check(
        from_state,
        to_state,
        has_submission_evidence=has_submission_evidence,
        failure_kind=kind,
    )
    if kind is not None:
        # Every kind is classified; this raises if the table ever loses one.
        failure.policy_for(kind)
    if to_state == "failed" and detail is None:
        detail = "%s: no detail supplied" % (kind.value,)

    assignments: list[str] = ["state = ?", "updated_at = ?"]
    values: list[Any] = [to_state, current]

    if to_state == "scheduled" and kind is None:
        # A re-queued row is a fresh try: the previous classification is history,
        # and it lives in the audit trail rather than on the row.
        assignments += ["failure_kind = NULL", "failure_detail = NULL"]
    if kind is not None:
        assignments.append("failure_kind = ?")
        values.append(kind.value)
    if kind is not None or detail is not None:
        assignments.append("failure_detail = ?")
        values.append(detail)
    if receipt is not None:
        assignments.append("receipt_json = ?")
        values.append(_receipt_json(receipt))
    if from_state == "claimed" and to_state != "claimed":
        # Leaving the lease: free the row, and with it the token.
        assignments += ["lease_owner = NULL", "lease_token = NULL", "lease_until = NULL"]
    if due_at is not None:
        assignments.append("due_at = ?")
        values.append(str(due_at))

    values.extend([row["id"], from_state])
    cursor = conn.execute(
        "UPDATE publication SET %s WHERE id = ? AND state = ?" % ", ".join(assignments),
        values,
    )
    if cursor.rowcount != 1:
        raise transitions.TransitionRefused(
            "publication %s: state moved away from %s underneath this writer"
            % (row["id"], from_state)
        )

    audit.record(
        conn,
        action=transitions.TRANSITIONS[(from_state, to_state)],
        publication_id=row["id"],
        detail={
            "from": from_state,
            "to": to_state,
            "operator": operator,
            "failure_kind": kind.value if kind is not None else None,
            "detail": detail,
        },
        now=current,
    )
    return _load(conn, row["id"])


def transition(
    conn: sqlite3.Connection,
    publication_id: int,
    to_state: str,
    *,
    token: str | None = None,
    failure_kind: failure.FailureKind | str | None = None,
    receipt: Any = None,
    has_submission_evidence: bool = False,
    detail: str | None = None,
) -> sqlite3.Row:
    """Move ``publication_id`` to ``to_state``, or raise ``TransitionRefused``.

    ``token`` is the ``lease_token`` returned by :func:`sau.queue.claim.claim_next`
    and is required for every move out of a non-operator state (it is ``None`` for
    a row that is legitimately unleased, such as ``admitted`` or ``submitted``).
    ``failure_kind`` is mandatory for ``failed`` and validated for every other
    target. ``receipt`` is a ``dict`` (stored as sorted JSON) or an already
    serialised string. ``has_submission_evidence`` must be true when a provider
    may have accepted the content and no receipt proves otherwise: it is what
    forces ``needs_review`` instead of a retry, and it is never inferred here ??    the caller is the only one that knows what the provider said.

    Returns the row after the update. Nothing is swallowed: every refusal is a
    ``TransitionRefused`` and the transaction is rolled back by the caller's scope.
    """
    with db.transaction(conn):
        row = _load(conn, publication_id)
        return _move(
            conn,
            row,
            to_state,
            token=token,
            failure_kind=failure_kind,
            receipt=receipt,
            has_submission_evidence=has_submission_evidence,
            detail=detail,
        )


def schedule(
    conn: sqlite3.Connection,
    publication_id: int,
    due_at: str,
    *,
    now: str | None = None,
) -> sqlite3.Row:
    """``admitted -> scheduled``: the one move that sets a due time.

    Refuses a ``due_at`` beyond the 14-day horizon (``ValueError`` from
    :func:`sau.queue.db.parse_iso` if it is not a timestamp at all) and otherwise
    delegates to the same fenced path as every other transition, so the state
    machine's ``admission_passed`` guard stays the only way in.
    """
    current = now or db.now_iso()
    due = db.parse_iso(due_at)
    latest = db.parse_iso(current) + db.HORIZON
    if due > latest:
        raise transitions.TransitionRefused(
            "publication %r: due_at %s is beyond the %d-day horizon (%s)"
            % (
                publication_id,
                db.format_iso(due),
                db.HORIZON.days,
                db.format_iso(latest),
            )
        )
    with db.transaction(conn):
        row = _load(conn, publication_id)
        return _move(conn, row, "scheduled", due_at=db.format_iso(due), now=current)
