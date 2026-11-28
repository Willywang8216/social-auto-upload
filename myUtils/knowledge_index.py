"""SQLite-backed semantic index over the Notion long-form history.

Pure standard library (``sqlite3`` + ``struct`` + ``math``): there is no numpy
and no vector database to install, because this has to run inside the same
container as the publisher. Embeddings are stored as ``struct``-packed
little-endian float32 BLOBs and scored with a plain-Python cosine.

Why the metadata filter is load-bearing (cross-brand leakage)
-------------------------------------------------------------
One process, one embedding gateway, one table — but three brands that must never
see each other's copy: ``nw`` (nakedwill), ``sw`` (sexualwill) and ``teaching``
(the education blog). An embedding is just a point in the model's space; it
carries no notion of brand. A ``Teaching`` piece about health, money or
relationships lands *very* close to ``Sexualwill`` copy in that space —
measurably closer than to unrelated teaching material — so a pure
"rank everything, take the top-k" query happily hands Sexualwill paragraphs to
the Teaching copy writer, which then paraphrases them into a published
education post. That is not a ranking bug, it is a brand leak, and it is
irreversible once published.

So :func:`search` filters by scope **in SQL** (``WHERE profile = ? AND
lang = ?``) and only ranks inside that slice. The scoring loop in Python never
sees a row from another profile: the isolation boundary is the ``WHERE``
clause, not the sort order. Never widen it, never "fetch top-k then filter",
and never post-filter in the caller — a query for ``Teaching`` must be
*incapable* of returning ``Sexualwill`` text no matter how close the vector is.

Language is part of the same boundary for the same reason: a Chinese account
must not be fed English passages (and vice versa) that happen to sit nearby.

Public API
----------
``SCHEMA_SQL``, ``ensure_schema``, ``chunk_text``, ``pack_embedding``,
``unpack_embedding``, ``cosine``, ``upsert_document``, ``search``,
``core_claim_summary``.
"""

from __future__ import annotations

import math
import re
import sqlite3
import struct
import unicodedata
from datetime import datetime, timezone
from typing import Callable, Sequence

#: Table name, kept in one place so the DDL and every statement agree.
TABLE = "content_index"

#: ``profile`` values the rest of the pipeline uses. Not enforced by the schema
#: (the column is free text so a new brand does not need a migration) but every
#: caller in this repo passes one of these.
PROFILES = ("nw", "sw", "teaching")

#: ``lang`` values in use. Deliberately the same tokens
#: :func:`myUtils.content_language.audience_language` returns so an account and
#: an index slice can be compared without a translation table.
LANGS = ("en", "zh-Hant")

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS content_index (
    chunk_id TEXT PRIMARY KEY,
    page_id TEXT NOT NULL,
    profile TEXT NOT NULL,
    lang TEXT NOT NULL,
    url TEXT,
    published_at TEXT,
    title TEXT,
    summary TEXT,
    chunk_index INTEGER NOT NULL,
    text TEXT NOT NULL,
    embedding BLOB,
    model TEXT,
    indexed_at TEXT
);

CREATE INDEX IF NOT EXISTS ix_content_index_scope ON content_index(profile, lang);
"""


# ---------------------------------------------------------------------------
# schema
# ---------------------------------------------------------------------------
def _schema_statements(sql: str = SCHEMA_SQL) -> list[str]:
    """Split the DDL script into executable statements (``execute`` takes one)."""
    body = "\n".join(
        line for line in sql.splitlines() if not line.strip().startswith("--")
    )
    return [statement.strip() for statement in body.split(";") if statement.strip()]


def _table_exists(conn: sqlite3.Connection, name: str = TABLE) -> bool:
    try:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (name,),
        ).fetchone()
    except sqlite3.Error:  # pragma: no cover - a broken connection is the caller's problem
        return False
    return row is not None


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Create the table and the scope index when they are missing.

    Idempotent: every statement is ``IF NOT EXISTS``, so running it against a
    database that already has ``content_index`` — including one written by an
    older build that lacked ``ix_content_index_scope`` — changes nothing and
    adds the missing index. Safe to call before any read or write on a database
    of unknown vintage.

    The statements are executed individually rather than through
    ``executescript`` so this never commits a transaction the caller already
    has open (``executescript`` issues an implicit COMMIT first; DDL itself is
    not part of sqlite3's implicit transaction).
    """
    for statement in _schema_statements():
        conn.execute(statement)


