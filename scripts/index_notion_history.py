#!/usr/bin/env python3
"""Index the Notion long-form history into the semantic index.

The publish pipeline currently writes every caption from scratch, so a new
Teaching/NW/SW piece repeats what the operator already published last month —
or contradicts it. This script fills ``content_index`` (see
``myUtils/knowledge_index.py``) from the Notion databases so a later commit can
retrieve the closest past passages before writing.

Dry-run by default, because embedding costs money and a wrong ``--profile``
would put one brand's copy into another brand's slice:

    python scripts/index_notion_history.py --profile teaching
    python scripts/index_notion_history.py --profile teaching --apply --batch 32
    python scripts/index_notion_history.py --profile nw --lang en --limit 20 --apply

Reads ``NOTION_TOKEN`` (or ``NOTION_TOKEN_FILE``) through
``tools/notion/accessors.py`` — the token is never printed, and an error message
is redacted before it reaches the terminal.

Exit codes: ``0`` indexed (or, in dry-run, would index), ``2`` nothing to do,
``1`` any failure.
"""

from __future__ import annotations

import argparse
import os
import re
import sqlite3
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from myUtils import content_language  # noqa: E402
from myUtils import knowledge_index  # noqa: E402
from myUtils import llm_client  # noqa: E402
from myUtils import notion_posting  # noqa: E402
from tools.notion import accessors  # noqa: E402

#: The two databases the scheduler already knows about. Teaching has no constant
#: in ``notion_posting`` yet, so its id comes from the environment rather than
#: being guessed (indexing the wrong database would write another brand's rows
#: under ``profile="teaching"``, which is exactly the leak the scope column
#: exists to prevent).
PROFILE_DB_IDS = {
    "nw": notion_posting.NW_DB_ID,
    "sw": notion_posting.SW_DB_ID,
}
TEACHING_DB_ID_ENV = "NOTION_TEACHING_DB_ID"
TEACHING_DB_ID_ENV_ALIASES = (TEACHING_DB_ID_ENV, "SAU_TEACHING_NOTION_DB_ID")

#: Kept in sync with ``llm_client.embed``'s resolution order so the ``model``
#: column records the model whose vectors are actually stored.
EMBEDDING_MODEL_ENV = "SAU_LLM_EMBEDDING_MODEL"
DEFAULT_EMBEDDING_MODEL = "text-embedding-3-small"

#: Characters of a title shown in the plan table.
TITLE_WIDTH = 58
#: Rows printed before the table is truncated (the totals are always printed).
MAX_TABLE_ROWS = 40

#: ``secret_…`` / ``ntn_…`` (Notion) and ``sk-…`` (the LLM gateway). Whatever
#: lands in an exception message, none of these reach the terminal.
_SECRET_RE = re.compile(r"(?:secret_|ntn_|sk-)[A-Za-z0-9_\-]{10,}")


def _redact(value) -> str:
    text = _SECRET_RE.sub("<redacted>", str(value))
    return " ".join(text.split())[:400]


# ---------------------------------------------------------------------------
# configuration
# ---------------------------------------------------------------------------
def _db_id(profile: str) -> str:
    """The Notion database id for ``profile``, or a clear error."""
    if profile in PROFILE_DB_IDS:
        return PROFILE_DB_IDS[profile]
    for name in TEACHING_DB_ID_ENV_ALIASES:
        value = (os.environ.get(name) or "").strip()
        if value:
            return value
    raise RuntimeError(
        f"no Notion database id for the {profile!r} profile; set {TEACHING_DB_ID_ENV}"
    )


def _resolve_db_path(value: str | None) -> Path:
    """``--db-path`` > ``SAU_DB_PATH`` > the project default."""
    if value:
        return Path(value).expanduser()
    try:
        from utils.conf_defaults import default_db_path
    except ImportError:  # pragma: no cover - only without the repo on the path
        return REPO / "db" / "database.db"
    return Path(default_db_path())


def _embedding_model() -> str:
    return (os.environ.get(EMBEDDING_MODEL_ENV) or DEFAULT_EMBEDDING_MODEL).strip()


def _row_lang(requested: str | None, text: str) -> str:
    """``--lang`` when given, else the row's own language (``en`` / ``zh-Hant``).

    Uses :mod:`myUtils.content_language` rather than a second detector: the
    index slice has to use the same language tokens the accounts do, or a
    Chinese account can never match a ``zh-Hant`` chunk.
    """
    if requested and requested != "auto":
        return requested
    return "zh-Hant" if content_language.classify_text(text) == "zh" else "en"


# ---------------------------------------------------------------------------
# rows
# ---------------------------------------------------------------------------
def _row_text(row: dict) -> str:
    """The row body to index.

    ``NotionAccessor.fetch_pending_rows`` returns the first non-publish
    ``rich_text`` property as ``content``; rows whose body lives only in the
    page blocks come back empty and are reported as skipped rather than indexed
    as an empty document.
    """
    return str(row.get("content") or "").strip()


