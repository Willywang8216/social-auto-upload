"""Traceable archive filenames: ``YYYYMMDD_<slug>_<pageid>``.

Is ``YYYYMMDD_title_PageID`` better than a URL?
-----------------------------------------------
Yes — for a Drive archive it is strictly better, and the reason is mechanical
rather than aesthetic:

* **A page id reconstructs the Notion URL.** The Notion address an operator needs
  later (``https://www.notion.so/<pageid>``) is derivable from the filename
  alone, so the archive is self-describing: a file found on the VPS, on Drive, in
  a download folder or attached to an email still points back at the source
  record. A URL inside a filename cannot do that — it would carry ``/ : ? &``,
  none of which are legal on Google Drive or Windows, so it would need escaping
  and stop being a URL.
* **A URL rots; an id does not.** Renaming a Notion page changes the slug in its
  URL but never the id, and workspace moves change the URL but never the id.
* **The index is what makes it searchable.** A filename is a *key*: it stays
  short, sortable (the date leads, so ``ls`` and Drive both sort chronologically)
  and collision-free (the id is unique). Everything a human searches by — title,
  profile, Notion URL, upload size — lives in ``archive_index.csv`` written by
  :func:`write_index`, one row per archived file, keyed on ``page_id`` +
  filename. That split is the point: the name identifies, the index searches. A
  slug-only name would be pretty but ambiguous (two title edits, two files, no
  way back to the record); a URL-only name would be untypeable and illegal on
  both Drive and Windows.

The scheme
----------
``20261201_why-autumn-dry-skin-needs-oil_2f1c...e4b1.mp4``

* ``YYYYMMDD`` — the publish date (sorts chronologically; timezone-independent
  once decided by the caller).
* ``<slug>`` — lowercased, ASCII ``a-z0-9-``, with CJK characters preserved
  verbatim (a Chinese title must never be slugged to nothing) and everything
  else folded to ``-``. Truncated first when the name gets long.
* ``<pageid>`` — the Notion page id, never truncated, never reordered: it is the
  only part that cannot be reconstructed from anything else.

Nothing illegal on Google Drive or Windows (``/ \\ : * ? " < > |`` and control
characters) can survive: the slug never produces them, and everything else is
scrubbed on the way out.
"""

from __future__ import annotations

import csv
import os
import re
import unicodedata
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterable, Mapping

__all__ = [
    "INDEX_COLUMNS",
    "archive_filename",
    "archive_name_for_row",
    "index_row",
    "notion_page_url",
    "published_date",
    "slugify",
    "write_index",
]

# Characters that are illegal in a Google Drive object name *and* a Windows file
# name, plus C0 controls and DEL. Both platforms are named because an archive is
# written here and read from wherever the operator's Drive client runs.
_ILLEGAL_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f\x7f]')

_SLUG_RUN_RE = re.compile(r"-{2,}")

# A bare Notion page id is 32 hex characters; Notion URLs prefix it with the page
# title, so the id is the trailing run of hex.
_PAGE_ID_TAIL_RE = re.compile(r"([0-9a-fA-F]{32})$")

NOTION_BASE = "https://www.notion.so"

#: Column order of the archive index; also the CSV header.
INDEX_COLUMNS: tuple[str, ...] = (
    "archive_filename",
    "page_id",
    "notion_url",
    "profile",
    "published_at",
    "size_bytes",
)

#: Neutral slug for a title that slugs to nothing (emoji-only, punctuation-only).
EMPTY_SLUG = "untitled"


# --------------------------------------------------------------------------- #
# characters
# --------------------------------------------------------------------------- #


