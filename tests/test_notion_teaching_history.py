"""Teaching's database marks publication differently, and stores prose in the page body."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from tools.notion import accessors

REPO = Path(__file__).resolve().parents[1]


def _indexer():
    spec = importlib.util.spec_from_file_location("sau_indexer", REPO / "scripts" / "index_notion_history.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeAccessor:
    def __init__(self, rows, bodies):
        self._rows = rows
        self._bodies = bodies
        self.calls = []

    def fetch_pending_rows(self, db_id, *, status, property_name=None):
        self.calls.append({"db_id": db_id, "status": status, "property_name": property_name})
        return [dict(r) for r in self._rows]

    def fetch_page_text(self, page_id):
        return self._bodies.get(page_id, "")


def test_teaching_publishes_through_site_status(monkeypatch):
    idx = _indexer()
    monkeypatch.delenv(idx.TEACHING_STATUS_PROPERTY_ENV, raising=False)
    monkeypatch.delenv(idx.TEACHING_STATUS_VALUE_ENV, raising=False)

    assert idx._history_filter("teaching") == ("網站狀態", "已發布")


def test_other_brands_keep_the_scheduler_column(monkeypatch):
    idx = _indexer()
    for profile in ("nw", "sw"):
        assert idx._history_filter(profile) == (None, accessors.FINISHED_PUBLISHED)


def test_teaching_filter_is_overridable(monkeypatch):
    idx = _indexer()
    monkeypatch.setenv(idx.TEACHING_STATUS_PROPERTY_ENV, "審核狀態")
    monkeypatch.setenv(idx.TEACHING_STATUS_VALUE_ENV, "✅ 已審核・待排程")

    assert idx._history_filter("teaching") == ("審核狀態", "✅ 已審核・待排程")


def test_the_teaching_filter_reaches_the_query(monkeypatch):
    idx = _indexer()
    monkeypatch.delenv(idx.TEACHING_STATUS_PROPERTY_ENV, raising=False)
    monkeypatch.delenv(idx.TEACHING_STATUS_VALUE_ENV, raising=False)
    fake = FakeAccessor([], {})
    monkeypatch.setattr(idx.accessors, "NotionAccessor", lambda: fake)

    idx._fetch_rows("db-teaching", 0, "teaching")

    assert fake.calls[0]["property_name"] == "網站狀態"
    assert fake.calls[0]["status"] == "已發布"


def test_the_page_body_beats_a_relation_index(monkeypatch):
    """Teaching's 關聯候選 holds "候選（未核實）：…", which must never stand in for prose."""
    idx = _indexer()
    body = "真正的文章正文" * 400
    fake = FakeAccessor(
        [{"page_id": "p1", "title": "t", "content": "候選（未核實）：某篇別的文章｜some-slug"}],
        {"p1": body},
    )
    monkeypatch.setattr(idx.accessors, "NotionAccessor", lambda: fake)

    rows, _skipped = idx._fetch_rows("db", 0, "teaching")

    assert rows[0]["content"] == body


def test_a_longer_property_still_wins(monkeypatch):
    idx = _indexer()
    long_property = "屬性裡的完整內容" * 200
    fake = FakeAccessor(
        [{"page_id": "p1", "title": "t", "content": long_property}],
        {"p1": "短頁面"},
    )
    monkeypatch.setattr(idx.accessors, "NotionAccessor", lambda: fake)

    rows, _skipped = idx._fetch_rows("db", 0, "nw")

    assert rows[0]["content"] == long_property


def test_an_unreadable_page_leaves_the_property_intact(monkeypatch):
    idx = _indexer()

    class Exploding(FakeAccessor):
        def fetch_page_text(self, page_id):
            raise RuntimeError("blocked")

    fake = Exploding([{"page_id": "p1", "title": "t", "content": "屬性內容"}], {})
    monkeypatch.setattr(idx.accessors, "NotionAccessor", lambda: fake)

    rows, _skipped = idx._fetch_rows("db", 0, "teaching")

    assert rows[0]["content"] == "屬性內容"


class _FakeRequest:
    def __init__(self, payload):
        self.payload = payload

    def __call__(self, method, path, body=None):
        return self.payload


def test_publish_property_honours_an_explicit_name(monkeypatch):
    acc = accessors.NotionAccessor()
    acc._request = _FakeRequest({"properties": {
        "狀態": {"type": "select"},
        "網站狀態": {"type": "select"},
    }})

    assert acc.publish_property("db", name="網站狀態") == ("網站狀態", "select")


def test_publish_property_rejects_a_name_that_is_not_there(monkeypatch):
    acc = accessors.NotionAccessor()
    acc._request = _FakeRequest({"properties": {"狀態": {"type": "select"}}})

    with pytest.raises(accessors.NotionError):
        acc.publish_property("db", name="網站狀態")
