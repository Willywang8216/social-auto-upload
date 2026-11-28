"""The knowledge index must chunk sanely, rank honestly and leak nothing.

The last class here is the reason the module exists: one table holds three
brands' copy, and a ``Teaching`` query must be incapable of returning
``Sexualwill`` text even when the Sexualwill vector is a perfect match. If that
test ever goes green-by-accident, the index starts feeding one brand's copy into
another brand's published article.

No network, no Notion, no LLM: everything runs against ``sqlite3(":memory:")``
with hand-written vectors.
"""

from __future__ import annotations

import sqlite3
import unittest

from myUtils import knowledge_index

COLUMNS = [
    "chunk_id",
    "page_id",
    "profile",
    "lang",
    "url",
    "published_at",
    "title",
    "summary",
    "chunk_index",
    "text",
    "embedding",
    "model",
    "indexed_at",
]


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    knowledge_index.ensure_schema(conn)
    return conn


def _paragraph(chars: int, seed: str = "alpha beta gamma delta epsilon zeta eta theta ") -> str:
    """A block of whole words at least ``chars`` characters long."""
    text = ""
    while len(text) < chars:
        text += seed
    return text.strip()


def _store(
    conn: sqlite3.Connection,
    page_id: str,
    *,
    profile: str = "teaching",
    lang: str = "en",
    chunks: list[str] | None = None,
    vectors: list[list[float]] | None = None,
) -> int:
    chunks = chunks or [f"passage from {page_id}"]
    vectors = vectors if vectors is not None else [[1.0, 0.0, 0.0] for _ in chunks]
    return knowledge_index.upsert_document(
        conn,
        page_id=page_id,
        profile=profile,
        lang=lang,
        title=f"title {page_id}",
        url=f"https://example.invalid/{page_id}",
        published_at=None,
        summary=f"summary {page_id}",
        chunks=chunks,
        vectors=vectors,
        model="test-model",
    )


class SchemaTests(unittest.TestCase):
    def test_columns_match_the_documented_shape(self) -> None:
        conn = _connect()
        columns = [row[1] for row in conn.execute("PRAGMA table_info(content_index)")]
        self.assertEqual(columns, COLUMNS)

    def test_scope_index_is_created(self) -> None:
        conn = _connect()
        indexes = [row[1] for row in conn.execute("PRAGMA index_list(content_index)")]
        self.assertIn("ix_content_index_scope", indexes)

    def test_ensure_schema_is_idempotent(self) -> None:
        conn = _connect()
        knowledge_index.ensure_schema(conn)
        knowledge_index.ensure_schema(conn)
        self.assertEqual(
            [row[1] for row in conn.execute("PRAGMA table_info(content_index)")], COLUMNS
        )

    def test_ensure_schema_upgrades_a_database_without_the_index(self) -> None:
        # An old database has the table but not the scope index; ensure_schema
        # must add it rather than fail on the existing table.
        conn = sqlite3.connect(":memory:")
        conn.execute(
            "CREATE TABLE content_index (chunk_id TEXT PRIMARY KEY, page_id TEXT NOT NULL, "
            "profile TEXT NOT NULL, lang TEXT NOT NULL, url TEXT, published_at TEXT, "
            "title TEXT, summary TEXT, chunk_index INTEGER NOT NULL, text TEXT NOT NULL, "
            "embedding BLOB, model TEXT, indexed_at TEXT)"
        )
        conn.commit()
        knowledge_index.ensure_schema(conn)
        indexes = [row[1] for row in conn.execute("PRAGMA index_list(content_index)")]
        self.assertIn("ix_content_index_scope", indexes)


