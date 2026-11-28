"""Series must never publish out of order, and Notion already knows the order.

The operator maintains ``Film order`` (a number) and ``Featureimg`` (files) on
every row, and ``Types`` (select) says whether a row is content at all. None of
it was read: the accessor returned only page_id/title/content/url, so episodes
were scheduled in submit order and a series could publish episode 4 before 2.
"""

from __future__ import annotations

import unittest

from myUtils import notion_ordering, notion_posting
from tools.notion import accessors


def _row(page_id: str, order, *, category: str = "Health", brand: str = "nw") -> dict:
    return {
        "page_id": page_id,
        "title": f"episode {order}",
        "brand": brand,
        "category": category,
        "film_order": order,
    }


class FilmOrderValueTests(unittest.TestCase):
    def test_numeric_orders_are_read(self) -> None:
        self.assertEqual(notion_ordering.film_order({"film_order": 3}), 3)
        self.assertEqual(notion_ordering.film_order({"film_order": 2.0}), 2)

    def test_missing_or_boolean_is_not_an_episode_number(self) -> None:
        self.assertIsNone(notion_ordering.film_order({}))
        self.assertIsNone(notion_ordering.film_order({"film_order": None}))
        self.assertIsNone(notion_ordering.film_order({"film_order": True}))
        self.assertIsNone(notion_ordering.film_order({"film_order": "3"}))


class ChronologicalGuardTests(unittest.TestCase):
    def _scheduled(self, rows):
        return [
            {**row, "scheduled_at": f"2027-01-{index + 1:02d}T13:00:00"}
            for index, row in enumerate(rows)
        ]

    def test_in_order_batch_is_allowed(self) -> None:
        rows = self._scheduled([_row("a", 1), _row("b", 2), _row("c", 3)])
        notion_ordering.assert_chronological(rows)

    def test_earlier_episode_after_later_one_raises(self) -> None:
        rows = self._scheduled([_row("a", 2), _row("b", 1)])
        with self.assertRaises(notion_ordering.EpisodeOrderError) as caught:
            notion_ordering.assert_chronological(rows)
        self.assertIn("episode 1 would publish before episode 2", str(caught.exception))

    def test_inversion_inside_a_run_is_caught(self) -> None:
        # 1, 3, 2 - comparing only neighbours would miss this.
        rows = self._scheduled([_row("a", 1), _row("b", 3), _row("c", 2)])
        with self.assertRaises(notion_ordering.EpisodeOrderError):
            notion_ordering.assert_chronological(rows)

    def test_rows_without_an_order_are_ignored(self) -> None:
        rows = self._scheduled([_row("a", None), _row("b", 2), _row("c", None)])
        notion_ordering.assert_chronological(rows)

    def test_separate_series_do_not_constrain_each_other(self) -> None:
        rows = self._scheduled([
            _row("a", 5, category="Health"),
            _row("b", 1, category="Money"),
            _row("c", 6, category="Health"),
        ])
        notion_ordering.assert_chronological(rows)

    def test_brand_separates_otherwise_identical_categories(self) -> None:
        rows = self._scheduled([
            _row("a", 5, brand="nw"),
            _row("b", 1, brand="sw"),
        ])
        notion_ordering.assert_chronological(rows)

    def test_error_carries_the_conflicting_pair(self) -> None:
        rows = self._scheduled([_row("a", 7), _row("b", 2)])
        with self.assertRaises(notion_ordering.EpisodeOrderError) as caught:
            notion_ordering.assert_chronological(rows)
        self.assertEqual(caught.exception.details["earlier"], 2)
        self.assertEqual(caught.exception.details["later"], 7)

    def test_next_publishable_holds_the_inverted_tail(self) -> None:
        rows = self._scheduled([_row("a", 1), _row("b", 3), _row("c", 2)])
        kept = notion_ordering.next_publishable(rows)
        self.assertEqual([row["page_id"] for row in kept], ["a", "b"])


class SchedulerIntegrationTests(unittest.TestCase):
    def test_out_of_order_rows_refuse_to_schedule(self) -> None:
        rows = [_row("late", 2), _row("early", 1)]
        with self.assertRaises(notion_ordering.EpisodeOrderError):
            notion_posting.select_rows_to_schedule(rows, hour_utc=13)

    def test_in_order_rows_schedule_normally(self) -> None:
        rows = [_row("first", 1), _row("second", 2)]
        slots = notion_posting.select_rows_to_schedule(rows, hour_utc=13)
        self.assertEqual([slot.page_id for slot in slots], ["first", "second"])
        self.assertEqual(slots[0].account_id, notion_posting.BLOG_ACCOUNTS["nw"])


class AccessorFieldTests(unittest.TestCase):
    def _properties(self, **overrides) -> dict:
        properties = {
            "Name": {"type": "title", "title": [{"plain_text": "The Overlap Myth"}]},
            "Film order": {"type": "number", "number": 2},
            "Types": {"type": "select", "select": {"name": "YT trans"}},
            "Category": {"type": "select", "select": {"name": "Psychology"}},
            "Featureimg": {
                "type": "files",
                "files": [{"file": {"url": "https://files.notion/feature.jpg"}}],
            },
            "keyword": {"type": "rich_text", "rich_text": [{"plain_text": "attachment"}]},
            "meta": {"type": "rich_text", "rich_text": [{"plain_text": "meta blurb"}]},
        }
        properties.update(overrides)
        return properties

    def test_fields_the_scheduler_needs_are_extracted(self) -> None:
        fields = accessors._extract_fields(self._properties())
        self.assertEqual(fields["film_order"], 2)
        self.assertEqual(fields["types"], "YT trans")
        self.assertEqual(fields["category"], "Psychology")
        self.assertEqual(fields["featureimg"], "https://files.notion/feature.jpg")
        self.assertEqual(fields["keyword"], "attachment")
        self.assertEqual(fields["meta"], "meta blurb")

    def test_external_featureimg_url_is_used(self) -> None:
        properties = self._properties(Featureimg={
            "type": "files",
            "files": [{"external": {"url": "https://cdn.example/cover.png"}}],
        })
        self.assertEqual(
            accessors._extract_fields(properties)["featureimg"],
            "https://cdn.example/cover.png",
        )

    def test_empty_files_property_yields_no_url(self) -> None:
        properties = self._properties(Featureimg={"type": "files", "files": []})
        self.assertEqual(accessors._extract_fields(properties)["featureimg"], "")

    def test_absent_number_is_none_not_zero(self) -> None:
        properties = self._properties(**{"Film order": {"type": "number", "number": None}})
        self.assertIsNone(accessors._extract_fields(properties)["film_order"])

    def test_scaffolding_types_are_not_publishable(self) -> None:
        self.assertFalse(accessors.is_publishable({"types": "Prompts"}))
        self.assertFalse(accessors.is_publishable({"types": "Site Settings"}))
        self.assertTrue(accessors.is_publishable({"types": "YT trans"}))
        self.assertTrue(accessors.is_publishable({"types": "Blogs"}))
        # An unset type must not silently exclude content.
        self.assertTrue(accessors.is_publishable({}))


if __name__ == "__main__":
    unittest.main()
