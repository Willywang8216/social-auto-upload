"""Field-specific publishing counts. Validation never rewrites approved copy.

``message_length`` returns the primary provider unit; Bluesky additionally
requires <=3,000 UTF-8 bytes. ``truncate_message`` is ONLY for ordinary draft
creation/legacy non-recovery flows. Recovery callers use ``validate_message``.
X uses twitter-text v3 weights, NFC for counting, emoji clusters and HTTP(S)
URLs of weight 23; uncommon URL forms remain conservatively literal text.
"""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable

import regex

from myUtils import platform_limits as pl

_GRAPHEME = regex.compile(r"\X")
_EMOJI = regex.compile(r"\p{Extended_Pictographic}|\p{Regional_Indicator}|[0-9#*]\ufe0f?\u20e3")
_URL = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)


class TextLimitError(ValueError):
    retryable = False

    def __init__(self, platform: str, field: str, length: int, limit: int, unit: str):
        super().__init__(f"{platform} {field} is {length} {unit}; limit is {limit}; approved copy needs review")
        self.details = {"textReviewRequired": True, "platform": platform, "field": field,
                        "length": length, "limit": limit, "unit": unit, "retrySafe": True}


def _text(value: str | None) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("Publishing text must be a string")
    try:
        value.encode("utf-8")  # refuse unpaired surrogates, never replace them
    except UnicodeError:
        raise ValueError("Publishing text contains invalid Unicode") from None
    return value


def utf8_length(text: str) -> int:
    return len(_text(text).encode("utf-8"))


def utf16_length(text: str) -> int:
    return len(_text(text).encode("utf-16-le")) // 2


def grapheme_length(text: str) -> int:
    return sum(1 for _ in _GRAPHEME.finditer(_text(text)))


def _x_literal_length(text: str) -> int:
    total = 0
    for cluster in _GRAPHEME.findall(text):
        if _EMOJI.search(cluster):
            total += 2
        else:
            total += sum(1 if (ord(char) <= 0x10FF or 0x2000 <= ord(char) <= 0x200D
                               or 0x2010 <= ord(char) <= 0x201F
                               or 0x2032 <= ord(char) <= 0x2037) else 2 for char in cluster)
    return total


def weighted_length(text: str) -> int:
    text = unicodedata.normalize("NFC", _text(text))
    total, position = 0, 0
    for match in _URL.finditer(text):
        url = match.group().rstrip(".,!?;:'\"")
        while url and url[-1] in ")]" and url.count(url[-1]) > url.count("(" if url[-1] == ")" else "["):
            url = url[:-1]
        # Count only an actual HTTP(S) URL with a host, not a bare scheme.
        if not url.split("://", 1)[1].split("/", 1)[0]:
            continue
        total += _x_literal_length(text[position:match.start()]) + 23
        position = match.start() + len(url)
    return total + _x_literal_length(text[position:])


def youtube_tags_length(tags: Iterable[str] | str) -> int:
    """YouTube's 500-character aggregate, including commas and quoted spaces."""
    values = [tags] if isinstance(tags, str) else list(tags)
    return sum(len(_text(tag)) + (2 if " " in tag else 0) for tag in values) + max(0, len(values) - 1)


def field_limit(platform: str, field: str = "message") -> tuple[int | None, str]:
    platform = str(platform or "").strip().lower()
    field = str(field or "message").strip().lower()
    if platform in pl.UNVERIFIED_BROWSER_ROUTES:
        if field not in {"message", "description", "caption", "title", "first_comment"}:
            raise ValueError(f"No verified text policy for {platform} field: {field}")
        # Preserve typed legacy preparation/storage, not a fabricated numeric
        # provider limit. These routes cannot acquire a publish-ready proof.
        return None, "characters"
    if platform not in pl.MESSAGE_MAX_CHARS:
        raise ValueError(f"No verified text limit policy for platform: {platform}")
    if platform == "youtube":
        if field == "title":
            return pl.YOUTUBE_TITLE_MAX_CHARS, "characters"
        if field == "tags":
            return pl.YOUTUBE_TAGS_MAX_CHARS, "tag_characters"
        if field in {"message", "description", "caption"}:
            return pl.YOUTUBE_DESCRIPTION_MAX_BYTES, "utf8_bytes"
    if platform == "tiktok":
        if field == "photo_title":
            return pl.TIKTOK_PHOTO_TITLE_MAX_UTF16, "utf16_units"
        if field == "photo_description":
            return pl.TIKTOK_PHOTO_DESCRIPTION_MAX_UTF16, "utf16_units"
    if platform == "reddit" and field == "title":
        return pl.REDDIT_TITLE_MAX_CHARS, "characters"
    if platform == "telegram" and field == "caption":
        return pl.TELEGRAM_CAPTION_MAX_CHARS, "characters"
    if field not in {"message", "description", "caption", "title", "first_comment"}:
        raise ValueError(f"No verified text policy for {platform} field: {field}")
    return pl.message_max_chars(platform), pl.MESSAGE_COUNT_UNITS.get(platform, "characters")


