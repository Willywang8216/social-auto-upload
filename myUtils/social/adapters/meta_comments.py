"""Facebook Page comment replies (Graph API)."""

from __future__ import annotations

from myUtils.social import http
from myUtils.social.base import SendRequest, SocialResult, Unsupported

PLATFORM = "facebook"
SUPPORTED_KINDS = ("reply",)
_GRAPH = "https://graph.facebook.com/v21.0"


def send(request: SendRequest, *, transport=None) -> SocialResult:
    token = request.credentials.get("access_token")
    if not token:
        raise Unsupported("the account has no page access token", detail={"platform": PLATFORM})
    url = f"{_GRAPH}/{request.target_id}/comments"
    payload = {"message": request.text, "access_token": token}
    data = (transport or http.post_json)(url, payload)
    return SocialResult(
        ok=True,
        code="SENT",
        platform=PLATFORM,
        detail={"remote_id": str(data.get("id") or "") or None},
    )