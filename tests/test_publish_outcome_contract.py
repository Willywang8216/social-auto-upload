"""Contract tests for the publish outcome: if there is no receipt, it did not happen.

These tests pin down the invariants that keep the publish queue honest:

* POSTED always has a receipt.
* FAILED always names an error class.
* UNKNOWN is never retried automatically, which prevents duplicate posts.
* Legacy uploader values are never promoted to success without proof.
"""

from __future__ import annotations

from typing import Any

import pytest

from myUtils.publish_outcome_bridge import from_legacy_result, summarize
from sau_core.outcome import OutcomeState, PublishOutcome, Receipt

PROVIDER = "douyin"


def _receipt() -> Receipt:
    return Receipt(provider=PROVIDER, post_id="123", url="https://example.com/p/123")


# --- Receipt ---------------------------------------------------------------


def test_receipt_requires_provider() -> None:
    with pytest.raises(ValueError, match="provider must be a non-empty string"):
        Receipt(provider="", post_id="1")


def test_receipt_requires_id_or_url() -> None:
    with pytest.raises(ValueError, match="at least one of post_id or url"):
        Receipt(provider=PROVIDER)


def test_receipt_url_only_is_valid() -> None:
    receipt = Receipt(provider=PROVIDER, url="https://example.com/x")
    assert receipt.to_dict()["url"] == "https://example.com/x"


# --- Classmethods ------------------------------------------------------------


def test_posted_classmethod() -> None:
    outcome = PublishOutcome.posted(_receipt())
    assert outcome.state is OutcomeState.POSTED
    assert outcome.is_terminal_success
    assert not outcome.requires_human_review


def test_failed_classmethod() -> None:
    outcome = PublishOutcome.failed("RateLimited", retry_safe=True)
    assert outcome.state is OutcomeState.FAILED
    assert outcome.retry_safe is True
    assert not outcome.is_terminal_success


def test_failed_may_carry_receipt() -> None:
    outcome = PublishOutcome.failed("PostRemoved", receipt=_receipt())
    assert outcome.receipt is not None


def test_unknown_classmethod() -> None:
    outcome = PublishOutcome.unknown("timeout_after_submit")
    assert outcome.state is OutcomeState.UNKNOWN
    assert outcome.requires_human_review
    assert outcome.retry_safe is False


# --- __post_init__ violations ------------------------------------------------


def test_posted_without_receipt_rejected() -> None:
    with pytest.raises(ValueError, match="POSTED outcome requires a receipt"):
        PublishOutcome(state=OutcomeState.POSTED)


@pytest.mark.parametrize("error_class", [None, "", "   "])
def test_failed_without_error_class_rejected(error_class: str | None) -> None:
    with pytest.raises(ValueError, match="FAILED outcome requires a non-empty error_class"):
        PublishOutcome(state=OutcomeState.FAILED, error_class=error_class)


def test_unknown_without_reason_rejected() -> None:
    with pytest.raises(ValueError, match="UNKNOWN outcome requires a non-empty reason"):
        PublishOutcome.unknown("")


def test_unknown_never_retry_safe() -> None:
    with pytest.raises(ValueError, match="UNKNOWN outcome must not be retry_safe"):
        PublishOutcome(state=OutcomeState.UNKNOWN, reason="x", retry_safe=True)


@pytest.mark.parametrize("bad", [1, 0, "yes", None])
def test_retry_safe_rejects_non_bool(bad: Any) -> None:
    with pytest.raises(ValueError, match="retry_safe must be a bool"):
        PublishOutcome.failed("Err", retry_safe=bad)


def test_state_must_be_enum() -> None:
    with pytest.raises(ValueError, match="state must be an OutcomeState"):
        PublishOutcome(state="posted", receipt=_receipt())  # type: ignore[arg-type]


# --- Serialisation -----------------------------------------------------------


@pytest.mark.parametrize(
    "outcome",
    [
        PublishOutcome.posted(
            Receipt(provider=PROVIDER, post_id="9", raw={"k": "v"})
        ),
        PublishOutcome.failed("Boom", retry_safe=True),
        PublishOutcome.failed("Gone", receipt=_receipt()),
        PublishOutcome.unknown("pending"),
    ],
)
def test_round_trip(outcome: PublishOutcome) -> None:
    assert PublishOutcome.from_dict(outcome.to_dict()) == outcome


def test_from_dict_rejects_unknown_keys() -> None:
    data = PublishOutcome.unknown("x").to_dict()
    data["extra"] = 1
    with pytest.raises(ValueError, match="unknown keys"):
        PublishOutcome.from_dict(data)


def test_receipt_from_dict_rejects_unknown_keys() -> None:
    data = PublishOutcome.posted(_receipt()).to_dict()
    data["receipt"]["bogus"] = True
    with pytest.raises(ValueError, match="unknown keys"):
        PublishOutcome.from_dict(data)