class ChunkTextTests(unittest.TestCase):
    def test_empty_and_whitespace_input_returns_no_chunks(self) -> None:
        for text in ("", "   ", "\n\n", " \t\n \t\n "):
            self.assertEqual(knowledge_index.chunk_text(text), [], msg=repr(text))

    def test_short_paragraphs_are_merged(self) -> None:
        first = _paragraph(300, "one two three four five ")
        second = _paragraph(300, "six seven eight nine ten ")
        chunks = knowledge_index.chunk_text(f"{first}\n\n{second}")
        self.assertEqual(len(chunks), 1)
        self.assertIn(first, chunks[0])
        self.assertIn(second, chunks[0])
        self.assertLessEqual(len(chunks[0]), 800)

    def test_large_paragraphs_are_not_merged(self) -> None:
        first = _paragraph(700, "one two three four five ")
        second = _paragraph(700, "six seven eight nine ten ")
        chunks = knowledge_index.chunk_text(f"{first}\n\n{second}")
        self.assertEqual(len(chunks), 2)
        self.assertTrue(all(len(chunk) <= 800 for chunk in chunks))

    def test_oversized_paragraph_is_hard_split(self) -> None:
        text = _paragraph(3000)
        chunks = knowledge_index.chunk_text(text)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(chunk) <= 800 for chunk in chunks), [len(c) for c in chunks])
        self.assertEqual(" ".join(chunks).split(), text.split())

    def test_every_character_survives(self) -> None:
        text = "\n\n".join(
            [
                _paragraph(120, "short one "),
                _paragraph(2400, "long middle section with words "),
                _paragraph(90, "tail "),
            ]
        )
        chunks = knowledge_index.chunk_text(text)
        self.assertEqual(" ".join(chunks).split(), text.split())

    def test_single_line_breaks_do_not_split_a_paragraph(self) -> None:
        text = "first line\nsecond line\nthird line"
        self.assertEqual(knowledge_index.chunk_text(text), [text])

    def test_an_unbreakable_token_is_cut_on_a_grapheme_boundary(self) -> None:
        cluster = "\U0001F468\u200d\U0001F469\u200d\U0001F467\u200d\U0001F466"
        text = cluster * 40
        chunks = knowledge_index.chunk_text(text, min_chars=5, max_chars=10)
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertFalse(chunk.startswith("\u200d"), "cut inside a ZWJ sequence")
            self.assertFalse(chunk.endswith("\u200d"), "cut inside a ZWJ sequence")
        self.assertEqual("".join(chunks), text)

    def test_max_chars_must_be_positive(self) -> None:
        with self.assertRaises(ValueError):
            knowledge_index.chunk_text("text", max_chars=0)


class EmbeddingCodecTests(unittest.TestCase):
    def test_round_trip(self) -> None:
        vector = [0.25, -1.5, 3.0, 0.0]
        blob = knowledge_index.pack_embedding(vector)
        self.assertEqual(len(blob), 4 * len(vector))
        self.assertEqual(knowledge_index.unpack_embedding(blob), vector)

    def test_float32_precision_is_enough_for_ranking(self) -> None:
        vector = [0.1, 0.2, 0.3]
        restored = knowledge_index.unpack_embedding(knowledge_index.pack_embedding(vector))
        for original, copied in zip(vector, restored):
            self.assertAlmostEqual(original, copied, places=6)

    def test_degenerate_inputs(self) -> None:
        self.assertEqual(knowledge_index.pack_embedding([]), b"")
        self.assertEqual(knowledge_index.unpack_embedding(None), [])
        self.assertEqual(knowledge_index.unpack_embedding(b""), [])
        self.assertEqual(knowledge_index.unpack_embedding(b"\x01\x02"), [])  # not a whole float


class CosineTests(unittest.TestCase):
    def test_ordering(self) -> None:
        query = [1.0, 0.0, 0.0]
        same = knowledge_index.cosine(query, [2.0, 0.0, 0.0])
        adjacent = knowledge_index.cosine(query, [1.0, 1.0, 0.0])
        orthogonal = knowledge_index.cosine(query, [0.0, 1.0, 0.0])
        opposite = knowledge_index.cosine(query, [-1.0, 0.0, 0.0])
        self.assertAlmostEqual(same, 1.0, places=6)
        self.assertGreater(same, adjacent)
        self.assertGreater(adjacent, orthogonal)
        self.assertGreater(orthogonal, opposite)
        self.assertAlmostEqual(opposite, -1.0, places=6)

    def test_degenerate_inputs_return_zero(self) -> None:
        cases = [
            ([], []),
            ([], [1.0]),
            ([0.0, 0.0], [1.0, 1.0]),
            ([1.0, 2.0], [1.0, 2.0, 3.0]),
            ([1.0], []),
        ]
        for left, right in cases:
            self.assertEqual(knowledge_index.cosine(left, right), 0.0, msg=f"{left} {right}")


