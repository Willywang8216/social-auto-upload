"""The alert outbox must have a terminal state (SAU-LAYOUT invariant #6).

``_finish`` used to put every failed send back to ``pending`` forever, and 0026
forbade any other state. An alert the sender could never deliver therefore
never escalated: the thing that was supposed to shout stayed quiet. Migration
0032 adds ``dead``; these tests pin the schema and the park behaviour.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

from myUtils import publish_alert_outbox as outbox


SCHEMA = """
CREATE TABLE publish_alert_outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_key TEXT NOT NULL UNIQUE CHECK (length(event_key) BETWEEN 1 AND 512),
    subject TEXT NOT NULL CHECK (length(subject) BETWEEN 1 AND 256),
    body TEXT NOT NULL CHECK (length(body) BETWEEN 1 AND 16384),
    state TEXT NOT NULL DEFAULT 'pending'
        CHECK (state IN ('pending', 'sending', 'sent', 'dead')),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    next_attempt_at TEXT NOT NULL,
    lease_token TEXT,
    lease_expires_at TEXT,
    created_at TEXT NOT NULL,
    sent_at TEXT,
    last_error TEXT CHECK (
        last_error IS NULL OR last_error IN
            ('sender_did_not_acknowledge', 'sender_raised', 'attempts_exhausted')
    ),
    CHECK (
        (state = 'sending' AND lease_token IS NOT NULL
            AND lease_expires_at IS NOT NULL AND sent_at IS NULL)
        OR (state = 'pending' AND lease_token IS NULL
            AND lease_expires_at IS NULL AND sent_at IS NULL)
        OR (state = 'sent' AND lease_token IS NULL
            AND lease_expires_at IS NULL AND sent_at IS NOT NULL)
        OR (state = 'dead' AND lease_token IS NULL
            AND lease_expires_at IS NULL AND sent_at IS NULL)
    )
)
"""


@pytest.fixture()
def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "alerts.db"
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    conn.commit()
    conn.close()
    return path


def _seed(path: Path, *, state: str, attempts: int, token: str | None) -> None:
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO publish_alert_outbox"
        " (event_key, subject, body, state, attempts, next_attempt_at, created_at, lease_token,"
        "  lease_expires_at)"
        " VALUES ('k1', 'subject', 'body', ?, ?, '2026-01-01T00:00:00+00:00',"
        " '2026-01-01T00:00:00+00:00', ?, '2027-01-01T00:00:00+00:00')",
        (state, attempts, token),
    )
    conn.commit()
    conn.close()


def _row(path: Path) -> sqlite3.Row:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM publish_alert_outbox WHERE id = 1").fetchone()
    conn.close()
    return row


def test_schema_accepts_dead_and_rejects_unknown_states(db_path):
    _seed(db_path, state="sending", attempts=1, token="t")
    conn = sqlite3.connect(db_path)
    conn.execute(
        "UPDATE publish_alert_outbox SET state = 'dead', lease_token = NULL,"
        " lease_expires_at = NULL, last_error = 'attempts_exhausted' WHERE id = 1"
    )
    conn.commit()
    assert _row(db_path)["state"] == "dead"
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE publish_alert_outbox SET state = 'bogus' WHERE id = 1")
    conn.close()


def test_attempt_cap_constant_matches_the_migration():
    source = Path(__file__).resolve().parents[1] / "migrations/versions/0032_publish_alert_dead_state.py"
    assert "MAX_DELIVERY_ATTEMPTS = " + str(outbox.MAX_DELIVERY_ATTEMPTS) in source.read_text(encoding="utf-8")


def test_finish_parks_the_alert_when_attempts_are_exhausted(db_path):
    _seed(db_path, state="sending", attempts=outbox.MAX_DELIVERY_ATTEMPTS - 1, token="tok")
    claim = outbox._Claim(1, "subject", "body", outbox.MAX_DELIVERY_ATTEMPTS, "tok")
    assert outbox._finish(db_path, claim, delivered=False, error="sender_raised",
                          now=datetime.now(timezone.utc)) is True
    row = _row(db_path)
    assert row["state"] == "dead"
    assert row["last_error"] == "attempts_exhausted"
    assert row["lease_token"] is None


def test_finish_keeps_retrying_below_the_cap(db_path):
    _seed(db_path, state="sending", attempts=1, token="tok")
    claim = outbox._Claim(1, "subject", "body", 2, "tok")
    assert outbox._finish(db_path, claim, delivered=False, error="sender_raised",
                          now=datetime.now(timezone.utc)) is True
    row = _row(db_path)
    assert row["state"] == "pending"
    assert row["last_error"] == "sender_raised"


def test_dead_alerts_are_not_claimed_again(db_path):
    _seed(db_path, state="sending", attempts=outbox.MAX_DELIVERY_ATTEMPTS - 1, token="tok")
    outbox._finish(db_path, outbox._Claim(1, "s", "b", outbox.MAX_DELIVERY_ATTEMPTS, "tok"),
                   delivered=False, error="sender_raised", now=datetime.now(timezone.utc))
    assert outbox._claim_one(db_path, None, None) is None
