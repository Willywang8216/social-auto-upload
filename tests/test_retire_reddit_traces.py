"""Migration 0032: the Reddit traces are gone and cancelled receipts are settled."""

from __future__ import annotations

import importlib.util
import json
import sqlite3
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
REVISION_PATH = REPO_ROOT / "migrations" / "versions" / "0032_retire_reddit_traces.py"

_DDL = (
    "CREATE TABLE publish_jobs (id INTEGER PRIMARY KEY, platform TEXT NOT NULL)",
    "CREATE TABLE publish_job_targets (id INTEGER PRIMARY KEY, job_id INTEGER, "
    "status TEXT NOT NULL, delivery_state TEXT, last_error TEXT, checkpoint_json TEXT)",
    "CREATE TABLE account_events (id INTEGER PRIMARY KEY, platform TEXT NOT NULL)",
    "CREATE TABLE reddit_oauth_requests (state_token TEXT PRIMARY KEY)",
    "CREATE TABLE _sched_backup_20260912 (id INTEGER PRIMARY KEY, schedule_at TEXT)",
)


def _load():
    spec = importlib.util.spec_from_file_location("m0032_retire_reddit_traces", REVISION_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class RetireRedditTracesTests(unittest.TestCase):
    """Each statement runs against a schema shaped like production."""

    def setUp(self) -> None:
        self.module = _load()
        self.conn = sqlite3.connect(":memory:")
        for statement in _DDL:
            self.conn.execute(statement)
        self.conn.executemany(
            "INSERT INTO publish_jobs (id, platform) VALUES (?, ?)",
            [(1, "reddit"), (2, "youtube")],
        )
        receipt = json.dumps({"provider_receipt": {"id": "2220", "provider": "facebook"}})
        self.conn.executemany(
            "INSERT INTO publish_job_targets "
            "(id, job_id, status, delivery_state, last_error, checkpoint_json) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [
                (10, 1, "failed", "failed", "reddit target", None),
                (11, 2, "cancelled", "failed", "cancelled: permanent", receipt),
                (12, 2, "cancelled", "failed", "cancelled: manual", None),
                (13, 2, "failed", None, None, None),
            ],
        )
        self.conn.executemany(
            "INSERT INTO account_events (id, platform) VALUES (?, ?)",
            [(100, "reddit"), (101, "youtube")],
        )
        self.conn.execute("INSERT INTO reddit_oauth_requests (state_token) VALUES ('abc')")
        self.conn.execute(
            "INSERT INTO _sched_backup_20260912 (id, schedule_at) VALUES (1, '2026-09-12')"
        )

    def tearDown(self) -> None:
        self.conn.close()

    def _apply(self) -> None:
        for statement in self.module.STATEMENTS:
            self.conn.execute(statement)

    def _tables(self) -> set[str]:
        return {row[0] for row in self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}

    def test_metadata_continues_the_chain(self) -> None:
        self.assertEqual(self.module.revision, "0032_retire_reddit_traces")
        self.assertEqual(self.module.down_revision, "0031_ops_canary_and_guard")

    def test_reddit_rows_and_tables_are_gone(self) -> None:
        self._apply()
        self.assertEqual(
            self.conn.execute("SELECT platform FROM publish_jobs").fetchall(), [("youtube",)]
        )
        self.assertEqual(
            [row[0] for row in self.conn.execute("SELECT id FROM publish_job_targets ORDER BY id")],
            [11, 12, 13],
        )
        self.assertEqual(
            self.conn.execute("SELECT platform FROM account_events").fetchall(), [("youtube",)]
        )
        tables = self._tables()
        self.assertNotIn("reddit_oauth_requests", tables)
        self.assertNotIn("_sched_backup_20260912", tables)

    def test_cancelled_target_with_receipt_is_settled_not_deleted(self) -> None:
        self._apply()
        status, delivery, last_error, checkpoint = self.conn.execute(
            "SELECT status, delivery_state, last_error, checkpoint_json "
            "FROM publish_job_targets WHERE id = 11"
        ).fetchone()
        self.assertEqual(status, "failed")
        self.assertEqual(delivery, "failed")
        self.assertIn("settled: cancelled target carried a provider receipt", last_error)
        self.assertIn("cancelled: permanent", last_error)
        self.assertIsNotNone(checkpoint)

    def test_cancelled_target_without_receipt_is_untouched(self) -> None:
        self._apply()
        row = self.conn.execute(
            "SELECT status, last_error FROM publish_job_targets WHERE id = 12"
        ).fetchone()
        self.assertEqual(row, ("cancelled", "cancelled: manual"))

    def test_running_twice_does_not_duplicate_the_settlement(self) -> None:
        self._apply()
        self._apply()
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM publish_job_targets").fetchone()[0], 3
        )
        last_error = self.conn.execute(
            "SELECT last_error FROM publish_job_targets WHERE id = 11"
        ).fetchone()[0]
        self.assertEqual(last_error.count("settled"), 1)

    def test_downgrade_is_deliberately_empty(self) -> None:
        self.assertIsNone(self.module.downgrade())