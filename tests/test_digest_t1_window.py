"""The T-1 (day-ahead) digest window in ``myUtils/publish_digest.py``.

The operator's rule: *the day before a post is due, send one message listing it,
with a link into the app, and publish anyway unless they object.* These tests pin
the four things that rule needs:

* ``--window t1`` reads **tomorrow** in Asia/Shanghai, not today;
* ``today`` (the default) is untouched — same subject, same body, same links;
* the per-target deep link appears only when an origin is configured, and
  contains the target id;
* the once-per-day reservation is per **window + day**, so the day-ahead notice
  cannot suppress today's digest (or vice versa), nor repeat itself.

Every test builds a throwaway SQLite in a temp dir with just the tables the
module's own SQL touches. No real database is opened and no alert channel is
configured: each test injects a recording ``sender``.
"""

from __future__ import annotations

import contextlib
from contextlib import closing
import io
import os
import sqlite3
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

from myUtils import publish_digest


# publish_digest only ever reads these four; the media/asset tables are optional
# (``_load_group_assets`` tolerates their absence).
SCHEMA = """
CREATE TABLE publish_jobs (
    id INTEGER PRIMARY KEY,
    platform TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'pending'
);
CREATE TABLE publish_job_targets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL,
    account_ref TEXT NOT NULL,
    file_ref TEXT NOT NULL,
    schedule_at TEXT,
    status TEXT NOT NULL DEFAULT 'pending'
);
CREATE TABLE media_groups (
    id INTEGER PRIMARY KEY,
    name TEXT
);
CREATE TABLE campaigns (
    id INTEGER PRIMARY KEY,
    profile_id INTEGER,
    media_group_id INTEGER
);
"""

# Noon in Shanghai on 2026-11-30 == 04:00 UTC.
NOW_UTC = datetime(2026, 11, 30, 4, 0, 0)  # naive -> the module treats it as UTC
TODAY = date(2026, 11, 30)
TOMORROW = date(2026, 12, 1)

# Shanghai-local 09:00 on each day, stored as naive UTC as the pipeline does.
TODAY_SCHEDULE = "2026-11-30T01:00:00"
TOMORROW_SCHEDULE = "2026-12-01T01:00:00"


class RecordingSender:
    def __init__(self, result: bool = True) -> None:
        self.result = result
        self.calls: list[dict] = []

    def __call__(self, *, subject: str, body: str):
        self.calls.append({"subject": subject, "body": body})
        return self.result


@contextlib.contextmanager
def no_origin():
    """No public origin configured at all.

    Both variables are cleared: ``public_app_origin`` falls back to
    ``SAU_PUBLIC_BASE_URL`` when ``SAU_PUBLIC_APP_URL`` is unset, so leaving the
    former set on a host that has it would make the "no link" assertion depend on
    the machine.
    """

    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop("SAU_PUBLIC_APP_URL", None)
        os.environ.pop("SAU_PUBLIC_BASE_URL", None)
        yield


@contextlib.contextmanager
def origin(value: str):
    with patch.dict(os.environ, {"SAU_PUBLIC_APP_URL": value}):
        os.environ.pop("SAU_PUBLIC_BASE_URL", None)
        yield


class DigestWindowTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = self.root / "database.db"
        conn = sqlite3.connect(self.db)
        conn.executescript(SCHEMA)
        conn.commit()
        conn.close()

    def tearDown(self):
        self.tmp.cleanup()

    # -- helpers ----------------------------------------------------------- #

    def add_job(self, job_id, platform, payload=None):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                "INSERT INTO publish_jobs (id, platform, payload_json) VALUES (?, ?, ?)",
                (job_id, platform, _json(payload or {})),
            )

    def add_target(self, job_id, account_ref, schedule_at, status="pending"):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                "INSERT INTO publish_job_targets "
                "(job_id, account_ref, file_ref, schedule_at, status) "
                "VALUES (?, ?, ?, ?, ?)",
                (job_id, account_ref, f"campaign_post:{job_id}", schedule_at, status),
            )

    def add_campaign(self, campaign_id, media_group_id, name=None):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                "INSERT INTO media_groups (id, name) VALUES (?, ?)",
                (media_group_id, name),
            )
            conn.execute(
                "INSERT INTO campaigns (id, profile_id, media_group_id) VALUES (?, ?, ?)",
                (campaign_id, 1, media_group_id),
            )

    def digest_rows(self):
        with closing(sqlite3.connect(self.db)) as conn:
            conn.row_factory = sqlite3.Row
            return conn.execute(
                f"SELECT * FROM {publish_digest.DIGEST_TABLE} ORDER BY local_date"
            ).fetchall()

    def row_for(self, key):
        with closing(sqlite3.connect(self.db)) as conn:
            conn.row_factory = sqlite3.Row
            return conn.execute(
                f"SELECT * FROM {publish_digest.DIGEST_TABLE} WHERE local_date = ?",
                (key,),
            ).fetchone()

    def send(self, sender, window="today", now=NOW_UTC):
        with no_origin():
            return publish_digest.send_daily_digest(
                now=now, db_path=self.db, sender=sender, window=window
            )

    def seed_two_days(self):
        """One post today, a different one tomorrow, both still pending."""

        self.add_job(1, "douyin")
        self.add_target(1, "account:today", TODAY_SCHEDULE)
        self.add_job(2, "tiktok")
        self.add_target(2, "account:tomorrow", TOMORROW_SCHEDULE)

    # -- window selection -------------------------------------------------- #

    def test_t1_window_selects_tomorrow_not_today(self):
        self.seed_two_days()

        with no_origin():
            digest = publish_digest.build_t1_digest(TOMORROW, db_path=self.db)

        self.assertEqual(digest["window"], "t1")
        self.assertEqual(digest["local_date"], "2026-12-01")
        self.assertEqual(digest["target_count"], 1)
        self.assertIn("account:tomorrow", digest["body"])
        self.assertNotIn("account:today", digest["body"])
        self.assertIn("2026-12-01", digest["subject"])

    def test_t1_send_reads_the_day_after_now(self):
        self.seed_two_days()
        sender = RecordingSender()

        result = self.send(sender, window="t1")

        self.assertEqual(result["status"], "sent")
        self.assertEqual(result["window"], "t1")
        # NOW_UTC is 2026-11-30 in Shanghai, so the notice is about 2026-12-01.
        self.assertEqual(result["local_date"], "2026-12-01")
        self.assertIn("account:tomorrow", sender.calls[0]["body"])
        self.assertNotIn("account:today", sender.calls[0]["body"])

    def test_t1_subject_names_the_day_and_the_default_action(self):
        self.add_job(1, "tiktok")
        self.add_target(1, "account:1", TOMORROW_SCHEDULE)
        self.add_target(1, "account:2", TOMORROW_SCHEDULE)

        with no_origin():
            digest = publish_digest.build_t1_digest(TOMORROW, db_path=self.db)

        subject = digest["subject"]
        self.assertTrue(subject.startswith("SAU: 2 posts scheduled for 2026-12-01"), subject)
        self.assertIn("auto-publish unless you object", subject)

    def test_t1_groups_campaign_targets_like_the_today_digest(self):
        self.add_campaign(campaign_id=5, media_group_id=42, name="Morning reel")
        self.add_job(10, "tiktok", payload={"campaignId": 5})
        self.add_job(11, "instagram", payload={"campaignId": "5"})
        self.add_target(10, "account:12", TOMORROW_SCHEDULE)
        self.add_target(11, "account:5", TOMORROW_SCHEDULE)

        with no_origin():
            digest = publish_digest.build_t1_digest(TOMORROW, db_path=self.db)

        self.assertEqual(digest["group_count"], 1)
        self.assertEqual(digest["target_count"], 2)
        self.assertIn("[media-group:42] Morning reel (instagram, tiktok)", digest["body"])

    # -- today (regression) ------------------------------------------------ #

    def test_today_window_is_unchanged(self):
        self.seed_two_days()

        with origin("https://app.example.com"):
            digest = publish_digest.build_daily_digest(TODAY, db_path=self.db)

        self.assertEqual(digest["window"], "today")
        self.assertEqual(digest["local_date"], "2026-11-30")
        self.assertEqual(digest["reservation_key"], "2026-11-30")
        # The historical subject/body shape, verbatim.
        self.assertEqual(
            digest["subject"], "[SAU] Publish schedule 2026-11-30 — 1 group · 1 target"
        )
        self.assertTrue(
            digest["body"].startswith("Daily publish schedule for 2026-11-30 (Asia/Shanghai)")
        )
        self.assertIn(
            "edit:  https://app.example.com/#/publish/queue?job=1", digest["body"]
        )
        # The T-1 affordance must not leak into the daily digest.
        self.assertNotIn("publish/compose", digest["body"])
        self.assertNotIn("account:tomorrow", digest["body"])

    def test_today_and_t1_slots_are_independent(self):
        self.seed_two_days()
        sender = RecordingSender()

        today_result = self.send(sender, window="today")
        t1_result = self.send(sender, window="t1")

        self.assertEqual(today_result["status"], "sent")
        self.assertEqual(t1_result["status"], "sent")
        self.assertEqual(len(sender.calls), 2)
        # Bare date for the historical window, namespaced key for t1.
        self.assertIsNotNone(self.row_for("2026-11-30"))
        self.assertIsNotNone(self.row_for("t1:2026-12-01"))
        self.assertIsNone(self.row_for("2026-12-01"))
        self.assertEqual(self.row_for("t1:2026-12-01")["status"], publish_digest.STATE_SENT)

    # -- links ------------------------------------------------------------- #

    def test_deep_link_needs_an_origin_and_carries_the_target_id(self):
        self.add_job(1, "tiktok")
        self.add_target(1, "account:1", TOMORROW_SCHEDULE)
        self.add_target(1, "account:2", TOMORROW_SCHEDULE)

        with no_origin():
            bare = publish_digest.build_t1_digest(TOMORROW, db_path=self.db)
        # No origin: no URL at all, and certainly no invented host.
        self.assertNotIn("http", bare["body"])
        for group in bare["groups"]:
            for target in group["targets"]:
                self.assertIsNone(target["url"])

        with origin("https://app.example.com/"):
            linked = publish_digest.build_t1_digest(TOMORROW, db_path=self.db)

        target_ids = [t["target_id"] for g in linked["groups"] for t in g["targets"]]
        self.assertEqual(len(target_ids), 2)
        for target_id in target_ids:
            expected = f"https://app.example.com/#/publish/compose?target={target_id}"
            self.assertIn(expected, linked["body"])
        self.assertEqual(linked["body"].count("#/publish/compose?target="), 2)

    def test_explicit_app_url_beats_the_environment(self):
        self.add_job(1, "tiktok")
        self.add_target(1, "account:1", TOMORROW_SCHEDULE)

        with origin("https://from-env.example.com"):
            digest = publish_digest.build_t1_digest(
                TOMORROW, db_path=self.db, app_url="https://explicit.example.com"
            )

        self.assertIn(
            "https://explicit.example.com/#/publish/compose?target=1", digest["body"]
        )
        self.assertNotIn("from-env", digest["body"])

    # -- reservation ------------------------------------------------------- #

    def test_reservation_blocks_a_second_send_for_the_same_window_and_day(self):
        self.seed_two_days()
        sender = RecordingSender()

        first = self.send(sender, window="t1")
        second = self.send(sender, window="t1")

        self.assertEqual(first["status"], "sent")
        self.assertEqual(second["status"], "skipped")
        self.assertFalse(second["sent"])
        self.assertEqual(len(sender.calls), 1)
        self.assertEqual([row["local_date"] for row in self.digest_rows()], ["t1:2026-12-01"])

        # The next day is a fresh slot for the same window.
        third = self.send(sender, window="t1", now=datetime(2026, 12, 1, 4, 0, 0))
        self.assertEqual(third["status"], "sent")
        self.assertEqual(third["local_date"], "2026-12-02")
        self.assertEqual(len(sender.calls), 2)

    def test_reservation_key_roundtrip_keeps_old_rows_readable(self):
        self.assertEqual(
            publish_digest.parse_reservation_key("2026-11-30"),
            (publish_digest.WINDOW_TODAY, TODAY),
        )
        self.assertEqual(
            publish_digest.parse_reservation_key("t1:2026-12-01"),
            (publish_digest.WINDOW_T1, TOMORROW),
        )

    def test_unknown_window_is_rejected(self):
        self.add_job(1, "douyin")
        with self.assertRaises(ValueError):
            publish_digest.build_digest(TODAY, db_path=self.db, window="t2")
        with self.assertRaises(ValueError):
            publish_digest.send_daily_digest(
                now=NOW_UTC, db_path=self.db, sender=RecordingSender(), window="tomorrow"
            )

    # -- CLI --------------------------------------------------------------- #

    def test_cli_window_flag_defaults_to_today(self):
        self.seed_two_days()
        stdout = io.StringIO()

        with no_origin(), contextlib.redirect_stdout(stdout):
            code = publish_digest.main(
                ["--dry-run", "--db-path", str(self.db), "--date", "2026-11-30"]
            )

        self.assertEqual(code, 0)
        printed = stdout.getvalue()
        self.assertIn("[SAU] Publish schedule 2026-11-30", printed)
        self.assertIn("account:today", printed)
        self.assertNotIn("account:tomorrow", printed)

    def test_cli_dry_run_t1_previews_without_reserving(self):
        self.seed_two_days()
        stdout = io.StringIO()

        with origin("https://app.example.com"), contextlib.redirect_stdout(stdout):
            code = publish_digest.main(
                [
                    "--dry-run",
                    "--window",
                    "t1",
                    "--db-path",
                    str(self.db),
                    "--date",
                    "2026-12-01",
                ]
            )

        self.assertEqual(code, 0)
        printed = stdout.getvalue()
        self.assertIn("scheduled for 2026-12-01", printed)
        self.assertIn("https://app.example.com/#/publish/compose?target=", printed)
        self.assertIn("account:tomorrow", printed)
        # A preview must never claim the reservation.
        with closing(sqlite3.connect(self.db)) as conn:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
        self.assertNotIn(publish_digest.DIGEST_TABLE, tables)


def _json(value) -> str:
    import json

    return json.dumps(value)


if __name__ == "__main__":
    unittest.main()
