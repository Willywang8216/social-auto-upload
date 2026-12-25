"""One module per platform action, and one registry that says which exists.

The registry is the second half of the capability matrix: the matrix states what
a network allows, this package records what we actually implemented.  A platform
that advertises ``dm`` without a module here fails
``tests/test_social_capabilities.py`` rather than failing at 3am.
"""
from __future__ import annotations

from myUtils.social.base import Unsupported

from . import (
    dcard,
    fb_messenger,
    ig_comments,
    ig_messaging,
    meta_comments,
    threads_replies,
    x_replies,
    youtube_comments,
)

__all__ = ["ADAPTERS", "adapter_for", "registered"]

_MODULES = (
    meta_comments,
    ig_comments,
    threads_replies,
    x_replies,
    youtube_comments,
    fb_messenger,
    ig_messaging,
    dcard,
)

ADAPTERS: dict[tuple[str, str], object] = {}
for _module in _MODULES:
    for _kind in _module.SUPPORTED_KINDS:
        ADAPTERS[(_module.PLATFORM, _kind)] = _module


def adapter_for(platform: str, kind: str):
    """The module that sends ``kind`` on ``platform``.

    Raises :class:`Unsupported` when the action does not exist — the caller has
    already asked the capability matrix, so this is the implementation's own
    refusal, not a guess.
    """

    module = ADAPTERS.get((str(platform), str(kind)))
    if module is None:
        raise Unsupported(
            f"{platform} has no {kind} adapter",
            detail={"platform": str(platform), "kind": str(kind)},
        )
    return module


def registered() -> dict[str, list[str]]:
    """``{platform: [kinds]}`` for documentation and tests."""

    out: dict[str, list[str]] = {}
    for (platform, kind) in sorted(ADAPTERS):
        out.setdefault(platform, []).append(kind)
    return out