def message_length(message: str, platform: str, *, field: str = "message") -> int:
    _, unit = field_limit(platform, field)
    if unit == "tag_characters":
        return youtube_tags_length(message)
    counter = {"utf8_bytes": utf8_length, "utf16_units": utf16_length,
               "graphemes": grapheme_length, "weighted": weighted_length}.get(unit)
    return counter(message) if counter else len(_text(message))


def validate_message(message: str, platform: str, *, field: str = "message",
                     max_length: int | None = None) -> str:
    """Return EXACT text or raise. Supplied ceilings may tighten, never relax."""
    text = _text(message)
    limit, unit = field_limit(platform, field)
    if max_length is not None:
        if type(max_length) is not int or max_length < 0:
            raise ValueError("Text ceiling must be a non-negative integer")
        limit = min(limit, max_length) if limit is not None else max_length
    length = message_length(text, platform, field=field)
    if limit is not None and length > limit:
        raise TextLimitError(platform, field, length, limit, unit)
    if str(platform).strip().lower() == "bluesky" and utf8_length(text) > pl.BLUESKY_BYTE_MAX:
        raise TextLimitError(platform, field, utf8_length(text), pl.BLUESKY_BYTE_MAX, "utf8_bytes")
    return text


def validate_youtube_tags(tags: Iterable[str]) -> list[str]:
    values = list(tags)
    length = youtube_tags_length(values)
    if length > pl.YOUTUBE_TAGS_MAX_CHARS:
        raise TextLimitError("youtube", "tags", length, pl.YOUTUBE_TAGS_MAX_CHARS, "tag_characters")
    return values


def composed_message(payload: dict, platform: str) -> str:
    """Count final caption + missing explicit hashtags, without rewriting input.

    Matches the managed composer; native publishers must consume this composed
    body (or prove their field-specific mapping) rather than drop approved tags.
    YouTube tags are a separate field, not description hashtags.
    """
    draft = payload.get("draft") or {}
    if not isinstance(draft, dict):
        raise ValueError("draft must be an object")
    fallback = payload.get("description", draft.get("description", "")) if platform == "youtube" else payload.get("title", draft.get("title", ""))
    message = _text(payload.get("message") if "message" in payload else draft.get("message", fallback))
    tags = draft.get("hashtags", payload.get("hashtags", payload.get("tags", [])))
    if isinstance(tags, str):
        import json
        try:
            tags = json.loads(tags)
        except ValueError:
            tags = [tag.strip() for tag in tags.split(",") if tag.strip()]
    if not isinstance(tags, list) or any(not isinstance(tag, str) for tag in tags):
        raise ValueError("hashtags must contain strings")
    for tag in tags:
        _text(tag)
    if platform != "youtube":
        missing = [tag if tag.startswith("#") else "#" + tag for tag in tags
                   if tag and (tag if tag.startswith("#") else "#" + tag).lower() not in message.lower()]
        if missing:
            message += ("\n\n" if message else "") + " ".join(missing)
    return message


