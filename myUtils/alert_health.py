"""Is the thing that raises alerts still working?

The review's biggest surprise was that the alert chain itself was the silent
part: the outbox retried forever, nothing watched it, and the only symptom of a
dead deliverer was that nobody heard anything. A gate that can shout is useless
if the shouting path is deaf.

There is no external uptime check for an outbox, so the health has to come from
the rows it holds. This module turns those rows into three facts an operator can
scrape:

* ``pending`` rows older than a bound means the flusher is not running;
* any ``dead`` row means an alert was given up on and nobody was told;
* ``oldest_pending_age`` is the freshness of the whole chain.

It is pure: pass rows and a clock, get a verdict. No database, no scheduler.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sau_core import contract

#: A pending alert older than this means the flusher stopped running.
STALE_PENDING = timedelta(minutes=60)

OK = "ok"
ALERTS_STUCK = "alerts_stuck"
ALERTS_DEAD = "alerts_dead"


@dataclass(frozen=True)
class AlertHealth:
    ok: bool
    reason_code: str = OK
    pending: int = 0
    dead: int = 0
    oldest_pending_age: timedelta | None = None

    def as_dict(self) -> dict:
        return {
            "ok": self.ok,
            "reason_code": self.reason_code,
            "pending": self.pending,
            "dead": self.dead,
            "oldest_pending_seconds": (
                int(self.oldest_pending_age.total_seconds())
                if self.oldest_pending_age is not None else None
            ),
        }


def _state(row) -> str:
    try:
        return str(row["state"] or "").strip().lower()
    except (KeyError, IndexError, TypeError):
        return ""


def _created(row):
    try:
        return row["created_at"]
    except (KeyError, IndexError, TypeError):
        return None


def assess(rows, *, now: datetime | None = None,
           stale_after: timedelta = STALE_PENDING) -> AlertHealth:
    """Summarise the outbox. Dead wins over stuck: both are failures, one is final."""
    moment = now if now is not None else datetime.now(timezone.utc)
    pending = 0
    dead = 0
    oldest: timedelta | None = None

    for row in rows:
        state = _state(row)
        if state == "dead":
            dead += 1
            continue
        if state != "pending":
            continue
        pending += 1
        created = _created(row)
        if created in (None, ""):
            continue
        age = contract.as_utc(moment) - contract.as_utc(created)
        if age < timedelta(0):
            age = timedelta(0)
        if oldest is None or age > oldest:
            oldest = age

    if dead:
        return AlertHealth(False, ALERTS_DEAD, pending, dead, oldest)
    if oldest is not None and oldest > stale_after:
        return AlertHealth(False, ALERTS_STUCK, pending, dead, oldest)
    return AlertHealth(True, OK, pending, dead, oldest)
