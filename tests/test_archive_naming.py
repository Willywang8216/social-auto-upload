"""``myUtils/archive_naming.py``: traceable ``YYYYMMDD_<slug>_<pageid>`` names.

The naming scheme only pays off if two things hold, so that is what these tests
pin: a name never carries a character Google Drive or Windows refuses, and the
Notion page id — the only part that reconstructs the record's URL — survives
everything, including a title long enough to force truncation. Plus the index:
one header, no duplicate rows however often the archiving step re-runs.
"""

from __future__ import annotations

import csv
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path

from myUtils import archive_naming


# A real-shaped Notion page id: 32 hex characters.
PAGE_ID = "2f1c8a1e4b7d4c9e8a3b5d6f7e8a9b0c"

# Everything Google Drive and Windows reject, plus control characters.
ILLEGAL = '/\\:*?"<>|'
CONTROL = "\x00\x01\x1f\x7f"


def _illegal_chars_in(text: str) -> list[str]:
    return [char for char in text if char in ILLEGAL or ord(char) < 0x20 or char == "\x7f"]


class SlugifyTests(unittest.TestCase):
    def test_basic_slug(self):
        self.assertEqual(archive_naming.slugify("Autumn Skincare Tips"), "autumn-skincare-tips")

    def test_runs_collapse_and_edges_are_trimmed(self):
        self.assertEqual(archive_naming.slugify("  --Hello   ///  World--  "), "hello-world")

    def test_cjk_characters_survive(self):
        # Stripping these would leave "" and make every Chinese archive file
        # indistinguishable from the next.
        self.assertEqual(
            archive_naming.slugify("秋天乾燥肌 需要油"), "秋天乾燥肌-需要油"
        )

    def test_cjk_punctuation_is_a_separator_not_a_character(self):
        self.assertEqual(archive_naming.slugify("秋天。乾燥"), "秋天-乾燥")

    def test_accented_latin_folds_to_ascii(self):
        self.assertEqual(archive_naming.slugify("Café Crème"), "cafe-creme")

    def test_illegal_characters_become_separators(self):
        slug = archive_naming.slugify('a/b\\c:d*e?f"g<h>i|j')
        self.assertEqual(slug, "a-b-c-d-e-f-g-h-i-j")
        self.assertEqual(_illegal_chars_in(slug), [])

    def test_max_length_is_enforced_and_re_trimmed(self):
        slug = archive_naming.slugify("abcdefghij klmno", max_length=5)
        self.assertEqual(slug, "abcde")
        # No dangling separator after the cut.
        self.assertEqual(archive_naming.slugify("ab cd ef", max_length=3), "ab")

    def test_empty_inputs_give_an_empty_slug(self):
        for value in (None, "", "   ", "!!!", "🎉🎉"):
            with self.subTest(value=value):
                self.assertEqual(archive_naming.slugify(value), "")


