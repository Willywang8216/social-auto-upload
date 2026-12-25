"""Dcard: a recorded refusal, not an implementation.

Dcard has no public API and no messaging interface.  The module exists so the
refusal has a name and so nothing else in the tree grows a "just this once"
scraper: ``SUPPORTED_KINDS`` is empty, every call raises ``Unsupported``.
"""

from __future__ import annotations

from myUtils.social.base import SendRequest, SocialResult, Unsupported

PLATFORM = "dcard"
SUPPORTED_KINDS: tuple[str, ...] = ()


def send(request: SendRequest, *, transport=None) -> SocialResult:
    raise Unsupported(
        "Dcard has no public API; publishing and messaging are not implemented",
        detail={"platform": PLATFORM, "kind": request.kind},
    )