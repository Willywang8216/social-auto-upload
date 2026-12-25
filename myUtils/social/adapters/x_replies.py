"""X (Twitter) replies through the v2 tweets endpoint, signed with OAuth 1.0a.

The publishing path in this repo already posts with user credentials; replies
follow the same model.  The signature covers the OAuth parameters only, which is
what the specification requires for a JSON body.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import time
from urllib.parse import quote

from myUtils.social import http
from myUtils.social.base import SendRequest, SocialResult, Unsupported

PLATFORM = "twitter"
SUPPORTED_KINDS = ("reply",)
_URL = "https://api.x.com/2/tweets"


def _pct(value: str) -> str:
    return quote(str(value), safe="~-._")


def auth_header(
    method: str,
    url: str,
    credentials: dict,
    *,
    nonce: str | None = None,
    timestamp: int | None = None,
) -> str:
    """Build the ``Authorization`` value for one request."""

    oauth = {
        "oauth_consumer_key": str(credentials["X_API_KEY"]),
        "oauth_nonce": nonce or secrets.token_hex(16),
        "oauth_signature_method": "HMAC-SHA1",
        "oauth_timestamp": str(timestamp if timestamp is not None else int(time.time())),
        "oauth_token": str(credentials["X_ACCESS_TOKEN"]),
        "oauth_version": "1.0",
    }
    encoded = sorted((_pct(key), _pct(value)) for key, value in oauth.items())
    parameter_string = "&".join(f"{key}={value}" for key, value in encoded)
    base_string = "&".join([method.upper(), _pct(url), _pct(parameter_string)])
    signing_key = f"{_pct(credentials['X_API_KEY_SECRET'])}&{_pct(credentials['X_ACCESS_TOKEN_SECRET'])}"
    digest = hmac.new(signing_key.encode(), base_string.encode(), hashlib.sha1).digest()
    oauth["oauth_signature"] = base64.b64encode(digest).decode()
    return "OAuth " + ", ".join(f'{_pct(key)}="{_pct(value)}"' for key, value in sorted(oauth.items()))


def send(request: SendRequest, *, transport=None) -> SocialResult:
    missing = [
        name
        for name in ("X_API_KEY", "X_API_KEY_SECRET", "X_ACCESS_TOKEN", "X_ACCESS_TOKEN_SECRET")
        if not request.credentials.get(name)
    ]
    if missing:
        raise Unsupported(
            "X user credentials are not configured: " + ", ".join(missing),
            detail={"platform": PLATFORM, "missing": missing},
        )
    payload = {"text": request.text, "reply": {"in_reply_to_tweet_id": request.target_id}}
    headers = {"Authorization": auth_header("POST", _URL, request.credentials)}
    data = (transport or http.post_json)(_URL, payload, headers=headers)
    remote_id = None
    if isinstance(data, dict):
        remote_id = (data.get("data") or {}).get("id") if isinstance(data.get("data"), dict) else None
    return SocialResult(ok=True, code="SENT", platform=PLATFORM, detail={"remote_id": remote_id})