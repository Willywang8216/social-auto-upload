"""The scope breaker must stop a dead dependency at three failures, not 8 x N."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from myUtils import dependency_guard as dg


def _db(tmp_path: Path) -> Path:
    path = tmp_path / "database.db"
    sqlite3.connect(path).close()
    return path


NOW = datetime(2026, 12, 8, tzinfo=timezone.utc)


def test_transient_failures_never_trip(tmp_path):
    db = _db(tmp_path)
    for index in range(5):
        result = dg.register_failure(db, "rclone:x", "transport",
                                     now=NOW + timedelta(seconds=index))
        assert result["tripped"] is False
    assert dg.is_blocked(db, "rclone:x", now=NOW) is False


def test_three_auth_failures_block_the_scope_for_an_hour(tmp_path):
    db = _db(tmp_path)
    first = dg.register_failure(db, "rclone:x", "auth", now=NOW)
    second = dg.register_failure(db, "rclone:x", "auth", now=NOW + timedelta(minutes=1))
    third = dg.register_failure(db, "rclone:x", "auth", now=NOW + timedelta(minutes=2))
    assert (first["tripped"], second["tripped"]) == (False, False)
    assert third["tripped"] is True
    assert dg.is_blocked(db, "rclone:x", now=NOW + timedelta(minutes=30)) is True


def test_the_hold_expires_and_a_new_failure_starts_a_new_streak(tmp_path):
    db = _db(tmp_path)
    for minute in range(3):
        dg.register_failure(db, "rclone:x", "auth", now=NOW + timedelta(minutes=minute))
    assert dg.is_blocked(db, "rclone:x", now=NOW + timedelta(minutes=63)) is False
    later = dg.register_failure(db, "rclone:x", "auth", now=NOW + timedelta(minutes=90))
    assert later["streak"] == 1
    assert later["tripped"] is False


def test_a_scope_is_independent_of_another(tmp_path):
    db = _db(tmp_path)
    for minute in range(3):
        dg.register_failure(db, "rclone:x", "auth", now=NOW + timedelta(minutes=minute))
    assert dg.is_blocked(db, "rclone:y", now=NOW) is False


def test_clear_forgets_the_streak(tmp_path):
    db = _db(tmp_path)
    for minute in range(3):
        dg.register_failure(db, "rclone:x", "auth", now=NOW + timedelta(minutes=minute))
    dg.clear(db, "rclone:x")
    assert dg.is_blocked(db, "rclone:x", now=NOW) is False