"""One entry point that decides whether a target may be queued at all.

The review found the NSFW decision implemented in three places, the queue
horizon enforced nowhere, and the "is the campaign ready" question answered by
whoever happened to be writing a row. This module composes those three answers
into one typed decision so the answer cannot differ per call site.

Pure functions: no database, no clock of its own (``now`` is injectable), so
every rule is testable without a fixture.

Wiring this into the enqueue path is a separate change: today the worker still
calls the individual predicates. The decision type is the contract those call
sites should converge on.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from myUtils import content_rating
from myUtils.jobs import NSFW_RESTRICTED_PLATFORMS
from sau_core import contract

#: Reason codes, aligned with ``myUtils.terminal.REASON_POLICIES`` so a rejection
#: can be written straight into ``fail_to_review``.
NSFW_BLOCKED = "policy"
CAMPAIGN_NOT_READY = "campaign_not_ready"
HORIZON_EXCEEDED = "horizon_exceeded"
SCHEDULE_MISSING = "schedule_missing"
SCHEDULE_STALE = "schedule_stale"

#: How far in the past a schedule may be before it is treated as stale rather
#: than merely late. A late target is normal; a target from last month is a bug.
STALE_SCHEDULE_HOURS = 24


@dataclass(frozen=True)
class Admission:
    """The verdict for one prospective target."""

    accepted: bool
    reason_code: str | None = None
    detail: str = ""

    def as_reason(self) -> tuple[str, str] | None:
        """``(reason_code, detail)`` for the terminal writer, or None if accepted."""
        if self.accepted:
            return None
        return (self.reason_code or "unclassified", self.detail)


def is_nsfw_blocked(platform: str, rating: str | None) -> bool:
    """An explicit ``sfw`` is the only rating allowed on a restricted platform."""
    if str(platform or "").strip().lower() not in NSFW_RESTRICTED_PLATFORMS:
        return False
    return str(rating or "").strip().lower() != content_rating.RATING_SFW


def evaluate(
    *,
    platform: str,
    rating: str | None,
    campaign_status: str | None,
    schedule_at: datetime | str | None,
    now: datetime | None = None,
) -> Admission:
    """Decide whether this target may enter the queue.

    Order matters: content safety first, because sending an explicit post to a
    platform that forbids it is the only failure here that cannot be undone.
    """
    moment = now if now is not None else datetime.now(timezone.utc)

    if is_nsfw_blocked(platform, rating):
        return Admission(False, NSFW_BLOCKED,
                         f"rating {rating!r} is not allowed on {platform!r}")

    status = str(campaign_status or "").strip().lower()
    if status in contract.BLOCKED_CAMPAIGN_STATES:
        return Admission(False, CAMPAIGN_NOT_READY,
                         f"campaign is {status!r}; its media may not exist yet")

    if schedule_at is None:
        return Admission(False, SCHEDULE_MISSING, "no schedule_at on the target")

    if not contract.within_horizon(schedule_at, moment):
        deliverable = contract.as_utc(schedule_at) - contract.as_utc(moment)
        return Admission(False, HORIZON_EXCEEDED,
                         f"scheduled {deliverable.days} days out; horizon is "
                         f"{contract.QUEUE_HORIZON_DAYS} days")

    age = contract.as_utc(moment) - contract.as_utc(schedule_at)
    if age.total_seconds() > STALE_SCHEDULE_HOURS * 3600:
        return Admission(False, SCHEDULE_STALE,
                         f"scheduled {age.days} days ago; that is not a late target, "
                         f"that is a stuck one")

    return Admission(True)