def validate_post_text(payload: dict, platform: str, *, media_kind=None) -> None:
    """Validate composed body and distinct provider fields; never shorten copy."""
    draft = payload.get("draft") or {}
    message = composed_message(payload, platform)
    field = "caption" if platform == "telegram" and media_kind else "message"
    if platform == "tiktok" and media_kind == "image":
        field = "photo_description"
    validate_message(message, platform, field=field)
    if platform == "youtube":
        for key in ("title", "description"):
            if key in draft:
                validate_message(draft[key], platform, field=key)
        tags = draft.get("tags", draft.get("hashtags", []))
        if isinstance(tags, str):
            tags = [tag.strip() for tag in tags.split(",") if tag.strip()]
        validate_youtube_tags(tags)
        from myUtils.prepared_publishers import youtube_text_fields
        youtube_text_fields({**payload, "_preserveApprovedText": True})
    if platform == "tiktok":
        settings = payload.get("tiktokPostSettings") or {}
        if not isinstance(settings, dict):
            raise ValueError("tiktokPostSettings must be an object")
        if "title" in settings:
            validate_message(settings["title"], platform, field="photo_title" if media_kind == "image" else "caption")
        if media_kind == "image":
            from myUtils.prepared_publishers import tiktok_photo_text_fields
            tiktok_photo_text_fields({**payload, "_preserveApprovedText": True})
    for source in (payload, draft):
        for key in ("firstComment", "first_comment"):
            if key in source:
                validate_message(source[key], platform, field="first_comment")


def truncate_message(message: str, platform: str, *, field: str = "message",
                     max_length: int | None = None, ellipsis: str = "…") -> str:
    """Grapheme-safe ordinary-draft truncation, measured in the right units."""
    text = _text(message)
    try:
        return validate_message(text, platform, field=field, max_length=max_length)
    except TextLimitError:
        pass
    clusters = _GRAPHEME.findall(text)
    # A bounded binary search avoids quadratic encoding for long descriptions.
    low, high = 0, len(clusters)
    try:
        validate_message(ellipsis, platform, field=field, max_length=max_length)
    except TextLimitError:
        ellipsis = ""
    while low < high:
        middle = (low + high + 1) // 2
        candidate = "".join(clusters[:middle]).rstrip() + ellipsis
        try:
            validate_message(candidate, platform, field=field, max_length=max_length)
        except TextLimitError:
            high = middle - 1
        else:
            low = middle
    return validate_message("".join(clusters[:low]).rstrip() + ellipsis, platform,
                            field=field, max_length=max_length)


def preserves_approved_text(payload: dict) -> bool:
    """Internal opt-in shared by recovery and publishers; no copy regeneration."""
    return (payload.get("_preserveApprovedText") is True
            or payload.get("strictTextLimits") is True
            or bool(payload.get("recoveryGeneration") or payload.get("recovery_generation")))


def strictest_message_limit(platform: str) -> int | None:
    """The tightest ceiling the platform applies to post copy.

    Telegram is the only platform here with two: a 4096-character *message* and
    a 1024-character *caption* once media is attached.
    """

    limits: list[int] = []
    for field in ("message", "caption"):
        try:
            limit, _unit = field_limit(platform, field)
        except ValueError:
            continue
        if limit is not None:
            limits.append(int(limit))
    return min(limits) if limits else None


def fit_generated_message(message: str, platform: str) -> str:
    """Truncate a *freshly generated* message to the platform's tightest limit.

    Generation runs before the post's media is known, so Telegram copy was
    written against the 4096-character message limit and then rejected at
    admission as a 1024-character caption - which refuses to shorten *approved*
    copy, leaving targets blocked with "telegram caption is 1958 characters;
    limit is 1024". Writing to the tighter ceiling means the copy publishes
    whether or not media ends up attached.

    Shortening is allowed here and only here: this is ordinary draft creation,
    the case ``truncate_message`` documents, never recovery of approved text.
    """

    text = _text(message)
    limit = strictest_message_limit(platform)
    if limit is None:
        return text
    return truncate_message(text, platform, field="message", max_length=limit)


_FIT_SENTENCE = re.compile(r"(?<=[\u3002\uff01\uff1f!?\u2026\n])")
_FIT_FIRST_PARAGRAPH_SHARE = 0.6


