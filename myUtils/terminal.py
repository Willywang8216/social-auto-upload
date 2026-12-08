"""Single terminal-failure funnel for publish targets.

Why this module exists
----------------------
Production had 857 of 861 review campaigns with no reason recorded in
``last_error``. A campaign could enter ``needs_review`` and nobody could tell
why, so the backlog was never worked (SAU-LAYOUT invariant #2). Every target
write already funnelled through ``jobs._write_target_state``; what was missing
was a refusal to write a review state without a reason.

``require_failure_reason`` is that refusal. It raises a plain ``ValueError``
subclass, so a missing reason becomes a loud failure at the write site instead
of a row an operator finds weeks later.

This module is stdlib-only on purpose: the queue writer imports it on the hot
path and must never pull a third-party dependency in.
"""

from __future__ import annotations

from dataclasses import dataclass

#: States that mean "a human has to look at this". They must carry a reason.
REVIEW_STATES: frozenset[str] = frozenset({"needs_review", "blocked"})

#: Terminal failure states, including the review states above.
TERMINAL_FAILURE_STATES: frozenset[str] = REVIEW_STATES | {"failed"}

UNCLASSIFIED = "unclassified"
MAX_REASON_LENGTH = 2000


class MissingFailureReason(ValueError):
    """Raised when a terminal failure is about to be written without a reason."""


@dataclass(frozen=True)
class ReasonPolicy:
    """How one failure category behaves: who owns it, and whether retrying helps."""

    code: str
    owner: str
    retry_safe: bool
    alert: bool = True
    requires_operator: bool = False


REASON_POLICIES: dict[str, ReasonPolicy] = {
    "auth": ReasonPolicy("auth", "credential", retry_safe=False, requires_operator=True),
    "credential": ReasonPolicy("credential", "credential", retry_safe=False, requires_operator=True),
    "quota": ReasonPolicy("quota", "platform", retry_safe=True, alert=False),
    "rate_limit": ReasonPolicy("rate_limit", "platform", retry_safe=True, alert=False),
    "transport": ReasonPolicy("transport", "platform", retry_safe=True),
    "media": ReasonPolicy("media", "media", retry_safe=False),
    "media_missing": ReasonPolicy("media_missing", "media", retry_safe=False),
    "configuration": ReasonPolicy("configuration", "operator", retry_safe=False, requires_operator=True),
    "policy": ReasonPolicy("policy", "platform", retry_safe=False),
    "duplicate": ReasonPolicy("duplicate", "queue", retry_safe=False, alert=False),
    "submission_unknown": ReasonPolicy("submission_unknown", "platform", retry_safe=False, requires_operator=True),
}

FALLBACK_POLICY = ReasonPolicy(UNCLASSIFIED, "queue", retry_safe=False, requires_operator=True)


def policy_for(code: str | None) -> ReasonPolicy:
    """Return the policy for ``code``, falling back to the unclassified policy."""
    key = normalize_category(code)
    return REASON_POLICIES.get(key, FALLBACK_POLICY)


def normalize_category(raw: object) -> str:
    """Collapse ``prerequisite_auth`` / ``provider_quota`` style categories.

    The tree grew several prefixes for the same cause (``prerequisite_``,
    ``provider_``, none at all). Normalising here means ``policy_for`` works for
    every spelling without a second lookup table.
    """
    text = str(raw or "").strip().lower()
    for prefix in ("prerequisite_", "provider_"):
        if text.startswith(prefix):
            text = text[len(prefix):]
    return text


def _clean(value: object) -> str:
    if value is None:
        return ""
    return str(value).strip()[:MAX_REASON_LENGTH]


def require_failure_reason(
    status: str, *, error: object = None, error_category: object = None
) -> tuple[str | None, str | None]:
    """Return ``(error, error_category)`` or raise when a reason is missing.

    ``needs_review`` and ``blocked`` are operator-facing: they always need a
    machine category (``error_category``) or a human text (``error``). A bare
    category is enough, because the category is the reason.

    Returns the values to persist, so the caller never writes a NULL reason.
    """
    if status not in TERMINAL_FAILURE_STATES:
        return (error, error_category)

    text = _clean(error)
    category = normalize_category(error_category)

    if category:
        return (text or category, category)
    if text:
        return (text, UNCLASSIFIED)
    raise MissingFailureReason(
        "refusing to write " + repr(status) + " without a reason: pass "
        "error_category= or error= (SAU-LAYOUT invariant #2)"
    )
