"""Instagram direct messages (Messenger platform for Instagram).

Same shape as the Facebook sender: the window decision already happened, and the
account must expose an ``igUserId`` because the Instagram messaging endpoint is
addressed by the professional account, not by the caller.
"""

from __future__ import annotations

from myUtils.social import http
from myUtils.social.base import SendRequest, SocialResult, Unsupported

PLATFORM = "instagram"
SUPPORTED_KINDS = ("dm",)
_GRAPH = "https://graph.facebook.com/v25.0"


def send(request: SendRequest, *, transport=None) -> SocialResult:
    token = request.credentials.get("access_token")
    ig_user_id = str(request.credentials.get("igUserId") or "").strip()
    if not token or not ig_user_id:
        raise Unsupported(
            "the Instagram account needs a token and an igUserId",
            detail={"platform": PLATFORM, "has_token": bool(token), "has_ig_user_id": bool(ig_user_id)},
        )
    payload = {
        "recipient": {"id": request.target_id},
        "message": {"text": request.text},
        "access_token": token,
    }
    tag = str(request.credentials.get("messaging_tag") or "").strip()
    if tag:
        payload["messaging_type"] = "MESSAGE_TAG"
        payload["tag"] = tag.upper()
    else:
        payload["messaging_type"] = "RESPONSE"
    root = str(request.credentials.get("apiRoot") or _GRAPH).rstrip("/")
    data = (transport or http.post_json)(f"{root}/{ig_user_id}/messages", payload)
    return SocialResult(
        ok=True,
        code="SENT",
        platform=PLATFORM,
        detail={"remote_id": str(data.get("message_id") or "") or None},
    )