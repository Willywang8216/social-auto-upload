"""Instagram Login must use graph.instagram.com for its own social actions."""
from __future__ import annotations

import pytest

from myUtils import instagram_login_auth as ig
from myUtils.social.adapters import ig_comments, ig_messaging
from myUtils.social.base import SendRequest


def test_instagram_login_comment_reply_uses_instagram_graph():
    seen = {}

    def transport(url, payload, **kwargs):
        seen["url"] = url
        return {"id": "reply-1"}

    request = SendRequest(
        platform="instagram",
        kind="reply",
        target_id="comment-1",
        text="hello",
        credentials={"access_token": "token", "apiRoot": "https://graph.instagram.com/v25.0"},
    )
    result = ig_comments.send(request, transport=transport)
    assert seen["url"] == "https://graph.instagram.com/v25.0/comment-1/replies"
    assert result.ok is True


def test_instagram_login_dm_uses_instagram_graph():
    seen = {}

    def transport(url, payload, **kwargs):
        seen["url"] = url
        return {"message_id": "mid-1"}

    request = SendRequest(
        platform="instagram",
        kind="dm",
        target_id="user-1",
        text="hello",
        credentials={
            "access_token": "token",
            "igUserId": "17841400000000000",
            "apiRoot": "https://graph.instagram.com/v25.0",
        },
    )
    result = ig_messaging.send(request, transport=transport)
    assert seen["url"] == "https://graph.instagram.com/v25.0/17841400000000000/messages"
    assert result.ok is True


def test_facebook_login_instagram_defaults_to_facebook_graph():
    seen = {}

    def transport(url, payload, **kwargs):
        seen["url"] = url
        return {"id": "reply-1"}

    request = SendRequest(
        platform="instagram",
        kind="reply",
        target_id="comment-1",
        text="hello",
        credentials={"access_token": "token"},
    )
    ig_comments.send(request, transport=transport)
    assert seen["url"] == "https://graph.facebook.com/v25.0/comment-1/replies"


def test_missing_instagram_app_id_is_reported(monkeypatch):
    monkeypatch.delenv("META_INSTAGRAM_APP_ID", raising=False)
    monkeypatch.delenv("INSTAGRAM_APP_ID", raising=False)
    with pytest.raises(ig.InstagramLoginError, match="META_INSTAGRAM_APP_ID"):
        ig.build_authorize_url(state="ig_login:1:nonce")
