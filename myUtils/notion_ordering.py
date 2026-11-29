"""Refuse to publish an episode before a lower-numbered sibling.

The operator keeps each piece's position in the Notion ``Film order`` number
property. Nothing read it, so a series could publish episode 4 before episode 2
and the mistake is permanent once it is out.

The guard is deliberately narrow:

* it compares only rows the caller is scheduling **together**, because that is
  the set whose relative order this decision actually controls;
* it never reorders anything itself - the caller holds the batch instead of
  silently resequencing a calendar the operator has already approved;
* rows with no ``film_order`` are skipped rather than guessed at, and rows are
  grouped by brand plus category so two unrelated series that happen to restart
  numbering do not constrain each other.
"""

from __future__ import annotations

from typing import Iterable


class EpisodeOrderError(ValueError):
    """A scheduled set would publish episodes out of order.

    Carries the offending pair so the operator sees which two pieces clash.
    """

    def __init__(self, message: str, *, earlier: int, later: int) -> None:
        super().__init__(message)
        self.details = {"episodeOrderConflict": True, "earlier": earlier, "later": later}


def film_order(row: dict) -> float | None:
    """The row's ``Film order``, or None when it is absent/non-numeric.

    ``bool`` is excluded on purpose: ``True`` is a number in Python but never a
    legitimate episode number. Fractions are preserved: live data uses 1.1, 1.2
    ... 7.2 for sub-episodes inside a series, and truncating them to int made
    such pairs compare equal, which raised a false EpisodeOrderError.
    """

    value = row.get("film_order")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return int(number) if number.is_integer() else number


def series_key(row: dict) -> tuple[str, str]:
    """Identify the series a row belongs to: brand (or profile) plus category."""

    brand = row.get("brand") or row.get("profile_id") or ""
    return (str(brand).strip().lower(), str(row.get("category") or "").strip().lower())


def _moment(row: dict) -> str:
    return str(row.get("scheduled_at") or row.get("schedule_at") or "")


def assert_chronological(rows: Iterable[dict]) -> None:
    """Raise when a scheduled set would publish episodes out of order.

    Rows must carry ``film_order`` and a schedule timestamp (``scheduled_at`` or
    ``schedule_at``). Comparison is against the highest number already placed,
    not the immediately preceding one, so 1, 3, 2 is caught as well as 3, 1.
    """

    grouped: dict[tuple[str, str], list[tuple[float, str]]] = {}
    for row in rows:
        order = film_order(row)
        if order is None:
            continue
        grouped.setdefault(series_key(row), []).append((order, _moment(row)))

    for (brand, category), entries in grouped.items():
        entries.sort(key=lambda item: item[1])
        highest: float | None = None
        for order, moment in entries:
            if highest is not None and order < highest:
                series = " / ".join(part for part in (brand, category) if part) or "series"
                raise EpisodeOrderError(
                    f"episode {order} would publish before episode {highest} "
                    f"({series}, scheduled {moment or 'unscheduled'})",
                    earlier=order,
                    later=highest,
                )
            highest = order if highest is None else max(highest, order)


def next_publishable(rows: Iterable[dict]) -> list[dict]:
    """Rows trimmed to the longest in-order prefix per series.

    Convenience for callers that would rather hold the tail than fail the batch:
    everything up to the first inversion is returned, the rest is left for the
    next run.
    """

    ordered: list[dict] = []
    highest: dict[tuple[str, str], float] = {}
    for row in sorted(rows, key=_moment):
        order = film_order(row)
        if order is None:
            ordered.append(row)
            continue
        key = series_key(row)
        ceiling = highest.get(key)
        if ceiling is not None and order < ceiling:
            continue
        highest[key] = order if ceiling is None else max(ceiling, order)
        ordered.append(row)
    return ordered
