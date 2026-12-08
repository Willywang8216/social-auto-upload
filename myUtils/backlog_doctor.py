"""Apply ``backlog_policy`` decisions to the rows already in the queue.

``backlog_policy`` says what should happen to one row; this module is the only
place that writes it. Everything is planned first and applied second, so the
operator can dry-run the 2,378 out-of-horizon rows before anything moves.

Guarantees:
  * ``plan()`` never writes.
  * ``apply()`` runs inside one ``BEGIN IMMEDIATE`` and is idempotent: a second
    run finds nothing to do.
  * every row that leaves ``pending`` carries a reason (LAYOUT#2); a deferral
    keeps the row ``pending`` and only moves its date, because the operator
    asked for that content.
  * nothing is deleted. Cancelled rows stay queryable with their reason.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from myUtils import backlog_policy
from sau_core import contract

#: Deferrals are spread over this many days inside the horizon so a mass re-lay
#: does not create one enormous day.
DEFER_SPREAD_DAYS = contract.QUEUE_HORIZON_DAYS - 2


@dataclass
class Plan:
    """What ``apply`` would do. Building one never touches the database."""

    items: list[backlog_policy.BacklogItem] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)
    dry_run: bool = True

    def __len__(self) -> int:
        return len(self.items)


def plan(conn, *, now: datetime | None = None, stale_days: int = backlog_policy.STALE_SCHEDULE_DAYS,
         limit: int | None = None) -> Plan:
    """Classify every pending target that is not plainly fine.

    Only rows that a decision could change are returned: in-horizon rows are
    counted as ``keep`` but not carried, which keeps an operator-sized dry run
    readable on a 2,700-row queue.
    """
    moment = now if now is not None else datetime.now(timezone.utc)
    sql = (
        "SELECT t.id AS id, t.schedule_at AS schedule_at, c.status AS campaign_status "
        "FROM publish_job_targets t "
        "LEFT JOIN campaign_posts cp ON ('campaign_post:' || cp.id) = t.file_ref "
        "LEFT JOIN campaigns c ON c.id = cp.campaign_id "
        "WHERE t.status = 'pending'"
    )
    params: list = []
    if limit is not None:
        sql += " LIMIT ?"
        params.append(int(limit))

    items = []
    counts = {action.value: 0 for action in backlog_policy.BacklogAction}
    for row in conn.execute(sql, params):
        item = backlog_policy.classify(
            target_id=row["id"],
            schedule_at=row["schedule_at"],
            now=moment,
            campaign_status=row["campaign_status"],
            stale_days=stale_days,
        )
        counts[item.action.value] += 1
        if item.changes_anything:
            items.append(item)
    return Plan(items=items, counts=counts, dry_run=True)


def apply(conn, plan_or_none: Plan, *, now: datetime | None = None) -> dict[str, int]:
    """Write the plan. Returns the number of rows actually changed per action.

    ``plan_or_none`` must be a plan built by :func:`plan`; passing None is
    allowed and means "nothing to do" so callers can chain without branching.
    """
    moment = now if now is not None else datetime.now(timezone.utc)
    changed = {action.value: 0 for action in backlog_policy.BacklogAction}
    if plan_or_none is None or not plan_or_none.items:
        return changed

    conn.execute("BEGIN IMMEDIATE")
    try:
        defer_index = 0
        for item in plan_or_none.items:
            if item.action is backlog_policy.BacklogAction.DEFER:
                defer_index += 1
                offset = min(DEFER_SPREAD_DAYS, defer_index)
                target_when = (moment + timedelta(days=offset)).replace(microsecond=0).isoformat(sep=" ")
                cursor = conn.execute(
                    "UPDATE publish_job_targets SET schedule_at = ?, last_error = NULL, "
                    "error_category = NULL, next_attempt_at = NULL "
                    "WHERE id = ? AND status = 'pending'",
                    (target_when, item.target_id),
                )
            else:
                status = ("cancelled" if item.action is backlog_policy.BacklogAction.CANCEL
                          else "needs_review")
                cursor = conn.execute(
                    "UPDATE publish_job_targets SET status = ?, last_error = ?, "
                    "error_category = ?, finished_at = ? "
                    "WHERE id = ? AND status = 'pending'",
                    (status, item.reason_code, item.reason_code,
                     moment.replace(microsecond=0).isoformat(sep=" "), item.target_id),
                )
            changed[item.action.value] += cursor.rowcount
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return changed
