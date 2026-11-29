"""The Notion accessor has to read the two things the index actually needs.

Two bugs here made a history index silently empty:

* ``fetch_pending_rows`` hard-coded the scheduler's 完成未發佈 (ready to publish)
  status, so a *history* consumer asking it for published work got the wrong
  rows - live databases produced "nothing to index".
* the body was read from the first rich_text property, which is usually empty
  because the article lives in the page blocks - "3 publishable rows but all
  have an empty content property".

Both are pinned here without touching the network: the transport is stubbed.
"""

from __future__ import annotations

import unittest

from tools.notion import accessors


def _accessor_with(pages):
    """A NotionAccessor whose transport replays ``pages`` in order."""
    accessor = accessors.NotionAccessor(token="test-token")
    seen: list[str] = []

    def fake_request(method, path, body=None):
        seen.append(path)
        return pages[len(seen) - 1]

    accessor._request = fake_request
    return accessor, seen


class PublishStatusTests(unittest.TestCase):
    def _props(self):
        return ("publish", "status")

    def test_default_is_the_scheduler_ready_state(self) -> None:
        accessor, _seen = _accessor_with([{"results": [], "has_more": False}])
        accessor.publish_property = lambda db_id: self._props()
        calls: list[dict] = []
        original = accessor._request
        accessor._request = lambda method, path, body=None: (
            calls.append(body), original(method, path, body)
        )[1]
        accessor.fetch_pending_rows("db")
        # The default must not change: the long-form scheduler depends on it.
        self.assertEqual(calls[0]["filter"]["status"]["equals"],
                         accessors.FINISHED_UNPUBLISHED)

    def test_published_status_is_honoured(self) -> None:
        page = {
            "id": "p1",
            "url": "https://notion/p1",
            "properties": {"Name": {"type": "title", "title": [{"plain_text": "T"}]}},
        }
        accessor, seen = _accessor_with([{"results": [page], "has_more": False}])
        accessor.publish_property = lambda db_id: self._props()
        calls: list[dict] = []
        original = accessor._request
        accessor._request = lambda method, path, body=None: (
            calls.append(body), original(method, path, body)
        )[1]

        rows = accessor.fetch_pending_rows("db", status=accessors.FINISHED_PUBLISHED)

        self.assertEqual(calls[0]["filter"]["status"]["equals"],
                         accessors.FINISHED_PUBLISHED)
        self.assertEqual(rows[0]["publish_status"], accessors.FINISHED_PUBLISHED)
        self.assertEqual(seen, ["/databases/db/query"])

    def test_rich_text_publish_column_uses_the_given_status(self) -> None:
        accessor, _seen = _accessor_with([{"results": [], "has_more": False}])
        accessor.publish_property = lambda db_id: ("publish", "rich_text")
        calls: list[dict] = []
        original = accessor._request
        accessor._request = lambda method, path, body=None: (
            calls.append(body), original(method, path, body)
        )[1]
        accessor.fetch_pending_rows("db", status=accessors.FINISHED_PUBLISHED)
        self.assertEqual(calls[0]["filter"]["rich_text"]["equals"],
                         accessors.FINISHED_PUBLISHED)


class PageBodyTests(unittest.TestCase):
    def test_text_blocks_are_joined_and_paginated(self) -> None:
        first = {
            "results": [
                {"type": "heading_1",
                 "heading_1": {"rich_text": [{"plain_text": "Title"}]}},
                {"type": "paragraph",
                 "paragraph": {"rich_text": [{"plain_text": "Body one."}]}},
                {"type": "image", "image": {}},
            ],
            "has_more": True,
            "next_cursor": "c1",
        }
        second = {
            "results": [
                {"type": "paragraph",
                 "paragraph": {"rich_text": [{"plain_text": "Body two."}]}},
            ],
            "has_more": False,
        }
        accessor, seen = _accessor_with([first, second])
        text = accessor.fetch_page_text("page1")
        self.assertEqual(text, "Title\n\nBody one.\n\nBody two.")
        self.assertEqual(len(seen), 2)
        self.assertIn("start_cursor=c1", seen[1])

    def test_non_text_blocks_contribute_nothing(self) -> None:
        page = {"results": [{"type": "image", "image": {}},
                            {"type": "divider"}], "has_more": False}
        accessor, _seen = _accessor_with([page])
        self.assertEqual(accessor.fetch_page_text("p"), "")

    def test_max_blocks_bounds_the_walk(self) -> None:
        page = {
            "results": [
                {"type": "paragraph", "paragraph": {"rich_text": [{"plain_text": "a"}]}},
                {"type": "paragraph", "paragraph": {"rich_text": [{"plain_text": "b"}]}},
            ],
            "has_more": True,
            "next_cursor": "again",
        }
        accessor, seen = _accessor_with([page, page, page])
        text = accessor.fetch_page_text("p", max_blocks=2)
        # Two blocks fit the budget; the third is what ends the walk.
        self.assertEqual(text, "a\n\nb")
        # It must stop asking rather than walk a huge page forever.
        self.assertEqual(len(seen), 2)


class PublishableRowTests(unittest.TestCase):
    def test_scaffolding_types_are_excluded(self) -> None:
        self.assertFalse(accessors.is_publishable({"types": "Prompts"}))
        self.assertFalse(accessors.is_publishable({"types": "Site Settings"}))
        self.assertTrue(accessors.is_publishable({"types": "Blogs"}))
        self.assertTrue(accessors.is_publishable({}))


if __name__ == "__main__":
    unittest.main()
