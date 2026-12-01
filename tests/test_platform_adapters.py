"""S4: one adapter record per platform, and a dispatch that cannot disagree.

The worker used to answer "does this platform publish?" from
``PREPARED_PUBLISHER_REGISTRY`` while answering "which uploader runs?" from an
if/elif chain, and the ownership test was repeated at three call sites. These
tests pin the derived registry to both tables, and pin the browser dispatch to
the table, so a copy-paste that routes one platform to another platform's
uploader fails here instead of in production.

The registry is derived per call on purpose: a version cached at import
silently ignored monkeypatched tables, which is exactly how
``test_delivery_reliability`` caught the first attempt at this change.
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from myUtils import worker
from sau_core import adapters as adapter_core


def test_registry_covers_every_prepared_publisher():
    registry = worker.platform_adapters()
    for platform, publisher in worker.PREPARED_PUBLISHER_REGISTRY.items():
        adapter = registry[platform]
        assert adapter.prepared is publisher, platform
        assert adapter.supports_prepared
        assert "prepared" in adapter.transports


def test_registry_covers_every_browser_uploader():
    registry = worker.platform_adapters()
    for platform, uploader in worker.BROWSER_UPLOADERS.items():
        adapter = registry[platform]
        assert adapter.browser is uploader, platform
        assert adapter.supports_browser
        assert "browser" in adapter.transports


def test_no_adapter_is_registered_without_a_transport():
    for platform, adapter in worker.platform_adapters().items():
        assert adapter.platform == platform
        assert adapter.transports, platform


def test_twitter_keeps_both_transports():
    # The live X account is cookie-authenticated, so the browser path is a
    # supported transport rather than a legacy leftover; dropping it would
    # break publishing for that account.
    adapter = worker.platform_adapters()["twitter"]
    assert adapter.supports_prepared and adapter.supports_browser
    assert adapter.transports == ("prepared", "browser")


def test_unknown_platform_has_no_adapter():
    registry = worker.platform_adapters()
    assert registry.get("myspace") is None
    assert not adapter_core.supports_prepared(registry, "myspace")
    assert adapter_core.browser_uploader(registry, "myspace") is None
    assert adapter_core.prepared_publisher(registry, "myspace") is None


def test_registry_follows_monkeypatched_tables(monkeypatch):
    """A substituted publisher must be the one dispatch resolves."""

    async def replacement(**kwargs):
        return None

    monkeypatch.setitem(worker.PREPARED_PUBLISHER_REGISTRY, "telegram", replacement)
    adapter = worker.platform_adapters()["telegram"]
    assert adapter.prepared is replacement


def _target():
    return SimpleNamespace(schedule_at=None, file_ref="", account_ref="acct", job_id=1)


def test_browser_dispatch_calls_the_table_entry_for_each_platform(monkeypatch):
    """Every platform in the table reaches its own uploader, once."""

    calls = []
    for platform in list(worker.BROWSER_UPLOADERS):

        async def fake(request, _platform=platform):
            calls.append((_platform, request.title, str(request.file_path)))
            return None

        monkeypatch.setitem(worker.BROWSER_UPLOADERS, platform, fake)

    for platform in worker.BROWSER_UPLOADERS:
        asyncio.run(
            worker._run_platform_upload(
                platform,
                {"title": f"title-{platform}"},
                _target(),
                account_file=Path("/tmp/account.json"),
                file_path=Path("/tmp/media.mp4"),
            )
        )

    assert [call[0] for call in calls] == list(worker.BROWSER_UPLOADERS)
    assert [call[1] for call in calls] == [
        f"title-{platform}" for platform in worker.BROWSER_UPLOADERS
    ]
    assert {call[2] for call in calls} == {"/tmp/media.mp4"}


def test_unsupported_platform_raises_the_original_error():
    with pytest.raises(ValueError, match="Unsupported publish platform"):
        asyncio.run(
            worker._run_platform_upload(
                "myspace",
                {},
                _target(),
                account_file=Path("/tmp/account.json"),
            )
        )
