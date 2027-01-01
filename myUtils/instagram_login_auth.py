"""Instagram Login (Instagram Platform) OAuth helpers.

This is deliberately separate from :mod:`myUtils.meta_auth`: Instagram Login
authorizes the Instagram professional account that is currently signed in and
uses the Instagram app's own client id/secret.  Facebook Login (Page -> IG
business account) remains the default and is untouched.
"""
from __future__ import annotations

import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

from myUtils import token_state

try:
    import requests
except ModuleNotFoundError:  # pragma: no cover - environment-specific
    requests = None

AUTHORIZE_URL = "https://www.instagram.com/oauth/authorize"
TOKEN_URL = "https://api.instagram.com/oauth/access_token"
LONG_TOKEN_URL = "https://graph.instagram.com/access_token"
REFRESH_URL = "https://graph.instagram.com/refresh_access_token"
ME_URL = "https://graph.instagram.com/v25.0/me"
CLIENT_ID_ENV = "META_INSTAGRAM_APP_ID"
CLIENT_SECRET_ENV = "META_INSTAGRAM_APP_SECRET"
REDIRECT_URI_ENV = "META_REDIRECT_URI"
DEFAULT_REDIRECT_URI = "https://socialupload.iamwillywang.com/oauth/meta/callback"
DEFAULT_SCOPES = (
    "instagram_business_basic",
    "instagram_business_manage_messages",
    "instagram_business_manage_comments",
    "instagram_business_content_publish",
    "instagram_business_manage_insights",
)
STATE_PREFIX = "ig_login:"


class InstagramLoginError(token_state.CredentialError):
    """Safe Instagram Login failure; never contains token material."""


def _get_session(session=None):
    if session is not None:
        return session
    if requests is None:
        raise RuntimeError("requests is required for Instagram Login")
    return requests.Session()


def _required_env(name: str) -> str:
    aliases = {
        CLIENT_ID_ENV: (CLIENT_ID_ENV, "INSTAGRAM_APP_ID"),
        CLIENT_SECRET_ENV: (CLIENT_SECRET_ENV, "INSTAGRAM_APP_SECRET"),
    }
    for candidate in aliases.get(name, (name,)):
        value = str(os.environ.get(candidate, "") or "").strip()
        if value:
            return value
    raise InstagramLoginError(f"Missing required environment variable: {name}", kind="configuration")


def default_redirect_uri() -> str:
    return str(os.environ.get(REDIRECT_URI_ENV) or DEFAULT_REDIRECT_URI).strip()


def build_state(account_id: int) -> str:
    return f"{STATE_PREFIX}{int(account_id)}:{secrets.token_urlsafe(18)}"


def is_instagram_login_state(state: str) -> bool:
    return str(state or "").startswith(STATE_PREFIX)


def normalize_username(value: str | None) -> str:
    username = value.strip().removeprefix('@').lower() if isinstance(value, str) else ''
    if not re.fullmatch(r'[a-z0-9._]{1,30}', username):
        raise ValueError('Enter the Instagram username you intend to connect (not an email or profile URL)')
    return username


def build_authorize_url(*, state: str, redirect_uri: str | None = None,
                        scopes: tuple[str, ...] | list[str] = DEFAULT_SCOPES) -> str:
    from urllib.parse import urlencode
    # Let Instagram reuse the browser session. Do not force a password prompt.
    return f"{AUTHORIZE_URL}?{urlencode({
        'client_id': _required_env(CLIENT_ID_ENV),
        'redirect_uri': redirect_uri or default_redirect_uri(),
        'response_type': 'code',
        'scope': ','.join(scopes),
        'state': state,
    })}"


def _json(response) -> dict[str, Any]:
    try:
        data = response.json()
    except ValueError as exc:
        raise InstagramLoginError("Instagram returned an unreadable response") from exc
    if not isinstance(data, dict):
        raise InstagramLoginError("Instagram returned an invalid response")
    return data


def exchange_code(*, code: str, redirect_uri: str, session=None) -> dict[str, Any]:
    http = _get_session(session)
    response = http.post(TOKEN_URL, data={
        "client_id": _required_env(CLIENT_ID_ENV),
        "client_secret": _required_env(CLIENT_SECRET_ENV),
        "grant_type": "authorization_code",
        "redirect_uri": redirect_uri,
        "code": code,
    }, timeout=120)
    if response.status_code >= 400:
        raise InstagramLoginError(f"Instagram code exchange failed (HTTP {response.status_code})")
    data = _json(response)
    if not str(data.get("access_token") or "").strip():
        raise InstagramLoginError("Instagram code exchange returned no access token")
    return data


def exchange_long_lived(*, access_token: str, session=None) -> dict[str, Any]:
    http = _get_session(session)
    response = http.get(LONG_TOKEN_URL, params={
        "grant_type": "ig_exchange_token",
        "client_secret": _required_env(CLIENT_SECRET_ENV),
        "access_token": access_token,
    }, timeout=120)
    if response.status_code >= 400:
        raise InstagramLoginError(f"Instagram long-lived exchange failed (HTTP {response.status_code})")
    data = _json(response)
    if not str(data.get("access_token") or "").strip():
        raise InstagramLoginError("Instagram long-lived exchange returned no access token")
    return data