def _row_title(row: dict) -> str:
    return str(row.get("title") or row.get("page_id") or "").strip()


TEACHING_STATUS_PROPERTY_ENV = "SAU_NOTION_TEACHING_STATUS_PROPERTY"
TEACHING_STATUS_VALUE_ENV = "SAU_NOTION_TEACHING_STATUS_VALUE"


def _history_filter(profile: str) -> tuple[str | None, str]:
    """Which property/value means "already published" for this brand.

    NW and SW share the scheduler's ``publish`` column. The Teaching database
    marks a piece as live in 網站狀態 (its 狀態 column tracks the writing
    lifecycle instead), so a single hard-coded status silently indexes nothing.
    """
    if profile == "teaching":
        prop = (os.environ.get(TEACHING_STATUS_PROPERTY_ENV) or "網站狀態").strip()
        value = (os.environ.get(TEACHING_STATUS_VALUE_ENV) or "已發布").strip()
        return prop, value
    return None, accessors.FINISHED_PUBLISHED


def _fetch_rows(db_id: str, limit: int, profile: str = "") -> tuple[list[dict], int]:
    """Already-published rows, plus the count of scaffolding skipped.

    A history index has to read 完成已發佈, not the scheduler's 完成未發佈.
    With the scheduler's status this CLI reported "nothing to index" against
    live databases that hold hundreds of published pieces - the retrieval
    feature would have shipped with a permanently empty index.
    """
    accessor = accessors.NotionAccessor()
    kept: list[dict] = []
    skipped = 0
    property_name, status = _history_filter(profile)
    for row in accessor.fetch_pending_rows(
        db_id, status=status, property_name=property_name
    ):
        if limit and len(kept) >= limit:
            break
        if not accessors.is_publishable(row):
            # Prompts / site settings: operator scaffolding, never content.
            skipped += 1
            continue
        # The article lives in the page body. The first rich_text property is
        # either blank (NW/SW) or worse, a relation index - the Teaching
        # database puts "候選（未核實）：..." in 關聯候選, which is metadata,
        # not prose. Read the body and keep whichever is genuinely longer, so a
        # one-line property can never stand in for a 4,000-character article.
        try:
            body = accessor.fetch_page_text(str(row.get("page_id") or ""))
        except Exception:  # noqa: BLE001 - one unreadable page must not stop the run
            body = ""
        if len(body.strip()) > len(str(row.get("content") or "").strip()):
            row["content"] = body
        kept.append(row)
    return kept, skipped


def _plan(rows: list[dict], requested_lang: str | None) -> tuple[list[tuple], int]:
    """``[(row, text, chunks, lang)]`` for the rows that have something to index."""
    planned: list[tuple] = []
    empty = 0
    for row in rows:
        text = _row_text(row)
        chunks = knowledge_index.chunk_text(text)
        if not chunks:
            empty += 1
            continue
        planned.append((row, text, chunks, _row_lang(requested_lang, text)))
    return planned, empty


# ---------------------------------------------------------------------------
# output
# ---------------------------------------------------------------------------
def _print_plan(planned: list[tuple], *, profile: str, db_path: Path,
                skipped: int, empty: int) -> None:
    total_chunks = sum(len(chunks) for _row, _text, chunks, _lang in planned)
    print(f"profile={profile}  db={db_path}")
    print("dry-run: nothing written (use --apply to embed and index)")
    print(f"{'chunks':>6}  {'profile':<9}  {'lang':<8}  title")
    for row, _text, chunks, lang in planned[:MAX_TABLE_ROWS]:
        print(f"{len(chunks):>6}  {profile:<9}  {lang:<8}  {_row_title(row)[:TITLE_WIDTH]}")
    if len(planned) > MAX_TABLE_ROWS:
        print(f"{'':>6}  ... {len(planned) - MAX_TABLE_ROWS} more rows not shown")
    print(
        f"total: {len(planned)} pages, {total_chunks} chunks; "
        f"skipped {skipped} non-publishable, {empty} empty"
    )


# ---------------------------------------------------------------------------
# write
# ---------------------------------------------------------------------------
_EMBED_PACING_SECONDS = 2.0


def _embed_with_retry(texts, *, model: str, attempts: int = 5, base_delay: float = 5.0):
    """Embed one batch, riding out rate limits instead of aborting the whole run.

    The embedder is a single pinned gateway now, so a bare ``embed()`` call has no
    second endpoint to fall back to: one HTTP 429 used to kill a twenty-minute
    index build halfway through a profile. Back off and retry; the batch is
    idempotent and ``upsert_document`` replaces a page's chunks wholesale.
    """
    import time

    delay = base_delay
    for attempt in range(1, attempts + 1):
        try:
            vectors = llm_client.embed(texts, model=model)
            # The gateway answers 422 (not 429) once a burst exceeds its quota,
            # and a 47-page profile is ~60 back-to-back batches. Pace them.
            time.sleep(_EMBED_PACING_SECONDS)
            return vectors
        except Exception as exc:  # noqa: BLE001 - retry any transport/gateway error
            if attempt == attempts:
                raise
            print(
                f"embedding batch failed (attempt {attempt}/{attempts}), "
                f"retrying in {delay:.0f}s: {str(exc)[:140]}",
                file=sys.stderr,
            )
            time.sleep(delay)
            delay = min(delay * 2, 60.0)
    raise RuntimeError("unreachable")