def fit_message(message: str, platform: str, *, field: str = "message",
                max_length: int | None = None, ellipsis: str = "\u2026") -> str:
    """Shorten copy until it satisfies the platform's ceiling for ``field``.

    Deterministic and conservative, so a caller can rely on the result instead
    of refusing to publish: keep the opening paragraph when it already carries
    most of the budget (>= 60%), otherwise keep the longest prefix that ends on
    a sentence boundary, and only fall back to a grapheme cut as a last resort.
    Text that already fits is returned unchanged.
    """
    text = _text(message)
    try:
        return validate_message(text, platform, field=field, max_length=max_length)
    except TextLimitError:
        pass

    limit, _unit = field_limit(platform, field)
    if max_length is not None:
        limit = min(limit, max_length) if limit is not None else max_length
    if limit is None:
        return text

    stamp_length = message_length(ellipsis, platform, field=field)
    paragraphs = [piece.strip() for piece in re.split(r"\n\s*\n", text) if piece.strip()]
    if paragraphs and message_length(paragraphs[0], platform, field=field) <= limit:
        if message_length(paragraphs[0], platform, field=field) >= _FIT_FIRST_PARAGRAPH_SHARE * limit:
            return paragraphs[0]

    prefix = ""
    for piece in _FIT_SENTENCE.split(text):
        trial = (prefix + piece).strip()
        if not trial:
            continue
        if message_length(trial, platform, field=field) > limit - stamp_length:
            break
        prefix = trial
    if prefix:
        remainder = text[len(prefix):]
        if remainder and not remainder[0].isspace() and remainder[0] not in "\u3002\uff01\uff1f!?\u2026":
            # The cut landed inside a word or hashtag; drop that partial token so
            # a reader never sees a broken tag such as "#naturism #na".
            trimmed = re.sub(r"\S+$", "", prefix).rstrip()
            if trimmed:
                prefix = trimmed
        return validate_message(prefix + ellipsis, platform, field=field, max_length=max_length)
    return truncate_message(text, platform, field=field, max_length=max_length, ellipsis=ellipsis)


def _composer_hashtags(draft: dict, message: str, platform: str) -> str:
    """The hashtag line ``composed_message`` will append, if any."""
    if platform == "youtube":
        return ""
    tags = draft.get("hashtags", [])
    if isinstance(tags, str):
        tags = [tag.strip() for tag in tags.split(",") if tag.strip()]
    if not isinstance(tags, list):
        return ""
    missing = []
    for tag in tags:
        if not str(tag).strip():
            continue
        label = tag if str(tag).startswith("#") else "#" + str(tag)
        if label.lower() not in message.lower():
            missing.append(label)
    return "\n\n" + " ".join(missing) if missing else ""


def _fit_auxiliary_fields(draft: dict, platform: str) -> dict:
    for key, field in (("title", "title"), ("description", "description")):
        value = draft.get(key)
        if isinstance(value, str) and value:
            try:
                draft[key] = validate_message(value, platform, field=field)
            except TextLimitError:
                draft[key] = fit_message(value, platform, field=field)
    return draft


def fit_draft_for_platform(draft: dict, platform: str) -> dict:
    """Return ``draft`` fitted to the platform, preferring the author's summary.

    Cutting a long message leaves a sentence that stops mid-thought. When the
    draft carries a ``summary`` (the author already wrote a short version), that
    summary plus the CTA becomes the caption whenever it fits. Truncation is kept
    only as the last resort, and the budget always reserves room for the hashtags
    the composer appends.
    """
    fitted = dict(draft)
    message = _text(fitted.get("message", ""))
    limit = strictest_message_limit(platform)
    if limit is None or not message:
        return _fit_auxiliary_fields(fitted, platform)

    reserve_text = _composer_hashtags(fitted, message, platform)
    budget = max(0, limit - (message_length(reserve_text, platform) if reserve_text else 0))

    try:
        validate_message(message, platform, max_length=budget)
    except TextLimitError:
        pass
    else:
        return _fit_auxiliary_fields(fitted, platform)

    summary = _text(fitted.get("summary", "")).strip()
    cta = _text(fitted.get("cta", "")).strip()
    for candidate in (summary + "\n\n" + cta if summary and cta else "",
                      summary):
        candidate = candidate.strip()
        if not candidate:
            continue
        try:
            validate_message(candidate, platform, max_length=budget)
        except TextLimitError:
            continue
        fitted["message"] = candidate
        fitted["_fittedFrom"] = "summary"
        return _fit_auxiliary_fields(fitted, platform)

    fitted["message"] = fit_message(message, platform, max_length=budget)
    fitted["_fittedFrom"] = "truncated-message"
    return _fit_auxiliary_fields(fitted, platform)


