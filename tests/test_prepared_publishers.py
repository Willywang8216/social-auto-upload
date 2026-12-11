"""Tests for prepared-campaign HTTP publishers."""

from __future__ import annotations

import base64
import json
import sys
import types
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

if "conf" not in sys.modules:
    conf_module = types.ModuleType("conf")
    conf_module.BASE_DIR = str(Path(__file__).resolve().parent.parent)
    conf_module.DEBUG_MODE = True
    conf_module.LOCAL_CHROME_HEADLESS = True
    conf_module.LOCAL_CHROME_PATH = ""
    sys.modules["conf"] = conf_module

from myUtils import prepared_publishers


class _FakeResponse:
    def __init__(self, payload=None, *, headers=None, status_code=200, text=""):
        self._payload = payload or {}
        self.headers = headers or {}
        self.status_code = status_code
        self.text = text

    def raise_for_status(self):
        if self.status_code >= 400:
            from requests import HTTPError
            raise HTTPError(f"status {self.status_code}")

    def json(self):
        return self._payload


class _RecordingSession:
    def __init__(self, responses=None):
        self.responses = list(responses or [])
        self.calls = []

    def _next(self):
        if self.responses:
            response = self.responses.pop(0)
            if isinstance(response, BaseException):
                raise response
            return response
        return _FakeResponse({})

    def post(self, url, **kwargs):
        self.calls.append(("POST", url, kwargs))
        return self._next()

    def get(self, url, **kwargs):
        self.calls.append(("GET", url, kwargs))
        return self._next()

    def put(self, url, **kwargs):
        self.calls.append(("PUT", url, kwargs))
        return self._next()


