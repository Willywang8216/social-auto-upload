"""The only module that changes a publication's state.

One helper, :func:`transition`, and one special case, :func:`schedule`. Every move
is fenced four ways:

1. **The state machine.** :func:`sau.core.transitions.check` decides whether the
   edge exists at all, refuses ``-> failed`` without a kind that proves the
   provider never took the content, and refuses any move away from a state
   carrying submission evidence except ``needs_review`` or ``delivered``.
2. **The lease token.** A row in ``claimed``, ``submitting`` or ``submitted`` is
   owned by the attempt that claimed it, and only that attempt may move it: the
   token on the row must be presented and must match. A row with no lease token
   can only be moved by an operator transition, because there is nobody to ask.
   The one exception is ``admitted``, which has no lease by construction and is
   moved by :func:`schedule`.
3. **The state and token the row was read in.** The ``UPDATE`` is conditional on
   both (``WHERE id = ? AND state = ? AND lease_token IS ?``). That is what closes
   the ABA window: if the row was reaped and re-claimed while the caller was
   thinking, the state is ``claimed`` again but the token is not, so the stale
   writer's update matches nothing instead of overwriting the new owner's row.
4. **``BEGIN IMMEDIATE``.** The read, the state-machine decision and the write
   share one transaction that already holds the write lock, so no other
   connection can change the row in between.

Worker ordering, and this is the duplicate-delivery rule: a worker commits
``claimed -> submitting`` **before** it calls the provider, and never after. A
crash before that commit leaves a ``claimed`` row that the reaper may safely
re-queue; a crash after it leaves a ``submitting`` row that the reaper can only
park in ``needs_review``. Moving to ``submitting`` after the call, or skipping it,
reintroduces exactly the duplicate post this state exists to prevent.

Every accepted move appends a ``schedule_audit`` row named after the transition's
guard (``provider_call_started``, ``provider_accepted``, ``lease_expired``,
``operator_released``, ...), so the trail reads as the state machine is written.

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

#: States in which the row belongs to a worker's attempt. The token that claimed
#: the row stays on it until the attempt ends, so ``submitted -> delivered`` is
#: still answerable by the worker that holds the receipt.
ATTEMPT_STATES = frozenset({"claimed", "submitting", "submitted"})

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
        return False
    return hmac.compare_digest(str(expected), str(supplied))


def _receipt_json(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)


def _operator_move(from_state: str, to_state: str) -> bool:
    """A move a human makes about a row nobody holds.

    Operator states are owned by humans, and so are the ``operator_*`` guards,
    which is how ``submitting -> cancelled`` stays available for an operator who
    has checked externally that nothing was posted.
    """
    if from_state in OPERATOR_STATES:
        return True
    return (transitions.TRANSITIONS.get((from_state, to_state)) or "").startswith(
        "operator_"
    )


def _check_token(row: sqlite3.Row, to_state: str, token: str | None) -> None:
    from_state = row["state"]
    if _operator_move(from_state, to_state):
        return
    if from_state == "admitted":
        if token is not None:
            raise transitions.TransitionRefused(
                "publication %s: admitted holds no lease, so its token must be None"
                % (row["id"],)
            )
        return
    expected = row["lease_token"]
    if expected is None:
        raise transitions.TransitionRefused(
            "publication %s: a %s row holds no lease token, so only an operator"
            " transition may move it" % (row["id"], from_state)
        )
    if not _token_matches(expected, token):
        raise transitions.TransitionRefused(
            "publication %s: %s -> %s needs the lease token held by the attempt"
            % (row["id"], from_state, to_state)
        )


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
    """Apply one already-loaded move. The caller owns the transaction.

    ``row`` is the snapshot the decision was made from: its ``state`` and
    ``lease_token`` are both pinned in the ``UPDATE``, so a row that moved on
    since it was read is refused rather than overwritten.
    """
    current = db.normalise_iso(now or db.now_iso())
    from_state = row["state"]

    kind = _kind(failure_kind)
    transitions.check(
        from_state,
        to_state,
        has_submission_evidence=has_submission_evidence,
        failure_kind=kind,
    )
    _check_token(row, to_state, token)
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
    if from_state in ATTEMPT_STATES and to_state not in ATTEMPT_STATES:
        # The attempt is over: free the row, and with it the token that proved it.
        assignments += [
            "lease_owner = NULL",
            "lease_token = NULL",
            "lease_until = NULL",
        ]
    if due_at is not None:
        assignments.append("due_at = ?")
        values.append(str(due_at))

    values.extend([row["id"], from_state, row["lease_token"]])
    cursor = conn.execute(
        "UPDATE publication SET %s"
        " WHERE id = ? AND state = ? AND lease_token IS ?" % ", ".join(assignments),
        values,
    )
    if cursor.rowcount != 1:
        raise transitions.TransitionRefused(
            "publication %s: state or lease moved away from the %s snapshot this"
            " writer verified (%s -> %s)" % (row["id"], from_state, from_state, to_state)
        )

    audit.record(
        conn,
        action=transitions.TRANSITIONS[(from_state, to_state)],
        publication_id=row["id"],
        detail={
            "from": from_state,
            "to": to_state,
            "operator": _operator_move(from_state, to_state),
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
    and is required for every move of a ``claimed``, ``submitting`` or
    ``submitted`` row; it is ``None`` only for ``admitted`` (moved by
    :func:`schedule`) and for operator transitions, which need no lease.

    A worker recording a provider call moves ``claimed -> submitting`` first and
    only then calls the provider; see the module docstring.

    ``failure_kind`` is mandatory for ``failed`` and validated for every other
    target. ``receipt`` is a ``dict`` (stored as sorted JSON) or an already
    serialised string. ``has_submission_evidence`` must be true when a provider
    may have accepted the content and no receipt proves otherwise: it is what
    forces ``needs_review`` instead of a retry, and it is never inferred here:
    the caller is the only one that knows what the provider said.

    Returns the row after the update. Nothing is swallowed: every refusal is a
    ``TransitionRefused`` and the caller's transaction is rolled back.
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
    current = db.normalise_iso(now or db.now_iso())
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
