"""Canonical byte facts for legacy ``file_records`` rows.

``size_bytes`` is the authoritative byte count.  ``filesize`` is the legacy
display column and is stored in MiB by the upload paths, while a few older
writers put raw bytes there.  Never treat an arbitrary ``filesize`` as bytes:
that made a 0.06 MiB upload look like an invalid fractional byte count.
"""
from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

MIB = 1024 * 1024


class InvalidSize(ValueError):
    """A known byte count is missing or contradictory."""


def byte_facts(size_bytes: int) -> dict[str, int | float]:
    """Return the one canonical representation written by every upload path."""
    if type(size_bytes) is not int or size_bytes <= 0:
        raise InvalidSize("byte count must be a positive integer")
    return {"size_bytes": size_bytes, "filesize": round(size_bytes / MIB, 2)}


def _value(row: Mapping, key: str):
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return None


def expected_size_bytes(row: Mapping, path: str | Path | None = None) -> int | None:
    """Best verified byte count for a legacy row, without inventing one.

    Order:
    1. ``size_bytes`` when it is a positive integer;
    2. an integral legacy ``filesize`` only when it exactly matches the
       measured local file (old rows that wrote bytes into that column);
    3. the measured local file size when the row has no usable count.

    A fractional ``filesize`` is MiB, not bytes, and is never used as an
    expected byte count.  If the file is absent and the row carries no
    ``size_bytes``, return ``None`` so the caller can fail closed on the
    missing source rather than inventing a size.
    """
    raw = _value(row, "size_bytes")
    if type(raw) is int and raw > 0:
        return raw
    local = Path(path) if path is not None else None
    measured = None
    if local is not None:
        try:
            if local.is_file():
                measured = local.stat().st_size
        except OSError:
            measured = None
    legacy = _value(row, "filesize")
    if legacy is not None and isinstance(legacy, (int, float)) and not isinstance(legacy, bool):
        if float(legacy).is_integer() and legacy > 0 and measured == int(legacy):
            return int(legacy)
    if measured is not None and measured > 0:
        return measured
    return None
