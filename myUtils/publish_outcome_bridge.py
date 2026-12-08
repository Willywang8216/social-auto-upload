"""Bridge from legacy uploader return values to PublishOutcome.

Legacy adapters return bools, dicts, None, strings, or raise. This module
maps those values onto the receipt-based contract without changing the
adapters. A bare ``True`` has no receipt, so it maps to UNKNOWN, not
POSTED: if there is no receipt, it did not happen.

This module depends only on the stdlib and sau_core.outcome.
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping

from sau_core.outcome import OutcomeState, PublishOutcome, Receipt

__all__ = ["from_legacy_result", "summarize"]

_ID_KEYS: tuple[str, ...] = ("post_id", "id", "id_str", "video_id", "uri")
_UNKNOWN_STATUSES: frozenset[str] = frozenset(
    {"pending", "processing", "unknown", "requires_approval"}
)
_RETRY_SAFE_EXC: tuple[type[BaseException], ...] = (TimeoutError, ConnectionError)


def _receipt_from_dict(result: Mapping[str, Any], provider: str) -> Receipt | None:
    post_id: str | None = None
    for key in _ID_KEYS:
        value = result.get(key)
        if value:
            post_id = str(value)
            break
    url_value = result.get("url")
    url = str(url_value) if url_value else None
    if post_id is None and url is None:
        return None
    return Receipt(provider=provider, post_id=post_id, url=url, raw=dict(result))


def _from_dict(result: Mapping[str, Any], provider: str) -> PublishOutcome:
    receipt = _receipt_from_dict(result, provider)
    error = result.get("error") or result.get("error_message")
    if error:
        return PublishOutcome.failed(
            f"legacy_error:{error}", retry_safe=False, receipt=receipt
        )
    if receipt is not None:
        return PublishOutcome.posted(receipt)
    for flag in ("pending", "processing"):
        if result.get(flag):
            return PublishOutcome.unknown(flag)
    status = result.get("status")
    if isinstance(status, str) and status.lower() in _UNKNOWN_STATUSES:
        return PublishOutcome.unknown(status.lower())
    return PublishOutcome.unknown("legacy_unrecognised:dict")


def from_legacy_result(
    result: object,
    *,
    provider: str,
    exception: BaseException | None = None,
) -> PublishOutcome:
    """Map a legacy uploader result (or the exception it raised) to an outcome."""
    if exception is not None:
        return PublishOutcome.failed(
            type(exception).__name__,
            retry_safe=isinstance(exception, _RETRY_SAFE_EXC),
        )
    if result is True:
        return PublishOutcome.unknown("legacy_bool_true_without_receipt")
    if result is False:
        return PublishOutcome.failed("legacy_bool_false", retry_safe=False)
    if result is None:
        return PublishOutcome.unknown("legacy_none_result")
    if isinstance(result, Mapping):
        return _from_dict(result, provider)
    return PublishOutcome.unknown(f"legacy_unrecognised:{type(result).__name__}")


def summarize(outcomes: Iterable[PublishOutcome]) -> dict[str, int]:
    """Count outcomes by state, plus failures that are safe to retry."""
    counts: dict[str, int] = {
        "posted": 0,
        "failed": 0,
        "unknown": 0,
        "retry_safe_failures": 0,
    }
    for outcome in outcomes:
        counts[outcome.state.value] += 1
        if outcome.state is OutcomeState.FAILED and outcome.retry_safe:
            counts["retry_safe_failures"] += 1
    return counts
