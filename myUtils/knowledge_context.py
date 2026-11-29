"""What this brand has already published, as context for the next draft.

``myUtils.knowledge_index`` builds a semantic index of the Notion long-form
history. Building it is only half a feature: unless something reads it, the
writer has no memory of what it already said. This module turns a profile, a
language and a topic into a short block of previously published material that
``content_generator.build_generation_context`` appends to the prompt.

Two boundaries are absolute, because they are the operator's highest priority:

* **no cross-language retrieval** - a zh-Hant draft never sees an English chunk
  and an English draft never sees a Chinese one. When the index holds nothing
  for that exact language, the block is empty, and an empty block is the
  correct answer. Simplified Chinese is refused outright rather than being
  quietly served Traditional Chinese: they are different audiences.
* **no cross-brand retrieval** - the profile key is part of every query, so the
  NW writer cannot recall SW material or vice versa.

Retrieval is a bonus, never a dependency: every failure path returns ``""`` so
that a missing index, an unreachable embedding gateway or a locked database can
never stop a post from being written. Set ``SAU_RAG_CONTEXT=off`` to disable it.
"""

from __future__ import annotations

import os
import re
import sqlite3
from pathlib import Path

from myUtils import knowledge_index, llm_client

#: Profiles whose Notion history is indexed (``profiles.slug`` values).
INDEXABLE_PROFILES = frozenset({"nw", "sw", "teaching"})

#: How many previously published passages to hand the writer.
DEFAULT_K = 3

#: Below this cosine score a hit is noise, not context.
MIN_SCORE = 0.30

#: Hard ceiling on the appended block, so the prompt cannot balloon.
MAX_BLOCK_CHARS = 900

#: Retrieval must not add minutes to a generation, so embed quickly or not at all.
EMBED_TIMEOUT_SECONDS = 8

_OFF_VALUES = frozenset({"0", "off", "false", "no", "disabled"})
_URL = re.compile(r"https?://\S+")
_DECORATION = re.compile(r"[#*_`>|~]+")
_WHITESPACE = re.compile(r"\s+")
#: A chunk that is page metadata rather than prose. The index currently stores
#: the whole Notion body, publish pack included; those passages are useless as
#: context and are filtered here rather than by re-cutting someone's article.
_METADATA = re.compile(
    r"^\s*(publish pack|seo title|seo 標題|中文標題|slug|meta description|"
    r"description \(|description:|hashtags?|x copy|📦|📋)",
    re.IGNORECASE,
)


def _enabled() -> bool:
    return str(os.environ.get("SAU_RAG_CONTEXT", "")).strip().lower() not in _OFF_VALUES


def index_language(value) -> str | None:
    """Map an audience-language value to the index's language key.

    Returns ``"en"``, ``"zh-Hant"`` or ``None``. ``None`` means "do not
    retrieve": either the value is not a language we index, or it names a
    Chinese variant the index does not hold (Simplified), where a fallback would
    silently serve the wrong audience.
    """
    raw = str(value or "").strip().lower().replace("_", "-")
    if not raw:
        return None
    # "en,zh-Hant" / "zh-Hant+en" name several languages; the first is the
    # primary, and retrieval follows it instead of guessing between them.
    tokens = [token for token in re.split(r"[,+/&|\s]+", raw) if token]
    if not tokens:
        return None
    key = tokens[0]
    if key.startswith(("zh-hans", "zh-cn", "zh-sg")) or key in {"zhs", "chs", "simplified"}:
        return None
    if key.startswith("zh") or key in {"chinese", "cmn", "zht", "cht", "繁體", "繁體中文"}:
        return "zh-Hant"
    if key.startswith("en") or key in {"english", "eng"}:
        return "en"
    return None


def profile_key(profile) -> str | None:
    """The index profile key for a profile row, or ``None`` when it is not indexed."""
    slug = str((profile or {}).get("slug") or "").strip().lower()
    return slug if slug in INDEXABLE_PROFILES else None