class ArchiveFilenameTests(unittest.TestCase):
    def test_layout_is_date_slug_pageid(self):
        name = archive_naming.archive_filename(
            "Autumn Skincare", date(2026, 12, 1), PAGE_ID
        )
        self.assertEqual(name, f"20261201_autumn-skincare_{PAGE_ID}")

    def test_every_illegal_character_is_removed(self):
        name = archive_naming.archive_filename(
            f"a/b\\c:d*e?f\"g<h>i|j{CONTROL}k", date(2026, 12, 1), PAGE_ID
        )
        self.assertEqual(_illegal_chars_in(name), [])
        for char in ILLEGAL:
            self.assertNotIn(char, name)
        # The rest of the name is still intact and traceable.
        self.assertTrue(name.startswith("20261201_"))
        self.assertTrue(name.endswith(PAGE_ID))

    def test_illegal_characters_are_removed_from_suffix_and_page_id(self):
        name = archive_naming.archive_filename(
            "Post", date(2026, 12, 1), PAGE_ID, suffix="/1*0"
        )
        self.assertEqual(_illegal_chars_in(name), [])

    def test_cjk_title_survives(self):
        name = archive_naming.archive_filename("秋天乾燥肌需要油", date(2026, 12, 1), PAGE_ID)
        self.assertEqual(name, f"20261201_秋天乾燥肌需要油_{PAGE_ID}")

    def test_empty_title_still_yields_a_traceable_name(self):
        name = archive_naming.archive_filename("", date(2026, 12, 1), PAGE_ID)
        self.assertEqual(name, f"20261201_untitled_{PAGE_ID}")

    def test_page_id_survives_a_very_long_title(self):
        name = archive_naming.archive_filename("長" * 300, date(2026, 12, 1), PAGE_ID)
        self.assertLessEqual(len(name), 180)
        self.assertIn(PAGE_ID, name)
        self.assertTrue(name.startswith("20261201_"))
        self.assertTrue(name.endswith(PAGE_ID))

    def test_page_id_survives_a_budget_too_small_for_it(self):
        # The id is the one part that must never be traded for length.
        name = archive_naming.archive_filename(
            "Autumn Skincare", date(2026, 12, 1), PAGE_ID, max_length=20
        )
        self.assertIn(PAGE_ID, name)
        self.assertEqual(name, f"20261201_{PAGE_ID}")

    def test_pasted_notion_url_yields_the_bare_id(self):
        name = archive_naming.archive_filename(
            "Autumn Skincare",
            date(2026, 12, 1),
            f"https://www.notion.so/Autumn-Skincare-{PAGE_ID}?pvs=4",
        )
        self.assertEqual(name, f"20261201_autumn-skincare_{PAGE_ID}")

    def test_suffix_follows_the_page_id(self):
        name = archive_naming.archive_filename(
            "Post", date(2026, 12, 1), PAGE_ID, suffix=".txt"
        )
        self.assertTrue(name.endswith(f"_{PAGE_ID}.txt"))

    # -- published_at shapes ---------------------------------------------- #

    def test_date_datetime_and_iso_string_agree(self):
        expected = f"20261201_post_{PAGE_ID}"
        cases = {
            "date": date(2026, 12, 1),
            "naive datetime": datetime(2026, 12, 1, 9, 30, 0),
            "aware datetime": datetime(2026, 12, 1, 9, 30, 0, tzinfo=timezone.utc),
            "iso date": "2026-12-01",
            "iso datetime": "2026-12-01T09:30:00",
            "iso offset": "2026-12-01T09:30:00+08:00",
            "iso zulu": "2026-12-01T09:30:00Z",
        }
        for label, value in cases.items():
            with self.subTest(shape=label):
                self.assertEqual(
                    archive_naming.archive_filename("Post", value, PAGE_ID), expected
                )

    def test_missing_or_invalid_date_raises(self):
        for value in (None, "", "   ", "December 1, 2026", "2026-13-01", "not-a-date"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    archive_naming.archive_filename("Post", value, PAGE_ID)

    def test_missing_page_id_raises(self):
        for value in (None, "", "   "):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    archive_naming.archive_filename("Post", date(2026, 12, 1), value)

    # -- row convenience wrapper ------------------------------------------ #

    def test_archive_name_for_row_reads_title_and_page_id(self):
        row = {"title": "Autumn Skincare", "page_id": PAGE_ID}
        self.assertEqual(
            archive_naming.archive_name_for_row(row, published_at=date(2026, 12, 1)),
            f"20261201_autumn-skincare_{PAGE_ID}",
        )

    def test_archive_name_for_row_accepts_notion_field_names(self):
        row = {"name": "Autumn Skincare", "id": PAGE_ID}
        self.assertEqual(
            archive_naming.archive_name_for_row(
                row, published_at="2026-12-01", suffix=".mp4"
            ),
            f"20261201_autumn-skincare_{PAGE_ID}.mp4",
        )


class IndexTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "archive_index.csv"

    def tearDown(self):
        self.tmp.cleanup()

    def _row(self, page_id=PAGE_ID, name=None):
        return archive_naming.index_row(
            name or f"20261201_autumn-skincare_{page_id}",
            page_id=page_id,
            notion_url=archive_naming.notion_page_url(page_id),
            profile="Main",
            published_at=date(2026, 12, 1),
            size_bytes=1234,
        )

    def test_index_row_shape_is_the_documented_columns(self):
        self.assertEqual(
            self._row(),
            {
                "archive_filename": f"20261201_autumn-skincare_{PAGE_ID}",
                "page_id": PAGE_ID,
                "notion_url": f"https://www.notion.so/{PAGE_ID}",
                "profile": "Main",
                "published_at": "2026-12-01",
                "size_bytes": 1234,
            },
        )
        self.assertEqual(tuple(self._row().keys()), archive_naming.INDEX_COLUMNS)

    def test_write_index_writes_the_header_once_and_dedupes(self):
        self.assertEqual(archive_naming.write_index([self._row()], self.path), 1)
        # Re-running the archiving step must not add a second copy.
        self.assertEqual(archive_naming.write_index([self._row()], self.path), 0)

        with open(self.path, newline="", encoding="utf-8") as handle:
            rows = list(csv.reader(handle))

        self.assertEqual(rows[0], list(archive_naming.INDEX_COLUMNS))
        self.assertEqual(rows.count(list(archive_naming.INDEX_COLUMNS)), 1)
        self.assertEqual(len(rows), 2)  # header + one data row

    def test_write_index_appends_new_rows_and_tolerates_repeats_in_one_call(self):
        other = "3a2b1c0d9e8f7a6b5c4d3e2f1a0b9c8d"
        added = archive_naming.write_index(
            [self._row(), self._row(), self._row(page_id=other)], self.path
        )
        self.assertEqual(added, 2)

        with open(self.path, newline="", encoding="utf-8") as handle:
            rows = list(csv.DictReader(handle))

        self.assertEqual([row["page_id"] for row in rows], [PAGE_ID, other])
        self.assertEqual(rows[0]["published_at"], "2026-12-01")
        self.assertEqual(rows[0]["size_bytes"], "1234")

    def test_write_index_creates_missing_parent_directories(self):
        nested = Path(self.tmp.name) / "logs" / "archive" / "index.csv"
        self.assertEqual(archive_naming.write_index([self._row()], nested), 1)
        self.assertTrue(nested.exists())

    def test_notion_page_url_roundtrips_the_id_into_a_url(self):
        self.assertEqual(
            archive_naming.notion_page_url(PAGE_ID), f"https://www.notion.so/{PAGE_ID}"
        )
        # A dashed UUID is accepted too; the URL carries the canonical 32 hex.
        dashed = "2f1c8a1e-4b7d-4c9e-8a3b-5d6f7e8a9b0c"
        self.assertEqual(
            archive_naming.notion_page_url(dashed), f"https://www.notion.so/{PAGE_ID}"
        )


if __name__ == "__main__":
    unittest.main()
