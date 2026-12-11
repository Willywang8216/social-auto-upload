"""Tests for prepared-campaign worker dispatch."""

from __future__ import annotations

import asyncio
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import db.createTable as create_table

if "conf" not in sys.modules:
    conf_module = types.ModuleType("conf")
    conf_module.BASE_DIR = str(Path(__file__).resolve().parent.parent)
    conf_module.XHS_SERVER = "http://127.0.0.1:11901"
    conf_module.LOCAL_CHROME_PATH = ""
    conf_module.LOCAL_CHROME_HEADLESS = True
    conf_module.DEBUG_MODE = False
    sys.modules["conf"] = conf_module

try:
    from myUtils import jobs, profiles, worker
    WORKER_IMPORT_ERROR = None
except ModuleNotFoundError as exc:  # pragma: no cover - environment-specific
    jobs = profiles = worker = None
    WORKER_IMPORT_ERROR = exc


@unittest.skipUnless(WORKER_IMPORT_ERROR is None, f"worker dependencies unavailable: {WORKER_IMPORT_ERROR}")
class PreparedWorkerDispatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "worker.db"
        create_table.bootstrap(self.db_path)
        self.profile = profiles.create_profile("Brand", db_path=self.db_path)
        self.account = profiles.add_account(
            self.profile.id,
            profiles.PLATFORM_TWITTER,
            "brand-main",
            cookie_path="/tmp/twitter-cookie.json",
            db_path=self.db_path,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_account_ref_resolves_to_registered_cookie_path(self) -> None:
        with patch.object(worker.profile_registry, "get_account", return_value=self.account):
            resolved = worker._resolve_account_path(f"account:{self.account.id}")
        self.assertEqual(resolved, Path("/tmp/twitter-cookie.json"))

    def test_prepared_twitter_dispatch_uses_artifact_paths(self) -> None:
        target = jobs.Target(
            id=1,
            job_id=1,
            account_ref=f"account:{self.account.id}",
            file_ref="campaign_post:1",
            schedule_at=None,
            status=jobs.TARGET_RUNNING,
            attempts=1,
        )
        payload = {
            "campaignId": 10,
            "campaignPostId": 22,
            "message": "hello world",
            "draft": {"message": "hello world", "hashtags": ["#a", "#b", "#c"]},
            "artifacts": [
                {"local_path": "/tmp/a.jpg"},
                {"local_path": "/tmp/a.jpg"},
                {"local_path": "/tmp/b.jpg"},
            ],
        }
        captured = {}
        media_a = Path(self._tmp.name) / "a.jpg"
        media_b = Path(self._tmp.name) / "b.jpg"
        media_a.write_bytes(b"image-a")
        media_b.write_bytes(b"image-b")
        payload["artifacts"] = [
            {"local_path": str(media_a)},
            {"local_path": str(media_a)},
            {"local_path": str(media_b)},
        ]

        async def fake_run_platform_upload(platform, payload, target, **kwargs):
            captured["platform"] = platform
            captured["payload"] = payload
            captured["thread_file_paths"] = kwargs["thread_file_paths"]

        with patch.object(worker, "_run_platform_upload", fake_run_platform_upload):
            asyncio.run(
                worker._publish_prepared_twitter(
                    "twitter",
                    payload,
                    target,
                    account_file=Path("/tmp/twitter-cookie.json"),
                )
            )

        self.assertEqual(captured["platform"], "twitter")
        self.assertEqual(
            captured["payload"]["threadFileRefs"],
            [str(media_a), str(media_b)],
        )
        self.assertEqual(
            [str(path) for path in captured["thread_file_paths"]],
            [str(media_a), str(media_b)],
        )

    def test_prepared_twitter_rejects_missing_artifact_file(self) -> None:
        target = jobs.Target(
            id=1, job_id=1, account_ref=f"account:{self.account.id}",
            file_ref="campaign_post:1", schedule_at=None,
            status=jobs.TARGET_RUNNING, attempts=1,
        )
        account = self.account
        account.config = {"twitterAuthType": "cookie"}
        payload = {
            "artifacts": [{"local_path": "/tmp/missing-x-media.mp4"}],
            "message": "test",
        }
        with self.assertRaises(FileNotFoundError):
            asyncio.run(worker._publish_prepared_twitter(
                "twitter", payload, target, account=account,
                account_file=Path("/tmp/twitter-cookie.json"),
            ))

    def test_prepared_twitter_rejects_artifact_without_local_path(self) -> None:
        target = jobs.Target(
            id=1, job_id=1, account_ref=f"account:{self.account.id}",
            file_ref="campaign_post:1", schedule_at=None,
            status=jobs.TARGET_RUNNING, attempts=1,
        )
        account = self.account
        account.config = {"twitterAuthType": "cookie"}
        with self.assertRaisesRegex(ValueError, "no usable local paths"):
            asyncio.run(worker._publish_prepared_twitter(
                "twitter", {"artifacts": [{"public_url": "https://media.test/x.mp4"}]},
                target, account=account, account_file=Path("/tmp/twitter-cookie.json"),
            ))

    def test_prepared_patreon_rejects_missing_declared_media(self) -> None:
        target = jobs.Target(
            id=1, job_id=1, account_ref=f"account:{self.account.id}",
            file_ref="campaign_post:1", schedule_at=None,
            status=jobs.TARGET_RUNNING, attempts=1,
        )
        payload = {
            "campaignId": 10,
            "campaignPostId": 22,
            "message": "Patreon post",
            "artifacts": [{"local_path": "/tmp/missing-patreon.jpg", "artifact_kind": "image"}],
        }
        with self.assertRaises(FileNotFoundError):
            asyncio.run(worker._publish_prepared_patreon(
                "patreon", payload, target, account=self.account,
                account_file=Path("/tmp/patreon-cookie.json"),
            ))

    def test_campaign_without_media_fails_before_prepared_publisher(self) -> None:
        target = jobs.Target(
            id=1, job_id=1, account_ref=f"account:{self.account.id}",
            file_ref="campaign_post:1", schedule_at=None,
            status=jobs.TARGET_RUNNING, attempts=1,
        )
        with patch.object(worker, "PREPARED_PUBLISHER_REGISTRY", {"twitter": unittest.mock.AsyncMock()}):
            with self.assertRaisesRegex(ValueError, "no media artifacts"):
                asyncio.run(worker._run_prepared_campaign_upload(
                    "twitter", {"campaignId": 1, "artifacts": []}, target,
                    account=self.account, account_file=Path("/tmp/twitter-cookie.json"),
                ))

    def test_unimplemented_prepared_platform_raises_clear_error(self) -> None:
        target = jobs.Target(
            id=1,
            job_id=1,
            account_ref=f"account:{self.account.id}",
            file_ref="campaign_post:1",
            schedule_at=None,
            status=jobs.TARGET_RUNNING,
            attempts=1,
        )
        with self.assertRaises(ValueError) as ctx:
            asyncio.run(
                worker._run_prepared_campaign_upload(
                    "nonexistent_platform",
                    {"campaignId": 1, "campaignPostId": 2},
                    target,
                    account=None,
                    account_file=None,
                )
            )
        self.assertIn("Unsupported prepared publish platform", str(ctx.exception))











