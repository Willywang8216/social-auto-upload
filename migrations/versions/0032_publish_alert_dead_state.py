"""publish_alert_outbox: add the dead state.

The outbox retried forever: ``_finish`` always put a failed send back to
``pending`` with exponential backoff, and the CHECK constraint from 0026 only
allowed ``pending``/``sending``/``sent``. An alert whose sender could never
succeed therefore stayed in the table forever and never escalated, which is the
quiet failure the December audit found (SAU-LAYOUT invariant #6).

SQLite cannot alter a CHECK constraint in place, so this revision rebuilds the
table. Rows are copied as-is, except that a ``pending`` row already past
``MAX_DELIVERY_ATTEMPTS`` becomes ``dead`` so the backlog drains on upgrade.

Revision ID: 0032_publish_alert_dead_state
Revises: 0031_ops_canary_and_guard
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0032_publish_alert_dead_state"
down_revision = "0031_ops_canary_and_guard"
branch_labels = None
depends_on = None

#: Must stay in sync with myUtils.publish_alert_outbox.MAX_DELIVERY_ATTEMPTS.
MAX_DELIVERY_ATTEMPTS = 8

_COLUMNS = (
    "id, event_key, subject, body, state, attempts, next_attempt_at, "
    "lease_token, lease_expires_at, created_at, sent_at, last_error"
)

_NEW_TABLE = """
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

_OLD_TABLE = """
CREATE TABLE publish_alert_outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_key TEXT NOT NULL UNIQUE CHECK (length(event_key) BETWEEN 1 AND 512),
    subject TEXT NOT NULL CHECK (length(subject) BETWEEN 1 AND 256),
    body TEXT NOT NULL CHECK (length(body) BETWEEN 1 AND 16384),
    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'sending', 'sent')),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    next_attempt_at TEXT NOT NULL,
    lease_token TEXT,
    lease_expires_at TEXT,
    created_at TEXT NOT NULL,
    sent_at TEXT,
    last_error TEXT CHECK (
        last_error IS NULL OR last_error IN ('sender_did_not_acknowledge', 'sender_raised')
    ),
    CHECK (
        (state = 'sending' AND lease_token IS NOT NULL
            AND lease_expires_at IS NOT NULL AND sent_at IS NULL)
        OR (state = 'pending' AND lease_token IS NULL
            AND lease_expires_at IS NULL AND sent_at IS NULL)
        OR (state = 'sent' AND lease_token IS NULL
            AND lease_expires_at IS NULL AND sent_at IS NOT NULL)
    )
)
"""

_INDEX = (
    "CREATE INDEX IF NOT EXISTS idx_publish_alert_outbox_due "
    "ON publish_alert_outbox(state, next_attempt_at, id)"
)


def upgrade() -> None:
    if not sa.inspect(op.get_bind()).has_table("publish_alert_outbox"):
        return
    op.execute("DROP INDEX IF EXISTS idx_publish_alert_outbox_due")
    op.execute("ALTER TABLE publish_alert_outbox RENAME TO publish_alert_outbox_0026")
    op.execute(_NEW_TABLE)
    op.execute(
        "INSERT INTO publish_alert_outbox (" + _COLUMNS + ") "
        "SELECT id, event_key, subject, body, "
        "CASE WHEN state = 'pending' AND attempts >= {cap} THEN 'dead' ELSE state END, "
        "attempts, next_attempt_at, lease_token, lease_expires_at, created_at, sent_at, "
        "CASE WHEN state = 'pending' AND attempts >= {cap} THEN 'attempts_exhausted' "
        "ELSE last_error END "
        "FROM publish_alert_outbox_0026".format(cap=MAX_DELIVERY_ATTEMPTS)
    )
    op.execute("DROP TABLE publish_alert_outbox_0026")
    op.execute(_INDEX)


def downgrade() -> None:
    if not sa.inspect(op.get_bind()).has_table("publish_alert_outbox"):
        return
    op.execute("DROP INDEX IF EXISTS idx_publish_alert_outbox_due")
    op.execute("ALTER TABLE publish_alert_outbox RENAME TO publish_alert_outbox_0032")
    op.execute(_OLD_TABLE)
    op.execute(
        "INSERT INTO publish_alert_outbox (" + _COLUMNS + ") "
        "SELECT id, event_key, subject, body, "
        "CASE WHEN state = 'dead' THEN 'pending' ELSE state END, "
        "attempts, next_attempt_at, lease_token, lease_expires_at, created_at, sent_at, "
        "CASE WHEN last_error = 'attempts_exhausted' THEN 'sender_raised' ELSE last_error END "
        "FROM publish_alert_outbox_0032"
    )
    op.execute("DELETE FROM publish_alert_outbox WHERE state = 'dead'")
    op.execute("DROP TABLE publish_alert_outbox_0032")
    op.execute(_INDEX)
