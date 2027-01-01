"""Instagram comment replies (Graph API ``/replies``)."""

from __future__ import annotations

from myUtils.social import http
from myUtils.social.base import SendRequest, SocialResult, Unsupported

PLATFORM = "instagram"
SUPPORTED_KINDS = ("reply",)
_GRAPH = "https://graph.facebook.com/v25.0"


def send(request: SendRequest, *, transport=None) -> SocialResult:
    token = request.credentials.get("access_token")
    if not token:
        raise Unsupported("the account has no access token", detail={"platform": PLATFORM})
    root = str(request.credentials.get("apiRoot") or _GRAPH).rstrip("/")
    url = f"{root}/{request.target_id}/replies"
    payload = {"message": request.text, "access_token": token}
    data = (transport or http.post_json)(url, payload)
    return SocialResult(
        ok=True,
        code="SENT",
        platform=PLATFORM,
        detail={"remote_id": str(data.get("id") or "") or None},
    )