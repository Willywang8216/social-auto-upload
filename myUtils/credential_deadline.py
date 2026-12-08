"""When does this credential actually die, and has its health *changed*?

Two things the December audit found missing:

1. **The deadline ignored the refresh token.** ``refreshTokenExpiresAt`` was not
   part of any deadline calculation, so the worker kept believing a credential
   that had seven days to live was healthy for as long as its access token
   lasted. The five-day outage on 2026-12-03 was a refresh token dying while
   every screen said ok.

2. **Health was a level, not an edge.** The canary wrote its status on every
   poll, so "failed" repeated forever and "recovered" never produced an alert.
   An operator needs the transition, not the level.

Both are pure computations, which is why they live here: no network, no clock,
no database. ``credential_health`` keeps the polling; this module owns the two
decisions.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from sau_core import contract

#: Refresh this long before the real expiry, so a refreshed token is not already
#: stale when it is written back.
DEFAULT_SKEW = timedelta(minutes=5)

#: The states the canary may report.
STATUS_OK = "ok"
STATUS_DEGRADED = "degraded"
STATUS_FAILED = "failed"
STATUS_UNKNOWN = "unknown"
STATUSES = (STATUS_OK, STATUS_DEGRADED, STATUS_FAILED, STATUS_UNKNOWN)

#: A transition into one of these is worth waking someone for.
ALERTING_STATES = frozenset({STATUS_FAILED})


def deadline_for(
    access_expires_at=None,
    refresh_expires_at=None,
    *,
    skew: timedelta = DEFAULT_SKEW,
) -> datetime | None:
    """The moment this credential must be treated as dead.

    The earlier of the two expiries, minus ``skew``. ``None`` means "no expiry
    known" and is deliberately *not* treated as "never expires": the caller must
    decide, and :func:`needs_attention` reports it.
    """
    candidates = []
    for value in (access_expires_at, refresh_expires_at):
        if value is None or value == "":
            continue
        candidates.append(contract.as_utc(value))
    if not candidates:
        return None
    return min(candidates) - skew


def is_expired(deadline: datetime | None, now: datetime) -> bool:
    """True when the deadline has passed (an unknown deadline is not expired)."""
    if deadline is None:
        return False
    return contract.as_utc(now) >= contract.as_utc(deadline)


def expires_within(deadline: datetime | None, now: datetime, window: timedelta) -> bool:
    """True when the deadline falls inside ``window`` (used for T-48h warnings)."""
    if deadline is None:
        return False
    return contract.as_utc(deadline) <= contract.as_utc(now) + window


@dataclass(frozen=True)
class Transition:
    """What changed between two canary observations."""

    changed: bool
    alert: bool
    reason: str


def transition(previous: str | None, current: str) -> Transition:
    """Compare two canary states.

    Alerts fire on the edge into a failing state and on recovery, never on a
    repeated observation of the same state. An unknown previous state is not a
    transition: the first poll of a process must not page anyone.
    """
    before = (previous or "").strip().lower()
    after = (current or "").strip().lower()
    if after not in STATUSES:
        raise ValueError(f"unknown credential status: {current!r}")
    if before == "" or before not in STATUSES:
        return Transition(False, False, f"initial:{after}")
    if before == after:
        return Transition(False, False, f"steady:{after}")
    if after in ALERTING_STATES:
        return Transition(True, True, f"{before}->{after}")
    if before in ALERTING_STATES:
        return Transition(True, True, f"recovered:{before}->{after}")
    return Transition(True, False, f"{before}->{after}")


def needs_attention(deadline: datetime | None, now: datetime) -> bool:
    """A credential with no known expiry is a defect, not a non-event."""
    return deadline is None or is_expired(deadline, now)