def test_from_dict_rejects_bad_state() -> None:
    with pytest.raises(ValueError, match="invalid state"):
        PublishOutcome.from_dict({"state": "maybe"})


def test_from_dict_rejects_non_bool_retry_safe() -> None:
    with pytest.raises(ValueError, match="retry_safe must be a bool"):
        PublishOutcome.from_dict(
            {"state": "failed", "error_class": "E", "retry_safe": 1}
        )


# --- Legacy bridge -----------------------------------------------------------


def test_legacy_true_is_unknown_not_posted() -> None:
    outcome = from_legacy_result(True, provider=PROVIDER)
    assert outcome.state is OutcomeState.UNKNOWN
    assert outcome.reason == "legacy_bool_true_without_receipt"
    assert outcome.retry_safe is False


def test_legacy_false_is_failed() -> None:
    outcome = from_legacy_result(False, provider=PROVIDER)
    assert outcome.state is OutcomeState.FAILED
    assert outcome.error_class == "legacy_bool_false"
    assert outcome.retry_safe is False


def test_legacy_none_is_unknown() -> None:
    outcome = from_legacy_result(None, provider=PROVIDER)
    assert outcome.state is OutcomeState.UNKNOWN
    assert outcome.reason == "legacy_none_result"


@pytest.mark.parametrize("key", ["post_id", "id", "id_str", "video_id", "uri"])
def test_legacy_dict_with_id_is_posted(key: str) -> None:
    outcome = from_legacy_result({key: "abc"}, provider=PROVIDER)
    assert outcome.state is OutcomeState.POSTED
    assert outcome.receipt is not None
    assert outcome.receipt.post_id == "abc"
    assert outcome.receipt.provider == PROVIDER


def test_legacy_dict_url_only_is_posted() -> None:
    outcome = from_legacy_result({"url": "https://example.com/v/1"}, provider=PROVIDER)
    assert outcome.state is OutcomeState.POSTED
    assert outcome.receipt is not None
    assert outcome.receipt.post_id is None
    assert outcome.receipt.url == "https://example.com/v/1"


@pytest.mark.parametrize("key", ["error", "error_message"])
def test_legacy_dict_error_is_failed(key: str) -> None:
    outcome = from_legacy_result({key: "quota"}, provider=PROVIDER)
    assert outcome.state is OutcomeState.FAILED
    assert outcome.error_class == "legacy_error:quota"
    assert outcome.retry_safe is False


def test_legacy_dict_falsy_id_not_posted() -> None:
    outcome = from_legacy_result({"post_id": ""}, provider=PROVIDER)
    assert outcome.state is OutcomeState.UNKNOWN


@pytest.mark.parametrize(
    ("payload", "reason"),
    [
        ({"pending": True}, "pending"),
        ({"processing": True}, "processing"),
        ({"status": "pending"}, "pending"),
        ({"status": "requires_approval"}, "requires_approval"),
        ({"status": "unknown"}, "unknown"),
    ],
)
def test_legacy_dict_pending_is_unknown(payload: dict[str, Any], reason: str) -> None:
    outcome = from_legacy_result(payload, provider=PROVIDER)
    assert outcome.state is OutcomeState.UNKNOWN
    assert outcome.reason == reason
    assert outcome.retry_safe is False


def test_legacy_string_is_unrecognised() -> None:
    outcome = from_legacy_result("ok", provider=PROVIDER)
    assert outcome.state is OutcomeState.UNKNOWN
    assert outcome.reason == "legacy_unrecognised:str"


def test_legacy_timeout_exception_retry_safe() -> None:
    outcome = from_legacy_result(None, provider=PROVIDER, exception=TimeoutError("t"))
    assert outcome.state is OutcomeState.FAILED
    assert outcome.error_class == "TimeoutError"
    assert outcome.retry_safe is True


def test_legacy_connection_exception_retry_safe() -> None:
    outcome = from_legacy_result(
        None, provider=PROVIDER, exception=ConnectionResetError("r")
    )
    assert outcome.retry_safe is True


def test_legacy_value_error_not_retry_safe() -> None:
    outcome = from_legacy_result(True, provider=PROVIDER, exception=ValueError("v"))
    assert outcome.state is OutcomeState.FAILED
    assert outcome.error_class == "ValueError"
    assert outcome.retry_safe is False


# --- summarize ---------------------------------------------------------------


def test_summarize_counts() -> None:
    outcomes = [
        PublishOutcome.posted(_receipt()),
        PublishOutcome.posted(_receipt()),
        PublishOutcome.failed("Timeout", retry_safe=True),
        PublishOutcome.failed("Bad"),
        PublishOutcome.unknown("pending"),
    ]
    assert summarize(outcomes) == {
        "posted": 2,
        "failed": 2,
        "unknown": 1,
        "retry_safe_failures": 1,
    }


def test_summarize_empty() -> None:
    assert summarize([]) == {
        "posted": 0,
        "failed": 0,
        "unknown": 0,
        "retry_safe_failures": 0,
    }
