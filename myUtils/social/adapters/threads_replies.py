"""Threads replies.

Threads has no messaging API at all, so this module deliberately implements only
``reply``.  ``adapter_for('threads', 'dm')`` therefore raises ``Unsupported``
before any credential is touched.
"""

from __future__ import annotations

from myUtils.social import http
from myUtils.social.base import SendRequest, SocialResult, Unsupported

PLATFORM = "threads"
SUPPORTED_KINDS = ("reply",)
_BASE = "https://graph.threads.net/v1.0"


def send(request: SendRequest, *, transport=None) -> SocialResult:
    token = request.credentials.get("access_token")
    if not token:
        raise Unsupported("the account has no threads access token", detail={"platform": PLATFORM})
    url = f"{_BASE}/{request.target_id}/reply"
    payload = {"media_type": "TEXT", "text": request.text, "access_token": token}
    data = (transport or http.post_form)(url, payload)
    return SocialResult(
        ok=True,
        code="SENT",
        platform=PLATFORM,
        detail={"remote_id": str(data.get("id") or "") or None},
    )