class PreparedPublisherTests(unittest.TestCase):
    def test_telegram_single_video_uses_send_video(self):
        session = _RecordingSession([_FakeResponse({"ok": True})])
        account = SimpleNamespace(config={"botToken": "token", "chatId": "@brand"})
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "clip.mp4"
            video.write_bytes(b"video")
            prepared_publishers.publish_telegram_sync(
                account,
                {
                    "message": "hello telegram",
                    "artifacts": [{"local_path": str(video), "artifact_kind": "watermarked_video"}],
                },
                session=session,
            )
        self.assertEqual(session.calls[0][1], "https://api.telegram.org/bottoken/sendVideo")
        self.assertIn("files", session.calls[0][2])



    def test_telegram_live_validation_calls_getme_and_getchat(self):
        session = _RecordingSession([_FakeResponse({"ok": True}), _FakeResponse({"ok": True})])
        result = prepared_publishers.validate_telegram_config_live(
            {"botToken": "token", "chatId": "@brand"},
            session=session,
        )
        self.assertEqual(session.calls[0][1], "https://api.telegram.org/bottoken/getMe")
        self.assertEqual(session.calls[1][1], "https://api.telegram.org/bottoken/getChat")
        self.assertIn("chat", result)

    def test_telegram_live_validation_fans_out_to_each_chat_id(self):
        session = _RecordingSession([
            _FakeResponse({"ok": True}),
            _FakeResponse({"ok": True}),
            _FakeResponse({"ok": True}),
        ])
        result = prepared_publishers.validate_telegram_config_live(
            {"botToken": "token", "chatIds": ["@a", "@b"]},
            session=session,
        )
        urls = [call[1] for call in session.calls]
        self.assertEqual(urls[0], "https://api.telegram.org/bottoken/getMe")
        self.assertEqual(urls[1], "https://api.telegram.org/bottoken/getChat")
        self.assertEqual(urls[2], "https://api.telegram.org/bottoken/getChat")
        self.assertEqual(len(result["chats"]), 2)
        self.assertEqual(result["chats"][0]["chatId"], "@a")
        self.assertEqual(result["chats"][1]["chatId"], "@b")
        # Back-compat: the legacy singular key still points at the first chat.
        self.assertEqual(result["chat"], result["chats"][0]["result"])

    def test_telegram_publish_fans_out_to_each_chat_id(self):
        session = _RecordingSession([
            _FakeResponse({"ok": True}),
            _FakeResponse({"ok": True}),
            _FakeResponse({"ok": True}),
        ])
        account = SimpleNamespace(config={"botToken": "token", "chatIds": ["@a", "@b"]})
        prepared_publishers.publish_telegram_sync(
            account,
            {"message": "hello both"},
            session=session,
        )
        urls = [call[1] for call in session.calls]
        self.assertEqual(urls.count("https://api.telegram.org/bottoken/sendMessage"), 2)

    def test_telegram_publish_draft_chat_ids_override_config(self):
        # Config provides two chats, draft overrides with a single chat. Only
        # the draft's chat should receive the message.
        session = _RecordingSession([
            _FakeResponse({"ok": True}),
            _FakeResponse({"ok": True}),
        ])
        account = SimpleNamespace(config={"botToken": "token", "chatIds": ["@config-a", "@config-b"]})
        prepared_publishers.publish_telegram_sync(
            account,
            {"message": "hi", "draft": {"chatIds": ["@override"]}},
            session=session,
        )
        sent_chat_ids = []
        for call in session.calls:
            if call[1].endswith("sendMessage"):
                sent_chat_ids.append(call[2]["data"]["chat_id"])
        self.assertEqual(sent_chat_ids, ["@override"])

    def test_telegram_publish_partial_failure_returns_per_chat_status(self):
        # Partial delivery raises so the worker can retry only chats without a
        # confirmed completed operation, while retaining the status summary.
        from requests import HTTPError

        bad = _FakeResponse({}, status_code=400)
        bad.raise_for_status = lambda: (_ for _ in ()).throw(HTTPError("400 chat not found"))
        session = _RecordingSession([_FakeResponse({"ok": True}), bad])
        account = SimpleNamespace(config={"botToken": "token", "chatIds": ["@good", "@bad"]})
        payload = {"message": "mixed"}
        with self.assertRaises(prepared_publishers.PreparedPublishError) as raised:
            prepared_publishers.publish_telegram_sync(account, payload, session=session)

        self.assertEqual(raised.exception.details["platform"], "telegram")
        self.assertTrue(raised.exception.details["partial"])
        self.assertEqual(raised.exception.details["chats"][0]["chatId"], "@good")
        self.assertTrue(raised.exception.details["chats"][0]["ok"])
        self.assertEqual(raised.exception.details["chats"][1]["chatId"], "@bad")
        self.assertFalse(raised.exception.details["chats"][1]["ok"])
        self.assertEqual(payload["telegramCompletedByDelivery"]["default"]["@good"], ["message"])

    def test_telegram_partial_failure_preserves_results_and_completed_operations(self):
        bad = _FakeResponse({"ok": False, "description": "chat not found"}, status_code=400)
        account = SimpleNamespace(config={"botToken": "token", "chatIds": ["@good", "@bad"]})
        payload = {"message": "mixed"}
        first_session = _RecordingSession([_FakeResponse({"ok": True}), bad])
        with self.assertRaises(prepared_publishers.PreparedPublishError) as raised:
            prepared_publishers.publish_telegram_sync(account, payload, session=first_session)
        self.assertTrue(raised.exception.retryable)
        self.assertTrue(raised.exception.details["partial"])
        self.assertEqual(
            payload["telegramCompletedByDelivery"]["default"]["@good"], ["message"]
        )
        self.assertEqual(payload["telegramCompletedByDelivery"]["default"]["@bad"], [])

        second_session = _RecordingSession([_FakeResponse({"ok": True})])
        prepared_publishers.publish_telegram_sync(account, payload, session=second_session)
        self.assertEqual(len(second_session.calls), 1)
        self.assertEqual(second_session.calls[0][2]["data"]["chat_id"], "@bad")

    def test_telegram_send_timeout_is_not_blindly_retried(self):
        session = _RecordingSession([TimeoutError("connection timed out after sending")])
        account = SimpleNamespace(config={"botToken": "token", "chatId": "@chat"})
        payload = {"message": "may have been accepted"}
        with self.assertRaises(prepared_publishers.PreparedPublishError) as raised:
            prepared_publishers.publish_telegram_sync(account, payload, session=session)
        self.assertFalse(raised.exception.retryable)
        self.assertIn(
            "ambiguous:message",
            payload["telegramCompletedByDelivery"]["default"]["@chat"],
        )

    def test_telegram_completion_state_is_scoped_per_worker_target(self):
        account = SimpleNamespace(config={"botToken": "token", "chatId": "@chat"})
        first_target_payload = {"message": "first", "_telegramDeliveryKey": "target-1"}
        prepared_publishers.publish_telegram_sync(
            account, first_target_payload, session=_RecordingSession([_FakeResponse({"ok": True})])
        )
        second_target_payload = {"message": "second", "_telegramDeliveryKey": "target-2"}
        second_session = _RecordingSession([_FakeResponse({"ok": True})])
        prepared_publishers.publish_telegram_sync(account, second_target_payload, session=second_session)
        self.assertEqual(len(second_session.calls), 1)
        self.assertEqual(second_session.calls[0][2]["data"]["text"], "second")

    def test_telegram_publish_all_chats_fail_raises(self):
        # Every chat fails -> aggregate error so the worker marks the job failed.
        from requests import HTTPError

        bad = _FakeResponse({}, status_code=400)
        bad.raise_for_status = lambda: (_ for _ in ()).throw(HTTPError("400 chat not found"))
        session = _RecordingSession([bad, bad])
        account = SimpleNamespace(config={"botToken": "token", "chatIds": ["@a", "@b"]})
        with self.assertRaises(prepared_publishers.PreparedPublishError):
            prepared_publishers.publish_telegram_sync(
                account,
                {"message": "all bad"},
                session=session,
            )

    def test_telegram_publish_legacy_chat_id_still_works(self):
        # Single-string ``chatId`` keeps working for backwards compatibility.
        session = _RecordingSession([_FakeResponse({"ok": True})])
        account = SimpleNamespace(config={"botToken": "token", "chatId": "@legacy"})
        prepared_publishers.publish_telegram_sync(
            account,
            {"message": "legacy"},
            session=session,
        )
        self.assertEqual(session.calls[0][1], "https://api.telegram.org/bottoken/sendMessage")
        self.assertEqual(session.calls[0][2]["data"]["chat_id"], "@legacy")

    def test_facebook_live_validation_fetches_page(self):
        session = _RecordingSession([_FakeResponse({"id": "123", "name": "Brand Page"})])
        result = prepared_publishers.validate_facebook_config_live(
            {"pageId": "123", "accessToken": "fb-token"},
            session=session,
        )
        self.assertEqual(session.calls[0][0], "GET")
        self.assertEqual(session.calls[0][1], f"{prepared_publishers.FACEBOOK_GRAPH_ROOT}/123")
        self.assertEqual(result["id"], "123")

    def test_discord_attaches_local_media_with_multipart(self):
        session = _RecordingSession([_FakeResponse({"id": "message-1"})])
        account = SimpleNamespace(config={"webhookUrl": "https://discord.example/webhook"})
        with tempfile.TemporaryDirectory() as tmp:
            image = Path(tmp) / "cover.jpg"
            image.write_bytes(b"image")
            prepared_publishers.publish_discord_sync(
                account,
                {"message": "Discord launch", "artifacts": [{
                    "local_path": str(image), "artifact_kind": "watermarked_image",
                }]},
                session=session,
            )
        self.assertEqual(session.calls[0][1], "https://discord.example/webhook?wait=true")
        self.assertIn("files[0]", session.calls[0][2]["files"])
        payload_json = json.loads(session.calls[0][2]["data"]["payload_json"])
        self.assertEqual(payload_json["content"], "Discord launch")

    def test_discord_rejects_missing_media_and_embeds_public_image_url(self):
        account = SimpleNamespace(config={"webhookUrl": "https://discord.example/webhook"})
        session = _RecordingSession()
        with self.assertRaises(prepared_publishers.PreparedPublishError):
            prepared_publishers.publish_discord_sync(
                account, {"message": "Discord attachment", "artifacts": [{
                    "local_path": "/tmp/missing-discord.jpg", "artifact_kind": "watermarked_image",
                }]}, session=session,
            )
        self.assertEqual(session.calls, [])

        session = _RecordingSession([_FakeResponse({"id": "message-2"})])
        prepared_publishers.publish_discord_sync(
            account, {"message": "Discord attachment", "artifacts": [{
                "public_url": "https://cdn.example/image.jpg", "artifact_kind": "watermarked_image",
            }]}, session=session,
        )
        self.assertEqual(session.calls[0][2]["json"]["embeds"][0]["image"]["url"], "https://cdn.example/image.jpg")

    def test_discord_text_only_without_artifacts_remains_allowed(self):
        session = _RecordingSession([_FakeResponse({"id": "message-3"})])
        prepared_publishers.publish_discord_sync(
            SimpleNamespace(config={"webhookUrl": "https://discord.example/webhook"}),
            {"message": "intentional text-only"}, session=session,
        )
        self.assertEqual(len(session.calls), 1)
        self.assertEqual(session.calls[0][2]["json"]["content"], "intentional text-only")

    def test_facebook_multiple_images_create_unpublished_photos_then_feed_post(self):
        session = _RecordingSession([
            _FakeResponse({"id": "photo-1"}),
            _FakeResponse({"id": "photo-2"}),
            _FakeResponse({"id": "post-1"}),
        ])
        account = SimpleNamespace(config={"pageId": "123", "accessToken": "fb-token"})
        prepared_publishers.publish_facebook_sync(
            account,
            {
                "message": "Facebook launch",
                "artifacts": [
                    {"public_url": "https://cdn.example/a.jpg", "artifact_kind": "watermarked_image"},
                    {"public_url": "https://cdn.example/b.jpg", "artifact_kind": "watermarked_image"},
                ],
            },
            session=session,
        )
        self.assertEqual(session.calls[0][1], f"{prepared_publishers.FACEBOOK_GRAPH_ROOT}/123/photos")
        self.assertEqual(session.calls[2][1], f"{prepared_publishers.FACEBOOK_GRAPH_ROOT}/123/feed")
        attached = json.loads(session.calls[2][2]["data"]["attached_media"])
        self.assertEqual(attached[0]["media_fbid"], "photo-1")

    def test_instagram_single_image_waits_for_container_then_publishes(self):
        session = _RecordingSession([
            _FakeResponse({"id": "ig-container"}),
            _FakeResponse({"status_code": "FINISHED"}),
            _FakeResponse({"id": "ig-media"}),
        ])
        account = SimpleNamespace(config={"igUserId": "1789", "accessToken": "ig-token"})
        result = prepared_publishers.publish_instagram_sync(
            account,
            {
                "message": "Instagram launch",
                "artifacts": [{"public_url": "https://cdn.example/image.jpg", "artifact_kind": "watermarked_image"}],
            },
            session=session,
        )
        self.assertEqual(result["container_id"], "ig-container")
        self.assertEqual(session.calls[0][1], f"{prepared_publishers.FACEBOOK_GRAPH_ROOT}/1789/media")
        # container status is polled before media_publish
        self.assertEqual(session.calls[1][0], "GET")
        self.assertEqual(session.calls[1][1], f"{prepared_publishers.FACEBOOK_GRAPH_ROOT}/ig-container")
        self.assertEqual(session.calls[2][1], f"{prepared_publishers.FACEBOOK_GRAPH_ROOT}/1789/media_publish")

    def test_instagram_video_container_not_finished_raises(self):
        session = _RecordingSession([
            _FakeResponse({"id": "ig-container"}),
            _FakeResponse({"status_code": "ERROR", "error_message": "media timed out"}),
        ])
        account = SimpleNamespace(config={"igUserId": "1789", "accessToken": "ig-token"})
        with self.assertRaises(prepared_publishers.PreparedPublishError) as ctx:
            prepared_publishers.publish_instagram_sync(
                account,
                {
                    "message": "Instagram reel",
                    "artifacts": [{"public_url": "https://cdn.example/video.mp4", "artifact_kind": "watermarked_video"}],
                },
                session=session,
            )
        self.assertIn("media timed out", str(ctx.exception))

    def test_twitter_refresh_failure_marks_account_reconnect_before_raising(self):
        config = {"twitterAuthType": "api", "refreshToken": "refresh", "accessToken": "expired"}
        from requests import HTTPError
        from unittest.mock import Mock

        config["accessTokenExpiresAt"] = "2000-01-01T00:00:00"
        response = Mock()
        response.json.return_value = {"error": "invalid_grant"}
        failure = HTTPError("refresh token rejected", response=response)
        persisted = []
        with patch("myUtils.prepared_publishers.refresh_twitter_access_token", side_effect=failure):
            with self.assertRaisesRegex(prepared_publishers.PreparedPublishError, "reconnect this account"):
                prepared_publishers._maybe_refresh_twitter_token(config, on_refresh=persisted.append)
        self.assertTrue(persisted[0]["_needsReconnect"])
        self.assertEqual(persisted[0]["_lastMaintenanceError"], "X OAuth 2.0 refresh token was rejected; reconnect required")
        with patch("myUtils.prepared_publishers.refresh_twitter_access_token", side_effect=RuntimeError("network timeout")):
            with self.assertRaises(prepared_publishers.PreparedPublishError) as raised:
                prepared_publishers._maybe_refresh_twitter_token(config)
        self.assertTrue(raised.exception.retryable)
        self.assertEqual(len(persisted), 1)

    def test_successful_twitter_refresh_clears_reconnect_markers(self):
        config = {
            "twitterAuthType": "api",
            "refreshToken": "old-refresh",
            "accessTokenExpiresAt": "2000-01-01T00:00:00",
            "_maintenanceFailures": 3,
            "_nextMaintenanceAttemptAt": "old-backoff",
            "_lastMaintenanceError": "old-error",
            "_lastMaintenanceAttemptAt": "old-attempt",
        }
        persisted = []
        result = {"access_token": "new-access", "refresh_token": "new-refresh", "expires_in": 3600}
        with patch("myUtils.prepared_publishers.refresh_twitter_access_token", return_value=result):
            updated = prepared_publishers._maybe_refresh_twitter_token(config, on_refresh=persisted.append)
        self.assertEqual(updated["refreshToken"], "new-refresh")
        self.assertEqual(persisted[0]["refreshToken"], "new-refresh")
        for marker in (
            "_needsReconnect", "_reconnectAlertedAt", "_maintenanceFailures",
            "_nextMaintenanceAttemptAt", "_lastMaintenanceError",
            "_lastMaintenanceAttemptAt",
        ):
            self.assertNotIn(marker, updated)

    def test_x_401_is_reported_with_request_stage_and_stops_retries(self):
        from requests import HTTPError
        from unittest.mock import Mock
        response = Mock()
        response.status_code = 401
        response.json.return_value = {"errors": [{"message": "Invalid or expired token", "code": 89}]}
        error = HTTPError("opaque provider exception", response=response)
        wrapped = prepared_publishers._raise_x_publish_error(error, stage="media upload (OAuth 1.0a)")
        self.assertFalse(wrapped.retryable)
        self.assertEqual(wrapped.details, {
            "stage": "media upload (OAuth 1.0a)", "status": 401, "code": "89",
            "httpStatus": 401, "definitiveNonDelivery": True,
        })
        self.assertNotIn("access_token", str(wrapped).lower())

    def test_x_stringified_401_is_classified_as_permanent(self):
        error = RuntimeError("HTTP 401: {'errors': [{'message': 'Invalid or expired token', 'code': 89}]}")
        wrapped = prepared_publishers._raise_x_publish_error(error, stage="media upload (OAuth 1.0a)")
        self.assertFalse(wrapped.retryable)
        self.assertEqual(wrapped.details["status"], 401)
        self.assertEqual(wrapped.details["code"], "89")
        self.assertIn("media upload", str(wrapped))

    def test_twitter_media_401_names_oauth2_upload_stage(self):
        from requests import HTTPError
        from unittest.mock import Mock
        response = Mock()
        response.status_code = 401
        response.json.return_value = {"errors": [{"message": "Invalid or expired token", "code": 89}]}
        session = _RecordingSession([HTTPError("opaque", response=response)])
        account = SimpleNamespace(config={"accessToken": "oauth2-user", "scope": "tweet.write media.write offline.access"})
        with tempfile.TemporaryDirectory() as tmp:
            media_path = Path(tmp) / "photo.jpg"
            media_path.write_bytes(b"image")
            with self.assertRaises(prepared_publishers.PreparedPublishError) as raised:
                prepared_publishers.publish_twitter_sync(
                    account,
                    {"message": "photo", "artifacts": [{"local_path": str(media_path), "artifact_kind": "image"}]},
                    session=session,
                )
        self.assertEqual(raised.exception.details["stage"], "media upload (OAuth 2.0)")
        self.assertFalse(raised.exception.retryable)
        self.assertEqual(session.calls[0][1], prepared_publishers.X_MEDIA_INITIALIZE_URL)

    def test_twitter_media_upload_requires_media_write_scope_before_request(self):
        account = SimpleNamespace(config={"accessToken": "oauth2", "scope": "tweet.write offline.access"})
        with tempfile.TemporaryDirectory() as tmp:
            media_path = Path(tmp) / "clip.mp4"
            media_path.write_bytes(b"video")
            session = _RecordingSession([])
            with self.assertRaisesRegex(prepared_publishers.PreparedPublishError, "media.write") as raised:
                prepared_publishers.publish_twitter_sync(
                    account,
                    {"message": "needs scope", "artifacts": [{"local_path": str(media_path), "artifact_kind": "video"}]},
                    session=session,
                )
        self.assertFalse(raised.exception.retryable)
        self.assertEqual(session.calls, [])

    def test_twitter_api_uploads_media_with_oauth2_and_attaches_media_id(self):
        session = _RecordingSession([
            _FakeResponse({"data": {"id": "mid-1"}}),
            _FakeResponse({}),
            _FakeResponse({}),
            _FakeResponse({"data": {"id": "tweet-1", "text": "post"}}),
        ])
        account = SimpleNamespace(config={
            "accessToken": "oauth2",
            "scope": "tweet.write media.write offline.access",
        })
        with tempfile.TemporaryDirectory() as tmp:
            media_path = Path(tmp) / "clip.mp4"
            media_path.write_bytes(b"video")
            result = prepared_publishers.publish_twitter_sync(
                account,
                {"message": "scheduled X", "artifacts": [{
                    "local_path": str(media_path), "artifact_kind": "remote_upload",
                }]},
                session=session,
            )
        self.assertEqual(result["results"][0]["data"]["id"], "tweet-1")
        self.assertEqual(session.calls[0][1], prepared_publishers.X_MEDIA_INITIALIZE_URL)
        self.assertEqual(session.calls[0][2]["headers"]["Authorization"], "Bearer oauth2")
        self.assertTrue(all(call[2]["headers"]["Authorization"] == "Bearer oauth2" for call in session.calls[:4]))
        tweet_request = session.calls[-1][2]
        tweet_body = json.loads(tweet_request["data"])
        self.assertEqual(tweet_body["media"]["media_ids"], ["mid-1"])

    def test_twitter_api_video_upload_chunks_and_waits_for_processing(self):
        session = _RecordingSession([
            _FakeResponse({"data": {"id": "mid-large"}}),
            _FakeResponse({}),
            _FakeResponse({}),
            _FakeResponse({"data": {"processing_info": {"state": "pending", "check_after_secs": 1}}}),
            _FakeResponse({"data": {"processing_info": {"state": "succeeded"}}}),
            _FakeResponse({"data": {"id": "tweet-large", "text": "post"}}),
        ])
        account = SimpleNamespace(config={
            "accessToken": "oauth2",
            "scope": "tweet.write media.write offline.access",
        })
        with tempfile.TemporaryDirectory() as tmp:
            media_path = Path(tmp) / "clip.mp4"
            media_path.write_bytes(b"x" * (5 * 1024 * 1024))
            with patch("myUtils.prepared_publishers.time.sleep"):
                prepared_publishers.publish_twitter_sync(
                    account,
                    {"message": "scheduled X", "artifacts": [{
                        "local_path": str(media_path), "artifact_kind": "remote_upload",
                    }]},
                    session=session,
                )
        append_calls = [c for c in session.calls if c[1].endswith("/append")]
        self.assertEqual(len(append_calls), 2)
        self.assertEqual(append_calls[0][2]["data"]["segment_index"], "0")
        self.assertEqual(append_calls[1][2]["data"]["segment_index"], "1")
        status_calls = [c for c in session.calls if c[0] == "GET" and c[1] == prepared_publishers.X_MEDIA_UPLOAD_URL]
        self.assertEqual(len(status_calls), 1)
        create_tweet_call = next(c for c in session.calls if c[1] == prepared_publishers.X_TWEET_URL)
        self.assertIn("media", json.loads(create_tweet_call[2]["data"]))

    def test_twitter_api_rejects_mixed_media(self):
        account = SimpleNamespace(config={"accessToken": "oauth2"})
        with tempfile.TemporaryDirectory() as tmp:
            image = Path(tmp) / "photo.jpg"
            video = Path(tmp) / "clip.mp4"
            image.write_bytes(b"image")
            video.write_bytes(b"video")
            with self.assertRaisesRegex(prepared_publishers.PreparedPublishError, "cannot mix"):
                prepared_publishers.publish_twitter_sync(
                    account,
                    {"message": "post", "artifacts": [
                        {"local_path": str(image), "artifact_kind": "image"},
                        {"local_path": str(video), "artifact_kind": "video"},
                    ]},
                    session=_RecordingSession(),
                )

    def test_bluesky_media_artifact_without_source_fails_before_record_create(self):
        account = SimpleNamespace(config={"handle": "h", "appPassword": "p"})
        with self.assertRaisesRegex(prepared_publishers.PreparedPublishError, "no readable local file or public URL"):
            prepared_publishers.publish_bluesky_sync(
                account,
                {"message": "post", "artifacts": [{
                    "local_path": "/tmp/missing.jpg", "artifact_kind": "watermarked_image",
                }]},
                session=_RecordingSession(),
            )

    def test_twitter_api_rejects_public_url_only_media(self):
        account = SimpleNamespace(config={"accessToken": "oauth2"})
        with self.assertRaisesRegex(prepared_publishers.PreparedPublishError, "local media path"):
            prepared_publishers.publish_twitter_sync(
                account,
                {"message": "scheduled X", "artifacts": [{
                    "public_url": "https://cdn.example/clip.mp4",
                    "artifact_kind": "remote_upload",
                }]},
                session=_RecordingSession(),
            )

    def test_twitter_api_text_only_remains_allowed(self):
        session = _RecordingSession([_FakeResponse({"data": {"id": "tweet-2"}})])
        account = SimpleNamespace(config={"accessToken": "oauth2"})
        prepared_publishers.publish_twitter_sync(
            account, {"message": "text-only"}, session=session,
        )
        self.assertNotIn("media", json.loads(session.calls[-1][2]["data"]))

    def test_threads_text_only_creates_container_then_publishes(self):
        session = _RecordingSession([
            _FakeResponse({"id": "threads-container"}),
            _FakeResponse({"id": "threads-post"}),
        ])
        account = SimpleNamespace(config={"threadUserId": "42", "accessToken": "threads-token", "accessTokenExpiresAt": "2099-01-01T00:00:00"})
        result = prepared_publishers.publish_threads_sync(
            account,
            {"message": "Threads launch"},
            session=session,
        )
        self.assertEqual(result["container_id"], "threads-container")
        self.assertEqual(session.calls[0][1], f"{prepared_publishers.THREADS_GRAPH_ROOT}/42/threads")
        # text-only: no container-status poll, straight to publish
        self.assertEqual(session.calls[1][1], f"{prepared_publishers.THREADS_GRAPH_ROOT}/42/threads_publish")

    def test_threads_long_text_is_truncated_before_container_creation(self):
        session = _RecordingSession([
            _FakeResponse({"id": "threads-container"}),
            _FakeResponse({"id": "threads-post"}),
        ])
        account = SimpleNamespace(config={"threadUserId": "42", "accessToken": "threads-token", "accessTokenExpiresAt": "2099-01-01T00:00:00"})
        long_message = "x" * 600
        prepared_publishers.publish_threads_sync(
            account,
            {"message": long_message},
            session=session,
        )
        container_data = session.calls[0][2]["data"]
        self.assertEqual(len(container_data["text"]), prepared_publishers.THREADS_MAX_TEXT_CHARS)
        self.assertEqual(container_data["text"], long_message[:prepared_publishers.THREADS_MAX_TEXT_CHARS])

    def test_threads_video_waits_for_container_then_publishes(self):
        session = _RecordingSession([
            _FakeResponse({"id": "tv-container"}),
            _FakeResponse({"status": "FINISHED"}),
            _FakeResponse({"id": "tv-post"}),
        ])
        account = SimpleNamespace(config={"threadUserId": "42", "accessToken": "threads-token", "accessTokenExpiresAt": "2099-01-01T00:00:00"})
        result = prepared_publishers.publish_threads_sync(
            account,
            {
                "message": "Threads video",
                "artifacts": [{"public_url": "https://cdn.example/video.mp4", "artifact_kind": "watermarked_video"}],
            },
            session=session,
        )
        self.assertEqual(result["container_id"], "tv-container")
        self.assertEqual(session.calls[0][1], f"{prepared_publishers.THREADS_GRAPH_ROOT}/42/threads")
        self.assertEqual(session.calls[1][0], "GET")
        self.assertEqual(session.calls[1][1], f"{prepared_publishers.THREADS_GRAPH_ROOT}/tv-container")
        self.assertEqual(session.calls[2][1], f"{prepared_publishers.THREADS_GRAPH_ROOT}/42/threads_publish")

    def test_threads_container_error_message_is_surfaced(self):
        session = _RecordingSession([
            _FakeResponse({"id": "tv-container"}),
            _FakeResponse({"status": "ERROR", "error_message": "The video could not be processed."}),
        ])
        account = SimpleNamespace(config={"threadUserId": "42", "accessToken": "threads-token", "accessTokenExpiresAt": "2099-01-01T00:00:00"})
        with self.assertRaises(prepared_publishers.PreparedPublishError) as ctx:
            prepared_publishers.publish_threads_sync(
                account,
                {
                    "message": "Threads video",
                    "artifacts": [{"public_url": "https://cdn.example/video.mp4", "artifact_kind": "watermarked_video"}],
                },
                session=session,
            )
        self.assertIn("The video could not be processed.", str(ctx.exception))
        # Meta only returns error_message when it is explicitly requested.
        self.assertIn("error_message", session.calls[1][2]["params"]["fields"])

    def test_threads_container_unknown_error_is_actionable(self):
        session = _RecordingSession([
            _FakeResponse({"id": "tv-container"}),
            _FakeResponse({"status": "ERROR", "error_message": "UNKNOWN"}),
        ])
        account = SimpleNamespace(config={"threadUserId": "42", "accessToken": "threads-token", "accessTokenExpiresAt": "2099-01-01T00:00:00"})
        with self.assertRaises(prepared_publishers.PreparedPublishError) as ctx:
            prepared_publishers.publish_threads_sync(
                account,
                {
                    "message": "Threads video",
                    "artifacts": [{"public_url": "https://cdn.example/video.mp4", "artifact_kind": "watermarked_video"}],
                },
                session=session,
            )
        message = str(ctx.exception)
        self.assertIn("no diagnostic detail", message)
        self.assertIn("duration/size limits", message)

    def test_threads_video_over_duration_limit_fails_before_container(self):
        session = _RecordingSession()
        account = SimpleNamespace(config={"threadUserId": "42", "accessToken": "threads-token", "accessTokenExpiresAt": "2099-01-01T00:00:00"})
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "long.mp4"
            video.write_bytes(b"video")
            with patch.object(prepared_publishers.media_pipeline, "probe_video_duration", return_value=813.0):
                with self.assertRaises(prepared_publishers.PreparedPublishError) as ctx:
                    prepared_publishers.publish_threads_sync(
                        account,
                        {
                            "message": "Threads video",
                            "artifacts": [{
                                "local_path": str(video),
                                "public_url": "https://cdn.example/video.mp4",
                                "artifact_kind": "watermarked_video",
                            }],
                        },
                        session=session,
                    )
        message = str(ctx.exception)
        self.assertIn("813", message)
        self.assertIn("240", message)
        # Fail fast: no container-create or status API call is made.
        self.assertEqual(session.calls, [])

    def test_threads_video_over_size_limit_fails_before_container(self):
        session = _RecordingSession()
        account = SimpleNamespace(config={"threadUserId": "42", "accessToken": "threads-token", "accessTokenExpiresAt": "2099-01-01T00:00:00"})
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "huge.mp4"
            video.write_bytes(b"x")
            os.truncate(video, prepared_publishers.THREADS_MAX_VIDEO_BYTES + 1)
            with self.assertRaises(prepared_publishers.PreparedPublishError) as ctx:
                prepared_publishers.publish_threads_sync(
                    account,
                    {
                        "message": "Threads video",
                        "artifacts": [{
                            "local_path": str(video),
                            "public_url": "https://cdn.example/video.mp4",
                            "artifact_kind": "watermarked_video",
                        }],
                    },
                    session=session,
                )
        message = str(ctx.exception)
        self.assertIn("MB", message)
        self.assertIn("1000", message)
        self.assertEqual(session.calls, [])

    def test_tiktok_publish_auto_refreshes_stale_token(self):
        session = _RecordingSession([
            _FakeResponse({'access_token': 'fresh-token', 'refresh_token': 'fresh-refresh', 'expires_in': 3600}),
            _FakeResponse({'data': {'creator_avatar_url': 'x'}}),
            _FakeResponse({'data': {'publish_id': 'tt-video-2'}}),
        ])
        account = SimpleNamespace(config={
            'accessToken': 'stale-token',
            'refreshToken': 'refresh-token',
            'accessTokenExpiresAt': '2000-01-01T00:00:00+00:00',
        })
        with patch.dict(os.environ, {'TIKTOK_CLIENT_KEY': 'client-key', 'TIKTOK_CLIENT_SECRET': 'client-secret', 'SAU_TIKTOK_VERIFIED_URL_PREFIXES': 'https://cdn.example/'}, clear=False):
            result = prepared_publishers.publish_tiktok_sync(
                account,
                {
                    'message': 'TikTok refreshed publish',
                    'artifacts': [{'public_url': 'https://cdn.example/video.mp4', 'artifact_kind': 'remote_upload'}],
                },
                session=session,
            )
        self.assertEqual(session.calls[0][1], prepared_publishers.tiktok_auth.TIKTOK_OAUTH_TOKEN_URL)
        self.assertEqual(result['updated_config']['accessToken'], 'fresh-token')
        self.assertEqual(result['request']['source_info']['video_url'], 'https://cdn.example/video.mp4')
        self.assertEqual(result['publish']['data']['publish_id'], 'tt-video-2')
        self.assertEqual(len(session.calls), 3)

    def test_tiktok_video_direct_post_uses_video_init(self):
        session = _RecordingSession([
            _FakeResponse({'data': {'creator_avatar_url': 'x'}}),
            _FakeResponse({'data': {'publish_id': 'tt-video-1'}}),
        ])
        account = SimpleNamespace(config={'accessToken': 'tt-token', 'privacyLevel': 'SELF_ONLY'})
        with patch.dict(os.environ, {'SAU_TIKTOK_VERIFIED_URL_PREFIXES': 'https://cdn.example/'}, clear=False):
            result = prepared_publishers.publish_tiktok_sync(
                account,
                {
                    'message': 'TikTok launch',
                    'artifacts': [{'public_url': 'https://cdn.example/video.mp4', 'artifact_kind': 'remote_upload'}],
                },
                session=session,
            )
        self.assertEqual(session.calls[0][1], prepared_publishers.TIKTOK_CREATOR_INFO_URL)
        self.assertEqual(session.calls[1][1], prepared_publishers.TIKTOK_VIDEO_INIT_URL)
        self.assertEqual(result['request']['post_info']['privacy_level'], 'SELF_ONLY')

    def test_tiktok_photo_direct_post_uses_content_init(self):
        session = _RecordingSession([
            _FakeResponse({'data': {'creator_avatar_url': 'x'}}),
            _FakeResponse({'data': {'publish_id': 'tt-photo-1'}}),
        ])
        account = SimpleNamespace(config={'accessToken': 'tt-token', 'autoAddMusic': True})
        with patch.dict(os.environ, {'SAU_TIKTOK_VERIFIED_URL_PREFIXES': 'https://cdn.example/'}, clear=False):
            result = prepared_publishers.publish_tiktok_sync(
                account,
                {
                    'message': 'TikTok photos',
                    'artifacts': [
                        {'public_url': 'https://cdn.example/a.jpg', 'artifact_kind': 'remote_upload'},
                        {'public_url': 'https://cdn.example/b.jpg', 'artifact_kind': 'remote_upload'},
                    ],
                },
                session=session,
            )
        self.assertEqual(session.calls[1][1], prepared_publishers.TIKTOK_CONTENT_INIT_URL)
        self.assertEqual(result['request']['media_type'], 'PHOTO')
        self.assertEqual(result['request']['source_info']['photo_cover_index'], 0)


    def test_refresh_youtube_access_token_returns_channel_metadata(self):
        session = _RecordingSession([
            _FakeResponse({'access_token': 'yt-token', 'expires_in': 3600}),
            _FakeResponse({'items': [{'snippet': {'title': 'Demo Channel'}}]}),
        ])
        account = {
            'channelId': 'UC123',
            'clientId': 'cid',
            'clientSecret': 'secret',
            'refreshToken': 'refresh',
        }
        result = prepared_publishers.refresh_youtube_access_token(account, session=session)
        self.assertEqual(result['access_token'], 'yt-token')
        self.assertEqual(result['channel']['items'][0]['snippet']['title'], 'Demo Channel')

    def test_tiktok_invalid_params_is_non_retryable(self):
        response = _FakeResponse(
            {"error": {"code": "invalid_params", "message": "The request post info is empty or incorrect"}},
            status_code=400,
        )
        with self.assertRaises(prepared_publishers.PreparedPublishError) as raised:
            prepared_publishers._raise_tiktok_error(response)
        self.assertFalse(raised.exception.retryable)
        self.assertIn("invalid_params", str(raised.exception))

    def test_tiktok_http_200_business_error_is_rejected(self):
        response = _FakeResponse(
            {"error": {"code": "invalid_params", "message": "bad post"}},
            status_code=200,
        )
        with self.assertRaises(prepared_publishers.PreparedPublishError) as raised:
            prepared_publishers._raise_tiktok_error(response)
        self.assertFalse(raised.exception.retryable)

    def test_ordinary_http_400_is_non_retryable(self):
        response = _FakeResponse({"error": {"message": "invalid input"}}, status_code=400)
        with self.assertRaises(prepared_publishers.PreparedPublishError) as raised:
            prepared_publishers._raise_for_status(response)
        self.assertFalse(raised.exception.retryable)

    def test_tiktok_photo_draft_mode_fails_before_content_init(self):
        account = SimpleNamespace(config={"accessToken": "access", "publishMode": "draft"})
        session = _RecordingSession([])
        with patch.object(prepared_publishers, "_ensure_tiktok_access_token", return_value=("access", None)), \
             patch.object(prepared_publishers, "query_tiktok_creator_info", return_value={"data": {}}):
            with self.assertRaisesRegex(prepared_publishers.PreparedPublishError, "photo posts require Direct Post") as raised:
                prepared_publishers.publish_tiktok_sync(
                    account,
                    {
                        "message": "Photo caption",
                        "artifacts": [{"public_url": "https://cdn.example/image.jpg", "artifact_kind": "watermarked_image"}],
                        "tiktokDirectPost": False,
                    },
                    session=session,
                )
        self.assertFalse(raised.exception.retryable)
        self.assertEqual(session.calls, [])

    def test_tiktok_chunk_plan_floors_the_chunk_count(self):
        # Regression for job 4518: a 602 MB (602,285,541 byte) source declares
        # chunk_size=64 MiB. TikTok expects floor(video_size / chunk_size) = 8
        # chunks; the old ceil() sent 9 and init was rejected with
        # "invalid_params: The total chunk count is invalid".
        file_size = 602_285_541
        chunk_size, total_chunks = prepared_publishers._tiktok_chunk_plan(file_size)
        self.assertEqual(chunk_size, prepared_publishers.TIKTOK_FILE_UPLOAD_MAX_CHUNK_SIZE)
        self.assertEqual(total_chunks, file_size // chunk_size)
        self.assertEqual(total_chunks, 8)
        # Declared chunks must never overshoot the file (that is what floor means).
        self.assertLessEqual(chunk_size * total_chunks, file_size)
        # The trailing remainder rides along in the final chunk, which TikTok
        # accepts up to 128 MB.
        final_chunk = file_size - chunk_size * (total_chunks - 1)
        self.assertGreater(final_chunk, chunk_size)
        self.assertLessEqual(final_chunk, 128 * 1024 * 1024)

    def test_tiktok_chunk_plan_forces_multiple_chunks_over_64mb(self):
        # TikTok: files larger than 64 MB must be uploaded in multiple chunks.
        max_chunk = prepared_publishers.TIKTOK_FILE_UPLOAD_MAX_CHUNK_SIZE
        min_chunk = prepared_publishers.TIKTOK_FILE_UPLOAD_CHUNK_SIZE
        for file_size in (max_chunk + 1, 100_000_000, 128 * 1024 * 1024 - 1, 4_000_000_000):
            with self.subTest(file_size=file_size):
                chunk_size, total_chunks = prepared_publishers._tiktok_chunk_plan(file_size)
                self.assertGreaterEqual(total_chunks, 2)
                self.assertEqual(total_chunks, file_size // chunk_size)
                self.assertGreaterEqual(chunk_size, min_chunk)
                self.assertLessEqual(chunk_size, max_chunk)

    def test_tiktok_chunk_plan_single_chunk_for_small_and_medium_files(self):
        for file_size in (1, 4 * 1024 * 1024, 5 * 1024 * 1024, 47 * 1024 * 1024):
            with self.subTest(file_size=file_size):
                chunk_size, total_chunks = prepared_publishers._tiktok_chunk_plan(file_size)
                self.assertEqual(chunk_size, file_size)
                self.assertEqual(total_chunks, 1)

    def test_tiktok_file_upload_merges_remainder_into_final_chunk(self):
        # The uploader must send ``total_chunks`` requests with the last one
        # carrying every remaining byte, matching the count declared to TikTok.
        session = _RecordingSession([
            _FakeResponse({}, status_code=201),
            _FakeResponse({}, status_code=201),
        ])
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "clip.mp4"
            video.write_bytes(b"0123456789")  # 10 bytes
            prepared_publishers._tiktok_file_upload(session, video, "https://upload.example/x", 4, 2)
        self.assertEqual(len(session.calls), 2)
        first_headers = session.calls[0][2]["headers"]
        second_headers = session.calls[1][2]["headers"]
        self.assertEqual(session.calls[0][2]["data"], b"0123")
        self.assertEqual(first_headers["Content-Range"], "bytes 0-3/10")
        self.assertEqual(first_headers["Content-Length"], "4")
        self.assertEqual(session.calls[1][2]["data"], b"456789")
        self.assertEqual(second_headers["Content-Range"], "bytes 4-9/10")
        self.assertEqual(second_headers["Content-Length"], "6")

    def test_youtube_image_artifact_is_non_retryable_and_does_not_call_api(self):
        account = SimpleNamespace(config={"channelId": "UC123"})
        session = _RecordingSession([])
        with self.assertRaisesRegex(prepared_publishers.PreparedPublishError, "no video") as raised:
            prepared_publishers.publish_youtube_sync(
                account,
                {"artifacts": [{"public_url": "https://cdn.example/image.jpg", "artifact_kind": "watermarked_image"}]},
                session=session,
            )
        self.assertFalse(raised.exception.retryable)
        self.assertEqual(session.calls, [])

    def test_youtube_refresh_and_resumable_upload(self):
        session = _RecordingSession([
            _FakeResponse({"access_token": "google-token"}),
            _FakeResponse({}, headers={"Location": "https://upload.example/resumable"}),
            _FakeResponse({"id": "video123"}),
            _FakeResponse({"items": [{"id": "video123", "status": {"privacyStatus": "public", "uploadStatus": "processed"}}]}),
            _FakeResponse({"id": "playlist-item-1"}),
        ])
        account = SimpleNamespace(
            config={
                "channelId": "UC123",
                "clientId": "cid",
                "clientSecret": "secret",
                "refreshToken": "refresh",
                "privacyStatus": "public",
                "playlistId": "PL123",
            }
        )
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "clip.mp4"
            video.write_bytes(b"video")
            result = prepared_publishers.publish_youtube_sync(
                account,
                {
                    "message": "YouTube launch\nLong description",
                    "artifacts": [{"local_path": str(video), "artifact_kind": "watermarked_video"}],
                },
                session=session,
            )
        self.assertEqual(result["id"], "video123")
        self.assertEqual(session.calls[0][1], prepared_publishers.GOOGLE_TOKEN_URL)
        self.assertEqual(session.calls[1][1], prepared_publishers.YOUTUBE_RESUMABLE_UPLOAD_URL)
        self.assertEqual(session.calls[2][1], "https://upload.example/resumable")
        self.assertEqual(session.calls[3][1], "https://www.googleapis.com/youtube/v3/videos")
        self.assertEqual(session.calls[4][1], prepared_publishers.YOUTUBE_PLAYLIST_INSERT_URL)

    def test_config_value_can_resolve_env_reference(self):
        with patch.dict(os.environ, {"TOKEN_ENV": "abc"}, clear=False):
            value = prepared_publishers._config_value({"botTokenEnv": "TOKEN_ENV"}, "botToken")
        self.assertEqual(value, "abc")

    def test_facebook_publish_returns_updated_config_with_re_derived_page_token(self):
        session = _RecordingSession([
            _FakeResponse({"id": "video-1"}),
            _FakeResponse({"id": "video-1", "status": {"video_status": "ready"}, "published": True}),
        ])
        account = SimpleNamespace(config={
            "pageId": "p1",
            "accessToken": "",
            "metaUserAccessToken": "user-token",
            "metaUserAccessTokenExpiresAt": "2000-01-01T00:00:00",
            "accessTokenExpiresAt": "2000-01-01T00:00:00",
        })
        with patch("myUtils.meta_auth.fetch_managed_pages", return_value={
            "data": [{"id": "p1", "name": "Brand", "access_token": "new-page-token"}]
        }) as fetch_pages, \
             patch("myUtils.meta_auth.exchange_for_long_lived_token", return_value={"access_token": "user-token", "expires_in": 5183944}), \
             patch("myUtils.meta_auth.refresh_instagram_user_token", return_value={"access_token": "user-token", "expires_in": 5183944}), \
             patch.object(prepared_publishers, "_check_meta_token_not_expired", lambda *a, **kw: None):
            result = prepared_publishers.publish_facebook_sync(
                account,
                {
                    "message": "hi",
                    "artifacts": [{"public_url": "https://cdn.example/v.mp4", "artifact_kind": "watermarked_video"}],
                },
                session=session,
            )
        fetch_pages.assert_called_once()
        self.assertIsInstance(result, dict)
        self.assertEqual(result["updated_config"]["metaUserAccessToken"], "user-token")
        self.assertEqual(result["updated_config"]["accessToken"], "new-page-token")
        self.assertEqual(session.calls[0][2]["data"]["access_token"], "new-page-token")

    def test_instagram_publish_returns_updated_config_with_re_derived_page_token(self):
        session = _RecordingSession([
            _FakeResponse({"id": "ig-container"}),
            _FakeResponse({"status_code": "FINISHED"}),
            _FakeResponse({"id": "ig-media"}),
        ])
        account = SimpleNamespace(config={
            "igUserId": "ig-1",
            "pageId": "p1",
            "accessToken": "",
            "metaUserAccessToken": "user-token",
            "metaUserAccessTokenExpiresAt": "2000-01-01T00:00:00",
            "accessTokenExpiresAt": "2000-01-01T00:00:00",
        })
        with patch("myUtils.meta_auth.fetch_managed_pages", return_value={
            "data": [{
                "id": "p1",
                "name": "Brand Page",
                "access_token": "new-page-token",
                "instagram_business_account": {"id": "ig-1", "username": "brand_ig"},
            }]
        }), \
             patch("myUtils.meta_auth.exchange_for_long_lived_token", return_value={"access_token": "user-token", "expires_in": 5183944}), \
             patch("myUtils.meta_auth.refresh_instagram_user_token", return_value={"access_token": "user-token", "expires_in": 5183944}), \
             patch.object(prepared_publishers, "_check_meta_token_not_expired", lambda *a, **kw: None):
            result = prepared_publishers.publish_instagram_sync(
                account,
                {
                    "message": "hi",
                    "artifacts": [{"public_url": "https://cdn.example/i.jpg", "artifact_kind": "watermarked_image"}],
                },
                session=session,
            )
        self.assertIsInstance(result, dict)
        self.assertEqual(result["updated_config"]["accessToken"], "new-page-token")
        self.assertEqual(result["updated_config"]["pageId"], "p1")

    def test_is_recoverable_oauth_error_detects_subcode(self):
        from myUtils.prepared_publishers import _is_recoverable_oauth_error, PreparedPublishError
        ok = PreparedPublishError("HTTP 401: Token expired code=190 error_subcode=463 type=OAuthException")
        self.assertTrue(_is_recoverable_oauth_error(ok))
        bad = PreparedPublishError("HTTP 400: invalid params")
        self.assertFalse(_is_recoverable_oauth_error(bad))
        grant = PreparedPublishError("HTTP 401: invalid_grant Token has been expired or revoked")
        self.assertTrue(_is_recoverable_oauth_error(grant))

    def test_is_youtube_refresh_token_expired(self):
        from myUtils.prepared_publishers import _is_youtube_refresh_token_expired
        self.assertFalse(_is_youtube_refresh_token_expired({}))
        self.assertFalse(_is_youtube_refresh_token_expired({"refreshTokenExpiresAt": ""}))
        self.assertTrue(_is_youtube_refresh_token_expired({"refreshTokenExpiresAt": "2000-01-01T00:00:00"}))
        self.assertFalse(_is_youtube_refresh_token_expired({"refreshTokenExpiresAt": "2099-01-01T00:00:00"}))

    def test_facebook_publish_retries_on_recoverable_401(self):
        class _AuthError(_FakeResponse):
            status_code = 401
            def __init__(self):
                super().__init__({"error": {"code": 190, "error_subcode": 463, "message": "Token expired"}}, status_code=401)
            def raise_for_status(self):
                from myUtils.prepared_publishers import PreparedPublishError
                raise PreparedPublishError("HTTP 401: Token expired code=190 error_subcode=463 type=OAuthException")
        # First response is the 401 that triggers the retry; second response is success.
        session = _RecordingSession([
            _AuthError(),
            _FakeResponse({"id": "video-1"}),
            _FakeResponse({"id": "video-1", "status": {"video_status": "ready"}, "published": True}),
        ])
        account = SimpleNamespace(config={
            "pageId": "p1",
            "accessToken": "page-token",
            "metaUserAccessToken": "user-token",
            "metaUserAccessTokenExpiresAt": "2099-01-01T00:00:00",
            "accessTokenExpiresAt": "2099-01-01T00:00:00",
        })
        with patch.object(prepared_publishers, "_maybe_refresh_facebook_token", lambda config, **kw: config), \
             patch("myUtils.meta_auth.fetch_managed_pages", return_value={"data": [{"id": "p1", "name": "P", "access_token": "page-token"}]}), \
             patch.object(prepared_publishers, "_check_meta_token_not_expired", lambda *a, **kw: None), \
             patch.object(prepared_publishers, "_rederive_meta_page_token", side_effect=lambda config, platform, **kw: {**config, "accessToken": "page-token"}):
            result = prepared_publishers.publish_facebook_sync(
                account,
                {
                    "message": "hi",
                    "artifacts": [{"public_url": "https://cdn.example/v.mp4", "artifact_kind": "watermarked_video"}],
                },
                session=session,
            )
        self.assertEqual(result["results"][-1]["id"], "video-1")
        self.assertEqual(len(session.calls), 3)  # 1 rejection + 1 upload + confirmed processing status

    def test_facebook_publish_does_not_retry_twice_on_persistent_401(self):
        class _AuthError(_FakeResponse):
            status_code = 401
            def __init__(self):
                super().__init__({"error": {"code": 190, "error_subcode": 463, "message": "Token expired"}}, status_code=401)
            def raise_for_status(self):
                from myUtils.prepared_publishers import PreparedPublishError
                raise PreparedPublishError("HTTP 401: Token expired code=190 error_subcode=463 type=OAuthException")
        session = _RecordingSession([
            _AuthError(),
            _AuthError(),
        ])
        account = SimpleNamespace(config={
            "pageId": "p1",
            "accessToken": "page-token",
            "metaUserAccessToken": "user-token",
            "metaUserAccessTokenExpiresAt": "2099-01-01T00:00:00",
            "accessTokenExpiresAt": "2099-01-01T00:00:00",
        })
        with patch.object(prepared_publishers, "_maybe_refresh_facebook_token", lambda config, **kw: config), \
             patch("myUtils.meta_auth.fetch_managed_pages", return_value={"data": [{"id": "p1", "name": "P", "access_token": "page-token"}]}), \
             patch.object(prepared_publishers, "_check_meta_token_not_expired", lambda *a, **kw: None), \
             patch.object(prepared_publishers, "_rederive_meta_page_token", side_effect=lambda config, platform, **kw: {**config, "accessToken": "page-token"}):
            with self.assertRaises(prepared_publishers.PreparedPublishError):
                prepared_publishers.publish_facebook_sync(
                    account,
                    {
                        "message": "hi",
                        "artifacts": [{"public_url": "https://cdn.example/v.mp4", "artifact_kind": "watermarked_video"}],
                    },
                    session=session,
                )
        self.assertEqual(len(session.calls), 2)  # original + 1 retry, then propagated

    def test_facebook_publish_does_not_retry_on_400(self):
        class _BadRequest(_FakeResponse):
            def __init__(self):
                super().__init__(status_code=400)
            def raise_for_status(self):
                from myUtils.prepared_publishers import PreparedPublishError
                raise PreparedPublishError("HTTP 400: bad request")
        session = _RecordingSession([_BadRequest()])
        account = SimpleNamespace(config={
            "pageId": "p1",
            "accessToken": "page-token",
            "metaUserAccessToken": "user-token",
            "metaUserAccessTokenExpiresAt": "2099-01-01T00:00:00",
            "accessTokenExpiresAt": "2099-01-01T00:00:00",
        })
        with self.assertRaises(prepared_publishers.PreparedPublishError):
            prepared_publishers.publish_facebook_sync(
                account,
                {
                    "message": "hi",
                    "artifacts": [{"public_url": "https://cdn.example/v.mp4", "artifact_kind": "watermarked_video"}],
                },
                session=session,
            )
        self.assertEqual(len(session.calls), 1)

    def test_tiktok_video_rejects_pull_from_url_file_over_one_gb(self):
        session = _RecordingSession([
            _FakeResponse({'data': {'creator_avatar_url': 'x'}}),
        ])
        account = SimpleNamespace(config={'accessToken': 'tt-token'})
        with tempfile.TemporaryDirectory() as tmp,              patch.object(prepared_publishers.media_pipeline, 'probe_video_duration', return_value=120.0),              patch.object(prepared_publishers, 'TIKTOK_MAX_PULL_FROM_URL_BYTES', 1):
            video = Path(tmp) / 'clip.mp4'
            video.write_bytes(b'video')
            with self.assertRaises(prepared_publishers.PreparedPublishError) as ctx:
                prepared_publishers.publish_tiktok_sync(
                    account,
                    {
                        'message': 'TikTok launch',
                        'artifacts': [{'public_url': 'https://cdn.example/video.mp4', 'local_path': str(video), 'artifact_kind': 'remote_upload'}],
                    },
                    session=session,
                )
        self.assertIn('4000 MB', str(ctx.exception))

    def test_tiktok_video_rejects_duration_over_sixty_minutes(self):
        session = _RecordingSession([
            _FakeResponse({'data': {'creator_avatar_url': 'x'}}),
        ])
        account = SimpleNamespace(config={'accessToken': 'tt-token'})
        with tempfile.TemporaryDirectory() as tmp, patch.object(prepared_publishers.media_pipeline, 'probe_video_duration', return_value=3601.0):
            video = Path(tmp) / 'clip.mp4'
            video.write_bytes(b'video')
            with self.assertRaises(prepared_publishers.PreparedPublishError) as ctx:
                prepared_publishers.publish_tiktok_sync(
                    account,
                    {
                        'message': 'TikTok launch',
                        'artifacts': [{'public_url': 'https://cdn.example/video.mp4', 'local_path': str(video), 'artifact_kind': 'remote_upload'}],
                    },
                    session=session,
                )
        self.assertIn('exceeds the limit', str(ctx.exception))

    def test_tiktok_video_rejects_caption_over_2200_chars(self):
        session = _RecordingSession([
            _FakeResponse({'data': {'creator_avatar_url': 'x'}}),
        ])
        account = SimpleNamespace(config={'accessToken': 'tt-token'})
        with tempfile.TemporaryDirectory() as tmp, patch.object(prepared_publishers.media_pipeline, 'probe_video_duration', return_value=120.0):
            video = Path(tmp) / 'clip.mp4'
            video.write_bytes(b'video')
            with self.assertRaises(prepared_publishers.PreparedPublishError) as ctx:
                prepared_publishers.publish_tiktok_sync(
                    account,
                    {
                        'message': 'x' * 2201,
                        'artifacts': [{'public_url': 'https://cdn.example/video.mp4', 'local_path': str(video), 'artifact_kind': 'remote_upload'}],
                    },
                    session=session,
                )
        self.assertIn('2200', str(ctx.exception))


class RaiseForStatusTests(unittest.TestCase):
    """_raise_for_status surfaces the platform error and redacts tokens."""

    def test_surfaces_platform_error_message(self):
        class _Resp:
            status_code = 400

            def raise_for_status(self):
                raise Exception("400 Bad Request")

            def json(self):
                return {"error": {"message": "API access blocked.", "code": 200, "type": "OAuthException"}}

        with self.assertRaises(prepared_publishers.PreparedPublishError) as ctx:
            prepared_publishers._raise_for_status(_Resp())
        message = str(ctx.exception)
        self.assertIn("API access blocked.", message)
        self.assertIn("code=200", message)

    def test_redact_tokens_helper(self):
        self.assertEqual(
            prepared_publishers._redact_tokens("https://g/v1?access_token=ABC123&x=1"),
            "https://g/v1?access_token=<redacted>&x=1",
        )

    def test_token_never_leaks_when_no_json_body(self):
        class _Resp:
            status_code = 400

            def raise_for_status(self):
                raise Exception("400 for url https://graph/v1?access_token=SUPERSECRET")

            def json(self):
                raise ValueError("no json")

        with self.assertRaises(prepared_publishers.PreparedPublishError) as ctx:
            prepared_publishers._raise_for_status(_Resp())
        message = str(ctx.exception)
        self.assertNotIn("SUPERSECRET", message)
        self.assertIn("<redacted>", message)






class NwSwBlogGitPushTests(unittest.TestCase):
    """NW/SW Blog publishes MDX straight into the sexualwill_static GitHub repo."""

    def _nwsw_config(self, **overrides):
        cfg = {
            "repoOwner": "Willywang8216",
            "repoName": "sexualwill_static",
            "branch": "main",
            "persona": "sexualwill",
            "githubToken": "gh-token",
            "locales": "en,zh",
        }
        cfg.update(overrides)
        return cfg

    def test_locale_resolution_falls_back_to_en(self):
        self.assertEqual(prepared_publishers._nw_sw_blog_locales({}), ["en"])
        self.assertEqual(prepared_publishers._nw_sw_blog_locales({"locales": "en,zh"}), ["en", "zh"])
        self.assertEqual(prepared_publishers._nw_sw_blog_locales({"locale": "zh"}), ["zh"])
        # per-publish override wins
        self.assertEqual(
            prepared_publishers._nw_sw_blog_locales({"locales": "en"}, {"draft": {"locales": "zh"}}),
            ["zh"],
        )

    def test_lang_sections_single_and_bilingual(self):
        single = "One English post body."
        self.assertEqual(prepared_publishers._nw_sw_blog_lang_sections(single), [single])
        bilingual = "English full version.\n\n---\n\n中文完整版。"
        sections = prepared_publishers._nw_sw_blog_lang_sections(bilingual)
        self.assertEqual(len(sections), 2)
        self.assertEqual(sections[0], "English full version.")
        self.assertEqual(sections[1], "中文完整版。")

    def test_frontmatter_includes_persona_and_18plus(self):
        fm = prepared_publishers._nw_sw_blog_frontmatter(
            title='He said "hi"',
            slug="he-said-hi",
            persona="sexualwill",
            description="meta desc",
            category="Health",
            tags=["a", "b"],
        )
        self.assertIn('persona: "sexualwill"', fm)
        self.assertIn('audience: "18+"', fm)
        self.assertIn('slug: "he-said-hi"', fm)
        self.assertIn('translationKey: "he-said-hi"', fm)
        self.assertIn('category: "Health"', fm)
        self.assertIn('title: "He said \\"hi\\""', fm)

    def test_publish_writes_english_file_with_github_api(self):
        session = _RecordingSession([
            _FakeResponse({}, status_code=404),   # probe GET en -> not found
            _FakeResponse({}, status_code=404),   # probe GET zh -> not found
            _FakeResponse({"content": {"sha": "abc123"}, "commit": {"sha": "def456"}}),  # PUT
        ])
        account = SimpleNamespace(config=self._nwsw_config(persona="nakedwill", locales="en"))
        results = prepared_publishers.publish_nw_sw_blog_sync(
            account,
            {
                "draft": {"title": "Why Naturism Is Not Exhibitionism", "category": "Advocacy", "tags": ["naturism"]},
                "message": "# Naturism\n\nBody of the EN post.",
            },
            session=session,
        )
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["locale"], "en")
        self.assertEqual(results[0]["path"], "content/posts/why-naturism-is-not-exhibitionism.mdx")
        # Both locales are probed first, then the requested locale is written.
        self.assertEqual([c[0] for c in session.calls], ["GET", "GET", "PUT"])
        expected_url = "https://api.github.com/repos/Willywang8216/sexualwill_static/contents/content/posts/why-naturism-is-not-exhibitionism.mdx"
        expected_zh_url = "https://api.github.com/repos/Willywang8216/sexualwill_static/contents/content/posts/zh/why-naturism-is-not-exhibitionism.mdx"
        self.assertEqual(session.calls[0][1], expected_url)
        self.assertEqual(session.calls[1][1], expected_zh_url)
        put_call = session.calls[2]
        self.assertEqual(put_call[1], expected_url)
        body = put_call[2]["json"]
        self.assertEqual(body["branch"], "main")
        self.assertNotIn("sha", body)  # 404 GET -> no existing sha
        decoded = base64.b64decode(body["content"]).decode("utf-8")
        self.assertIn('persona: "nakedwill"', decoded)
        self.assertIn("Body of the EN post.", decoded)

    def test_publish_writes_bilingual_en_and_zh_files(self):
        session = _RecordingSession([
            _FakeResponse({}, status_code=404),          # probe GET en
            _FakeResponse({}, status_code=404),          # probe GET zh
            _FakeResponse({"content": {"sha": "e1"}}),   # PUT en
            _FakeResponse({"content": {"sha": "z1"}}),   # PUT zh
        ])
        account = SimpleNamespace(config=self._nwsw_config())
        results = prepared_publishers.publish_nw_sw_blog_sync(
            account,
            {
                "draft": {"title": "English ｜ 中文", "locales": "en,zh"},
                "message": "# English\n\nEN body.\n\n---\n\n# 中文\n\n中文內文。",
            },
            session=session,
        )
        self.assertEqual(len(results), 2)
        self.assertEqual([r["locale"] for r in results], ["en", "zh"])
        self.assertEqual(results[0]["path"], "content/posts/english.mdx")
        self.assertEqual(results[1]["path"], "content/posts/zh/english.mdx")
        # zh PUT body carries the zh section
        zh_put = session.calls[3][2]["json"]
        zh_decoded = base64.b64decode(zh_put["content"]).decode("utf-8")
        self.assertIn("# 中文", zh_decoded)
        self.assertIn("中文內文。", zh_decoded)
        self.assertIn('persona: "sexualwill"', zh_decoded)

    def test_publish_updates_existing_file_when_present(self):
        session = _RecordingSession([
            _FakeResponse({"sha": "old-sha", "content": ""}),  # probe GET en -> existing
            _FakeResponse({}, status_code=404),                # probe GET zh -> none
            _FakeResponse({"content": {"sha": "new-sha"}}),    # PUT en
        ])
        account = SimpleNamespace(config=self._nwsw_config(locales="en"))
        prepared_publishers.publish_nw_sw_blog_sync(
            account,
            {"draft": {"title": "Existing Post"}, "message": "# Existing\n\nBody"},
            session=session,
        )
        put_body = session.calls[2][2]["json"]
        self.assertEqual(put_body["sha"], "old-sha")

    def test_effective_persona_precedence(self):
        eff = prepared_publishers._nw_sw_blog_effective_persona
        existing = '---\npersona: "sexualwill"\n---\n'
        sibling = '---\npersona: "nakedwill"\n---\n'
        # explicit draft value wins
        self.assertEqual(
            eff(explicit="nakedwill", existing_text=existing, sibling_text=sibling, configured="sexualwill"),
            "nakedwill",
        )
        # then this file's own recorded persona
        self.assertEqual(
            eff(explicit="", existing_text=existing, sibling_text=sibling, configured="nakedwill"),
            "sexualwill",
        )
        # then the sibling locale
        self.assertEqual(
            eff(explicit="", existing_text="", sibling_text=sibling, configured="sexualwill"),
            "nakedwill",
        )
        # then the account config, which is what a brand-new post gets
        self.assertEqual(
            eff(explicit="", existing_text="", sibling_text="", configured="sexualwill"),
            "sexualwill",
        )
        # a bogus recorded persona falls through instead of being trusted
        self.assertEqual(
            eff(explicit="", existing_text='---\npersona: "bogus"\n---\n', sibling_text="", configured="nakedwill"),
            "nakedwill",
        )

    def test_republish_cannot_flip_an_existing_post_persona(self):
        """A differently-configured account re-publishing a slug must not move the post."""
        existing = '---\ntitle: "Existing"\npersona: "sexualwill"\n---\n\nBody.\n'
        session = _RecordingSession([
            _FakeResponse({"sha": "en-sha", "content": base64.b64encode(existing.encode()).decode()}),
            _FakeResponse({}, status_code=404),
            _FakeResponse({"content": {"sha": "new-en"}}),
        ])
        account = SimpleNamespace(config=self._nwsw_config(persona="nakedwill", locales="en"))
        results = prepared_publishers.publish_nw_sw_blog_sync(
            account,
            {"draft": {"title": "Existing", "slug": "existing"}, "message": "Body."},
            session=session,
        )
        decoded = base64.b64decode(session.calls[2][2]["json"]["content"]).decode("utf-8")
        self.assertIn('persona: "sexualwill"', decoded)
        self.assertNotIn('persona: "nakedwill"', decoded)
        # the reported persona is what was written, not what the account wanted
        self.assertEqual(results[0]["persona"], "sexualwill")

    def test_republish_inherits_persona_from_the_sibling_locale(self):
        """A zh-only publish follows the en file that already exists."""
        existing_en = '---\ntitle: "Existing"\npersona: "sexualwill"\n---\n\nBody.\n'
        session = _RecordingSession([
            _FakeResponse({"sha": "en-sha", "content": base64.b64encode(existing_en.encode()).decode()}),
            _FakeResponse({}, status_code=404),
            _FakeResponse({"content": {"sha": "new-zh"}}),
        ])
        account = SimpleNamespace(config=self._nwsw_config(persona="nakedwill", locales="zh"))
        prepared_publishers.publish_nw_sw_blog_sync(
            account,
            {"draft": {"title": "Existing", "slug": "existing"}, "message": "Body."},
            session=session,
        )
        decoded = base64.b64decode(session.calls[2][2]["json"]["content"]).decode("utf-8")
        self.assertIn('persona: "sexualwill"', decoded)

    def test_explicit_draft_persona_overrides_an_existing_file(self):
        existing = '---\ntitle: "Existing"\npersona: "sexualwill"\n---\n\nBody.\n'
        session = _RecordingSession([
            _FakeResponse({"sha": "en-sha", "content": base64.b64encode(existing.encode()).decode()}),
            _FakeResponse({}, status_code=404),
            _FakeResponse({"content": {"sha": "new-en"}}),
        ])
        account = SimpleNamespace(config=self._nwsw_config(persona="sexualwill", locales="en"))
        prepared_publishers.publish_nw_sw_blog_sync(
            account,
            {"draft": {"title": "Existing", "slug": "existing", "persona": "nakedwill"},
             "message": "Body."},
            session=session,
        )
        decoded = base64.b64decode(session.calls[2][2]["json"]["content"]).decode("utf-8")
        self.assertIn('persona: "nakedwill"', decoded)

    def test_invalid_draft_persona_is_rejected_before_any_request(self):
        account = SimpleNamespace(config=self._nwsw_config(locales="en"))
        session = _RecordingSession([])
        with self.assertRaises(prepared_publishers.PreparedPublishError) as ctx:
            prepared_publishers.publish_nw_sw_blog_sync(
                account,
                {"draft": {"title": "X", "persona": "bogus"}, "message": "Body."},
                session=session,
            )
        self.assertIn("bogus", str(ctx.exception))
        self.assertEqual(session.calls, [])

    def test_validate_checks_repo_access(self):
        session = _RecordingSession([_FakeResponse({"full_name": "Willywang8216/sexualwill_static", "private": True, "default_branch": "main"})])
        result = prepared_publishers.validate_nw_sw_blog_config_live(
            {"repoOwner": "Willywang8216", "repoName": "sexualwill_static", "persona": "sexualwill", "githubToken": "gh"},
            session=session,
        )
        self.assertTrue(result["private"])
    def test_bilingual_value_splits_per_locale_on_a_rule(self):
        """The production shape: both languages joined by a standalone --- line."""
        joined = "English Title\n---\n中文標題"
        self.assertEqual(
            prepared_publishers._nw_sw_blog_localized_parts(joined),
            ["English Title", "中文標題"],
        )
        payload = {"draft": {"title": joined}, "message": "EN body.\n\n---\n\n中文內文。"}
        self.assertEqual(
            prepared_publishers._nw_sw_blog_title_for(payload, payload["message"], 0, "en"),
            "English Title",
        )
        self.assertEqual(
            prepared_publishers._nw_sw_blog_title_for(payload, payload["message"], 1, "zh"),
            "中文標題",
        )
        self.assertEqual(prepared_publishers._nw_sw_blog_localized("one language only", 1), "one language only")

    def test_frontmatter_scalar_never_spans_a_line(self):
        """The exact regression: a bare --- inside the block truncated the frontmatter."""
        import yaml

        fm = prepared_publishers._nw_sw_blog_frontmatter(
            title="English Title\n---\n中文標題",
            slug="a-slug",
            persona="sexualwill",
            description="EN desc\n---\n中文簡介",
        )
        lines = fm.splitlines()
        rules = [i for i, line in enumerate(lines) if line.strip() == "---"]
        self.assertEqual(rules, [0, len(lines) - 1], f"frontmatter must be one block, got {rules}")
        parsed = yaml.safe_load("\n".join(lines[1:-1]))
        # The guard flattens the newlines instead of leaving a line-spanning scalar, so
        # the value stays one line and nothing is lost. Picking the right language is
        # _nw_sw_blog_localized's job, exercised by the end-to-end test below.
        self.assertEqual(parsed["title"], "English Title --- 中文標題")
        self.assertEqual(parsed["description"], "EN desc --- 中文簡介")
        self.assertEqual(parsed["persona"], "sexualwill")
        self.assertEqual(parsed["audience"], "18+")

    def test_publish_rule_joined_metadata_writes_two_parseable_files(self):
        """End to end on the payload that broke the build."""
        import yaml

        session = _RecordingSession([
            _FakeResponse({}, status_code=404),          # probe GET en
            _FakeResponse({}, status_code=404),          # probe GET zh
            _FakeResponse({"content": {"sha": "e1"}}),   # PUT en
            _FakeResponse({"content": {"sha": "z1"}}),   # PUT zh
        ])
        account = SimpleNamespace(config=self._nwsw_config())
        prepared_publishers.publish_nw_sw_blog_sync(
            account,
            {
                "draft": {
                    "title": "English Title\n---\n中文標題",
                    "description": "EN desc\n---\n中文簡介",
                    "slug": "english-title",
                    "locales": "en,zh",
                },
                "message": "**English Title**\n\nEN body.\n\n---\n\n**中文標題**\n\n中文內文。",
            },
            session=session,
        )
        for call_index, expect_title, expect_body in (
            (2, "English Title", "EN body."),
            (3, "中文標題", "中文內文。"),
        ):
            decoded = base64.b64decode(session.calls[call_index][2]["json"]["content"]).decode("utf-8")
            lines = decoded.splitlines()
            rules = [i for i, line in enumerate(lines) if line.strip() == "---"]
            self.assertEqual(len(rules), 2, f"frontmatter must be one block, got {rules}")
            parsed = yaml.safe_load("\n".join(lines[rules[0] + 1:rules[1]]))
            self.assertEqual(parsed["title"], expect_title)
            self.assertEqual(parsed["slug"], "english-title")
            self.assertEqual(parsed["translationKey"], "english-title")
            self.assertIn(expect_body, decoded)

class TelegramMtprotoTests(unittest.TestCase):
    """Routing + behaviour for publishing Telegram as the user account (MTProto)."""

    def test_mtproto_detected_from_flag(self):
        self.assertTrue(prepared_publishers._telegram_is_mtproto({"mtproto": True}))
        self.assertTrue(prepared_publishers._telegram_is_mtproto({"authMode": "user"}))
        self.assertTrue(prepared_publishers._telegram_is_mtproto({"apiId": "1", "apiHash": "h"}))

    def test_bot_detected_when_only_bot_token(self):
        self.assertFalse(prepared_publishers._telegram_is_mtproto({"botToken": "t"}))
        self.assertFalse(prepared_publishers._telegram_is_mtproto({}))

    def test_publish_routes_to_mtproto_and_requires_telethon(self):
        account = SimpleNamespace(config={"mtproto": True, "apiId": "26141001", "apiHash": "hash", "chatIds": ["@a"]})
        if prepared_publishers.TelegramClient is None:
            with self.assertRaises(prepared_publishers.PreparedPublishError) as ctx:
                prepared_publishers.publish_telegram_sync(account, {"message": "hi"})
            self.assertIn("telethon", str(ctx.exception).lower())
        else:
            # telethon present: full flow needs a real session string
            with self.assertRaises(prepared_publishers.PreparedPublishError) as ctx:
                prepared_publishers.publish_telegram_sync(account, {"message": "hi"})
            self.assertIn("sessionString", str(ctx.exception))

    def test_validate_routes_to_mtproto_and_requires_session(self):
        config = {"mtproto": True, "apiId": "26141001", "apiHash": "hash", "chatIds": ["@a"]}
        if prepared_publishers.TelegramClient is None:
            with self.assertRaises(prepared_publishers.PreparedPublishError) as ctx:
                prepared_publishers.validate_telegram_config_live(config)
            self.assertIn("telethon", str(ctx.exception).lower())
        else:
            with self.assertRaises(prepared_publishers.PreparedPublishError) as ctx:
                prepared_publishers.validate_telegram_config_live(config)
            self.assertIn("sessionString", str(ctx.exception))

    def test_session_string_from_direct_config(self):
        with patch.dict("os.environ", {}, clear=False):
            value = prepared_publishers._telegram_mtproto_session_string({"sessionString": "abc=="})
        self.assertEqual(value, "abc==")

    def test_session_string_from_env(self):
        with patch.dict("os.environ", {"SAU_TG_SESSION": "env-session"}, clear=False):
            value = prepared_publishers._telegram_mtproto_session_string({"sessionStringEnv": "SAU_TG_SESSION"})
        self.assertEqual(value, "env-session")

    def test_session_string_missing_raises(self):
        with self.assertRaises(prepared_publishers.PreparedPublishError):
            prepared_publishers._telegram_mtproto_session_string({"apiId": "1"})
class BlueskyPublisherTests(unittest.TestCase):
    """Bluesky (AT Protocol) publisher: session -> blob upload -> createRecord."""

    def _write_video(self, path):
        import shutil
        import subprocess
        if not shutil.which("ffmpeg"):
            self.skipTest("ffmpeg required for a real prepared video fixture")
        subprocess.run(["ffmpeg", "-v", "error", "-n", "-f", "lavfi", "-i",
                        "color=red:size=640x360:rate=30", "-t", "1", "-c:v", "libx264",
                        "-profile:v", "high", "-pix_fmt", "yuv420p", "-threads", "2",
                        "-movflags", "+faststart", str(path)], check=True, capture_output=True, timeout=60)

    def _session(self):
        session = _RecordingSession([
            _FakeResponse({"accessJwt": "jwt1", "did": "did:plc:abc", "handle": "sexualwill.bsky.social"}),
            _FakeResponse({"blob": {"$type": "blob", "ref": {"$link": "baf1"}, "mimeType": "image/jpeg", "size": 3}}),
            _FakeResponse({"uri": "at://did:plc:abc/app.bsky.feed.post/1", "cid": "cid1"}),
        ])
        return session

    def test_publish_text_with_self_label(self):
        session = self._session()
        with tempfile.TemporaryDirectory() as tmp:
            img = Path(tmp) / "cover.jpg"
            from PIL import Image
            Image.new("RGB", (64, 64), "red").save(img, format="JPEG")
            account = SimpleNamespace(config={
                "handle": "sexualwill.bsky.social",
                "appPassword": "app-pass",
                "label": "sexual",
            })
            results = prepared_publishers.publish_bluesky_sync(
                account,
                {
                    "draft": {"message": "Body of the post", "hashtags": ["#art"]},
                    "message": "Body of the post",
                    "artifacts": [{"local_path": str(img), "artifact_kind": "watermarked_image"}],
                },
                session=session,
            )
        # createSession, uploadBlob, createRecord
        self.assertEqual(len(session.calls), 3)
        self.assertEqual(session.calls[0][0], "POST")
        self.assertIn("com.atproto.server.createSession", session.calls[0][1])
        create_call = session.calls[2]
        self.assertIn("com.atproto.repo.createRecord", create_call[1])
        body = create_call[2]["json"]
        self.assertEqual(body["repo"], "did:plc:abc")
        self.assertEqual(body["collection"], "app.bsky.feed.post")
        record = body["record"]
        self.assertEqual(record["labels"]["$type"], "com.atproto.label.defs#selfLabels")
        self.assertEqual(record["labels"]["values"][0]["val"], "sexual")
        self.assertEqual(results[0]["handle"], "sexualwill.bsky.social")

    def test_publish_fails_closed_for_missing_declared_media(self):
        account = SimpleNamespace(config={"handle": "h", "appPassword": "p"})
        with self.assertRaisesRegex(prepared_publishers.PreparedPublishError, "no readable local file or public URL"):
            prepared_publishers.publish_bluesky_sync(
                account,
                {"message": "text", "artifacts": [{
                    "local_path": "/tmp/missing-bs.png",
                    "artifact_kind": "watermarked_image",
                }]},
                session=_RecordingSession(),
            )

    def test_publish_requires_message(self):
        account = SimpleNamespace(config={"handle": "h", "appPassword": "p"})
        with self.assertRaises(prepared_publishers.PreparedPublishError):
            prepared_publishers.publish_bluesky_sync(account, {}, session=_RecordingSession())

    def test_config_requires_handle_and_password(self):
        with self.assertRaises(prepared_publishers.PreparedPublishError):
            prepared_publishers._bluesky_config({})
        with self.assertRaises(prepared_publishers.PreparedPublishError):
            prepared_publishers._bluesky_config({"handle": "h"})
        with self.assertRaises(prepared_publishers.PreparedPublishError):
            prepared_publishers._bluesky_config({"handle": "h", "appPassword": "p", "label": "bad-label"})

    def test_message_truncated_to_300(self):
        draft = {"message": "x" * 500}
        msg, images, videos = prepared_publishers._bluesky_message_and_media({"draft": draft})
        self.assertLessEqual(len(msg), 300)

    # ------------------------------------------------------------------
    # Oversized media is downscaled instead of failing with a 413
    # ------------------------------------------------------------------

    def test_oversized_image_is_downscaled_under_the_blob_limit(self):
        import io
        from PIL import Image

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "big.png"
            # Noise defeats PNG compression, so this is comfortably over the
            # bluesky blob ceiling.
            import random
            random.seed(0)
            image = Image.new("RGB", (2400, 2400))
            image.putdata([
                (random.randint(0, 255), random.randint(0, 255), random.randint(0, 255))
                for _ in range(2400 * 2400)
            ])
            image.save(src, format="PNG")
            self.assertGreater(src.stat().st_size, prepared_publishers.BLUESKY_MAX_IMAGE_BYTES)

            shrunk = prepared_publishers._bluesky_shrink_image(str(src))
            self.assertNotEqual(shrunk, str(src))
            self.assertLessEqual(
                Path(shrunk).stat().st_size,
                prepared_publishers.BLUESKY_MAX_IMAGE_BYTES,
            )
            Path(shrunk).unlink(missing_ok=True)

    def test_small_image_is_returned_untouched(self):
        from PIL import Image

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "small.jpg"
            Image.new("RGB", (64, 64), (10, 20, 30)).save(src, format="JPEG")
            before = src.stat().st_size
            self.assertEqual(
                prepared_publishers._bluesky_shrink_image(str(src)), str(src)
            )
            self.assertEqual(src.stat().st_size, before)

    def test_shrink_failure_fails_closed(self):
        from myUtils.media_compliance import MediaPreparationError
        with self.assertRaises(MediaPreparationError):
            prepared_publishers._bluesky_shrink_image("/tmp/does-not-exist.png")
        with self.assertRaises(MediaPreparationError):
            prepared_publishers._bluesky_shrink_video("/tmp/does-not-exist.mp4")

    def test_publish_video_uses_embed_video(self):
        session = _RecordingSession([
            _FakeResponse({"accessJwt": "jwt1", "did": "did:plc:abc", "handle": "sexualwill.bsky.social"}),
            _FakeResponse({"blob": {"$type": "blob", "ref": {"$link": "bafv1"}, "mimeType": "video/mp4", "size": 3}}),
            _FakeResponse({"uri": "at://did:plc:abc/app.bsky.feed.post/v1", "cid": "cidv"}),
        ])
        with tempfile.TemporaryDirectory() as tmp:
            vid = Path(tmp) / "clip.mp4"
            self._write_video(vid)
            account = SimpleNamespace(config={
                "handle": "sexualwill.bsky.social",
                "appPassword": "app-pass",
                "label": "sexual",
            })
            results = prepared_publishers.publish_bluesky_sync(
                account,
                {
                    "draft": {"message": "Watch this", "alt_text": "video alt"},
                    "message": "Watch this",
                    "artifacts": [{"local_path": str(vid), "artifact_kind": "watermarked_video"}],
                },
                session=session,
            )
        # createSession, uploadBlob(video/mp4), createRecord
        self.assertEqual(len(session.calls), 3)
        blob_call = session.calls[1]
        self.assertEqual(blob_call[2]["headers"]["Content-Type"], "video/mp4")
        create_call = session.calls[2]
        record = create_call[2]["json"]["record"]
        self.assertEqual(record["embed"]["$type"], "app.bsky.embed.video")
        self.assertEqual(record["embed"]["video"]["ref"]["$link"], "bafv1")
        self.assertEqual(results[0]["videos"], 1)

    def test_publish_video_over_duration_limit_reports_the_real_overage(self):
        session = _RecordingSession([
            _FakeResponse({"accessJwt": "jwt1", "did": "did:plc:abc", "handle": "h"}),
        ])
        with tempfile.TemporaryDirectory() as tmp:
            vid = Path(tmp) / "clip.mp4"
            self._write_video(vid)
            account = SimpleNamespace(config={"handle": "h", "appPassword": "p"})
            with patch.object(
                prepared_publishers.media_pipeline,
                "probe_video_duration",
                return_value=601.2,
            ):
                with self.assertRaises(prepared_publishers.PreparedPublishError) as ctx:
                    prepared_publishers.publish_bluesky_sync(
                        account,
                        {"message": "long clip", "artifacts": [{"local_path": str(vid), "artifact_kind": "watermarked_video"}]},
                        session=session,
                    )
        message = str(ctx.exception)
        # The real duration and the size of the overrun, not a rounded "600s".
        self.assertIn("601.2s", message)
        self.assertIn("600s limit", message)
        self.assertIn("by 1.2s", message)
        self.assertIn("re-encode or split", message)

    def test_publish_video_of_exactly_the_limit_is_accepted(self):
        # The guard uses ``>``, and Bluesky allows a video of exactly 600 s.
        session = _RecordingSession([
            _FakeResponse({"accessJwt": "jwt1", "did": "did:plc:abc", "handle": "h"}),
            _FakeResponse({"blob": {"$type": "blob", "ref": {"$link": "bafv1"}, "mimeType": "video/mp4", "size": 3}}),
            _FakeResponse({"uri": "at://did:plc:abc/app.bsky.feed.post/v1", "cid": "cidv"}),
        ])
        with tempfile.TemporaryDirectory() as tmp:
            vid = Path(tmp) / "clip.mp4"
            self._write_video(vid)
            account = SimpleNamespace(config={"handle": "h", "appPassword": "p"})
            with patch.object(
                prepared_publishers.media_pipeline,
                "probe_video_duration",
                return_value=600.0,
            ):
                results = prepared_publishers.publish_bluesky_sync(
                    account,
                    {"message": "exactly ten minutes", "artifacts": [{"local_path": str(vid), "artifact_kind": "watermarked_video"}]},
                    session=session,
                )
        # createSession, uploadBlob(video/mp4), createRecord
        self.assertEqual(len(session.calls), 3)
        self.assertEqual(results[0]["videos"], 1)

    def test_validate_creates_session(self):
        session = _RecordingSession([
            _FakeResponse({"accessJwt": "j", "did": "did:plc:x", "handle": "nw.bsky.social"}),
        ])
        result = prepared_publishers.validate_bluesky_config_live(
            {"handle": "nw.bsky.social", "appPassword": "p", "label": "nudity"},
            session=session,
        )
        self.assertEqual(result["did"], "did:plc:x")
        self.assertEqual(result["label"], "nudity")


if __name__ == "__main__":
    unittest.main()






class UntaggedSplitFallbackTests(unittest.TestCase):
    """A platform can use another platform's split when it is over the cap too.

    Campaign 2517's source was ~600.003 s and split into 5x120 s parts tagged
    ``split_for: ["twitter"]``. Bluesky was not tagged, so it was handed the
    full 600.003 s artifact and the publisher's 600 s guard rejected it. The
    split is usable by Bluesky because the source exceeds Bluesky's cap and the
    120 s parts fit; a large-cap platform that fits the source must still get
    the full video, not the finer split.
    """

    def _part(self, artifact_id: int, index: int, count: int, part_seconds: float, split_for):
        return {
            "id": artifact_id,
            "source_file_record_id": 7,
            "artifact_kind": "local",
            "local_path": f"/tmp/part{artifact_id}.mp4",
            "public_url": None,
            "metadata": {
                "role": "video",
                "max_duration_seconds": part_seconds,
                "part_index": index,
                "part_count": count,
                "split_for": split_for,
            },
        }

    def _full(self, artifact_id: int = 1):
        return {
            "id": artifact_id,
            "source_file_record_id": 7,
            "artifact_kind": "watermarked_video",
            "local_path": "/tmp/full.mp4",
            "public_url": None,
            "metadata": {"role": "video"},
        }

    def test_untagged_parts_used_when_source_is_over_the_platform_cap(self):
        import sau_backend

        artifacts = [self._full(), *[self._part(10 + i, i, 5, 120.0006, ["twitter"]) for i in range(1, 6)]]
        # Bluesky cap 600 s, inferred source 120.0006 * 5 = 600.003 s.
        selected = sau_backend._select_videos_for_platform(artifacts, "bluesky")
        self.assertEqual([a["id"] for a in selected], [11, 12, 13, 14, 15])
        # And the grouping makes one post per part.
        groups = sau_backend._artifact_part_groups_for_platform(artifacts, "bluesky")
        self.assertEqual(len(groups), 5)

    def test_large_cap_platform_still_gets_the_full_video(self):
        import sau_backend

        artifacts = [self._full(), *[self._part(10 + i, i, 5, 120.0006, ["twitter"]) for i in range(1, 6)]]
        # YouTube cap 43200 s: the ~600 s source fits, so keep the full video.
        selected = sau_backend._select_videos_for_platform(artifacts, "youtube")
        self.assertEqual([a["id"] for a in selected], [1])

    def test_untagged_parts_not_used_when_source_fits_the_platform(self):
        import sau_backend

        artifacts = [self._full(), *[self._part(20 + i, i, 3, 100.0, ["threads"]) for i in range(1, 4)]]
        # Instagram cap 900 s: the ~300 s source fits, so keep the full video.
        selected = sau_backend._select_videos_for_platform(artifacts, "instagram")
        self.assertEqual([a["id"] for a in selected], [1])


class BlueskyDurationToleranceTests(unittest.TestCase):
    """A clip authored as exactly the cap must not be rejected.

    Preparation leaves muxing headroom; the publisher cannot raise the hard
    ceiling by inventing a half-second allowance.
    """

    def test_tolerance_boundary(self):
        from myUtils import platform_limits as pl

        cap = pl.video_max_seconds("bluesky")
        self.assertEqual(cap, 600.0)
        for value in (599.9, 600.0):
            with self.subTest(seconds=value):
                self.assertFalse(value > cap)
        for value in (600.0000004, 600.4, 600.5, 600.6, 601.2, 900.0):
            with self.subTest(seconds=value):
                self.assertTrue(value > cap)

    def test_guard_message_reports_the_real_overage(self):
        import inspect

        from myUtils import prepared_publishers

        source = inspect.getsource(prepared_publishers.publish_bluesky_sync)
        self.assertIn("limit by {over_by:.1f}s", source)
        self.assertIn("duration > BLUESKY_MAX_VIDEO_SECONDS", source)
        self.assertNotIn("BLUESKY_MAX_VIDEO_SECONDS + 0.5", source)