def _write(planned: list[tuple], *, args, db_path: Path) -> int:
    """Embed every chunk and upsert each page (one transaction per page)."""
    model = _embedding_model()
    conn = sqlite3.connect(str(db_path))
    written = 0
    pages = 0
    try:
        knowledge_index.ensure_schema(conn)
        for row, text, chunks, lang in planned:
            page_id = str(row.get("page_id") or "")
            if not page_id:
                print("warning: skipping a row without a page_id", file=sys.stderr)
                continue
            kept: list[str] = []
            dropped: list[int] = []
            vectors: list[list[float]] = []
            for start in range(0, len(chunks), args.batch):
                batch = chunks[start:start + args.batch]
                try:
                    batch_vectors = _embed_with_retry(batch, model=model)
                except Exception:
                    # One chunk the gateway refuses must not cost the whole
                    # profile - that is how 1,821 chunks collapsed to 299. Fall
                    # back to embedding this batch one chunk at a time and keep
                    # everything that works, reporting what did not.
                    for offset, chunk in enumerate(batch):
                        try:
                            vectors.append(
                                _embed_with_retry([chunk], model=model, attempts=2)[0]
                            )
                            kept.append(chunk)
                        except Exception:
                            dropped.append(start + offset)
                    continue
                kept.extend(batch)
                vectors.extend(batch_vectors)
            if len(vectors) != len(kept):
                # Never let upsert_document(zip()) pair a vector with the wrong
                # text: the mismatch is an upstream bug, not something to pad.
                raise RuntimeError(
                    f"embedding count mismatch for {page_id}: "
                    f"{len(kept)} chunks vs {len(vectors)} vectors"
                )
            if not kept:
                print(
                    f"warning: no embeddable chunks for {page_id}; skipping page",
                    file=sys.stderr,
                )
                continue
            written += knowledge_index.upsert_document(
                conn,
                page_id=page_id,
                profile=args.profile,
                lang=lang,
                title=_row_title(row),
                url=row.get("url"),
                published_at=row.get("published_at"),
                summary=knowledge_index.core_claim_summary(text, limit=40),
                chunks=kept,
                vectors=vectors,
                model=model,
            )
            pages += 1
            note = f"  ({len(dropped)} unembeddable skipped)" if dropped else ""
            print(
                f"{len(kept):>6} chunks  {lang:<8}  "
                f"{_row_title(row)[:TITLE_WIDTH]}{note}"
            )
    finally:
        conn.close()
    print(f"indexed {written} chunks from {pages} pages into {db_path} (model {model})")
    return 0


# ---------------------------------------------------------------------------
# cli
# ---------------------------------------------------------------------------
def _parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Build the semantic index from the Notion long-form databases. "
            "Dry-run unless --apply is given."
        ),
    )
    parser.add_argument(
        "--profile",
        required=True,
        choices=("nw", "sw", "teaching"),
        help="which brand the rows belong to (the index's isolation key)",
    )
    parser.add_argument(
        "--lang",
        default="auto",
        choices=("auto", "en", "zh-Hant"),
        help="language of the rows; 'auto' detects it per row (default: auto)",
    )
    parser.add_argument(
        "--db-path",
        default=None,
        help="SQLite database (default: $SAU_DB_PATH or db/database.db)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="index at most N publishable rows (0 = all, default: 0)",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="embed and write; without it the script only prints what it would do",
    )
    parser.add_argument(
        "--batch",
        type=int,
        default=32,
        help="chunks per embedding request (default: 32)",
    )
    args = parser.parse_args(argv)
    if args.batch < 1:
        parser.error("--batch must be at least 1")
    if args.limit < 0:
        parser.error("--limit must be 0 or more")
    return args


def _run(args: argparse.Namespace) -> int:
    db_id = _db_id(args.profile)
    db_path = _resolve_db_path(args.db_path)
    rows, skipped = _fetch_rows(db_id, args.limit, args.profile)
    if not rows:
        print(f"nothing to index: no publishable rows in the {args.profile} database")
        return 2
    planned, empty = _plan(rows, args.lang)
    if not planned:
        print(
            f"nothing to index: {len(rows)} publishable rows but all have an empty "
            f"content property"
        )
        return 2
    if not args.apply:
        _print_plan(planned, profile=args.profile, db_path=db_path,
                    skipped=skipped, empty=empty)
        return 0
    return _write(planned, args=args, db_path=db_path)


def main(argv=None) -> int:
    args = _parse_args(argv)
    try:
        return _run(args)
    except KeyboardInterrupt:  # pragma: no cover - operator interrupt
        raise
    except Exception as exc:  # noqa: BLE001 - the CLI reports, it does not traceback
        print(f"error: {_redact(exc)}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