def _is_cjk(char: str) -> bool:
    """Whether ``char`` is a CJK/kana/hangul letter that must be kept as-is.

    Deliberately excludes CJK punctuation (``。``, ``、``, ``！``): a filename with
    ideographic full stops still cannot be typed, and those are separators, so
    they become ``-`` like any other punctuation.
    """

    code = ord(char)
    return (
        0x3040 <= code <= 0x30FF      # hiragana + katakana
        or 0x3400 <= code <= 0x4DBF   # CJK unified ideographs extension A
        or 0x4E00 <= code <= 0x9FFF   # CJK unified ideographs
        or 0xAC00 <= code <= 0xD7AF   # hangul syllables
        or 0xF900 <= code <= 0xFAFF   # CJK compatibility ideographs
        or 0x20000 <= code <= 0x2FA1F  # CJK extensions B..F
    )


def slugify(text: str, *, max_length: int = 60) -> str:
    """A filename-safe slug: lowercase, ``a-z0-9-`` and CJK, nothing else.

    Runs of separators collapse to a single ``-`` and leading/trailing dashes are
    trimmed. CJK characters are preserved verbatim — stripping them would turn a
    Chinese title into an empty string and make every archived file
    indistinguishable — while accented Latin letters are folded to their ASCII
    base (``café`` → ``cafe``) instead of being dropped.

    Args:
        text: Anything; ``None``/non-strings are stringified.
        max_length: Hard cap on the returned slug (dashes are re-trimmed after
            truncation). ``0`` yields ``""``.

    Returns:
        The slug, possibly empty when ``text`` holds no usable character.
    """

    if max_length < 0:
        raise ValueError(f"max_length must be >= 0, got {max_length!r}")

    decomposed = unicodedata.normalize("NFKD", str(text if text is not None else ""))
    chars: list[str] = []
    for char in decomposed.lower():
        if unicodedata.combining(char):
            continue  # the accent NFKD just separated from its base letter
        if char.isascii():
            chars.append(char if char.isalnum() else "-")
        elif _is_cjk(char):
            chars.append(char)
        else:
            chars.append("-")

    slug = _SLUG_RUN_RE.sub("-", "".join(chars)).strip("-")
    if max_length:
        slug = slug[:max_length].strip("-")
    else:
        slug = ""
    return slug


def _sanitise(text: object) -> str:
    """Drop every character that Drive or Windows would refuse."""

    return _ILLEGAL_RE.sub("", str(text if text is not None else ""))


# --------------------------------------------------------------------------- #
# dates and ids
# --------------------------------------------------------------------------- #


def published_date(value: date | datetime | str | None) -> date:
    """Coerce ``published_at`` to a ``date``.

    Accepts a ``date``, a ``datetime`` (naive or aware) and an ISO date or
    datetime string (``2026-12-01``, ``2026-12-01T09:30:00``,
    ``2026-12-01T09:30:00+08:00``, ``...Z``). A datetime keeps the calendar date
    it already shows — no implicit timezone conversion, because the archive name
    should read as the day the operator scheduled, not the day a UTC clock
    happened to be on.

    Raises:
        ValueError: when the value is missing (``None``/blank) or not a date.
            A guessed date would mislead every later lookup, so it fails loudly.
    """

    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value

    text = str(value).strip() if value is not None else ""
    if not text:
        raise ValueError("published_at is required (date, datetime or ISO string)")

    candidate = text
    if candidate.endswith(("Z", "z")):
        candidate = f"{candidate[:-1]}+00:00"
    try:
        return datetime.fromisoformat(candidate).date()
    except ValueError:
        pass
    try:
        return date.fromisoformat(candidate)
    except ValueError as exc:
        raise ValueError(
            f"published_at is not an ISO date/datetime: {value!r}"
        ) from exc


