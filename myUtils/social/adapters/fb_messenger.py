"""Facebook Page direct messages (Messenger platform).

The 24-hour rule is not enforced here: it is enforced before this module is
called, in :mod:`myUtils.social.approval`, because a closed window is a decision
for a human.  When an operator has recorded a human-agent window, the tag is
carried on the request and added to the payload.
"""

from __future__ import annotations

from myUtils.social import http
from myUtils.social.base import SendRequest, SocialResult, Unsupported

PLATFORM = "facebook"
SUPPORTED_KINDS = ("dm",)
_GRAPH = "https://graph.facebook.com/v21.0"


def send(request: SendRequest, *, transport=None) -> SocialResult:
    token = request.credentials.get("access_token")
    if not token:
        raise Unsupported("the page has no access token", detail={"platform": PLATFORM})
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
    data = (transport or http.post_json)(f"{_GRAPH}/me/messages", payload)
    return SocialResult(
        ok=True,
        code="SENT",
        platform=PLATFORM,
        detail={"remote_id": str(data.get("message_id") or "") or None},
    )