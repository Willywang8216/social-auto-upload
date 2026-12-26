"""Tests for myUtils.pipeline_monitor — the "tell me when it breaks" job.

The 2026-10-17..20 outage survived four days because nothing watched the
pipeline. These tests pin the checks that would have caught it (watcher
heartbeat missing/stale, needs_review campaigns, overdue targets) and the
dedupe that stops a permanent outage from becoming 96 messages a day.
"""

from __future__ import annotations

import io
import json
import os
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from myUtils import pipeline_monitor


def _db(path: Path) -> None:
    from db.createTable import bootstrap
    from myUtils import jobs
    from myUtils.sqlite_utils import connect
    bootstrap(path)
    with connect(path) as conn:
        conn.execute("INSERT INTO profiles (id,name,slug) VALUES (1,'fixture','fixture')")
        conn.execute("INSERT INTO media_groups (id,name) VALUES (1,'fixture')")
        conn.execute("INSERT INTO accounts (id,profile_id,platform,account_name,cookie_path,auth_type,status) "
                     "VALUES (11,1,'telegram','fixture','','api',1)")
        conn.execute("INSERT INTO publish_jobs (id,idempotency_key,platform,payload_json,status,created_at) "
                     "VALUES (1,'monitor','telegram','{}','pending','2020-01-01')")
    jobs.heartbeat_worker("fixture-publisher", db_path=path)


class CollectorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.repo = root / "repo"
        (self.repo / "logs").mkdir(parents=True)
        (self.repo / "logs" / "offload.log").write_text(
            "[2026-10-21T01:17:01Z] offload start\n"
            "[2026-10-21T01:17:05Z] offload done rc=0 local videoFile=12 uploads=0\n",
            encoding="utf-8",
        )
        self.inbox = root / "inbox"
        self.inbox.mkdir()
        (self.inbox / ".watch-health.json").write_text(json.dumps({
            "last_success_epoch": time.time(), "last_success": "2026-10-21T01:00:00+00:00",
        }), encoding="utf-8")
        self.db = root / "db.sqlite"
        _db(self.db)
        self.enterContext(patch.object(pipeline_monitor, '_load_dotenv'))
        self.canary = self.enterContext(patch('myUtils.credential_health.run_sweep'))

    def _collect(self, **kwargs):
        # The health and STT checks both hit the network. A test must not depend
        # on a live gateway: when the STT provider really is down (it was, for
        # days in October 2026) the "healthy box" test failed for a reason that
        # had nothing to do with the code under test.
        with patch.object(pipeline_monitor, "_check_healthz", return_value=None), \
             patch.object(pipeline_monitor, "_check_stt", return_value=[]), \
             patch.object(pipeline_monitor, "_check_disk", return_value=[]):
            return pipeline_monitor.collect_problems(
                self.db, self.repo, self.inbox, **kwargs
            )

    def test_healthy_box_reports_nothing(self):
        self.assertEqual(self._collect(), {})

    def test_stt_probe_is_silent_when_unconfigured(self):
        with patch.dict(os.environ, {"SAU_STT_BASE_URL": "", "SAU_STT_API_KEY": ""}):
            self.assertEqual(pipeline_monitor._check_stt(), [])

    def test_stt_probe_reports_a_rejected_gateway(self):
        import urllib.error

        error = urllib.error.HTTPError(
            "https://stt.example/v1/chat/completions", 503, "Service Unavailable", None,
            io.BytesIO(b'{"error":{"code":"model_not_found"}}'),
        )
        with patch.dict(os.environ, {"SAU_STT_BASE_URL": "https://stt.example",
                                     "SAU_STT_API_KEY": "k",
                                     "SAU_STT_MODEL": "mimo-v2.6-flash"}), \
             patch("urllib.request.urlopen", side_effect=error):
            problems = pipeline_monitor._check_stt()
        self.assertEqual(len(problems), 1)
        self.assertIn("503", problems[0])
        self.assertIn("model_not_found", problems[0])

    def test_stt_probe_is_silent_on_success(self):
        class _Response:
            def read(self, _n=-1):
                return b'{"choices":[]}'
            def __enter__(self):
                return self
            def __exit__(self, *_exc):
                return False

        with patch.dict(os.environ, {"SAU_STT_BASE_URL": "https://stt.example",
                                     "SAU_STT_API_KEY": "k"}), \
             patch("urllib.request.urlopen", return_value=_Response()):
            self.assertEqual(pipeline_monitor._check_stt(), [])

    def test_stale_watcher_heartbeat_is_reported(self):
        (self.inbox / ".watch-health.json").write_text(json.dumps({
            "last_success_epoch": time.time() - 4 * 3600,
        }), encoding="utf-8")
        problems = self._collect()
        self.assertIn("inbox-watcher", problems)
        self.assertIn("240 min", problems["inbox-watcher"][0])

    def test_missing_heartbeat_file_is_reported(self):
        (self.inbox / ".watch-health.json").unlink()
        self.assertIn("inbox-watcher", self._collect())

    def _campaign_days_ago(self, days: float) -> None:
        created = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                "INSERT INTO campaigns (profile_id, media_group_id, status, created_at) "
                "VALUES (1,1,'published',?)",
                (created,),
            )

    def _health(self, **fields) -> None:
        path = self.inbox / ".watch-health.json"
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload.update(fields)
        path.write_text(json.dumps(payload), encoding="utf-8")

    def test_idle_empty_inbox_is_not_a_pipeline_fault(self):
        # 2026-12-23: the watcher was healthy with ready=0 pending=0 and a
        # campaign-age alert mailed a pipeline fault every 12 hours.
        self._campaign_days_ago(20)
        self._health(ready=0, pending=0)
        self.assertNotIn("intake", self._collect())

    def _state(self, *, ready=(), pending=()):
        self._health(ready=len(ready), pending=len(pending))
        (self.inbox / 'state.json').write_text(json.dumps(dict(ready=ready, pending=pending)), encoding='utf-8')

    def test_first_campaign_uses_oldest_input_even_if_another_brand_is_active(self):
        now = datetime(2030, 1, 6)
        self._health(last_success_epoch=now.replace(tzinfo=timezone.utc).timestamp())
        self._state(ready=[
            {'profileIds': [3], 'createdAt': '2030-01-03T23:00:00Z', 'autoPublishAt': '2030-01-04T23:00:00Z'},
            {'profileIds': [3], 'createdAt': '2030-01-03T08:00:00+08:00', 'topic': 'SECRET'},
            {'profileIds': [1], 'createdAt': '2030-01-04T00:00:00Z'},  # 48h boundary
            {'profileIds': [1], 'createdAt': '2030-01-01', 'autoPublishAt': '2030-01-06T01:00:00Z'},
        ], pending=[{'persona': 'teaching', 'at': '2030-01-03T22:00:00Z', 'reason': 'SECRET'}])
        with patch.object(pipeline_monitor, '_now', return_value=now):
            before = self._collect()['intake']
            self._campaign_days_ago(0)
            self.assertEqual(self._collect()['intake'], before)
        self.assertEqual(len(before), 2)
        self.assertIn('profile 3: 2 overdue ready', before[0])
        self.assertIn('2030-01-03T00:00:00Z', before[0])
        self.assertIn('teaching: 1 overdue pending', before[1])
        self.assertNotIn('SECRET', str(before))

    def test_countdown_and_unknown_age_are_not_stalled_intake(self):
        self._campaign_days_ago(40)
        self._health(ready=1, pending=0)
        self.assertNotIn('intake', self._collect())
        now = datetime.now(timezone.utc)
        self._state(ready=[{'createdAt': now.isoformat(), 'autoPublishAt': (now + timedelta(days=1)).isoformat()},
                           {'createdAt': 'bad'}])
        self.assertNotIn('intake', self._collect())

    def test_bad_watcher_only_reports_heartbeat_not_stale_backlog_or_quarantine(self):
        self._state(ready=[{'createdAt': '2020-01-01', 'profileIds': [1, 3]}])
        self._health(quarantined=2)
        self.assertEqual(set(self._collect()), {'inbox-quarantine', 'intake'})
        for stamp in (time.time() - 60 * 21, time.time() + 3600, 'invalid', None):
            self._health(last_success_epoch=stamp)
            self.assertEqual(set(self._collect()), {'inbox-watcher'})

    def _status(self, *args):
        with patch.object(pipeline_monitor, '_check_healthz', return_value=None), \
             patch.object(pipeline_monitor, '_check_stt', return_value=[]), \
             patch('sys.stderr', new_callable=io.StringIO) as err, patch('sys.stdout', new_callable=io.StringIO) as out:
            rc = pipeline_monitor.main(['--status', '--db', str(self.db), '--repo', str(self.repo),
                                        '--inbox', str(self.inbox), *args])
        self.canary.assert_not_called()
        return rc, out.getvalue().strip(), err.getvalue()

    def test_month_long_empty_inbox_is_informational_only(self):
        self._campaign_days_ago(40)
        self._health(ready=0, pending=0)
        self.assertEqual(self._collect(), {})
        with patch.object(pipeline_monitor, '_check_disk', return_value=[]):
            rc, out, err = self._status()
        self.assertEqual((rc, out), (0, 'healthy'))
        self.assertIn('idle, not failing', err)

    def test_disk_defaults_overrides_and_rejected_limits(self):
        from types import SimpleNamespace
        with patch('os.statvfs', create=True, return_value=SimpleNamespace(f_blocks=100, f_frsize=1, f_bavail=23)):
            self.assertIn('77%', self._status()[1])
            self.assertEqual(self._status('--disk-warn', '80', '--disk-crit', '90')[0], 0)
            self.assertIn('failing', self._status('--disk-warn', '70', '--disk-crit', '77')[1])
            for warn, crit in [('80', '80'), ('nan', '90'), ('50', '101')]:
                with self.assertRaises(SystemExit):
                    self._status('--disk-warn', warn, '--disk-crit', crit)
        # The Windows fallback must apply the very same warning/critical cutoffs.
        with patch.object(pipeline_monitor, 'os', SimpleNamespace()), \
             patch.object(pipeline_monitor.shutil, 'disk_usage') as usage:
            for percent in (74, 75, 77, 85):
                usage.return_value = SimpleNamespace(total=100, free=100 - percent)
                findings = pipeline_monitor._check_disk(self.repo)
                self.assertEqual(bool(findings), percent >= 75)
                self.assertEqual('failing' in str(findings), percent >= 85)

    def test_needs_review_campaign_is_reported(self):
        from datetime import datetime, timezone
        now = datetime.now(tz=timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds")
        conn = sqlite3.connect(self.db)
        conn.execute(
            "INSERT INTO campaigns (id, profile_id, media_group_id, status, last_error, created_at) "
            "VALUES (42, 1, 1, 'needs_review', 'prep failed: boom', ?)", (now,))
        conn.commit()
        conn.close()
        problems = self._collect()
        self.assertIn("needs-review", problems)
        self.assertIn("42", problems["needs-review"][0])

    def test_overdue_pending_targets_are_reported(self):
        from datetime import datetime, timedelta, timezone
        past = (datetime.now(tz=timezone.utc).replace(tzinfo=None) - timedelta(hours=3)).isoformat(
            timespec="seconds")
        conn = sqlite3.connect(self.db)
        conn.execute(
            "INSERT INTO publish_job_targets (job_id, account_ref, file_ref, status, schedule_at) "
            "VALUES (1, 'account:11', 'campaign_post:1', 'pending', ?)", (past,))
        conn.commit()
        conn.close()
        problems = self._collect(overdue_min=45)
        self.assertIn("overdue", problems)

    def test_operator_disabled_platform_is_not_a_failure(self):
        from datetime import datetime, timezone
        now = datetime.now(tz=timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds")
        conn = sqlite3.connect(self.db)
        conn.execute(
            "INSERT INTO publish_job_targets (job_id, account_ref, file_ref, status, finished_at, last_error) "
            "VALUES (1, 'account:11', 'x', 'failed', ?, 'TikTok publishing is disabled by the operator')",
            (now,))
        conn.commit()
        conn.close()
        self.assertNotIn("publish-failures", self._collect())

    def test_full_disk_is_reported_before_it_breaks_publishing(self):
        """A full disk breaks SQLite/ffmpeg silently, so it must alert early."""
        from collections import namedtuple

        Stats = namedtuple("Stats", "f_blocks f_frsize f_bavail")
        with patch("os.statvfs", create=True, return_value=Stats(f_blocks=100 * 10**9 // 4096,
                                                    f_frsize=4096,
                                                    f_bavail=5 * 10**9 // 4096)):
            problems = pipeline_monitor._check_disk(self.repo)
        self.assertTrue(problems)
        self.assertIn("95%", problems[0])
        self.assertIn("failing", problems[0])

    def test_healthy_disk_is_silent(self):
        from collections import namedtuple

        Stats = namedtuple("Stats", "f_blocks f_frsize f_bavail")
        with patch("os.statvfs", create=True, return_value=Stats(f_blocks=100 * 10**9 // 4096,
                                                    f_frsize=4096,
                                                    f_bavail=50 * 10**9 // 4096)):
            self.assertEqual(pipeline_monitor._check_disk(self.repo), [])

    def test_repeated_alert_is_deduped_by_cooldown(self):
        state_path = Path(self.tmp.name) / "monitor-state.json"
        sent = []
        past = time.time() - 7200
        from datetime import datetime, timedelta, timezone
        stamp = datetime.fromtimestamp(past).isoformat(timespec="seconds")
        conn = sqlite3.connect(self.db)
        conn.execute(
            "INSERT INTO campaigns (id, profile_id, media_group_id, status, last_error, created_at) "
            "VALUES (77, 1, 1, 'needs_review', 'prep failed', ?)", (stamp,))
        conn.commit()
        conn.close()

        with patch.object(pipeline_monitor, "STATE_PATH", state_path), \
             patch.object(pipeline_monitor, "_check_healthz", return_value=None), \
             patch.object(pipeline_monitor, "_check_stt", return_value=[]), \
             patch.object(pipeline_monitor, "_check_disk", return_value=[]), \
             patch("myUtils.ops_alerts.send_ops_alert",
                   side_effect=lambda **kw: sent.append(kw) or True):
            argv = ["--db", str(self.db), "--repo", str(self.repo),
                    "--inbox", str(self.inbox), "--review-hours", "48"]
            pipeline_monitor.main(argv)
            pipeline_monitor.main(argv)
        self.assertEqual(len(sent), 1, "second run must be suppressed by the cooldown")


if __name__ == "__main__":
    unittest.main()