def _clean_page_id(value: object) -> str:
    """A filename-safe Notion page id; accepts a pasted URL or a bare id.

    Raises:
        ValueError: when the id is missing. The id is the only part of the name
            that reconstructs the Notion URL, so a filename without one is not
            traceable and must not be produced silently.
    """

    text = str(value).strip() if value is not None else ""
    if not text:
        raise ValueError(
            "notion_page_id is required: it is what reconstructs the Notion URL"
        )
    if "://" in text or "/" in text:
        text = text.split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1]
    cleaned = _sanitise(text).strip()
    if not cleaned:
        raise ValueError(f"notion_page_id has no usable characters: {value!r}")
    match = _PAGE_ID_TAIL_RE.search(cleaned)
    if match:
        # A Notion URL prefixes the id with the page title; keep only the id.
        cleaned = match.group(1)
    return cleaned


def notion_page_url(page_id: object) -> str:
    """Rebuild the canonical Notion URL from a page id (or a pasted Notion URL)."""

    return f"{NOTION_BASE}/{_clean_page_id(page_id).replace('-', '')}"


# --------------------------------------------------------------------------- #
# filenames
# --------------------------------------------------------------------------- #


def archive_filename(
    title: object,
    published_at: date | datetime | str | None,
    notion_page_id: object,
    *,
    suffix: str = "",
    max_length: int = 180,
) -> str:
    """``YYYYMMDD_<slug>_<pageid><suffix>`` for the Drive archive.

    The slug absorbs all truncation: the date leads (so the archive sorts
    chronologically) and the page id is never shortened, because it is the only
    part that cannot be recomputed from anything else. ``max_length`` is
    therefore a target, not a guarantee — an id longer than the budget keeps the
    name whole rather than losing traceability.

    Args:
        title: Post title; may be empty (the slug becomes ``untitled``).
        published_at: ``date``, ``datetime`` or ISO string.
        notion_page_id: Bare id or a pasted Notion URL.
        suffix: Appended verbatim after the id, e.g. ``".txt"``, ``"_NSFW"`` or
            ``"_carousel-02"``. Include your own separator.
        max_length: Best-effort overall length budget.

    Returns:
        A name with no Drive/Windows-illegal character in it.

    Raises:
        ValueError: for a missing/invalid ``published_at`` or ``notion_page_id``.
    """

    if max_length < 0:
        raise ValueError(f"max_length must be >= 0, got {max_length!r}")

    stamp = published_date(published_at).strftime("%Y%m%d")
    page_id = _clean_page_id(notion_page_id)
    tail = _sanitise(suffix)

    slug = slugify(title) or EMPTY_SLUG
    fixed = f"{stamp}_{page_id}{tail}"  # always survives truncation

    if max_length:
        room = max_length - len(fixed) - 1  # room for "<stamp>_<slug>_<page>"
        if room <= 0:
            return _finalise(fixed)
        slug = slug[:room].strip("-")

    name = f"{stamp}_{slug}_{page_id}{tail}" if slug else fixed
    return _finalise(name)


def _finalise(name: str) -> str:
    """Last line of defence: scrub illegals, and the Windows trailing rule."""

    cleaned = _sanitise(name)
    # Windows silently drops a trailing "." or " "; a name that changes on
    # download is a name that no longer matches the index.
    cleaned = cleaned.rstrip(" .")
    return cleaned or EMPTY_SLUG


def _row_value(row: object, *keys: str) -> Any:
    """Read the first present value out of a dict-like row or an object."""

    getter = getattr(row, "get", None)
    for key in keys:
        if callable(getter):
            value = getter(key)
            if value not in (None, ""):
                return value
        value = getattr(row, key, None)
        if value not in (None, ""):
            return value
    return None


def archive_name_for_row(
    row: Mapping[str, Any] | object,
    *,
    published_at: date | datetime | str | None,
    suffix: str = "",
) -> str:
    """Name an archive file straight from a Notion row.

    The row needs ``title`` and ``page_id`` (``name``/``id`` are accepted as
    fallbacks, since that is how the Notion API and the queue differ).

    Raises:
        ValueError: for a missing/invalid ``published_at`` or page id.
    """

    title = _row_value(row, "title", "name", "Title")
    page_id = _row_value(row, "page_id", "pageId", "notion_page_id", "id")
    return archive_filename(title, published_at, page_id, suffix=suffix)