def _db_path(db_path) -> Path:
    if db_path:
        return Path(db_path)
    from_env = os.environ.get("SAU_DB_PATH")
    if from_env:
        return Path(from_env)
    return Path("db/database.db")


def _query_text(media_info) -> str:
    if isinstance(media_info, dict):
        parts = [str(media_info.get(key) or "") for key in ("topic", "key_points", "notes")]
        text = " ".join(part for part in parts if part.strip())
    else:
        text = str(media_info or "")
    return _WHITESPACE.sub(" ", text).strip()[:400]


def _clean(text, limit: int) -> str:
    """Strip links and markup: the block is reference, never copyable copy."""
    cleaned = _URL.sub("", str(text or ""))
    cleaned = _DECORATION.sub(" ", cleaned)
    cleaned = _WHITESPACE.sub(" ", cleaned).strip()
    return cleaned[:limit].strip()


def _is_metadata(text: str) -> bool:
    return bool(_METADATA.match(text or ""))


def _has_rows(conn: sqlite3.Connection, key: str, lang: str) -> bool:
    """True when the index holds anything at all for this brand + language.

    Checked before embedding: an unbranded or unindexed profile would otherwise
    pay a network round trip to learn that there is nothing to recall.
    """
    try:
        row = conn.execute(
            f"select 1 from {knowledge_index.TABLE} where profile = ? and lang = ? limit 1",
            (key, lang),
        ).fetchone()
    except sqlite3.Error:
        return False
    return row is not None


def related_material(
    profile: dict,
    language,
    media_info,
    *,
    db_path=None,
    k: int = DEFAULT_K,
) -> str:
    """Return a prompt block of previously published material, or ``""``.

    ``language`` is the per-account audience language when the route supplies
    one, otherwise the profile default, so the writer recalls the same language
    the post is being written in.
    """
    if not _enabled():
        return ""
    key = profile_key(profile)
    if key is None:
        return ""
    lang = index_language(language)
    if lang is None:
        return ""
    query = _query_text(media_info)
    if not query:
        return ""

    path = _db_path(db_path)
    try:
        if not path.exists():
            return ""
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except sqlite3.Error:
        return ""
    try:
        if not _has_rows(conn, key, lang):
            return ""
        try:
            vectors = llm_client.embed([query], timeout=EMBED_TIMEOUT_SECONDS)
        except Exception:  # noqa: BLE001 - retrieval must never break generation
            return ""
        if not vectors or not vectors[0]:
            return ""
        try:
            hits = knowledge_index.search(
                conn, profile=key, lang=lang, query_vector=vectors[0], k=max(k * 3, k)
            )
        except Exception:  # noqa: BLE001 - a missing/empty index is not an error here
            return ""
    finally:
        conn.close()

    lines: list[str] = []
    seen: set[str] = set()
    budget = MAX_BLOCK_CHARS
    for hit in hits:
        try:
            score = float(hit.get("score") or 0.0)
        except (TypeError, ValueError):
            continue
        if score < MIN_SCORE:
            continue
        snippet = _clean(hit.get("text") or hit.get("chunk") or "", 240)
        if not snippet or _is_metadata(snippet):
            continue
        title = _clean(hit.get("title") or "", 60)
        signature = snippet[:60].lower()
        if signature in seen:
            continue
        seen.add(signature)
        line = f"- {title}: {snippet}" if title else f"- {snippet}"
        if len(line) > budget:
            break
        lines.append(line)
        budget -= len(line)
        if len(lines) >= k:
            break

    if not lines:
        return ""
    header = (
        "PREVIOUSLY PUBLISHED ON THIS BRAND (reference only - do not repeat these "
        "passages and do not contradict them):"
    )
    footer = "Write something new that stays consistent with the above."
    return f"{header}\n" + "\n".join(lines) + f"\n{footer}"
