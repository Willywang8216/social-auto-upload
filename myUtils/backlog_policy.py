"""What to do with targets that are already in the queue.

Admission control stops new targets from being scheduled beyond the horizon. It
does nothing for the ones already there: production carried 2,729 pending
targets, 2,378 of them more than 14 days out, and 121 rows blocked on a
prerequisite that can never be rebuilt. Leaving those as ``pending`` means the
claim clause keeps trying to work a backlog whose media, tokens and platform
rules have expired (SAU-LAYOUT invariants #3 and #4).

This module is the decision half of ``queue_doctor``: given the facts about one
row, say what should happen to it. It is pure, so the policy can be tested
without a database and the migration can be dry-run before it is applied.

The actions are deliberately three, not five:
  * ``KEEP``   — inside the horizon, nothing to do.
  * ``DEFER``  — beyond the horizon: keep the intent, move the date. Never
                 silently cancel content the operator asked for.
  * ``CANCEL`` — the row cannot be published as-is (no schedule, or so stale
                 that its inputs are gone). Settle it with a reason so the
                 backlog stops growing.
  * ``REVIEW`` — the campaign is not ready; a human has to decide.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum

from sau_core import contract

#: A schedule older than this is not "late", it is abandoned.
STALE_SCHEDULE_DAYS = 30

HORIZON_EXCEEDED = "horizon_exceeded"
SCHEDULE_MISSING = "schedule_missing"
SCHEDULE_STALE = "schedule_stale"
CAMPAIGN_NOT_READY = "campaign_not_ready"


class BacklogAction(str, Enum):
    KEEP = "keep"
    DEFER = "defer"
    CANCEL = "cancel"
    REVIEW = "review"


@dataclass(frozen=True)
class BacklogItem:
    target_id: int
    action: BacklogAction
    reason_code: str = ""
    detail: str = ""

    @property
    def changes_anything(self) -> bool:
        return self.action is not BacklogAction.KEEP


def classify(
    *,
    target_id: int,
    schedule_at: datetime | str | None,
    now: datetime | None = None,
    campaign_status: str | None = None,
    stale_days: int = STALE_SCHEDULE_DAYS,
) -> BacklogItem:
    """Decide what should happen to one queued target.

    Order matters: a campaign that is not ready dominates the schedule, because
    re-laying the date would only hide the real problem.
    """
    moment = now if now is not None else datetime.now(timezone.utc)

    status = str(campaign_status or "").strip().lower()
    if status in contract.BLOCKED_CAMPAIGN_STATES:
        return BacklogItem(target_id, BacklogAction.REVIEW, CAMPAIGN_NOT_READY,
                           f"campaign is {status!r}")

    if schedule_at is None:
        return BacklogItem(target_id, BacklogAction.CANCEL, SCHEDULE_MISSING,
                           "target has no schedule and can never come due")

    scheduled = contract.as_utc(schedule_at)
    now_utc = contract.as_utc(moment)
    age = now_utc - scheduled

    if age > timedelta(days=stale_days):
        return BacklogItem(target_id, BacklogAction.CANCEL, SCHEDULE_STALE,
                           f"scheduled {age.days} days ago")

    if not contract.within_horizon(scheduled, now_utc):
        ahead = scheduled - now_utc
        return BacklogItem(target_id, BacklogAction.DEFER, HORIZON_EXCEEDED,
                           f"scheduled {ahead.days} days out")

    return BacklogItem(target_id, BacklogAction.KEEP)


def summarise(items) -> dict[str, int]:
    """Count actions, for a dry run before anything is written."""
    counts = {action.value: 0 for action in BacklogAction}
    for item in items:
        counts[item.action.value] += 1
    return counts
