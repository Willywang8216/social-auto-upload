"""retire the last Reddit traces and settle cancelled deliveries with receipts

``7d4d7f2`` deleted the publisher and every helper behind it, but the schema
still remembered the platform: 0005 created ``reddit_oauth_requests``, the
bootstrap kept creating it, and the live database still carried jobs, targets
and account events for it. Retirement is not finished while a fresh database is
born with a Reddit table, so this drops the table and deletes the rows.

It also settles the one contradiction ``sau_core.states`` reports: a target
marked ``cancelled`` whose checkpoint holds a provider receipt. Cancelling is a
scheduling decision; it does not prove non-delivery. Both live rows belong to
posts that are already ``failed``, so ``failed`` is the honest terminal state,
and the receipt stays in the checkpoint for anyone investigating.

Finally it drops ``_sched_backup_20260912``, an ad-hoc copy of schedule
timestamps left by a September migration rehearsal. Nothing reads it.

Revision ID: 0032_retire_reddit_traces
Revises: 0031_ops_canary_and_guard
Create Date: 2026-12-11

Downgrade is deliberately empty: the rows are gone, and re-creating the table
would restore the fiction this migration removes.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0032_retire_reddit_traces"
down_revision = "0031_ops_canary_and_guard"
branch_labels = None
depends_on = None

SETTLE_REASON = (
    "settled: cancelled target carried a provider receipt; "
    "delivery unconfirmed, verify on the platform"
)

SETTLE_SQL = f"""
UPDATE publish_job_targets
   SET status = 'failed',
       delivery_state = COALESCE(delivery_state, 'failed'),
       last_error = CASE
           WHEN last_error IS NULL OR TRIM(last_error) = '' THEN '{SETTLE_REASON}'
           ELSE last_error || ' | {SETTLE_REASON}'
       END
 WHERE status = 'cancelled'
   AND checkpoint_json IS NOT NULL
   AND json_valid(checkpoint_json)
   AND (json_extract(checkpoint_json, '$.provider_receipt') IS NOT NULL
        OR json_extract(checkpoint_json, '$.completed_operations') IS NOT NULL)
"""

STATEMENTS: tuple[str, ...] = (
    # Targets first: they reference the jobs that are about to disappear.
    """
    DELETE FROM publish_job_targets
     WHERE job_id IN (SELECT id FROM publish_jobs WHERE platform = 'reddit')
    """,
    "DELETE FROM publish_jobs WHERE platform = 'reddit'",
    "DELETE FROM account_events WHERE platform = 'reddit'",
    SETTLE_SQL,
    "DROP TABLE IF EXISTS reddit_oauth_requests",
    "DROP TABLE IF EXISTS _sched_backup_20260912",
)


def upgrade() -> None:
    bind = op.get_bind()
    for statement in STATEMENTS:
        bind.execute(sa.text(statement))


def downgrade() -> None:
    # Neither the table nor the rows can be honestly restored: the platform is
    # retired, and the jobs it produced were failures.
    return