"""One record per publishing platform: which transports can publish it.

S4. Before this module the answer to "does this platform publish?" came from
two places that could disagree: ``PREPARED_PUBLISHER_REGISTRY`` (the API path)
and an if/elif chain inside :func:`myUtils.worker._run_platform_upload` (the
browser path), with the ownership test ``platform in
PREPARED_PUBLISHER_REGISTRY`` repeated at three call sites. Adding a platform
to one and not the other produced a queue entry that only failed at dispatch
time, and the two answers drifted apart one edit at a time.

``PlatformAdapter`` records the transports that exist for a platform, and the
registry built from those records is the single authority the worker consults.
It deliberately holds no publisher implementations -- those need the worker's
runtime state (db path, leases, rotated credentials) -- so this module cannot
drift from *how* a platform publishes, only record *that* it does.

The registry is built at worker import time from the two existing tables, so a
platform missing from both is an unknown platform, and a platform present in
both is one record with two transports (twitter is the live example: its
account is cookie-authenticated, so the browser path is not legacy).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping

# (platform, payload, target, *, account, account_file) -> None
PreparedPublisher = Callable[..., Awaitable[None]]
# (UploadRequest) -> None
BrowserUploader = Callable[["UploadRequest"], Awaitable[None]]


@dataclass(frozen=True)
class UploadRequest:
    """Everything a browser uploader needs, shaped once by the dispatcher.

    The dispatcher used to read these keys per branch, which is how two
    branches ended up reading different fallbacks for the same field. Reading
    them once means a missing key fails the same way for every platform.
    """

    payload: dict
    title: str
    tags: list
    category: Any
    is_draft: Any
    thumbnail_path: str
    product_link: str
    product_title: str
    schedule_at: Any
    account_file: Path
    file_path: Path | None = None
    thread_file_paths: list = field(default_factory=list)
    delivery_observer: Any = None


@dataclass(frozen=True)
class PlatformAdapter:
    """The transports that exist for one platform.

    ``prepared`` is the API publisher used for campaign payloads; ``browser``
    is the Playwright uploader. A platform may legitimately have both, and a
    platform may legitimately have only one -- what is not legitimate is the
    dispatcher and the ownership test disagreeing about which.
    """

    platform: str
    prepared: PreparedPublisher | None = None
    browser: BrowserUploader | None = None

    @property
    def supports_prepared(self) -> bool:
        return self.prepared is not None

    @property
    def supports_browser(self) -> bool:
        return self.browser is not None

    @property
    def transports(self) -> tuple[str, ...]:
        names = []
        if self.prepared is not None:
            names.append("prepared")
        if self.browser is not None:
            names.append("browser")
        return tuple(names)


def build_registry(
    *,
    prepared: Mapping[str, PreparedPublisher],
    browser: Mapping[str, BrowserUploader],
) -> dict[str, PlatformAdapter]:
    """Merge the two dispatch tables into one record per platform.

    Sorted so a diff of the registry is a diff of platform coverage rather
    than a diff of dict insertion order.
    """

    registry: dict[str, PlatformAdapter] = {}
    for name, publisher in prepared.items():
        registry[name] = PlatformAdapter(platform=name, prepared=publisher)
    for name, uploader in browser.items():
        existing = registry.get(name)
        if existing is None:
            registry[name] = PlatformAdapter(platform=name, browser=uploader)
        else:
            registry[name] = PlatformAdapter(
                platform=name, prepared=existing.prepared, browser=uploader
            )
    return dict(sorted(registry.items()))


def supports_prepared(
    registry: Mapping[str, PlatformAdapter], platform: str
) -> bool:
    """Can ``platform`` publish through the API path?"""

    adapter = registry.get(platform)
    return bool(adapter is not None and adapter.supports_prepared)


def browser_uploader(
    registry: Mapping[str, PlatformAdapter], platform: str
) -> BrowserUploader | None:
    """The browser uploader for ``platform``, or None when it has none."""

    adapter = registry.get(platform)
    return adapter.browser if adapter is not None else None


def prepared_publisher(
    registry: Mapping[str, PlatformAdapter], platform: str
) -> PreparedPublisher | None:
    """The API publisher for ``platform``, or None when it has none."""

    adapter = registry.get(platform)
    return adapter.prepared if adapter is not None else None
