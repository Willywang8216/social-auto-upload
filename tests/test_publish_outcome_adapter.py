"""PublishOutcome must speak the delivery layer's language, not a second one.

The review found the tree already carries a four-outcome delivery model
(confirmed / retry-safe / confirmed-failure / unknown). WP2 adds a typed
outcome; this adapter is the single translation point, so there is still only
one state machine.
"""

from __future__ import annotations

import pytest

from myUtils import delivery
from myUtils.publish_outcome_adapter import (
    DeliveryAction,
    action_for,
    from_exception,
    raise_for,
)
from sau_core.outcome import PublishOutcome, Receipt


def _posted() -> PublishOutcome:
    return PublishOutcome.posted(Receipt(provider="x", post_id="123"))


def test_posted_maps_to_confirmed():
    assert action_for(_posted()) is DeliveryAction.CONFIRMED
    assert raise_for(_posted()) is DeliveryAction.CONFIRMED


def test_retry_safe_failure_maps_to_retry_safe():
    outcome = PublishOutcome.failed("transport", retry_safe=True)
    assert action_for(outcome) is DeliveryAction.RETRY_SAFE
    assert raise_for(outcome) is DeliveryAction.RETRY_SAFE


def test_terminal_failure_raises_provider_confirmed_failure():
    outcome = PublishOutcome.failed("policy", receipt=Receipt(provider="threads", post_id="p1"))
    with pytest.raises(delivery.ProviderConfirmedFailure) as excinfo:
        raise_for(outcome)
    assert excinfo.value.details["provider"] == "threads"
    assert excinfo.value.details["receiptId"] == "p1"
    assert excinfo.value.details["retrySafe"] is False


def test_terminal_failure_without_receipt_still_raises():
    with pytest.raises(delivery.ProviderConfirmedFailure):
        raise_for(PublishOutcome.failed("policy"))


def test_unknown_raises_delivery_unknown_with_the_reason():
    with pytest.raises(delivery.DeliveryUnknown) as excinfo:
        raise_for(PublishOutcome.unknown("sociamonials returned requires_approval"))
    assert "requires_approval" in str(excinfo.value)


def test_pending_exception_becomes_unknown():
    outcome = from_exception(delivery.DeliveryPending("still uploading"))
    assert outcome.state.value == "unknown"
    assert outcome.reason == "delivery_pending"


def test_delivery_unknown_keeps_its_message():
    outcome = from_exception(delivery.DeliveryUnknown("receipt not readable"))
    assert outcome.reason == "receipt not readable"
    assert outcome.retry_safe is False


def test_confirmed_failure_becomes_terminal_with_receipt():
    error = delivery.ProviderConfirmedFailure("x", "999", "media rejected")
    outcome = from_exception(error)
    assert outcome.state.value == "failed"
    assert outcome.retry_safe is False
    assert outcome.receipt is not None and outcome.receipt.post_id == "999"


def test_confirmed_failure_without_id_has_no_receipt():
    outcome = from_exception(delivery.ProviderConfirmedFailure("x", "", "media rejected"))
    assert outcome.receipt is None


def test_lease_lost_is_retry_safe():
    outcome = from_exception(delivery.LeaseLost("stolen"))
    assert outcome.retry_safe is True
    assert outcome.error_class == "lease_lost"


def test_unknown_exception_is_unknown_not_success():
    outcome = from_exception(RuntimeError("boom"))
    assert outcome.state.value == "unknown"
    assert outcome.requires_human_review is True


@pytest.mark.parametrize(
    "outcome,action",
    [
        (_posted(), DeliveryAction.CONFIRMED),
        (PublishOutcome.failed("a", retry_safe=True), DeliveryAction.RETRY_SAFE),
        (PublishOutcome.failed("a"), DeliveryAction.TERMINAL),
        (PublishOutcome.unknown("a"), DeliveryAction.UNKNOWN),
    ],
)
def test_every_outcome_has_exactly_one_action(outcome, action):
    assert action_for(outcome) is action
