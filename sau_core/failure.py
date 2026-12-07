"""What a failure means to the person who has to deal with it.

``myUtils/failure_classification`` answers a machine question: can the system
retry this, or must it stop (transient / recoverable / permanent). That is a
retry decision, not an instruction.

This module answers the human question: *whose* problem is it and *what do I do
next*. It maps the ``error_category`` values the queue actually stores onto a
stable code, an owner and one imperative sentence.

It deliberately does **not** re-classify anything. If it started deciding
retryability there would be two opinions about the same failure, which is how
this codebase collected most of its scars. Categories it has never seen fall
through to an explicit "unclassified" guidance rather than being guessed at.

Only categories observed in production are listed, plus the two structural ones
(generic failure, unknown). Adding a category here is a deliberate act: it means
someone has decided what an operator should do about it.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

__all__ = ["Guidance", "GUIDANCE", "UNCLASSIFIED", "guidance", "known_categories"]

#: Who has to act. ``system`` means no human action is required.
SYSTEM = "system"
OPERATOR = "operator"
PROVIDER = "provider"


@dataclass(frozen=True)
class Guidance:
    code: str
    owner: str
    next_action: str


UNCLASSIFIED = Guidance(
    "unclassified",
    OPERATOR,
    "Read last_error for this row and decide whether it is retryable, a provider "
    "problem, or a configuration problem; then add it to sau_core.failure.",
)

GUIDANCE: dict[str, Guidance] = {
    "prerequisite_exhausted": Guidance(
        "prerequisite_exhausted",
        OPERATOR,
        "The retry budget for this prerequisite is spent: supply the missing input "
        "(media, capacity or a new recovery generation) or cancel the target.",
    ),
    "prerequisite_capacity": Guidance(
        "prerequisite_capacity",
        SYSTEM,
        "Waiting for storage or provider capacity; it clears on its own. Investigate "
        "only if the age exceeds a day.",
    ),
    "prerequisite_configuration": Guidance(
        "prerequisite_configuration",
        OPERATOR,
        "The account or profile is missing configuration this platform needs. Fix the "
        "account settings, then resubmit.",
    ),
    "prerequisite_identity": Guidance(
        "prerequisite_identity",
        OPERATOR,
        "The stored credential no longer proves the account's identity. Reconnect the "
        "account; do not retry the target first.",
    ),
    "prerequisite_explicit_recovery_required": Guidance(
        "prerequisite_explicit_recovery_required",
        OPERATOR,
        "A prior attempt left evidence that must be reconciled deliberately. Confirm on "
        "the provider what was delivered before any retry.",
    ),
    "provider_media_mismatch": Guidance(
        "provider_media_mismatch",
        PROVIDER,
        "The provider refused the bytes after we handed them over intact. Check the "
        "provider for the post; if absent, cancel or re-export at an accepted size.",
    ),
    "provider_quota": Guidance(
        "provider_quota",
        SYSTEM,
        "Provider rate or daily limit reached; it resets. Retry later without changing "
        "the target.",
    ),
    "prerequisite_auth": Guidance(
        "prerequisite_auth",
        OPERATOR,
        "The stored credential was rejected by the provider. Re-authorise it (or replace "
        "the rclone config), then let the queue retry; do not retry the target first.",
    ),
    "prerequisite_transport": Guidance(
        "prerequisite_transport",
        SYSTEM,
        "The media source could not be reached. It usually clears on its own; investigate "
        "only if the same scope keeps failing for more than an hour.",
    ),
    "prerequisite_verification": Guidance(
        "prerequisite_verification",
        OPERATOR,
        "The checksum evidence for this media is missing or disagrees. Re-verify the "
        "artifact (scripts/verify_pipeline_integrity.py) before retrying.",
    ),
    "prerequisite_missing": Guidance(
        "prerequisite_missing",
        OPERATOR,
        "The source file no longer exists. Restore it or re-prepare the campaign; retrying "
        "cannot help.",
    ),
    "prerequisite_integrity": Guidance(
        "prerequisite_integrity",
        OPERATOR,
        "The stored bytes do not match the approved checksum. Re-prepare the media; do not "
        "publish the current artifact.",
    ),
    "campaign_not_ready": Guidance(
        "campaign_not_ready",
        OPERATOR,
        "The campaign is needs_review/cancelled/failed, so this target can never be claimed. "
        "Fix or re-prepare the campaign; the target itself will not be retried.",
    ),
    "prerequisite_quota": Guidance(
        "prerequisite_quota",
        SYSTEM,
        "A provider or storage quota is reached. It resets on its own; a later retry is the "
        "correct action.",
    ),
}


def guidance(category: Any) -> Guidance:
    """Guidance for a stored ``error_category``; never raises, never guesses."""
    if category is None:
        return UNCLASSIFIED
    return GUIDANCE.get(str(category).strip().lower(), UNCLASSIFIED)


def known_categories() -> tuple[str, ...]:
    return tuple(sorted(GUIDANCE))
