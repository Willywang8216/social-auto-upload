"""Disk exhaustion must page loudly instead of retrying silently.

On 2026-11-19 and again 2026-11-28 this host ran out of space. The worker logged
273 identical ``database or disk is full`` (SQLITE_FULL) lines two seconds apart
with no alert, and the inbox watcher died with ``[Errno 28] No space left on
device``. Publishing stopped for six days, and by the time anyone looked the
disk had already healed itself.

So the behaviour pinned here is: classify a host-write failure separately from a
provider rejection, alert once per episode, back off with a bound, and keep
reporting the log evidence after the free space comes back.
"""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from myUtils import pipeline_monitor, worker


def _recent_stamp(*, minutes_ago: int = 5) -> str:
    moment = datetime.now(tz=timezone.utc).replace(tzinfo=None) - timedelta(minutes=minutes_ago)
    return moment.strftime("%Y-%m-%d %H:%M:%S") + ".123"


class DiskExhaustionClassificationTests(unittest.TestCase):
    def test_sqlite_full_is_disk_exhaustion(self) -> None:
        exc = sqlite3.OperationalError("database or disk is full")
        self.assertTrue(worker.is_disk_exhaustion(exc))

    def test_errno_28_is_disk_exhaustion(self) -> None:
        self.assertTrue(worker.is_disk_exhaustion(OSError(28, "No space left on device")))
        self.assertTrue(worker.is_disk_exhaustion("scan failed: errno 28"))

    def test_quota_is_disk_exhaustion(self) -> None:
        self.assertTrue(worker.is_disk_exhaustion("OSError: Disk quota exceeded"))

    def test_provider_rejection_is_not_disk_exhaustion(self) -> None:
        for text in (
            "Provider rejected request/application configuration (code invalid_request)",
            "X media upload (OAuth 2.0) request failed (HTTP 402)",
            "Prerequisite deferred/stopped before provider create: transport",
            "",
        ):
            self.assertFalse(worker.is_disk_exhaustion(text), text)

    def test_backoff_is_bounded_and_escalating(self) -> None:
        self.assertEqual(worker.disk_backoff_seconds(1), 60.0)
        self.assertEqual(worker.disk_backoff_seconds(2), 120.0)
        self.assertEqual(worker.disk_backoff_seconds(3), 240.0)
        self.assertEqual(worker.disk_backoff_seconds(4), 300.0)
        # Holds at the ceiling instead of growing without bound.
        self.assertEqual(worker.disk_backoff_seconds(99), 300.0)

    def test_backoff_never_raises_on_junk(self) -> None:
        self.assertEqual(worker.disk_backoff_seconds("nonsense"), 60.0)
        self.assertEqual(worker.disk_backoff_seconds(0), 60.0)
        self.assertEqual(worker.disk_backoff_seconds(-4), 60.0)


class MonitorStorageEvidenceTests(unittest.TestCase):
    def _write_log(self, root: Path, text: str) -> None:
        (root / "logs").mkdir(parents=True, exist_ok=True)
        (root / "logs" / "worker.log").write_text(text, encoding="utf-8")

    def test_missing_log_is_not_a_problem(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(pipeline_monitor._check_storage_errors(Path(tmp)), [])

    def test_recent_write_failure_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self._write_log(
                Path(tmp),
                f"{_recent_stamp()} | ERROR | worker tick failed; retrying safely: "
                "database or disk is full\n",
            )
            problems = pipeline_monitor._check_storage_errors(Path(tmp), minutes=180)
        self.assertEqual(len(problems), 1)
        self.assertIn("database or disk is full", problems[0])

    def test_errno_28_line_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self._write_log(
                Path(tmp),
                f"{_recent_stamp()} | ERROR | save_state: OSError: [Errno 28] "
                "No space left on device\n",
            )
            problems = pipeline_monitor._check_storage_errors(Path(tmp), minutes=180)
        self.assertEqual(len(problems), 1)
        self.assertIn("no space left on device", problems[0].lower())

    def test_failure_outside_the_window_is_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self._write_log(
                Path(tmp),
                f"{_recent_stamp(minutes_ago=60 * 9)} | ERROR | database or disk is full\n",
            )
            self.assertEqual(
                pipeline_monitor._check_storage_errors(Path(tmp), minutes=180), []
            )

    def test_unrelated_errors_are_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self._write_log(
                Path(tmp),
                f"{_recent_stamp(minutes_ago=1)} | ERROR | "
                "Prerequisite deferred/stopped before provider create: transport\n",
            )
            self.assertEqual(pipeline_monitor._check_storage_errors(Path(tmp)), [])


class DiskThresholdTests(unittest.TestCase):
    def _statvfs(self, used_pct: float):
        total = 1000
        avail = int(total * (1.0 - used_pct / 100.0))
        fake = mock.Mock()
        fake.f_blocks = total
        fake.f_frsize = 1
        fake.f_bavail = avail
        return fake

    def test_quiet_when_healthy(self) -> None:
        with mock.patch.object(
            pipeline_monitor.os, "statvfs", return_value=self._statvfs(50)
        ):
            self.assertEqual(pipeline_monitor._check_disk(Path("/")), [])

    def test_warns_at_the_level_that_previously_stopped_publishing(self) -> None:
        # 78% is where the 2026-11 ENOSPC episodes were; the old 85% threshold
        # stayed silent through a six-day outage.
        with mock.patch.object(
            pipeline_monitor.os, "statvfs", return_value=self._statvfs(78)
        ):
            problems = pipeline_monitor._check_disk(Path("/"))
        self.assertEqual(len(problems), 1)
        self.assertIn("78%", problems[0])

    def test_critical_near_full(self) -> None:
        with mock.patch.object(
            pipeline_monitor.os, "statvfs", return_value=self._statvfs(90)
        ):
            problems = pipeline_monitor._check_disk(Path("/"))
        self.assertEqual(len(problems), 1)
        self.assertIn("will start failing", problems[0])


if __name__ == "__main__":
    unittest.main()