class UpsertTests(unittest.TestCase):
    def test_upsert_is_idempotent(self) -> None:
        conn = _connect()
        chunks = ["first chunk", "second chunk"]
        vectors = [[1.0, 0.0], [0.0, 1.0]]
        first = _store(conn, "page-1", chunks=chunks, vectors=vectors)
        second = _store(conn, "page-1", chunks=chunks, vectors=vectors)
        self.assertEqual((first, second), (2, 2))
        rows = conn.execute(
            "SELECT COUNT(*) FROM content_index WHERE page_id = ?", ("page-1",)
        ).fetchone()[0]
        self.assertEqual(rows, 2)

    def test_reindexing_replaces_old_chunks(self) -> None:
        conn = _connect()
        _store(conn, "page-1", chunks=["a", "b", "c"], vectors=[[1.0], [1.0], [1.0]])
        written = _store(conn, "page-1", chunks=["only one"], vectors=[[1.0]])
        self.assertEqual(written, 1)
        stored = conn.execute(
            "SELECT text FROM content_index WHERE page_id = ?", ("page-1",)
        ).fetchall()
        self.assertEqual([row[0] for row in stored], ["only one"])

    def test_chunk_vector_length_mismatch_is_rejected(self) -> None:
        conn = _connect()
        with self.assertRaises(ValueError):
            _store(conn, "page-1", chunks=["a", "b"], vectors=[[1.0]])
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM content_index").fetchone()[0], 0
        )

    def test_upsert_creates_the_table_when_it_is_missing(self) -> None:
        conn = sqlite3.connect(":memory:")  # no ensure_schema()
        self.assertEqual(_store(conn, "page-1"), 1)


class SearchTests(unittest.TestCase):
    def test_absent_table_returns_empty_and_does_not_raise(self) -> None:
        conn = sqlite3.connect(":memory:")
        result = knowledge_index.search(
            conn, profile="teaching", lang="en", query_vector=[1.0, 0.0], k=5
        )
        self.assertEqual(result, [])

    def test_empty_index_returns_empty(self) -> None:
        conn = _connect()
        self.assertEqual(
            knowledge_index.search(
                conn, profile="teaching", lang="en", query_vector=[1.0, 0.0]
            ),
            [],
        )

    def test_results_are_ranked_and_shaped(self) -> None:
        conn = _connect()
        _store(conn, "near", chunks=["near"], vectors=[[1.0, 0.0]])
        _store(conn, "far", chunks=["far"], vectors=[[0.0, 1.0]])
        hits = knowledge_index.search(
            conn, profile="teaching", lang="en", query_vector=[1.0, 0.0], k=5
        )
        self.assertEqual([hit["page_id"] for hit in hits], ["near", "far"])
        self.assertEqual(
            sorted(hits[0]),
            sorted(["page_id", "title", "url", "summary", "text", "chunk_index", "score"]),
        )
        self.assertAlmostEqual(hits[0]["score"], 1.0, places=5)

    def test_k_bounds_the_result(self) -> None:
        conn = _connect()
        for index in range(5):
            _store(conn, f"page-{index}", chunks=[f"chunk {index}"], vectors=[[1.0, 0.0]])
        hits = knowledge_index.search(
            conn, profile="teaching", lang="en", query_vector=[1.0, 0.0], k=2
        )
        self.assertEqual(len(hits), 2)

    def test_rows_without_an_embedding_do_not_raise(self) -> None:
        conn = _connect()
        _store(conn, "no-vector", chunks=["no vector"], vectors=[[]])
        hits = knowledge_index.search(
            conn, profile="teaching", lang="en", query_vector=[1.0, 0.0]
        )
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["score"], 0.0)


