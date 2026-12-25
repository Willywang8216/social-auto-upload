"""YouTube comment replies (``commentThreads``-style insert)."""

from __future__ import annotations

from myUtils.social import http
from myUtils.social.base import SendRequest, SocialResult, Unsupported

PLATFORM = "youtube"
SUPPORTED_KINDS = ("reply",)
_BASE = "https://www.googleapis.com/youtube/v3/comments?part=snippet"


def send(request: SendRequest, *, transport=None) -> SocialResult:
    token = request.credentials.get("access_token")
    if not token:
        raise Unsupported(
            "the YouTube account needs a refreshed OAuth token",
            detail={"platform": PLATFORM},
        )
    payload = {"snippet": {"parentId": request.target_id, "textOriginal": request.text}}
    data = (transport or http.post_json)(_BASE, payload, headers={"Authorization": f"Bearer {token}"})
    return SocialResult(
        ok=True,
        code="SENT",
        platform=PLATFORM,
        detail={"remote_id": str(data.get("id") or "") or None},
    )