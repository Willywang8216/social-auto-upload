"""One explicit time authority.

The legacy application interpreted a naive datetime three different ways
depending on which module read it:

* ``myUtils/jobs.py``          -- naive meant UTC,
* ``myUtils/prepared_publishers.py`` -- naive meant UTC,
* ``myUtils/pre_flight.py``    -- naive meant the *container's* local wall time,
  which happens to be ``Asia/Taipei`` today and would silently move if ``TZ``
  changed or the workload ran in another container.

The same string therefore described two instants eight hours apart, with no
name marking the difference. This module keeps both behaviours -- changing them
now would reinterpret live token expiries -- but makes each one explicit, so a
reader can see which convention a call site uses and no new caller can pick the
wrong one by accident.

Use ``parse_utc`` unless you are deliberately reading a legacy credential
field. ``parse_legacy_local`` is deprecated and exists only for the token expiry
path; delete it once every stored expiry carries an offset.
"""
from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

#: The operator's wall-clock zone. Configurable, but defaulted so behaviour is
#: identical on a host with no TZ set.
DEFAULT_OPERATOR_TZ = "Asia/Taipei"
OPERATOR_TZ_ENV = "SAU_OPERATOR_TZ"

# Strict: a bare date or a non-ISO form is not a timestamp. Mirrors the regex
# the schedule storage path already enforced.
_ISO_DATETIME = re.compile(
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?"
    r"(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)?\Z"
)


def operator_tz() -> ZoneInfo:
    """The zone that ambiguous legacy wall-clock values belong to."""
    name = (os.environ.get(OPERATOR_TZ_ENV) or DEFAULT_OPERATOR_TZ).strip()
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo(DEFAULT_OPERATOR_TZ)


def utc_now() -> datetime:
    """Now, timezone-aware, in UTC. The only clock in the new core."""
    return datetime.now(tz=timezone.utc)


def _parse(value: str, *, field: str) -> datetime:
    text = str(value).strip()
    if not _ISO_DATETIME.fullmatch(text):
        raise ValueError(f"{field} must be a valid ISO datetime")
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{field} must be a valid ISO datetime") from exc


def parse_utc(value: datetime | str, *, field: str = "timestamp") -> datetime:
    """Parse to an aware UTC datetime; a naive value is UTC.

    This is the convention for everything the queue stores and compares.
    """
    parsed = value if isinstance(value, datetime) else _parse(value, field=field)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    try:
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError) as exc:
        raise ValueError(f"{field} is outside the supported UTC datetime range") from exc


def parse_legacy_local(value: datetime | str, *, field: str = "timestamp") -> datetime:
    """Parse to an aware UTC datetime; a naive value is *operator* wall time.

    Deprecated. Only credential expiry fields written before offsets were
    recorded use this. Never call it for a schedule.
    """
    parsed = value if isinstance(value, datetime) else _parse(value, field=field)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=operator_tz())
    try:
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError) as exc:
        raise ValueError(f"{field} is outside the supported UTC datetime range") from exc


def to_storage(value: datetime | str, *, field: str = "timestamp") -> str:
    """Canonical stored form: naive UTC, ``T`` separator, second precision."""
    return parse_utc(value, field=field).replace(tzinfo=None).isoformat(timespec="seconds")


def to_operator(value: datetime | str, *, field: str = "timestamp") -> datetime:
    """Render a stored instant in the operator's zone, for display only."""
    return parse_utc(value, field=field).astimezone(operator_tz())


def format_operator(value: datetime | str, *, field: str = "timestamp") -> str:
    """Human-facing operator time, explicitly labelled with its zone."""
    rendered = to_operator(value, field=field).strftime("%Y-%m-%d %H:%M")
    return f"{rendered} ({operator_tz().key})"
