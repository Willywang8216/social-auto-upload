"""The only place a publication state may change.

``TRANSITIONS`` is the whole state machine. A transition that is not listed is
refused; a terminal state has no outgoing edges; and a state carrying provider
submission evidence can only go to ``needs_review`` or ``delivered``.

``claimed`` and ``submitting`` are different promises. A worker that is
``claimed`` has not touched the provider yet, so the row may safely go back to
``scheduled``. A worker that is ``submitting`` has committed the decision to
call the provider and may already have been accepted, so the row may only go
to ``submitted``, ``needs_review`` (outcome unknown) or, for an operator who has
checked externally, ``cancelled``. That is the whole duplicate-delivery fence,
and it only holds if the worker moves to ``submitting`` *before* the call.
"""
from __future__ import annotations

from typing import Literal

from .failure import FailureKind, is_definitive_non_delivery

State = Literal[
    "admitted", "scheduled", "claimed", "submitting", "submitted",
    "delivered", "failed", "blocked", "cancelled", "needs_review",
]

STATES: frozenset[str] = frozenset(
    {"admitted", "scheduled", "claimed", "submitting", "submitted",
     "delivered", "failed", "blocked", "cancelled", "needs_review"}
)

TERMINAL: frozenset[str] = frozenset({"delivered", "failed", "cancelled"})

#: ``blocked`` is deliberately not terminal: it has exactly one outgoing edge,
#: "operator_released", and no automatic one.

#: (from, to) -> guard name. The guard name is documentation and test anchor.
TRANSITIONS: dict[tuple[str, str], str] = {
    ("admitted", "scheduled"): "admission_passed",
    ("admitted", "blocked"): "admission_refused",
    ("admitted", "cancelled"): "operator_cancelled",
    ("scheduled", "claimed"): "lease_acquired",
    ("scheduled", "cancelled"): "operator_cancelled",
    ("scheduled", "needs_review"): "due_unclaimable",
    ("claimed", "submitting"): "provider_call_started",
    ("claimed", "failed"): "definitive_failure",
    ("claimed", "needs_review"): "submission_uncertain",
    ("claimed", "blocked"): "policy_refused",
    ("claimed", "scheduled"): "lease_expired",
    ("submitting", "submitted"): "provider_accepted",
    ("submitting", "failed"): "definitive_failure",
    ("submitting", "needs_review"): "submission_uncertain",
    ("submitting", "cancelled"): "operator_cancelled",
    ("submitted", "delivered"): "receipt_confirmed",
    ("submitted", "failed"): "definitive_failure",
    ("submitted", "needs_review"): "receipt_uncertain",
    ("blocked", "scheduled"): "operator_released",
    ("blocked", "cancelled"): "operator_cancelled",
    ("needs_review", "delivered"): "operator_confirmed_delivery",
    ("needs_review", "failed"): "operator_confirmed_non_delivery",
    ("needs_review", "cancelled"): "operator_abandoned",
}

#: States from which a new attempt may be claimed.
CLAIMABLE: frozenset[str] = frozenset({"scheduled"})


class TransitionRefused(ValueError):
    """A transition that the state machine does not allow."""


def check(
    from_state: str,
    to_state: str,
    *,
    has_submission_evidence: bool = False,
    failure_kind: FailureKind | str | None = None,
) -> None:
    """Raise ``TransitionRefused`` unless this move is legal."""
    if from_state not in STATES:
        raise TransitionRefused(f"unknown from_state {from_state!r}")
    if to_state not in STATES:
        raise TransitionRefused(f"unknown to_state {to_state!r}")
    if (from_state, to_state) not in TRANSITIONS:
        raise TransitionRefused(f"{from_state} -> {to_state} is not in the table")
    if has_submission_evidence and to_state in {"failed", "scheduled", "blocked", "cancelled"}:
        raise TransitionRefused(
            "submission evidence exists: only delivered or needs_review are legal"
        )
    if to_state == "failed":
        if failure_kind is None:
            raise TransitionRefused("failed requires an explicit failure kind")
        if not is_definitive_non_delivery(failure_kind):
            raise TransitionRefused(
                f"failure kind {failure_kind!r} does not prove non-delivery"
            )


def can(from_state: str, to_state: str, **kwargs) -> bool:
    try:
        check(from_state, to_state, **kwargs)
    except TransitionRefused:
        return False
    return True


def outgoing(state: str) -> tuple[str, ...]:
    return tuple(sorted(to for (src, to) in TRANSITIONS if src == state))
