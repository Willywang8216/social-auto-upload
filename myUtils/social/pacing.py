"""Per-account daily allowances for replies and DMs.

A rate limit that lives in three places is a rate limit that will be exceeded on
the day they disagree.  The caps are read here, counted by
:func:`myUtils.social.store.sent_today`, and enforced by
:func:`myUtils.social.approval.dispatch`; the API only translates the refusal.

Defaults are deliberately conservative: 20 DMs per account per day is enough for
a real conversation and small enough that a mistake is not a ban.
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from typing import Mapping

from myUtils.social.base import RateLimited

__all__ = [
    "KIND_DM",
    "KIND_REPLY",
    "DEFAULT_CAPS",
    "daily_cap",
    "remaining",
    "check_capacity",
    "retry_after_seconds",
]

KIND_DM = "dm"
KIND_REPLY = "reply"

DEFAULT_CAPS: dict[str, int] = {KIND_DM: 20, KIND_REPLY: 50}

_ENV_KEYS = {
    KIND_DM: "SAU_SOCIAL_DM_DAILY_CAP",
    KIND_REPLY: "SAU_SOCIAL_REPLY_DAILY_CAP",
}


def daily_cap(kind: str, env: Mapping[str, str] | None = None) -> int:
    """The allowance for ``kind``, overridable per deployment."""

    source = env if env is not None else os.environ
    key = _ENV_KEYS.get(str(kind))
    raw = source.get(key) if key else None
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return DEFAULT_CAPS.get(str(kind), 0)
    return max(0, value)


def remaining(sent_count: int, kind: str, env: Mapping[str, str] | None = None) -> int:
    return max(0, daily_cap(kind, env) - max(0, int(sent_count)))


def retry_after_seconds(now: datetime | None = None) -> int:
    """Seconds until the allowance resets (next UTC midnight)."""

    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    tomorrow = (moment.astimezone(timezone.utc) + timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return max(1, int((tomorrow - moment.astimezone(timezone.utc)).total_seconds()))


def check_capacity(
    sent_count: int,
    kind: str,
    *,
    now: datetime | None = None,
    env: Mapping[str, str] | None = None,
) -> None:
    """Raise :class:`RateLimited` when today's allowance is already spent."""

    cap = daily_cap(kind, env)
    if max(0, int(sent_count)) >= cap:
        raise RateLimited(
            retry_after_seconds(now),
            f"{kind} allowance spent ({sent_count}/{cap})",
            detail={"kind": kind, "cap": cap, "sent": int(sent_count)},
        )
