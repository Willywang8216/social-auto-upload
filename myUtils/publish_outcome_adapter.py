"""Bridge ``PublishOutcome`` onto the delivery state machine already in use.

Why this exists
---------------
``myUtils/delivery.py`` already models the four things that can happen to a
publish attempt: confirmed, retryable failure, confirmed-but-failed, and
"nobody knows" (``DeliveryUnknown``). The review's WP2 asks for a typed
``PublishOutcome``; adding it as a *second* result model would recreate the
problem the report calls out ("two state machines, one owner").

So this module is the only place that translates between the two. Adapters can
return ``PublishOutcome`` while the worker keeps raising the delivery
exceptions it already handles, and nothing else in the tree learns a new
vocabulary.

Pure functions only: no payload mutation, no I/O, so the mapping is testable
without a database or a worker.
"""

from __future__ import annotations

from enum import Enum

from myUtils import delivery
from sau_core.outcome import OutcomeState, PublishOutcome, Receipt


class DeliveryAction(str, Enum):
    """What the caller should do with an outcome, in delivery-layer terms."""

    CONFIRMED = "confirmed"
    RETRY_SAFE = "retry_safe"
    TERMINAL = "terminal"
    UNKNOWN = "unknown"


def action_for(outcome: PublishOutcome) -> DeliveryAction:
    """Map an outcome onto the delivery layer's four outcomes."""
    if outcome.state is OutcomeState.POSTED:
        return DeliveryAction.CONFIRMED
    if outcome.state is OutcomeState.FAILED:
        return DeliveryAction.RETRY_SAFE if outcome.retry_safe else DeliveryAction.TERMINAL
    return DeliveryAction.UNKNOWN


def raise_for(outcome: PublishOutcome) -> DeliveryAction:
    """Raise the delivery exception that matches ``outcome``, else return the action.

    ``CONFIRMED`` and ``RETRY_SAFE`` are returned because the worker handles
    those inline; ``TERMINAL`` and ``UNKNOWN`` are raised because the worker
    already has handlers for ``ProviderConfirmedFailure`` and ``DeliveryUnknown``.
    """
    action = action_for(outcome)
    if action is DeliveryAction.UNKNOWN:
        raise delivery.DeliveryUnknown(outcome.reason or "unknown_outcome")
    if action is DeliveryAction.TERMINAL:
        receipt = outcome.receipt
        raise delivery.ProviderConfirmedFailure(
            receipt.provider if receipt is not None else "unknown",
            (receipt.post_id if receipt is not None else "") or "",
            outcome.error_class or "confirmed_failure",
        )
    return action


def from_exception(error: BaseException) -> PublishOutcome:
    """Translate a delivery exception back into an outcome.

    Used by code that still catches exceptions (the whole worker today) and
    needs to hand a typed result to newer callers.
    """
    if isinstance(error, delivery.DeliveryPending):
        return PublishOutcome.unknown("delivery_pending")
    if isinstance(error, delivery.DeliveryUnknown):
        return PublishOutcome.unknown(str(error) or "delivery_unknown")
    if isinstance(error, delivery.ProviderConfirmedFailure):
        # The exception carries its identity in `details`, not as attributes.
        details = getattr(error, "details", None) or {}
        receipt_id = str(details.get("receiptId") or "")
        provider = str(details.get("provider") or "unknown")
        receipt = Receipt(provider=provider, post_id=receipt_id) if receipt_id else None
        return PublishOutcome.failed("provider_confirmed_failure", receipt=receipt)
    if isinstance(error, delivery.LeaseLost):
        return PublishOutcome.failed("lease_lost", retry_safe=True)
    return PublishOutcome.unknown("delivery_exception:" + type(error).__name__)