class BrandIsolationTests(unittest.TestCase):
    """A ``teaching`` query must be incapable of reaching ``sw`` content."""

    def setUp(self) -> None:
        self.conn = _connect()
        self.query = [1.0, 0.0, 0.0]
        # The Sexualwill chunk is an EXACT match for the query vector; the
        # Teaching chunk is orthogonal. Ranking alone would return sw first.
        _store(self.conn, "sw-page", profile="sw", chunks=["sexualwill passage"],
               vectors=[[1.0, 0.0, 0.0]])
        _store(self.conn, "teaching-page", profile="teaching", chunks=["teaching passage"],
               vectors=[[0.0, 1.0, 0.0]])

    def test_teaching_query_returns_only_teaching_content(self) -> None:
        hits = knowledge_index.search(
            self.conn, profile="teaching", lang="en", query_vector=self.query, k=10
        )
        self.assertEqual([hit["page_id"] for hit in hits], ["teaching-page"])
        self.assertNotIn("sexualwill passage", [hit["text"] for hit in hits])

    def test_the_leaking_vector_really_is_the_closest_one(self) -> None:
        # Proves the isolation is doing the work, not the distance: in the sw
        # slice the identical vector ranks first with a perfect score.
        hits = knowledge_index.search(
            self.conn, profile="sw", lang="en", query_vector=self.query
        )
        self.assertEqual(hits[0]["page_id"], "sw-page")
        self.assertAlmostEqual(hits[0]["score"], 1.0, places=5)

    def test_language_is_part_of_the_boundary(self) -> None:
        _store(self.conn, "teaching-zh", profile="teaching", lang="zh-Hant",
               chunks=["teaching zh passage"], vectors=[[1.0, 0.0, 0.0]])
        english = knowledge_index.search(
            self.conn, profile="teaching", lang="en", query_vector=self.query, k=10
        )
        chinese = knowledge_index.search(
            self.conn, profile="teaching", lang="zh-Hant", query_vector=self.query, k=10
        )
        self.assertEqual([hit["page_id"] for hit in english], ["teaching-page"])
        self.assertEqual([hit["page_id"] for hit in chinese], ["teaching-zh"])


class CoreClaimSummaryTests(unittest.TestCase):
    TEXT = "The overlap myth is wrong. People believe the two must collide. They do not."

    def test_empty_input_is_empty(self) -> None:
        self.assertEqual(knowledge_index.core_claim_summary(""), "")
        self.assertEqual(knowledge_index.core_claim_summary("   "), "")

    def test_fallback_is_the_first_sentence(self) -> None:
        summary = knowledge_index.core_claim_summary(self.TEXT)
        self.assertEqual(summary, "The overlap myth is wrong")
        self.assertTrue(self.TEXT.startswith(summary))

    def test_fallback_never_adds_words(self) -> None:
        summary = knowledge_index.core_claim_summary(self.TEXT, limit=3)
        self.assertEqual(summary, "The overlap myth")
        self.assertTrue(set(summary.split()) <= set(self.TEXT.split()))
        self.assertTrue(self.TEXT.startswith(summary))

    def test_limit_bounds_a_long_first_sentence(self) -> None:
        text = " ".join("word" for _ in range(300))
        summary = knowledge_index.core_claim_summary(text, limit=10)
        self.assertLessEqual(len(summary.split()), 10)
        self.assertTrue(text.startswith(summary))

    def test_unspaced_text_still_returns_a_prefix(self) -> None:
        text = "這是一段沒有任何空格的中文內容" * 5
        summary = knowledge_index.core_claim_summary(text, limit=6)
        self.assertTrue(text.startswith(summary))
        self.assertLessEqual(len(summary), 6)

    def test_generate_is_used_when_provided(self) -> None:
        prompts: list[str] = []

        def generate(prompt: str) -> str:
            prompts.append(prompt)
            return "the two do not have to collide"

        summary = knowledge_index.core_claim_summary(self.TEXT, generate=generate)
        self.assertEqual(summary, "the two do not have to collide")
        self.assertIn(self.TEXT, prompts[0])

    def test_generated_output_is_clipped(self) -> None:
        summary = knowledge_index.core_claim_summary(
            self.TEXT, limit=3, generate=lambda prompt: "one two three four five"
        )
        self.assertEqual(summary, "one two three")

    def test_a_failing_generate_falls_back_to_the_input(self) -> None:
        def generate(prompt: str) -> str:
            raise RuntimeError("gateway down")

        summary = knowledge_index.core_claim_summary(self.TEXT, generate=generate)
        self.assertEqual(summary, "The overlap myth is wrong")

    def test_an_empty_generate_result_falls_back_to_the_input(self) -> None:
        summary = knowledge_index.core_claim_summary(self.TEXT, generate=lambda prompt: "  ")
        self.assertEqual(summary, "The overlap myth is wrong")


if __name__ == "__main__":
    unittest.main()
