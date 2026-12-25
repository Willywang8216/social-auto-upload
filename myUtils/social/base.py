"""Shared vocabulary for the social inbox.

Every sender returns a :class:`SocialResult` or raises a :class:`SocialError`
subclass.  The distinction matters: ``unsupported`` and ``needs_human_agent``
are *correct* outcomes the operator must see, while a transport failure is an
error.  Mapping them onto exceptions here keeps the HTTP layer honest — a
platform that cannot send a DM answers 422 with a code, never a 200 that hides
a message nobody received.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

__all__ = [
    "SocialError",
    "Unsupported",
    "NeedsHumanAgent",
    "NeedsAppReview",
    "NotApproved",
    "RateLimited",
    "TransportError",
    "SocialResult",
    "SendRequest",
]


class SocialError(Exception):
    """Base class: a refusal we can explain to the caller."""

    code = "ERROR"
    http_status = 400

    def __init__(self, message: str = "", *, detail: Mapping[str, Any] | None = None) -> None:
        super().__init__(message or self.code)
        self.detail: dict[str, Any] = dict(detail or {})

    def to_dict(self) -> dict:
        return {"code": self.code, "msg": str(self), "detail": self.detail}


class Unsupported(SocialError):
    """The platform has no interface for this action.  Not retryable."""

    code = "UNSUPPORTED"
    http_status = 422


class NeedsHumanAgent(SocialError):
    """The messaging window closed; a human must reply or tag the message."""

    code = "NEEDS_HUMAN_AGENT"
    http_status = 422


class NeedsAppReview(SocialError):
    """The API exists but this deployment is not approved to use it yet."""

    code = "NEEDS_APP_REVIEW"
    http_status = 422


class NotApproved(SocialError):
    """Nothing is sent without an explicit, recorded approval."""

    code = "NOT_APPROVED"
    http_status = 403


class RateLimited(SocialError):
    """The per-account daily allowance is spent."""

    code = "RATE_LIMITED"
    http_status = 429

    def __init__(
        self,
        retry_after: int = 60,
        message: str = "",
        *,
        detail: Mapping[str, Any] | None = None,
    ) -> None:
        self.retry_after = max(1, int(retry_after))
        payload = dict(detail or {})
        payload.setdefault("retry_after", self.retry_after)
        super().__init__(message or "daily allowance spent", detail=payload)


class TransportError(SocialError):
    """The provider call itself failed."""

    code = "TRANSPORT_ERROR"
    http_status = 502


@dataclass(frozen=True, slots=True)
class SocialResult:
    ok: bool
    code: str
    platform: str
    detail: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "code": self.code,
            "platform": self.platform,
            "detail": self.detail,
        }


@dataclass(frozen=True, slots=True)
class SendRequest:
    """One outbound reply or DM, fully resolved before it reaches an adapter.

    ``credentials`` carries only the fields the adapter needs (never the whole
    account row) so a log line or an error payload cannot leak a token.
    """

    platform: str
    kind: str  # "reply" | "dm"
    target_id: str
    text: str
    credentials: Mapping[str, Any] = field(default_factory=dict)
    account_id: int | None = None
    thread_id: int | None = None
    idempotency_key: str | None = None
