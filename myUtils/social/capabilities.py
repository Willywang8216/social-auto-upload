"""What each network can actually do from Socialupload.

This module is the single source of truth for publish / reply / direct-message
ability.  It deliberately touches neither the network nor the database: the API
blueprint, the approval state machine and the PI-Desktop plugin all read this
table, and ``tests/test_social_capabilities.py`` asserts that every platform
advertising ``reply`` or ``dm`` has an adapter that really implements it, so a
claim cannot drift away from an implementation.

A capability that does not exist is recorded as a capability that does not
exist.  Threads has no DM API, Dcard has no public API, and X only sells DM
access on its enterprise tier; each of those is a row here with ``dm=False`` and
a stated reason, not a hidden `if` somewhere in a sender.

Platform keys are the ones the ``accounts`` table already uses (see
``myUtils/profiles.py`` and the account rows): ``facebook``, ``instagram``,
``threads``, ``twitter``, ``youtube``, ``tiktok``, ``telegram``, ``bluesky``,
``dcard`` and the two git-backed blogs.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass

__all__ = [
    "WINDOWED",
    "NATIVE",
    "NO_DM",
    "NEEDS_APP_REVIEW",
    "PlatformCapability",
    "CAPABILITIES",
    "UNKNOWN",
    "capability_for",
    "dm_platforms",
    "platform_matrix",
    "reply_platforms",
]

#: A DM is only allowed inside the platform's customer-service window.
WINDOWED = "windowed"
#: Messaging is native to the transport (bots); no window applies.
NATIVE = "native"
#: The platform has no messaging interface this deployment may use.
NO_DM = "unsupported"
#: The API exists but this deployment is not approved to call it yet.
NEEDS_APP_REVIEW = "needs_app_review"


@dataclass(frozen=True, slots=True)
class PlatformCapability:
    """One row of the matrix."""

    platform: str
    label: str
    publish: bool
    reply: bool
    dm: bool
    reply_kind: str | None = None
    dm_status: str = NO_DM
    dm_window_hours: float | None = None
    dm_window_tag: str | None = None
    dm_requires_app_review: bool = False
    note: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)


#: Instagram and Facebook share Meta's 24-hour messaging window.  A reply after
#: the window is not a formatting problem, it is a refusal: the platform only
#: accepts it when the business attaches the ``human_agent`` tag, which is a
#: human decision, so this module reports the window and lets the caller stop.
_META_WINDOW = 24.0

CAPABILITIES: dict[str, PlatformCapability] = {
    "facebook": PlatformCapability(
        platform="facebook",
        label="Facebook Page",
        publish=True,
        reply=True,
        dm=True,
        reply_kind="comment",
        dm_status=WINDOWED,
        dm_window_hours=_META_WINDOW,
        dm_window_tag="human_agent",
        note="Page token; Messenger DM inside the 24h window, human_agent tag to extend.",
    ),
    "instagram": PlatformCapability(
        platform="instagram",
        label="Instagram",
        publish=True,
        reply=True,
        dm=True,
        reply_kind="comment",
        dm_status=WINDOWED,
        dm_window_hours=_META_WINDOW,
        dm_window_tag="human_agent",
        dm_requires_app_review=True,
        note="Comment replies + private replies; the messaging API needs App Review first.",
    ),
    "threads": PlatformCapability(
        platform="threads",
        label="Threads",
        publish=True,
        reply=True,
        dm=False,
        reply_kind="post_reply",
        note="Threads publishes replies and hides comments; it has no DM API at all.",
    ),
    "twitter": PlatformCapability(
        platform="twitter",
        label="X",
        publish=True,
        reply=True,
        dm=False,
        reply_kind="post_reply",
        note="Replies go through the v2 tweets endpoint; DM is enterprise-tier only.",
    ),
    "youtube": PlatformCapability(
        platform="youtube",
        label="YouTube",
        publish=True,
        reply=True,
        dm=False,
        reply_kind="video_comment",
        note="commentThreads.insert for replies; YouTube has no DM.",
    ),
    "tiktok": PlatformCapability(
        platform="tiktok",
        label="TikTok",
        publish=True,
        reply=False,
        dm=False,
        note="Comment endpoints are limited to apps with the extra scope; not enabled here.",
    ),
    "telegram": PlatformCapability(
        platform="telegram",
        label="Telegram",
        publish=True,
        reply=False,
        dm=False,
        note="Bot/MTProto messaging exists in the publishing path; the inbox does not wire it yet.",
    ),
    "bluesky": PlatformCapability(
        platform="bluesky",
        label="Bluesky",
        publish=True,
        reply=False,
        dm=False,
        note="AT Protocol replies need a per-account session; not wired in this release.",
    ),
    "dcard": PlatformCapability(
        platform="dcard",
        label="Dcard",
        publish=False,
        reply=False,
        dm=False,
        note="No public API and no messaging interface. Read-only scraping stays off.",
    ),
    "nw_sw_blog": PlatformCapability(
        platform="nw_sw_blog",
        label="Blog (sexualwill_static)",
        publish=True,
        reply=False,
        dm=False,
        note="Git-backed publishing; no comments or messaging.",
    ),
    "teaching_blog": PlatformCapability(
        platform="teaching_blog",
        label="Blog (iamwillywang)",
        publish=True,
        reply=False,
        dm=False,
        note="Git-backed publishing; no comments or messaging.",
    ),
}

#: Returned for a platform this table does not know, rather than raising: an
#: unknown account must be visible to the operator, not silently unpublishable.
UNKNOWN = PlatformCapability(
    platform="unknown",
    label="Unknown platform",
    publish=False,
    reply=False,
    dm=False,
    note="Not in the capability matrix; add a row before sending anything.",
)

_ALIASES = {
    "x": "twitter",
    "fb": "facebook",
    "ig": "instagram",
    "th": "threads",
    "yt": "youtube",
    "tg": "telegram",
    "tk": "tiktok",
    "bsky": "bluesky",
    "blog": "nw_sw_blog",
}


def normalize(platform: str | None) -> str:
    key = str(platform or "").strip().lower()
    return _ALIASES.get(key, key)


def capability_for(platform: str | None) -> PlatformCapability:
    """The capability row for ``platform``; :data:`UNKNOWN` when absent."""

    key = normalize(platform)
    found = CAPABILITIES.get(key)
    if found is not None:
        return found
    return PlatformCapability(**{**UNKNOWN.to_dict(), "platform": key or "unknown"})


def platform_matrix() -> list[dict]:
    """Every row as JSON-ready dicts, ordered by platform key."""

    return [CAPABILITIES[key].to_dict() for key in sorted(CAPABILITIES)]


def reply_platforms() -> list[str]:
    return sorted(key for key, cap in CAPABILITIES.items() if cap.reply)


def dm_platforms() -> list[str]:
    return sorted(key for key, cap in CAPABILITIES.items() if cap.dm)
