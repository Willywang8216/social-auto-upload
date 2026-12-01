"""publish_*: refuse a status outside the vocabulary

Three status columns carried unbounded text: ``publish_job_targets.status``,
``publish_jobs.status`` and ``campaign_posts.status`` had no ``CHECK``, no
trigger and no enum, so every illegal state the code could produce was
representable and was only ever discovered by reading the data afterwards.

``sau_core/states.py`` now declares the vocabulary and audits for violations;
the live database reports zero unknown values in all three columns. This
revision turns that finding into an invariant: a write with a value outside the
declared set aborts, in the same way a foreign-key violation would.

Deliberately *not* enforced here:

* transition legality (``pending -> succeeded`` without a claim). That needs
  ``OLD``/``NEW`` and would have to know whether a lease was held; it belongs in
  the write helpers, and the audit already reports the outcomes.
* the semantic checks the audit performs (a cancelled target holding a provider
  receipt, a ready post already linked to a job). Those are states an operator
  has to resolve, not states SQL should refuse -- refusing the write would
  block legitimate recovery.

``campaign_posts.status`` accepts the job vocabulary on purpose: ``sync_job_
delivery`` passes job statuses through, and narrowing that is a separate change
with its own readers to migrate.

Downgrade drops the triggers; no data is touched either way.
"""
from __future__ import annotations

from alembic import op

revision = "0030_publish_status_guards"
down_revision = "0029_profile_brand_fields"
branch_labels = None
depends_on = None

# Mirrors sau_core/states.py. Kept literal so the migration is stable even if
# the module's sets are reorganised later.
TARGET_STATES = (
    "pending", "running", "succeeded", "retrying", "failed",
    "cancelled", "blocked", "awaiting_delivery", "needs_review",
)
JOB_STATES = (
    "pending", "running", "succeeded", "failed",
    "cancelled", "blocked", "awaiting_delivery", "needs_review",
)
POST_STATES = (
    "draft", "ready", "queued", "published", "pending", "running", "retrying",
    "awaiting_delivery", "blocked", "needs_review", "failed", "cancelled",
)

_GUARDED = (
    ("publish_job_targets", TARGET_STATES),
    ("publish_jobs", JOB_STATES),
    ("campaign_posts", POST_STATES),
)


def _allowed(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{value}'" for value in values)


def _statements(table: str, values: tuple[str, ...]):
    allowed = _allowed(values)
    for event in ("INSERT", "UPDATE OF status"):
        name = f"{table}_status_guard_{event.split()[0].lower()}"
        yield name, (
            f"CREATE TRIGGER IF NOT EXISTS {name} "
            f"BEFORE {event} ON {table} "
            f"FOR EACH ROW WHEN NEW.status NOT IN ({allowed}) "
            f"BEGIN SELECT RAISE(ABORT, "
            f"'{table}.status outside the legal vocabulary'); END"
        )


def upgrade() -> None:
    bind = op.get_bind()
    for table, values in _GUARDED:
        for _name, statement in _statements(table, values):
            bind.exec_driver_sql(statement)


def downgrade() -> None:
    bind = op.get_bind()
    for table, values in _GUARDED:
        for name, _statement in _statements(table, values):
            bind.exec_driver_sql(f"DROP TRIGGER IF EXISTS {name}")
