import json
from urllib.parse import parse_qs, urlsplit

import pytest

from myUtils import instagram_login_auth as ig


class FakeResponse:
    def __init__(self, status=200, payload=None):
        self.status_code = status
        self._payload = payload or {}

    def json(self):
        return self._payload

    def raise_for_status(self):
        assert self.status_code < 400


class FakeSession:
    def __init__(self):
        self.calls = []

    def post(self, url, data=None, timeout=None):
        self.calls.append(("POST", url, data))
        return FakeResponse(payload={"access_token": "short", "user_id": "178", "expires_in": 3600})

    def get(self, url, params=None, timeout=None):
        self.calls.append(("GET", url, params))
        if url == ig.LONG_TOKEN_URL:
            return FakeResponse(payload={"access_token": "long", "expires_in": 5184000})
        if url == ig.REFRESH_URL:
            return FakeResponse(payload={"access_token": "refreshed", "expires_in": 5184000})
        return FakeResponse(payload={"user_id": "178", "username": "koubo.kaipai.tw",
                                     "account_type": "BUSINESS", "followers_count": 12,
                                     "media_count": 3})


def test_authorize_url_reuses_session_and_keeps_instagram_business_scopes(monkeypatch):
    monkeypatch.setenv("META_INSTAGRAM_APP_ID", "1402120035014079")
    monkeypatch.setenv("META_INSTAGRAM_APP_SECRET", "secret")
    url = ig.build_authorize_url(state="ig_login:139:nonce")
    query = parse_qs(urlsplit(url).query)
    assert urlsplit(url).netloc == "www.instagram.com"
    assert query["client_id"] == ["1402120035014079"]
    assert 'force_reauth' not in query and 'force_authentication' not in query
    assert query['redirect_uri'] == [ig.default_redirect_uri()]
    assert query['response_type'] == ['code']
    assert "instagram_business_content_publish" in query["scope"][0]
    assert query["state"] == ["ig_login:139:nonce"]


def test_exchange_and_credential_patch_stores_identity_and_expiry(monkeypatch):
    monkeypatch.setenv("META_INSTAGRAM_APP_ID", "1402120035014079")
    monkeypatch.setenv("META_INSTAGRAM_APP_SECRET", "secret")
    http = FakeSession()
    short = ig.exchange_code(code="c", redirect_uri=ig.DEFAULT_REDIRECT_URI, session=http)
    long = ig.exchange_long_lived(access_token=short["access_token"], session=http)
    me = ig.fetch_me(access_token=long["access_token"], session=http)
    patch = ig.credential_patch({}, long, me, ig.DEFAULT_SCOPES)
    assert patch["accessToken"] == "long"
    assert patch["igUserId"] == "178"
    assert patch["instagramUserName"] == "koubo.kaipai.tw"
    assert patch["authMode"] == "instagram_login"
    assert patch["accessTokenExpiryMode"] == "expiring"
    assert patch["accessTokenExpiresAtEpoch"] > 0
    assert patch["instagramAccountType"] == "BUSINESS"
    assert patch["followersCount"] == 12


def test_refresh_and_api_root(monkeypatch):
    http = FakeSession()
    refreshed = ig.refresh_long_lived(access_token="long", session=http)
    patch = ig.refresh_patch({}, refreshed)
    assert patch["accessToken"] == "refreshed"
    assert patch["credentialSource"] == "instagram_login"
    assert ig.api_root({"authMode": "instagram_login"}).startswith("https://graph.instagram.com/")
    assert ig.api_root({}).startswith("https://graph.facebook.com/")


@pytest.mark.parametrize("state,expected", [("ig_login:139:x", True), ("random", False), ("", False)])
def test_state_detection(state, expected):
    assert ig.is_instagram_login_state(state) is expected


def test_publish_refresh_accepts_instagram_login_without_page_token():
    from myUtils import prepared_publishers
    config = {
        "authMode": "instagram_login",
        "accessToken": "long",
        "accessTokenExpiresAt": "2099-01-01T00:00:00+00:00",
        "accessTokenExpiryMode": "expiring",
    }
    assert prepared_publishers._maybe_refresh_meta_token(config, "instagram") is config


def test_publish_refresh_rotates_expiring_instagram_login(monkeypatch):
    from myUtils import prepared_publishers, token_maintenance
    calls = {}

    def fake_maintain(config, platform, **kwargs):
        calls["platform"] = platform
        return {"accessToken": "fresh"}

    monkeypatch.setattr(token_maintenance, "maintain_meta", fake_maintain)
    config = {
        "authMode": "instagram_login",
        "accessToken": "old",
        "accessTokenExpiresAt": "2000-01-01T00:00:00+00:00",
        "accessTokenExpiryMode": "expiring",
    }
    merged = prepared_publishers._maybe_refresh_meta_token(config, "instagram")
    assert merged["accessToken"] == "fresh"
    assert calls == {"platform": "instagram"}
