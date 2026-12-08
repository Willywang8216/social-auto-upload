"""Publish-result contract for every SAU platform adapter.

The rule is: if there is no receipt, it did not happen. Legacy uploaders
returned bare booleans, so a post that never went live could still be
reported as "posted". This module makes that impossible to express:

* POSTED always carries a Receipt (a post id or URL from the provider).
* FAILED always names an error class and says explicitly whether a retry
  is safe.
* UNKNOWN is for ambiguous results. It always needs a human to review it
  and is never retried automatically, because a blind retry can publish a
  duplicate.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Mapping

__all__ = ["OutcomeState", "Receipt", "PublishOutcome", "OutcomeContractError"]


class OutcomeContractError(Exception):
    """Raised when an adapter breaks the publish-outcome contract at runtime."""


class OutcomeState(str, Enum):
    POSTED = "posted"
    FAILED = "failed"
    UNKNOWN = "unknown"


_RECEIPT_KEYS: frozenset[str] = frozenset({"provider", "post_id", "url", "raw"})
_OUTCOME_KEYS: frozenset[str] = frozenset(
    {"state", "receipt", "retry_safe", "error_class", "reason"}
)


def _opt_str(value: object, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a str or None, got {type(value).__name__}")
    return value


@dataclass(frozen=True)
class Receipt:
    """Provider-issued proof that a post exists."""

    provider: str
    post_id: str | None = None
    url: str | None = None
    raw: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.provider, str) or not self.provider.strip():
            raise ValueError("Receipt.provider must be a non-empty string")
        _opt_str(self.post_id, "Receipt.post_id")
        _opt_str(self.url, "Receipt.url")
        if not self.post_id and not self.url:
            raise ValueError("Receipt requires at least one of post_id or url")
        if self.raw is not None and not isinstance(self.raw, Mapping):
            raise ValueError("Receipt.raw must be a Mapping or None")

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "post_id": self.post_id,
            "url": self.url,
            "raw": dict(self.raw) if self.raw is not None else None,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Receipt:
        if not isinstance(data, Mapping):
            raise ValueError("Receipt.from_dict expects a mapping")
        unknown = set(data) - _RECEIPT_KEYS
        if unknown:
            raise ValueError(f"Receipt.from_dict got unknown keys: {sorted(unknown)}")
        if "provider" not in data:
            raise ValueError("Receipt.from_dict missing required key: provider")
        return cls(
            provider=data["provider"],
            post_id=data.get("post_id"),
            url=data.get("url"),
            raw=data.get("raw"),
        )


@dataclass(frozen=True)
class PublishOutcome:
    """The only value a publish adapter may return."""

    state: OutcomeState
    receipt: Receipt | None = None
    retry_safe: bool = False
    error_class: str | None = None
    reason: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.state, OutcomeState):
            raise ValueError(
                f"state must be an OutcomeState, got {type(self.state).__name__}"
            )
        if type(self.retry_safe) is not bool:
            raise ValueError(
                f"retry_safe must be a bool, got {type(self.retry_safe).__name__}"
            )
        if self.receipt is not None and not isinstance(self.receipt, Receipt):
            raise ValueError("receipt must be a Receipt or None")
        if not isinstance(self.reason, str):
            raise ValueError("reason must be a str")
        _opt_str(self.error_class, "error_class")

        if self.state is OutcomeState.POSTED:
            if self.receipt is None:
                raise ValueError("POSTED outcome requires a receipt")
        elif self.state is OutcomeState.FAILED:
            if not self.error_class or not self.error_class.strip():
                raise ValueError("FAILED outcome requires a non-empty error_class")
        else:  # UNKNOWN
            if not self.reason.strip():
                raise ValueError("UNKNOWN outcome requires a non-empty reason")
            if self.retry_safe:
                raise ValueError("UNKNOWN outcome must not be retry_safe")

    @classmethod
    def posted(cls, receipt: Receipt) -> PublishOutcome:
        return cls(state=OutcomeState.POSTED, receipt=receipt)

    @classmethod
    def failed(
        cls,
        error_class: str,
        *,
        retry_safe: bool = False,
        receipt: Receipt | None = None,
    ) -> PublishOutcome:
        return cls(
            state=OutcomeState.FAILED,
            error_class=error_class,
            retry_safe=retry_safe,
            receipt=receipt,
        )

    @classmethod
    def unknown(cls, reason: str, *, receipt: Receipt | None = None) -> PublishOutcome:
        return cls(state=OutcomeState.UNKNOWN, reason=reason, receipt=receipt)

    @property
    def is_terminal_success(self) -> bool:
        return self.state is OutcomeState.POSTED

    @property
    def requires_human_review(self) -> bool:
        return self.state is OutcomeState.UNKNOWN

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state.value,
            "receipt": self.receipt.to_dict() if self.receipt is not None else None,
            "retry_safe": self.retry_safe,
            "error_class": self.error_class,
            "reason": self.reason,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PublishOutcome:
        if not isinstance(data, Mapping):
            raise ValueError("PublishOutcome.from_dict expects a mapping")
        unknown = set(data) - _OUTCOME_KEYS
        if unknown:
            raise ValueError(
                f"PublishOutcome.from_dict got unknown keys: {sorted(unknown)}"
            )
        if "state" not in data:
            raise ValueError("PublishOutcome.from_dict missing required key: state")
        try:
            state = OutcomeState(data["state"])
        except ValueError as exc:
            raise ValueError(f"invalid state: {data['state']!r}") from exc
        raw_receipt = data.get("receipt")
        receipt = Receipt.from_dict(raw_receipt) if raw_receipt is not None else None
        return cls(
            state=state,
            receipt=receipt,
            retry_safe=data.get("retry_safe", False),
            error_class=data.get("error_class"),
            reason=data.get("reason", ""),
        )
