"""credential canary, ops state, dependency breaker, and review reasons

Three tables and one backfill, all additive:

* ``credential_probes`` -- the last probe result per credential scope, written by
  ``myUtils.credential_health``. The canary alerts on a *transition*; this table
  is what makes "already failing" distinguishable from "just failed".
* ``ops_state`` -- a tiny key/value row store for "when did this last run" and
  "was this window already alerted", so a 15-minute monitor cannot mail every
  run. Shared deliberately: the alternative is one bespoke table per check.
* ``dependency_failures`` -- per-scope failure streaks for
  ``myUtils.dependency_guard``. Three consecutive non-transient failures of one
  scope trip a one-hour hold, instead of every target in that scope spending its
  own eight-attempt budget.

The backfill gives the campaigns that entered ``needs_review`` with no reason a
filterable marker. It cannot reconstruct why they were parked -- that information
was never written -- so it says exactly that instead of guessing.

Revision ID: 0031_ops_canary_and_guard
Revises: 0029_profile_brand_fields
Create Date: 2026-12-08

(0030 is deliberately skipped: it was the reverted status-guard-trigger revision
described in ``jobs._write_target_state``.)
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0031_ops_canary_and_guard"
down_revision = "0029_profile_brand_fields"
branch_labels = None
depends_on = None

REVIEW_REASON = "unknown (pre-2026-12)"

_TABLES = (
    """
    CREATE TABLE IF NOT EXISTS credential_probes (
        scope_key   TEXT PRIMARY KEY,
        kind        TEXT NOT NULL,
        status      TEXT NOT NULL,
        checked_at  TEXT NOT NULL,
        expires_at  TEXT,
        error_class TEXT,
        detail      TEXT,
        alert_state TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ops_state (
        key        TEXT PRIMARY KEY,
        value      TEXT,
        updated_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS dependency_failures (
        scope_key       TEXT PRIMARY KEY,
        streak          INTEGER NOT NULL,
        last_category   TEXT,
        last_failure_at TEXT,
        blocked_until   TEXT,
        alerted_at      TEXT
    )
    """,
)

_BACKFILL = """
UPDATE campaigns
   SET last_error = :reason
 WHERE status = 'needs_review'
   AND (last_error IS NULL OR TRIM(last_error) = '')
"""

_DROPS = ("dependency_failures", "ops_state", "credential_probes")


def backfill_statement() -> tuple[str, dict[str, str]]:
    """The exact statement the migration runs, so a test can execute it alone."""
    return _BACKFILL, {"reason": REVIEW_REASON}


def upgrade() -> None:
    bind = op.get_bind()
    for statement in _TABLES:
        bind.execute(sa.text(statement))
    sql, params = backfill_statement()
    bind.execute(sa.text(sql), params)


def downgrade() -> None:
    for name in _DROPS:
        op.execute(f"DROP TABLE IF EXISTS {name}")
    # The backfill is not reversed: the reason it wrote is still true.