# ---------------------------------------------------------------------------
# chunking
# ---------------------------------------------------------------------------
#: A blank line separates paragraphs; a single newline does not.
_PARAGRAPH_BREAK = re.compile(r"\n[ \t]*(?:\n[ \t]*)+")
_ZWJ = "\u200d"
_VARIATION_SELECTORS = frozenset({"\ufe0e", "\ufe0f"})


def _inside_grapheme(text: str, index: int) -> bool:
    """True when cutting *before* ``index`` would split one grapheme cluster.

    Python strings are already code points, so surrogate pairs cannot be split
    by slicing — but an emoji flag, a skin-tone modifier, a combining accent or
    a ZWJ family emoji would be torn in half, which corrupts the text that ends
    up in the embeddings and in the prompt.
    """
    if index <= 0 or index >= len(text):
        return False
    following = text[index]
    preceding = text[index - 1]
    if unicodedata.combining(following):
        return True
    if following in _VARIATION_SELECTORS or following == _ZWJ:
        return True
    if preceding == _ZWJ:
        return True
    if 0x1F3FB <= ord(following) <= 0x1F3FF:  # skin-tone modifier
        return True
    if 0x1F1E6 <= ord(preceding) <= 0x1F1FF and 0x1F1E6 <= ord(following) <= 0x1F1FF:
        return True  # regional-indicator pair: one flag
    return False


def _cut_at_grapheme(text: str, limit: int) -> tuple[str, str]:
    """``(head, tail)`` with ``len(head) <= limit`` and no cluster split."""
    cut = min(limit, len(text))
    while cut > 0 and _inside_grapheme(text, cut):
        cut -= 1
    if cut <= 0:  # one cluster longer than the whole budget: take it and move on
        cut = min(limit, len(text))
    return text[:cut], text[cut:]


def _paragraphs(text: str) -> list[str]:
    normalised = text.replace("\r\n", "\n").replace("\r", "\n")
    return [part.strip() for part in _PARAGRAPH_BREAK.split(normalised) if part.strip()]


def _hard_split(paragraph: str, max_chars: int) -> list[str]:
    """Break an over-long paragraph on whitespace, never inside a grapheme.

    Short paragraphs are returned untouched (including their internal newlines),
    so only the rare oversized block gets its whitespace normalised.
    """
    if len(paragraph) <= max_chars:
        return [paragraph]
    pieces: list[str] = []
    current = ""
    for word in paragraph.split():
        if current and len(current) + 1 + len(word) <= max_chars:
            current = f"{current} {word}"
            continue
        if current:
            pieces.append(current)
            current = ""
        while len(word) > max_chars:  # a single token longer than the budget
            head, word = _cut_at_grapheme(word, max_chars)
            pieces.append(head)
        current = word
    if current:
        pieces.append(current)
    return pieces


def chunk_text(text: str, *, min_chars: int = 500, max_chars: int = 800) -> list[str]:
    """Split ``text`` into paragraph-aware chunks of roughly ``min_chars``..``max_chars``.

    * paragraphs are separated by blank lines and never merged across one
      unless the result stays within ``max_chars``;
    * a paragraph longer than ``max_chars`` is hard-split on whitespace (a
      single unbreakable token is cut on a grapheme boundary);
    * whitespace-only or empty input returns ``[]``.

    Characters are preserved: ``" ".join(chunk_text(text)).split()`` equals
    ``text.split()`` (every word survives, once, in order). Only the
    inter-paragraph whitespace runs are normalised, and the chunks are separate
    strings, so a chunk boundary neither inserts nor drops a word.
    """
    max_chars = int(max_chars)
    if max_chars < 1:
        raise ValueError("max_chars must be at least 1")
    min_chars = max(0, int(min_chars))

    paragraphs = _paragraphs(str(text or ""))
    if not paragraphs:
        return []

    units: list[str] = []
    for paragraph in paragraphs:
        units.extend(_hard_split(paragraph, max_chars))

    chunks: list[str] = []
    current = ""
    for unit in units:
        if not current:
            current = unit
            continue
        candidate = f"{current}\n\n{unit}"
        if len(current) < min_chars and len(candidate) <= max_chars:
            current = candidate
        else:
            chunks.append(current)
            current = unit
    if current:
        chunks.append(current)
    return [chunk for chunk in chunks if chunk.strip()]


# ---------------------------------------------------------------------------
# embedding codec
# ---------------------------------------------------------------------------
def pack_embedding(vector: Sequence[float]) -> bytes:
    """Pack a vector as little-endian float32 (half the size of JSON text)."""
    if not vector:
        return b""
    values = [float(value) for value in vector]
    return struct.pack(f"<{len(values)}f", *values)