# --------------------------------------------------------------------------- #
# index
# --------------------------------------------------------------------------- #


def index_row(
    archive_filename: object,
    *,
    page_id: object,
    notion_url: object,
    profile: object = "",
    published_at: date | datetime | str | None,
    size_bytes: int | None = None,
) -> dict:
    """One ``archive_index.csv`` row: the searchable side of the naming scheme.

    ``published_at`` is normalised to ``YYYY-MM-DD`` so the index sorts and greps
    predictably; ``size_bytes`` stays an ``int`` when known and ``""`` when not,
    which is what the CSV writer emits either way.
    """

    return {
        "archive_filename": _finalise(_sanitise(archive_filename)),
        "page_id": str(page_id).strip() if page_id is not None else "",
        "notion_url": str(notion_url or "").strip(),
        "profile": str(profile or "").strip(),
        "published_at": published_date(published_at).isoformat(),
        "size_bytes": "" if size_bytes is None else int(size_bytes),
    }


def _normalise_index_row(row: Mapping[str, Any]) -> dict:
    normalised = {column: row.get(column, "") for column in INDEX_COLUMNS}
    if normalised["size_bytes"] not in ("", None):
        normalised["size_bytes"] = int(normalised["size_bytes"])
    elif normalised["size_bytes"] is None:
        normalised["size_bytes"] = ""
    for column in INDEX_COLUMNS:
        normalised[column] = "" if normalised[column] is None else normalised[column]
    return normalised


def _lock(handle) -> None:
    try:
        import fcntl
    except ModuleNotFoundError:  # pragma: no cover - Windows dev boxes
        return
    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)


def _unlock(handle) -> None:
    try:
        import fcntl
    except ModuleNotFoundError:  # pragma: no cover - Windows dev boxes
        return
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError:  # pragma: no cover - closing releases the lock anyway
        pass


def write_index(rows: Iterable[Mapping[str, Any]], path: Path | str) -> int:
    """Append index ``rows`` to the CSV at ``path``; return how many were added.

    Safe to call repeatedly: the header is written exactly once (on an empty or
    missing file), and a row whose ``(page_id, archive_filename)`` is already in
    the file is skipped — so re-running an archiving step is idempotent rather
    than filling the index with duplicates. On POSIX the append takes an
    exclusive ``flock``, so a cron run and a manual run cannot interleave.

    Args:
        rows: Mappings with :data:`INDEX_COLUMNS` keys (see :func:`index_row`).
            Missing columns are written empty; unknown keys are ignored.
        path: CSV path; parent directories are created as needed.
    """

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)

    # "a+" keeps the file (and its O_APPEND flag) across the read/write pair, so
    # another process appending concurrently cannot be overwritten by a seek.
    with open(target, "a+", newline="", encoding="utf-8") as handle:
        _lock(handle)
        try:
            handle.seek(0, os.SEEK_END)
            empty = handle.tell() == 0
            handle.seek(0)

            seen: set[tuple[str, str]] = set()
            if not empty:
                for existing in csv.DictReader(handle):
                    seen.add(
                        (
                            str(existing.get("page_id") or ""),
                            str(existing.get("archive_filename") or ""),
                        )
                    )

            writer = csv.DictWriter(
                handle, fieldnames=list(INDEX_COLUMNS), extrasaction="ignore",
                lineterminator="\n",
            )
            if empty:
                writer.writeheader()

            added = 0
            for row in rows:
                normalised = _normalise_index_row(row)
                key = (
                    str(normalised["page_id"]),
                    str(normalised["archive_filename"]),
                )
                if not normalised["archive_filename"] or key in seen:
                    continue
                writer.writerow(normalised)
                seen.add(key)
                added += 1
            handle.flush()
        finally:
            _unlock(handle)
    return added