def refresh_long_lived(*, access_token: str, session=None) -> dict[str, Any]:
    http = _get_session(session)
    response = http.get(REFRESH_URL, params={
        "grant_type": "ig_refresh_token",
        "access_token": access_token,
    }, timeout=120)
    data = token_state.response_payload(response, error_class=InstagramLoginError)
    if not str(data.get("access_token") or "").strip():
        raise InstagramLoginError("Instagram token refresh returned no access token")
    return data


def fetch_me(*, access_token: str, session=None) -> dict[str, Any]:
    http = _get_session(session)
    response = http.get(ME_URL, params={
        "fields": "user_id,username,account_type,profile_picture_url,followers_count,media_count",
        "access_token": access_token,
    }, timeout=120)
    data = token_state.response_payload(response, error_class=InstagramLoginError)
    user_id = str(data.get("user_id") or data.get("id") or "").strip()
    username = str(data.get("username") or "").strip()
    if not user_id or not username:
        raise InstagramLoginError("Instagram did not return a stable account identity")
    data["user_id"] = user_id
    data["username"] = username
    return data


def _expiry(expires_in) -> tuple[str, str, int]:
    try:
        seconds = int(expires_in)
    except (TypeError, ValueError):
        seconds = 60 * 24 * 60 * 60
    if seconds <= 0:
        seconds = 60 * 24 * 60 * 60
    deadline = datetime.now(timezone.utc) + timedelta(seconds=seconds)
    return deadline.replace(microsecond=0).isoformat(), "expiring", int(deadline.timestamp())


def credential_patch(config: dict[str, Any], token_payload: dict[str, Any], me: dict[str, Any],
                     scopes: list[str] | tuple[str, ...], *, expected_username: str | None = None) -> dict[str, Any]:
    access_token = str(token_payload.get("access_token") or "").strip()
    if not access_token:
        raise InstagramLoginError("Instagram returned no credential")
    user_id, username = (str(me.get(key) or "").strip() for key in ("user_id", "username"))
    if not user_id or not username:
        raise InstagramLoginError("Instagram did not return a stable account identity")
    if expected_username and username.lower() != expected_username:
        raise InstagramLoginError('Instagram returned a different username. Switch to the intended Instagram account and try again.',
                                  code='identity_mismatch', terminal=True, kind='identity')
    same_source = config.get("authMode") == "instagram_login"
    expected = str(config.get("igUserId") or "").strip()
    if same_source and ((expected and user_id != expected) or (config.get("accessToken") and not expected)):
        raise InstagramLoginError("Instagram authorization did not confirm the existing account identity",
                                  code="identity_mismatch", terminal=True, kind="identity")
    expires_at, expiry_mode, expires_epoch = _expiry(token_payload.get("expires_in"))
    patch = {
        "accessToken": access_token,
        "accessTokenUpdatedAt": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "accessTokenExpiresAt": expires_at,
        "accessTokenExpiryMode": expiry_mode,
        "accessTokenExpiresAtEpoch": expires_epoch,
        "igUserId": user_id,
        "instagramUserName": username,
        "authMode": "instagram_login",
        "credentialSource": "instagram_login",
        "scope": " ".join(str(scope) for scope in scopes),
        "connectedAt": (config.get("connectedAt") if same_source else None) or token_state.iso_now(),
    }
    if not same_source:
        # A successful explicit switch replaces this row's credential set, not
        # other account rows. Never pair the new token with old Page metadata.
        for key in ("accessTokenEnv", "metaUserAccessToken", "metaUserAccessTokenEnv", "pageId",
                    "facebookPageName", "metaUserAccessTokenExpiresAt", "metaTokenExpiryMode",
                    "metaTokenExpiresAtEpoch", "metaUserDataAccessExpiresAt", "metaUserDataAccessExpiresAtEpoch",
                    "dataAccessExpiresAt", "dataAccessExpiresAtEpoch", "lastAutoRefreshAt", "lastManualRefreshAt",
                    "avatarUrl", "followersCount", "mediaCount", "instagramAccountType"):
            if key in config:
                patch[key] = None
    for source, target in (("account_type", "instagramAccountType"),
                           ("profile_picture_url", "avatarUrl"),
                           ("followers_count", "followersCount"),
                           ("media_count", "mediaCount")):
        value = me.get(source)
        if value not in (None, ""):
            patch[target] = value
    return patch


def refresh_patch(config: dict[str, Any], token_payload: dict[str, Any]) -> dict[str, Any]:
    access_token = str(token_payload.get("access_token") or "").strip()
    if not access_token:
        raise InstagramLoginError("Instagram refresh returned no credential")
    expires_at, expiry_mode, expires_epoch = _expiry(token_payload.get("expires_in"))
    return {
        "accessToken": access_token,
        "accessTokenUpdatedAt": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "accessTokenExpiresAt": expires_at,
        "accessTokenExpiryMode": expiry_mode,
        "accessTokenExpiresAtEpoch": expires_epoch,
        "authMode": "instagram_login",
        "credentialSource": "instagram_login",
        "lastAutoRefreshAt": token_state.iso_now(),
    }


def api_root(config: dict[str, Any]) -> str:
    return "https://graph.instagram.com/v25.0" if str(config.get("authMode") or "") == "instagram_login" \
        else "https://graph.facebook.com/v25.0"