def unpack_embedding(blob) -> list[float]:
    """Inverse of :func:`pack_embedding`; ``None``/empty/foreign bytes give ``[]``.

    A blob written by a different code path (or truncated by a half-finished
    copy) must not raise inside a search, so an unusable tail is ignored.
    """
    if not blob:
        return []
    try:
        data = bytes(blob)
    except (TypeError, ValueError):
        return []
    usable = len(data) - (len(data) % 4)
    if usable <= 0:
        return []
    return list(struct.unpack(f"<{usable // 4}f", data[:usable]))


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    """Cosine similarity in ``[-1, 1]``; ``0.0`` for empty/mismatched/zero vectors.

    Degenerate input is a normal condition here (a page indexed before the
    embedding gateway was configured has ``embedding = NULL``), and a search
    that raises because one row is unrankable would take the whole query down.
    """
    try:
        if not a or not b or len(a) != len(b):
            return 0.0
    except TypeError:  # not a sequence; fall back to materialising it
        try:
            a, b = list(a), list(b)
        except TypeError:
            return 0.0
        if not a or not b or len(a) != len(b):
            return 0.0
    dot = 0.0
    norm_a = 0.0
    norm_b = 0.0
    try:
        for left, right in zip(a, b):
            x = float(left)
            y = float(right)
            dot += x * y
            norm_a += x * x
            norm_b += y * y
    except (TypeError, ValueError):
        return 0.0
    if norm_a <= 0.0 or norm_b <= 0.0:
        return 0.0
    return dot / (math.sqrt(norm_a) * math.sqrt(norm_b))


