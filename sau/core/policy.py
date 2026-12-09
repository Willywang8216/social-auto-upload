"""Content policy: rating, platform admissibility, language, copy limits.

Pure functions only: no database, no network, no environment reads, no I/O.
Every publish path calls this module; nothing else may decide these questions.
"""
from __future__ import annotations

import re
from pathlib import PurePath
from typing import Iterable, Sequence

SFW = "sfw"
NSFW = "nsfw"

#: Platforms whose terms forbid nudity or sexual content.
RESTRICTED_PLATFORMS: frozenset[str] = frozenset(
    {"instagram", "facebook", "threads", "youtube", "tiktok"}
)

#: A token must sit at an edge of the stem, separated by space/_/-/. or be the
#: whole stem. ``\b`` is not enough because ``_`` is a word character.
_SFW_EDGE = re.compile(r"^sfw(?:[\s_\-.]|$)|(?:^|[\s_\-])sfw$", re.IGNORECASE)

#: A standalone ``nsfw`` token anywhere beats ``sfw``: contradictory names are
#: read strictly.
_NSFW_TOKEN = re.compile(r"nsfw", re.IGNORECASE)

#: Decorations this pipeline appends after the operator's tag.
_DERIVATIVE = re.compile(
    r"(?:"
    r"[-_](?:watermarked|watermark)(?:_(?:video|image))?"
    r"|_part\d+(?:of\d+)?"
    r"|_sfw_pub"
    r"|_pub"
    r"|_tg"
    r")+$",
    re.IGNORECASE,
)


def _strip_derivatives(stem: str) -> str:
    previous = None
    while previous != stem:
        previous, stem = stem, _DERIVATIVE.sub("", stem)
    return stem


def is_sfw(name: str) -> bool:
    """``True`` only when the basename stem starts or ends with ``sfw``."""
    stem = _strip_derivatives(PurePath(str(name)).stem.strip())
    if _NSFW_TOKEN.search(stem):
        return False
    return bool(_SFW_EDGE.search(stem))


def rating(names: Sequence[str] | Iterable[str]) -> str:
    """Rating for a whole publish; unlabelled or empty is NSFW.

    ``sfw`` requires every file to be explicitly tagged. One ``__nsfw`` clip in
    a batch taints the batch, and a payload with no media cannot be proven SFW.
    """
    values = [str(name) for name in names]
    if not values:
        return NSFW
    return SFW if all(is_sfw(name) for name in values) else NSFW


#: Platforms that are allowed to carry nudity. Everything else is treated as
#: restricted, so a new or misspelled platform name fails closed instead of
#: silently becoming an adult destination.
UNRESTRICTED_PLATFORMS: frozenset[str] = frozenset(
    {"telegram", "bluesky", "twitter", "nw_sw_blog"}
)


def may_send(rating_value: str, platform: str) -> bool:
    """Only an explicit ``sfw`` rating may reach a platform outside the allowlist."""
    if str(rating_value).strip().lower() == SFW:
        return True
    return str(platform or "").strip().lower() in UNRESTRICTED_PLATFORMS


def language_matches(content_language: str | None, audience_language: str | None) -> bool:
    """True when the copy's language is one the destination declares.

    ``audience_language`` may hold several comma-separated tags (one account in
    production declares ``en,zh-Hant``); a destination that declares nothing
    accepts any language, and a content with no language is only accepted by
    such a destination.
    """
    declared = {_canonical_language(part) for part in str(audience_language or "").split(",") if part.strip()}
    if not declared:
        return True
    content = _canonical_language(content_language)
    if not content:
        return False
    return content in declared


#: Production stores a bare ``zh`` for copy that is written in Traditional
#: Chinese and an account audience of ``zh-Hant``. Treating those as different
#: languages rejected 1,130 perfectly good rows in the shadow run, so the
#: ambiguous tags are folded onto the script they actually mean. ``zh-Hans`` is
#: deliberately NOT folded: Simplified copy sent to a Traditional audience is a
#: real mismatch, not a labelling detail.
_LANGUAGE_ALIASES: dict[str, str] = {
    "zh": "zh-hant",
    "zh-tw": "zh-hant",
    "zh-hk": "zh-hant",
}


def _canonical_language(value: str | None) -> str:
    tag = str(value or "").strip().lower().replace("_", "-")
    return _LANGUAGE_ALIASES.get(tag, tag)


#: Hard copy limits per platform, in graphemes where the platform counts them.
COPY_LIMITS: dict[str, int] = {
    "threads": 500,
    "bluesky": 300,
    "twitter": 280,
    "telegram": 4096,
    "instagram": 2200,
    "facebook": 63206,
    "tiktok": 2200,
    "youtube": 5000,
}


def copy_fits(platform: str, message: str) -> bool:
    limit = COPY_LIMITS.get(str(platform or "").strip().lower())
    if limit is None:
        return True
    return len(str(message or "")) <= limit
