"""Do the new pieces actually compose?

Every module in this tranche was tested on its own. That proves the rules, not
that they survive contact with each other: an admission decision that no writer
consults, a backlog plan nobody applies, or an alert that dies in an outbox
nobody watches would each pass its unit tests and still leave the operator with
the same silent system.

This file chains them on one SQLite file:

  admission rejects a far-future target  ->  the row that predates the gate is
  settled by the doctor  ->  the alert it produces is delivered (or parked as
  dead)  ->  alert_health reports what happened.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from myUtils import admission_gate, alert_health, backlog_doctor
from myUtils import publish_alert_outbox as outbox
from sau_core import contract

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)

SCHEMA = """
CREATE TABLE campaigns (id INTEGER PRIMARY KEY, status TEXT);
CREATE TABLE campaign_posts (id INTEGER PRIMARY KEY, campaign_id INTEGER);
CREATE TABLE publish_job_targets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL,
    account_ref TEXT NOT NULL,
    file_ref TEXT NOT NULL,
    schedule_at DATETIME,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    started_at DATETIME,
    finished_at DATETIME,
    error_category TEXT,
    next_attempt_at TEXT,
    checkpoint_json TEXT,
    delivery_state TEXT,
    lease_owner TEXT,
    lease_token TEXT,
    lease_expires_at TEXT
);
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
);
"""


@pytest.fixture()
def db(tmp_path: Path) -> Path:
    path = tmp_path / "tranche.db"
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    conn.execute("INSERT INTO campaigns (id, status) VALUES (1, 'ready')")
    conn.execute("INSERT INTO campaign_posts (id, campaign_id) VALUES (10, 1)")
    conn.execute(
        "INSERT INTO publish_job_targets (job_id, account_ref, file_ref, schedule_at, status)"
        " VALUES (1, 'acct', 'campaign_post:10', ?, 'pending')",
        ((NOW + timedelta(days=200)).replace(microsecond=0).isoformat(sep=" "),),
    )
    conn.commit()
    conn.close()
    return path


def _conn(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


def test_new_intake_is_refused_before_it_reaches_the_queue():
    verdict = admission_gate.evaluate(
        platform="instagram", rating="nsfw", campaign_status="ready",
        schedule_at=NOW + timedelta(days=200), now=NOW,
    )
    assert verdict.accepted is False
    assert verdict.reason_code == admission_gate.NSFW_BLOCKED


def test_the_row_that_predates_the_gate_is_settled_into_the_horizon(db: Path):
    conn = _conn(db)
    before = conn.execute("SELECT schedule_at FROM publish_job_targets WHERE id = 1").fetchone()[0]
    applied = backlog_doctor.apply(conn, backlog_doctor.plan(conn, now=NOW), now=NOW)
    after = conn.execute("SELECT schedule_at, status FROM publish_job_targets WHERE id = 1").fetchone()
    assert applied["defer"] == 1
    assert after["status"] == "pending", "a deferral keeps the operator's intent"
    assert after["schedule_at"] != before
    assert contract.within_horizon(after["schedule_at"], NOW)
    conn.close()


def test_an_alert_that_cannot_be_delivered_is_parked_and_then_reported(db: Path):
    conn = _conn(db)
    conn.execute(
        "INSERT INTO publish_alert_outbox (event_key, subject, body, state, attempts,"
        " next_attempt_at, created_at, lease_token, lease_expires_at)"
        " VALUES ('k1', 'subject', 'body', 'sending', ?, ?, ?, 'tok', ?)",
        (outbox.MAX_DELIVERY_ATTEMPTS - 1,
         (NOW - timedelta(minutes=5)).isoformat(),
         (NOW - timedelta(hours=3)).isoformat(),
         (NOW + timedelta(hours=1)).isoformat()),
    )
    conn.commit()
    conn.close()

    claim = outbox._Claim(1, "subject", "body", outbox.MAX_DELIVERY_ATTEMPTS, "tok")
    assert outbox._finish(db, claim, delivered=False, error="sender_raised", now=NOW) is True

    rows = list(_conn(db).execute("SELECT state, created_at FROM publish_alert_outbox"))
    health = alert_health.assess(rows, now=NOW)
    assert health.ok is False
    assert health.reason_code == alert_health.ALERTS_DEAD
    assert health.dead == 1


def test_a_healthy_chain_reports_healthy_end_to_end(db: Path):
    conn = _conn(db)
    backlog_doctor.apply(conn, backlog_doctor.plan(conn, now=NOW), now=NOW)
    conn.execute(
        "INSERT INTO publish_alert_outbox (event_key, subject, body, state, attempts,"
        " next_attempt_at, created_at, sent_at)"
        " VALUES ('k2', 'subject', 'body', 'sent', 1, ?, ?, ?)",
        ((NOW - timedelta(minutes=1)).isoformat(),
         (NOW - timedelta(minutes=2)).isoformat(),
         (NOW - timedelta(minutes=1)).isoformat()),
    )
    conn.commit()
    rows = list(conn.execute("SELECT state, created_at FROM publish_alert_outbox"))
    health = alert_health.assess(rows, now=NOW)
    assert health.ok is True
    assert health.pending == 0 and health.dead == 0
    conn.close()