# ---------------------------------------------------------------------------
# writes
# ---------------------------------------------------------------------------
_INSERT_SQL = f"""
INSERT INTO {TABLE} (
    chunk_id, page_id, profile, lang, url, published_at, title, summary,
    chunk_index, text, embedding, model, indexed_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


def upsert_document(
    conn: sqlite3.Connection,
    *,
    page_id: str,
    profile: str,
    lang: str,
    title: str,
    url: str | None,
    published_at: str | None,
    summary: str | None,
    chunks: Sequence[str],
    vectors: Sequence[Sequence[float]],
    model: str | None,
) -> int:
    """Replace every indexed chunk of ``page_id`` with the given ones.

    The delete and the inserts run in one transaction, so re-indexing a page is
    atomic: a crash midway leaves the previous version intact instead of a page
    with half its chunks missing. Idempotent — indexing the same page twice
    leaves exactly the same rows (``chunk_id`` is derived from the position).

    Raises ``ValueError`` when ``len(chunks) != len(vectors)``: misaligned
    embeddings would attach the wrong vector to the wrong text and silently
    poison retrieval, so this must fail loudly at the point of the mistake.

    Returns the number of rows written.
    """
    chunk_list = [str(chunk) for chunk in (chunks or ())]
    vector_list = list(vectors or ())
    if len(chunk_list) != len(vector_list):
        raise ValueError(
            f"chunks/vectors length mismatch for page {page_id}: "
            f"{len(chunk_list)} chunks vs {len(vector_list)} vectors"
        )
    if not _table_exists(conn):
        ensure_schema(conn)

    key = str(page_id)
    indexed_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    rows = [
        (
            f"{key}:{index:04d}",
            key,
            str(profile),
            str(lang),
            url,
            published_at,
            title,
            summary,
            index,
            text,
            pack_embedding(vector),
            model,
            indexed_at,
        )
        for index, (text, vector) in enumerate(zip(chunk_list, vector_list))
    ]
    with conn:  # single transaction: the delete and the inserts commit together
        conn.execute(f"DELETE FROM {TABLE} WHERE page_id = ?", (key,))
        if rows:
            conn.executemany(_INSERT_SQL, rows)
    return len(rows)


# ---------------------------------------------------------------------------
# reads
# ---------------------------------------------------------------------------
_SELECT_SCOPE_SQL = f"""
SELECT page_id, title, url, summary, text, chunk_index, embedding
FROM {TABLE}
WHERE profile = ? AND lang = ?
"""


def search(
    conn: sqlite3.Connection,
    *,
    profile: str,
    lang: str,
    query_vector: Sequence[float],
    k: int = 5,
) -> list[dict]:
    """Top-``k`` chunks **inside** ``(profile, lang)``, best cosine first.

    The ``WHERE profile = ? AND lang = ?`` clause is the isolation boundary:
    a ``teaching`` query cannot see ``sw``/``nw`` rows at all, however close
    their vectors are (see the module docstring — this is the cross-brand leak
    guard, not an optimisation). Ranking happens afterwards, in Python, inside
    the already-narrowed slice.

    Never raises: a missing table (a database written before this module
    existed), an empty index or a row without an embedding simply yields fewer
    results — ``[]`` when there is nothing to return. An assistant that cannot
    search should write without retrieved context, not crash the campaign.

    Returns dicts with ``page_id, title, url, summary, text, chunk_index,
    score``.
    """
    try:
        limit = int(k)
    except (TypeError, ValueError):
        limit = 5
    if limit <= 0 or not query_vector:
        return []
    try:
        rows = conn.execute(_SELECT_SCOPE_SQL, (str(profile), str(lang))).fetchall()
    except sqlite3.Error:
        return []

    scored: list[dict] = []
    for page_id, title, url, summary, text, chunk_index, blob in rows:
        scored.append(
            {
                "page_id": page_id,
                "title": title,
                "url": url,
                "summary": summary,
                "text": text,
                "chunk_index": int(chunk_index or 0),
                "score": cosine(query_vector, unpack_embedding(blob)),
            }
        )
    scored.sort(key=lambda item: item["score"], reverse=True)
    return scored[:limit]


# ---------------------------------------------------------------------------
# summaries
# ---------------------------------------------------------------------------
#: Asking for one sentence and nothing else keeps the summary usable as prompt
#: context and as the ``summary`` column.
_CLAIM_PROMPT = (
    "State the single core claim of the passage below as one plain sentence of "
    "at most {limit} words.\n"
    "Use only what the passage says: do not add facts, numbers, names, "
    "opinions or claims that are not in it.\n"
    "Reply with the sentence only - no preamble, no quotes, no markdown.\n\n"
    "PASSAGE:\n{passage}"
)
#: The prompt is bounded so one oversized page cannot blow the context window.
_PROMPT_PASSAGE_CHARS = 4000
#: A sentence ends after ``.``/``!``/``?``/``。``/``！``/``？``/``…`` only when a
#: space or the end of the text follows — otherwise ``3.5`` would end it.
_SENTENCE_END = re.compile(r"[.!?。！？…]+(?=\s|$)")


def _first_sentence(text: str) -> str:
    match = _SENTENCE_END.search(text)
    if match and match.start() > 0:
        return text[: match.start()].strip()
    return text.strip()


def _clip_text(text: str, limit: int) -> str:
    """Keep at most ``limit`` words — always a prefix of ``text``, never new words."""
    words = text.split()
    if not words:
        return ""
    if len(words) == 1:
        # A single unspaced run (CJK, a URL, a hash) has no word boundary to
        # clip on; cut characters so the result is still a prefix of the input.
        return words[0][:limit] if len(words[0]) > limit else words[0]
    return " ".join(words[:limit])


def core_claim_summary(
    text: str,
    *,
    limit: int = 100,
    generate: Callable[[str], str] | None = None,
) -> str:
    """One-sentence summary of ``text``, at most ``limit`` words.

    With ``generate`` (a callable taking a prompt and returning text — e.g.
    ``lambda prompt: llm_client.generate_chat_completion(SYSTEM, prompt)``, whose
    ``.content`` is accepted too) the model writes the claim; a raising or empty
    generator falls back rather than failing the caller, because a summary is
    never worth losing a campaign over.

    Without it, or when the model returns nothing, the fallback is the first
    sentence of the input, clipped to ``limit`` words. That path cannot invent
    anything: every word comes from ``text``, and the result is a prefix of it.
    """
    source = str(text or "").strip()
    if not source:
        return ""
    try:
        max_words = int(limit)
    except (TypeError, ValueError):
        max_words = 100
    max_words = max(1, max_words)

    if callable(generate):
        prompt = _CLAIM_PROMPT.format(
            limit=max_words, passage=source[:_PROMPT_PASSAGE_CHARS]
        )
        try:
            produced = generate(prompt)
        except Exception:  # noqa: BLE001 - a broken summariser must not lose the text
            produced = ""
        produced = getattr(produced, "content", produced)  # ChatCompletionResult
        summary = _clip_text(str(produced or "").strip(), max_words)
        if summary:
            return summary

    return _clip_text(_first_sentence(source), max_words)
