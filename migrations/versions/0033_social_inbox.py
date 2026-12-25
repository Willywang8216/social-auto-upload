"""social inbox: threads, messages, drafts, windows and a send log

Revision ID: 0033_social_inbox
Revises: 0032_retire_reddit_traces
Create Date: 2026-12-25

The DDL lives in ``myUtils.social.store.SCHEMA_SQL`` so the migration, the test
fixture and the runtime cannot disagree about it.  Every statement is
``IF NOT EXISTS``: the blueprint also calls ``ensure_schema`` on first use, which
keeps a database usable between a deploy and the alembic run, and makes this
migration a no-op when it already happened.

Downgrade drops the five tables.  They hold a send history, not the posts
themselves, so losing them costs the audit trail in ``logs/social/audit.jsonl``
nothing; that file is the durable record.
"""

from __future__ import annotations

from alembic import op

from myUtils.social import store

revision = "0033_social_inbox"
down_revision = "0032_retire_reddit_traces"
branch_labels = None
depends_on = None

_TABLES = (
    "social_send_log",
    "social_windows",
    "social_drafts",
    "social_messages",
    "social_threads",
)


def upgrade() -> None:
    for statement in store.SCHEMA_SQL.split(";"):
        cleaned = statement.strip()
        if cleaned:
            op.execute(cleaned)


def downgrade() -> None:
    for table in _TABLES:
        op.execute(f"DROP TABLE IF EXISTS {table}")