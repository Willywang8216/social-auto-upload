"""Threads publishing grant: live identity plus the scope the OAuth exchange recorded.

``graph.threads.net/debug_token`` answered HTTP 400 / code 190 ("Invalid OAuth
access token - Cannot parse access token") for every input it was given on
2026-11-28: the configured app pair, a deliberately wrong secret, a garbage
``input_token`` and a second, freshly issued app pair — while the same user
token answered 200 on ``/me``. A probe that cannot separate a good grant from a
bad one may neither authorise publishing nor block it, so the grant evidence is
the exchange record while the identity is still read live. These tests pin that
contract: no introspection call, and every missing, foreign or expired piece of
evidence fails closed.
"""
from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone

import pytest

from myUtils import native_authorization as auth, token_state

NOW = datetime(2030, 4, 5, 12, tzinfo=timezone.utc)
ACCOUNT_ID = "28858955340399498"
TOKEN = "threads-token"


class Response:
    status_code = 200
    text = ""

    def __init__(self, payload):
        self.payload = payload

    def json(self):
        return copy.deepcopy(self.payload)

    def raise_for_status(self):
        return None


class HTTP:
    def __init__(self, *payloads):
        self.payloads = list(payloads)
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if not self.payloads:
            raise AssertionError("unexpected extra provider read: %s" % url)
        return Response(self.payloads.pop(0))


@pytest.fixture(autouse=True)
def frozen_now(monkeypatch):
    monkeypatch.setattr(token_state, "utc_now", lambda: NOW)


def account_config(**changes):
    config = {
        "accessToken": TOKEN,
        "accessTokenExpiresAt": (NOW + timedelta(days=60)).isoformat(),
        "accessTokenExpiryMode": "expiring",
        "scope": "threads_basic threads_content_publish threads_delete",
        "threadUserId": ACCOUNT_ID,
        "threadsUserName": "itsmenakedwill",
    }
    config.update(changes)
    return config


def capabilities(config=None, http=None, expected_id=ACCOUNT_ID):
    return auth.threads_capabilities(config or account_config(), expected_id=expected_id,
                                     token=TOKEN, http=http if http is not None else HTTP({"id": ACCOUNT_ID}))


def test_recorded_grant_plus_live_identity_is_accepted_without_introspection():
    http = HTTP({"id": ACCOUNT_ID, "username": "itsmenakedwill"})
    result = capabilities(http=http)
    assert result["capabilities"] == ["text", "image", "carousel", "video"]
    assert result["expires_at"] == (NOW + timedelta(days=60)).isoformat()
    assert len(http.calls) == 1
    url, kwargs = http.calls[0]
    assert url.endswith("/me")
    assert "debug_token" not in url
    assert kwargs["params"]["access_token"] == TOKEN
    assert "input_token" not in kwargs["params"]


def test_never_expiring_grant_reports_no_deadline():
    assert capabilities(account_config(accessTokenExpiresAt=None,
                                       accessTokenExpiryMode="never"))["expires_at"] is None


@pytest.mark.parametrize("changes", [
    {"scope": None},
    {"scope": ""},
    {"scope": []},
    {"scope": "threads_basic"},
    {"scope": ["threads_basic", "threads_delete"]},
    {"accessTokenExpiresAt": None},
    {"accessTokenExpiresAt": ""},
    {"accessTokenExpiresAt": "not-a-date"},
    {"accessTokenExpiresAt": (NOW - timedelta(seconds=1)).isoformat()},
    {"threadUserId": ""},
    {"threadUserId": None},
    {"threadUserId": "999"},
])
def test_every_missing_or_foreign_evidence_fails_closed(changes):
    with pytest.raises(ValueError):
        capabilities(account_config(**changes))


def test_live_identity_must_match_the_selected_destination():
    with pytest.raises(ValueError, match="identity"):
        capabilities(http=HTTP({"id": "999", "username": "someone-else"}))


def test_scope_may_be_recorded_as_a_list():
    result = capabilities(account_config(scope=["threads_basic", "threads_content_publish"]))
    assert "text" in result["capabilities"]
