"""A Notion row publishes text, not media.

55 queued targets carry ``file_ref = "notion:<page-id>"``, payload
``source = "notion"`` and **no artifacts at all**. Dispatch fell through to the
browser uploaders, which demand validated local media, so every one of them
died with "Dispatch requires validated local media" ??while the NW/SW blog
publisher only ever needed the message (it commits MDX to the static site and
has no media requirement whatsoever).

The guard that matters: a payload that *does* carry artifacts, or a platform
with no prepared publisher, must keep the old media route.
"""
import types

from myUtils import worker


def _target(ref: str):
    return types.SimpleNamespace(file_ref=ref)


def test_notion_payload_routes_to_the_text_publisher():
    payload = {"source": "notion", "message": "body", "artifacts": []}
    assert worker._is_text_only_page(payload, "nw_sw_blog", _target("notion:abc")) is True


def test_notion_ref_without_the_source_flag_still_routes():
    payload = {"message": "body"}
    assert worker._is_text_only_page(payload, "nw_sw_blog", _target("notion:abc")) is True


def test_payload_with_media_never_routes_as_text():
    payload = {"source": "notion", "artifacts": [{"local_path": "generated/a.jpg"}]}
    assert worker._is_text_only_page(payload, "nw_sw_blog", _target("notion:abc")) is False


def test_platform_without_a_prepared_publisher_is_not_routed():
    payload = {"source": "notion", "artifacts": []}
    assert worker._is_text_only_page(payload, "bilibili", _target("notion:abc")) is False


def test_ordinary_media_target_is_not_routed():
    payload = {"artifacts": []}
    assert worker._is_text_only_page(payload, "nw_sw_blog", _target("videoFile/a.mp4")) is False

