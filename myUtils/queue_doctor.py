"""Operator reconciler for the publication queue.

The queue is authoritative; campaigns and their posts are *projections* of it.
``myUtils.campaign_delivery`` only refreshes those projections when a job
happens to transition through the worker, so any job that was cancelled,
replaced or repaired out-of-band leaves its campaign frozen at ``publishing``
and its posts frozen at ``queued``. Likewise a target whose recorded
prerequisites are exhausted stays ``pending`` and is rescanned on every tick
without ever resolving, and a job whose targets are all terminal but never
succeeded stays ``pending`` -- which makes the worker rewrite its post back to
``queued`` on every recount, so the projection can never settle.

This module repairs all three in one transaction, using the queue's own
aggregation (``jobs._recount_job``) rather than a second opinion. It is
read-only unless ``--apply`` is given.

Guarantees:

* ``published`` posts are never rewritten; ``succeeded`` targets are never
  touched; no destination, account or schedule is invented.
* Every change is journaled as JSONL before it is committed.
* A second ``--apply`` is a no-op.

Usage::

    python -m myUtils.queue_doctor                 # report only
    python -m myUtils.queue_doctor --json          # machine readable
    python -m myUtils.queue_doctor --apply         # journaled repair
    python -m myUtils.queue_doctor --apply --dry-run   # show what would change
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from myUtils import campaign_delivery, jobs
from sau_core import contract, failure, states

DB_PATH = Path(__file__).resolve().parent.parent / "db" / "database.db"
JOURNAL_DIR = Path(__file__).resolve().parent.parent / "logs" / "queue-doctor"

TERMINAL_JOB_STATUSES = {"succeeded", "failed", "cancelled", "blocked", "needs_review"}

#: Attention-only parents whose live targets make the parent state stale.
#: Terminal parents (cancelled/failed) are never reopened: that would resurrect
#: work the operator or the provider already settled.
REOPENABLE_JOB_STATES = ("blocked", "needs_review")
LIVE_TARGET_STATUSES = ("pending", "retrying", "running", "awaiting_delivery")

# Only these post statuses are safe to rewrite: they claim the work is still in
# flight. Anything terminal already carries a decision, and "published" is
# proof of delivery that a reconciler must never revoke.
#: ``ready`` is included because a post that already points at a job is no
#: longer merely ready -- the join in ``_POST_SQL`` only returns posts with a
#: job, so an unsubmitted "ready" row is never touched by this.
REWRITABLE_POST_STATUSES = {"ready", "queued", "pending", "running", "retrying", "awaiting_delivery"}

#: Attention states may be re-derived, but only to a proven terminal outcome.
#: They were left untouched before, so a post whose target was cancelled
#: out-of-band stayed ``blocked``/``needs_review`` forever; derive_campaign_status
#: then pinned its campaign to ``needs_review`` and this planner reported
#: "nothing to repair" -- a self-consistent wrong fixed point. 2026-12-23: 62
#: such posts across 29 campaigns had to be repaired by hand.
REATTENTION_POST_STATUSES = {"blocked", "needs_review"}
POST_TERMINAL_FROM_ATTENTION = {"cancelled", "published", "failed"}


def _connect(db_path: Path, *, read_only: bool) -> sqlite3.Connection:
    if read_only:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=30)
    else:
        conn = sqlite3.connect(str(db_path), timeout=60, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=60000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _now() -> str:
    return datetime.now(tz=timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds")


# ---------------------------------------------------------------- post replay

_POST_SQL = """
SELECT cp.id            AS post_id,
       cp.campaign_id   AS campaign_id,
       cp.status        AS post_status,
       cp.last_published_job_id AS job_id,
       j.status         AS job_status,
       (SELECT COUNT(*) FROM publish_job_targets t WHERE t.job_id = j.id) AS n_targets,
       (SELECT COUNT(*) FROM publish_job_targets t
          WHERE t.job_id = j.id AND t.status = 'succeeded')               AS n_ok,
       (SELECT COUNT(*) FROM publish_job_targets t
          WHERE t.job_id = j.id AND t.status IN ('pending','retrying','running','awaiting_delivery')) AS n_live,
       (SELECT COUNT(*) FROM publish_job_targets t
          WHERE t.job_id = j.id AND t.status = 'failed')                  AS n_failed,
       (SELECT COUNT(*) FROM publish_job_targets t
          WHERE t.job_id = j.id AND t.status = 'cancelled')               AS n_cancelled,
       (SELECT COUNT(*) FROM publish_job_targets t
          WHERE t.job_id = j.id AND t.status = 'blocked')                 AS n_blocked,
       (SELECT COUNT(*) FROM publish_job_targets t
          WHERE t.job_id = j.id AND t.status = 'needs_review')            AS n_review
  FROM campaign_posts cp
  JOIN publish_jobs j ON j.id = cp.last_published_job_id
 WHERE cp.last_published_job_id IS NOT NULL
"""


def derive_post_status(row: sqlite3.Row) -> tuple[str, str]:
    """Return (status, reason) derived from the authoritative target rows.

    Ordering mirrors ``jobs.aggregate_job_state`` so a job and its post cannot
    disagree about the same terminal outcomes.
    """
    total = row["n_targets"]
    if not total:
        mapping = {"succeeded": "published", "cancelled": "cancelled", "failed": "failed",
                   "blocked": "blocked", "needs_review": "needs_review"}
        status = mapping.get(row["job_status"], "queued")
        return status, f"job:{row['job_status']} (no targets)"
    if row["n_live"]:
        return "queued", f"{row['n_live']} live target(s)"
    if row["n_ok"] == total:
        return "published", "all targets succeeded"
    if row["n_cancelled"] == total:
        return "cancelled", "all targets cancelled"
    if row["n_review"] == total:
        return "needs_review", "all targets need review"
    if row["n_blocked"] == total:
        return "blocked", "all targets blocked"
    if row["n_failed"] == total:
        return "failed", "all targets failed"
    if row["n_review"] or row["n_blocked"]:
        return "needs_review", "mixed terminal outcomes needing attention"
    if row["n_ok"]:
        return "needs_review", f"{row['n_ok']}/{total} delivered, rest terminal"
    return "needs_review", "mixed terminal outcomes"


def plan_post_repairs(conn: sqlite3.Connection) -> list[dict]:
    changes: list[dict] = []
    for row in conn.execute(_POST_SQL):
        current = row["post_status"]
        if current not in REWRITABLE_POST_STATUSES | REATTENTION_POST_STATUSES:
            continue
        status, reason = derive_post_status(row)
        if status == current:
            continue
        if current in REATTENTION_POST_STATUSES:
            # Only when the targets prove a terminal outcome, and never while an
            # unresolved provider receipt exists: an uncertain outcome must not be
            # relabelled as cancelled or published.
            if status not in POST_TERMINAL_FROM_ATTENTION:
                continue
            if conn.execute(
                "SELECT 1 FROM publish_job_targets t WHERE t.job_id = ? "
                "AND json_extract(t.checkpoint_json, '$.provider_receipt') IS NOT NULL "
                "LIMIT 1", (row["job_id"],)).fetchone() is not None:
                continue
            reason = reason + " (re-derived from an attention state)"
        changes.append({
            "kind": "post",
            "post_id": row["post_id"],
            "campaign_id": row["campaign_id"],
            "from": row["post_status"],
            "to": status,
            "reason": reason,
            "job_id": row["job_id"],
        })
    return changes


# ------------------------------------------------------------ campaign replay

_CAMPAIGN_SQL = """
SELECT c.id AS campaign_id, c.status AS campaign_status
  FROM campaigns c
 WHERE c.status IN ('publishing','needs_review','failed','cancelled','published')
"""


def derive_campaign_status(conn: sqlite3.Connection, campaign_id: int) -> str:
    """Mirror ``campaign_delivery.sync_campaign_delivery`` without writing."""
    posts = conn.execute(
        "SELECT status FROM campaign_posts WHERE campaign_id=?", (campaign_id,)
    ).fetchall()
    states = {p[0] for p in posts}
    if not states:
        return "draft"
    if states == {"published"}:
        return "published"
    if states <= {"published", "cancelled"} and "published" in states:
        return "published"
    if states & {"queued", "pending", "running", "retrying", "awaiting_delivery"}:
        return "publishing"
    if states == {"cancelled"}:
        return "cancelled"
    if states == {"failed"}:
        return "failed"
    return "needs_review"


def plan_campaign_repairs(conn: sqlite3.Connection) -> list[dict]:
    changes: list[dict] = []
    for row in conn.execute(_CAMPAIGN_SQL):
        # sync_campaign_delivery returns early when a campaign has no posts, and
        # when none of its posts was ever submitted. Mirror both, or the plan
        # keeps proposing a change the projection refuses to make.
        posts = conn.execute(
            "SELECT status, last_published_job_id FROM campaign_posts WHERE campaign_id=?",
            (row["campaign_id"],),
        ).fetchall()
        if not posts or not any(post[1] is not None for post in posts):
            continue
        derived = derive_campaign_status(conn, row["campaign_id"])
        if derived == row["campaign_status"]:
            continue
        changes.append({
            "kind": "campaign",
            "campaign_id": row["campaign_id"],
            "from": row["campaign_status"],
            "to": derived,
        })
    return changes


# ------------------------------------------------------- exhausted  targets

_TARGET_SQL = """
SELECT id, job_id, account_ref, status, attempts, schedule_at, last_error,
       error_category, checkpoint_json
  FROM publish_job_targets
 WHERE status IN ('pending','retrying')
"""


def _exhausted(checkpoint_json: str | None) -> bool:
    if not checkpoint_json:
        return False
    try:
        data = json.loads(checkpoint_json)
    except (TypeError, ValueError):
        return False
    prerequisites = data.get("prerequisites")
    return isinstance(prerequisites, dict) and prerequisites.get("exhausted") is True


def plan_target_repairs(conn: sqlite3.Connection) -> list[dict]:
    changes: list[dict] = []
    for row in conn.execute(_TARGET_SQL):
        if not _exhausted(row["checkpoint_json"]):
            continue
        changes.append({
            "kind": "target",
            "target_id": row["id"],
            "job_id": row["job_id"],
            "account_ref": row["account_ref"],
            "from": row["status"],
            "to": "needs_review",
            "attempts": row["attempts"],
            "schedule_at": row["schedule_at"],
            "category": row["error_category"] or "prerequisite_exhausted",
        })
    return changes


# ------------------------------------------------------- not-ready  campaigns

_ZOMBIE_SQL = """
SELECT t.id, t.job_id, t.account_ref, t.status, t.schedule_at, t.attempts,
       c.id AS campaign_id, c.status AS campaign_status
  FROM publish_job_targets t
  JOIN campaign_posts cp ON ('campaign_post:' || cp.id) = t.file_ref
  JOIN campaigns c ON c.id = cp.campaign_id
 WHERE t.status IN ('pending','retrying')
   AND c.status IN ('needs_review','cancelled','failed')
   AND (t.lease_expires_at IS NULL OR julianday(t.lease_expires_at) <= julianday(?))
"""


def plan_zombie_repairs(conn: sqlite3.Connection, now: str) -> list[dict]:
    """Targets the claim rule can never see, because their campaign is not ready.

    They are not failures the worker can retry: ``jobs._claimable_clause``
    excludes a post whose campaign is ``needs_review``/``cancelled``/``failed``,
    so the row stays ``pending`` forever with no error and no monitor sees it.

    Settled as ``needs_review`` with a stated reason rather than ``cancelled``:
    cancelling the targets would cascade through the post projection and turn
    hundreds of review campaigns into ``cancelled``, destroying the operator's
    review queue. ``needs_review`` removes the zombie without that side effect.
    """
    changes: list[dict] = []
    for row in conn.execute(_ZOMBIE_SQL, (now,)):
        changes.append({
            "kind": "campaign_not_ready",
            "target_id": row["id"],
            "job_id": row["job_id"],
            "account_ref": row["account_ref"],
            "campaign_id": row["campaign_id"],
            "campaign_status": row["campaign_status"],
            "from": row["status"],
            "to": "needs_review",
            "attempts": row["attempts"],
            "schedule_at": row["schedule_at"],
        })
    return changes


# -------------------------------------------------------------- job recound

_JOB_SQL = """
SELECT j.id AS job_id, j.status AS job_status
  FROM publish_jobs j
 WHERE j.status NOT IN ('succeeded','failed','cancelled','blocked','needs_review')
   AND NOT EXISTS (
        SELECT 1 FROM publish_job_targets t
         WHERE t.job_id = j.id
           AND t.status IN ('pending','retrying','running','awaiting_delivery'))
"""


def plan_job_repairs(conn: sqlite3.Connection) -> list[dict]:
    """Non-terminal jobs with no live target, which the queue can settle."""
    changes: list[dict] = []
    for row in conn.execute(_JOB_SQL):
        changes.append({
            "kind": "job",
            "job_id": row["job_id"],
            "from": row["job_status"],
        })
    return changes


def plan_parent_state_repairs(conn: sqlite3.Connection) -> list[dict]:
    """Jobs parked in an attention state that still hold claimable work.

    ``sau_core.contract`` rule 3 refuses to claim a target whose parent job is
    not ``pending``/``running``/``awaiting_delivery``. A ``blocked`` or
    ``needs_review`` parent therefore holds targets that can never publish while
    still counting toward the queue and toward the content runway.

    This is the complement of :func:`plan_job_repairs`: that settles a job with
    no live target, this reopens a job whose live target was stranded by a
    reschedule. On 2026-12-22 six such jobs held six unreachable targets, and
    this report called itself a fixed point throughout.
    """
    placeholders = ", ".join("?" * len(REOPENABLE_JOB_STATES))
    rows = conn.execute(
        "SELECT j.id AS job_id, j.status AS job_status, COUNT(t.id) AS live_targets "
        "  FROM publish_jobs j JOIN publish_job_targets t ON t.job_id = j.id "
        f" WHERE j.status IN ({placeholders}) "
        "   AND t.status IN ('pending','retrying','awaiting_delivery') "
        " GROUP BY j.id ORDER BY j.id",
        REOPENABLE_JOB_STATES,
    ).fetchall()
    return [{"kind": "job_parent_state", "job_id": row["job_id"],
             "from": row["job_status"], "live_targets": row["live_targets"]}
            for row in rows]


# ------------------------------------------------------------- failure  guidance

def failure_guidance(conn: sqlite3.Connection) -> list[dict]:
    """Group non-terminal rows by stored category and say who acts next.

    Guidance is descriptive only: it maps a category the queue already wrote
    onto an owner and an action. It never decides retryability -- that is
    ``myUtils.failure_classification``'s job, and having two opinions about the
    same failure is how this codebase collected most of its scars.
    """
    out: list[dict] = []
    for row in conn.execute(
        "SELECT COALESCE(error_category,'') AS category, status, COUNT(*) AS n "
        "  FROM publish_job_targets "
        " WHERE status IN ('failed','blocked','needs_review','retrying') "
        " GROUP BY 1,2 ORDER BY n DESC"
    ):
        advice = failure.guidance(row["category"])
        out.append({
            "category": row["category"] or None,
            "status": row["status"],
            "rows": row["n"],
            "code": advice.code,
            "owner": advice.owner,
            "next_action": advice.next_action,
        })
    return out


# -------------------------------------------------------- unclaimable  report

def explain_unclaimable(conn: sqlite3.Connection, now: str) -> list[dict]:
    """Why a due target cannot or should not be claimed right now."""
    rows = conn.execute(
        """
        SELECT t.id, t.job_id, t.file_ref, t.status, t.schedule_at, t.account_ref, t.next_attempt_at,
               t.checkpoint_json, j.status AS job_status, j.platform, j.payload_json,
               (SELECT c.status FROM campaign_posts cp JOIN campaigns c ON c.id = cp.campaign_id
                 WHERE ('campaign_post:' || cp.id) = t.file_ref) AS campaign_status,
               (SELECT COUNT(*) FROM accounts a
                 WHERE ('account:' || a.id) = t.account_ref AND a.enabled = 1) AS account_ok
          FROM publish_job_targets t
          LEFT JOIN publish_jobs j ON j.id = t.job_id
         WHERE t.status IN ('pending','retrying')
           AND t.schedule_at IS NOT NULL AND t.schedule_at <> ''
           AND julianday(t.schedule_at) <= julianday(?)
        """,
        (now,),
    ).fetchall()
    out: list[dict] = []
    from myUtils import jobs
    touched = jobs._account_content_keys(conn, now) if rows and jobs.DAILY_PUBLISH_CAP > 0 else {}
    for row in rows:
        reasons = []
        if row["job_status"] not in ("pending", "running", "awaiting_delivery"):
            reasons.append(f"job is {row['job_status']}")
        if row["next_attempt_at"] and row["next_attempt_at"] > now:
            reasons.append(f"backoff until {row['next_attempt_at']}")
        if row["campaign_status"] in ("preparing", "needs_review", "draft"):
            reasons.append(f"campaign is {row['campaign_status']}")
        if not row["account_ok"]:
            reasons.append("account missing or disabled")
        if _exhausted(row["checkpoint_json"]):
            reasons.append("prerequisites exhausted")
        checkpoint = jobs._decode_checkpoint(row['checkpoint_json'])
        if 'provider_receipt' not in checkpoint:
            try:
                payload = json.loads(row['payload_json'] or '{}')
            except ValueError:
                payload = None
            hold = jobs._claim_policy_hold(row, row['platform'], payload, checkpoint, touched)
            if hold:
                reasons.append(hold)
        out.append({
            "target_id": row["id"],
            "schedule_at": row["schedule_at"],
            "status": row["status"],
            "reasons": reasons or ["claimable"],
        })
    return out


# ------------------------------------------------------------------- writing

def _journal_handle(journal_dir: Path):
    journal_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    path = journal_dir / f"queue-doctor-{stamp}.jsonl"
    return path, path.open("a", encoding="utf-8")


def apply_repairs(conn: sqlite3.Connection, *, journal_dir: Path, dry_run: bool) -> dict:
    target_changes = plan_target_repairs(conn)
    zombie_changes = plan_zombie_repairs(conn, _now())
    post_changes = plan_post_repairs(conn)
    campaign_changes = plan_campaign_repairs(conn)
    parent_changes = plan_parent_state_repairs(conn)

    path, handle = _journal_handle(journal_dir)
    applied = {"targets": 0, "jobs": 0, "posts": 0, "campaigns": 0}
    zombies_applied = 0
    try:
        if not dry_run:
            conn.execute("BEGIN IMMEDIATE")
        for change in target_changes:
            handle.write(json.dumps({"at": _now(), "action": "target", **change}) + "\n")
            if dry_run:
                continue
            cur = conn.execute(
                "UPDATE publish_job_targets SET status='needs_review', "
                "error_category='prerequisite_exhausted', "
                "last_error=COALESCE(last_error, 'prerequisites exhausted; operator review required'), "
                "next_attempt_at=NULL "
                "WHERE id=? AND status IN ('pending','retrying')",
                (change["target_id"],),
            )
            applied["targets"] += cur.rowcount

        for change in zombie_changes:
            handle.write(json.dumps({"at": _now(), "action": "campaign_not_ready", **change}) + "\n")
            if dry_run:
                continue
            cur = conn.execute(
                "UPDATE publish_job_targets SET status='needs_review', "
                "error_category='campaign_not_ready', last_error=?, next_attempt_at=NULL, "
                "finished_at=?, lease_owner=NULL, lease_token=NULL, lease_expires_at=NULL "
                "WHERE id=? AND status IN ('pending','retrying')",
                (f"campaign {change['campaign_status']} cannot publish; target settled for "
                 "review (re-prepare the campaign to publish again)", _now(), change["target_id"]),
            )
            zombies_applied += cur.rowcount
            if cur.rowcount:
                jobs._recount_job(conn, change["job_id"])

        # Settle jobs only after the targets moved: a job with no live target
        # left is one the queue can finish, and settling it is what stops the
        # worker from rewriting its post back to "queued" on the next recount.
        if not dry_run:
            for change in plan_job_repairs(conn):
                known = conn.execute(
                    "SELECT status FROM publish_jobs WHERE id=?", (change["job_id"],)
                ).fetchone()
                handle.write(json.dumps({"at": _now(), "action": "job", **change}) + "\n")
                jobs._recount_job(conn, change["job_id"])
                after = conn.execute(
                    "SELECT status FROM publish_jobs WHERE id=?", (change["job_id"],)
                ).fetchone()
                if known and after and after[0] != known[0]:
                    applied["jobs"] += 1

            # Then reopen a parent that a reschedule stranded in an attention
            # state while it still owned live work. Counted as a job repair.
            for change in parent_changes:
                handle.write(json.dumps({"at": _now(), "action": "job_parent_state", **change}) + "\n")
                jobs._recount_job(conn, change["job_id"], allow_reopen=True)
                applied["jobs"] += 1

        for change in post_changes:
            handle.write(json.dumps({"at": _now(), "action": "post", **change}) + "\n")
            if dry_run:
                continue
            # Move exactly the row the planner observed, so a concurrent
            # transition is never clobbered and a post can only leave a state the
            # planner is allowed to rewrite. The old hardcoded whitelist here made
            # every attention-state repair a silent no-op: the plan said
            # blocked -> cancelled while this UPDATE matched zero rows.
            cur = conn.execute(
                "UPDATE campaign_posts SET status=?, updated_at=CURRENT_TIMESTAMP "
                "WHERE id=? AND status=?",
                (change["to"], change["post_id"], change["from"]),
            )
            applied["posts"] += cur.rowcount

        if not dry_run:
            # A post replay moves its campaign too, so sync the union of both
            # sets -- the campaign plan was computed before the posts moved.
            touched = {c["campaign_id"] for c in campaign_changes}
            touched |= {c["campaign_id"] for c in post_changes}
            before: dict[int, str] = {}
            if touched:
                placeholders = ",".join("?" * len(touched))
                before = {
                    row[0]: row[1]
                    for row in conn.execute(
                        f"SELECT id, status FROM campaigns WHERE id IN ({placeholders})",
                        tuple(touched),
                    )
                }
            for change in campaign_changes:
                handle.write(json.dumps({"at": _now(), "action": "campaign", **change}) + "\n")
            for campaign_id in sorted(touched):
                campaign_delivery.sync_campaign_delivery(conn, campaign_id)
            applied["campaigns"] = sum(
                1 for campaign_id in touched
                if conn.execute(
                    "SELECT status FROM campaigns WHERE id=?", (campaign_id,)
                ).fetchone()[0] != before.get(campaign_id)
            )
        else:
            for change in campaign_changes:
                handle.write(json.dumps({"at": _now(), "action": "campaign", "dry_run": True, **change}) + "\n")

        if not dry_run:
            conn.execute("COMMIT")
    except Exception:
        if not dry_run:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        raise
    finally:
        handle.close()
    return {
        "planned": {
            "targets": len(target_changes),
            "jobs": len(plan_job_repairs(conn)) + len(parent_changes),
            "posts": len(post_changes),
            "campaigns": len(campaign_changes),
        },
        "applied": applied,
        "campaign_not_ready": {"planned": len(zombie_changes), "applied": zombies_applied},
        "dry_run": dry_run,
        "journal": str(path),
    }


# --------------------------------------------------------------------- report

def report(conn: sqlite3.Connection, now: str) -> dict:
    def scalar(sql: str, params=()):
        row = conn.execute(sql, params).fetchone()
        return row[0] if row else 0

    counts = {
        status: scalar("SELECT COUNT(*) FROM publish_job_targets WHERE status=?", (status,))
        for status in ("pending", "retrying", "running", "awaiting_delivery", "failed",
                       "blocked", "needs_review")
    }
    campaigns = {
        row[0]: row[1]
        for row in conn.execute("SELECT status, COUNT(*) FROM campaigns GROUP BY status")
    }
    posts = {
        row[0]: row[1]
        for row in conn.execute("SELECT status, COUNT(*) FROM campaign_posts GROUP BY status")
    }
    return {
        "generated_at": now,
        "targets_by_status": counts,
        "campaigns_by_status": campaigns,
        "posts_by_status": posts,
        "planned_repairs": {
            "targets": len(plan_target_repairs(conn)),
            "jobs": len(plan_job_repairs(conn)) + len(plan_parent_state_repairs(conn)),
            "posts": len(plan_post_repairs(conn)),
            "campaigns": len(plan_campaign_repairs(conn)),
        },
        "campaign_not_ready": len(plan_zombie_repairs(conn, now)),
        "job_parent_state": len(plan_parent_state_repairs(conn)),
        "state_violations": states.summary(conn),
        "failure_guidance": failure_guidance(conn),
        "unclaimable_due": explain_unclaimable(conn, now),
    }


def _print_human(payload: dict) -> None:
    print(f"queue doctor {payload['generated_at']}Z")
    for label, table in (("targets", payload["targets_by_status"]),
                         ("campaigns", payload["campaigns_by_status"]),
                         ("posts", payload["posts_by_status"])):
        rendered = ", ".join(f"{k}={v}" for k, v in sorted(table.items()))
        print(f"  {label:<9} {rendered or '-'}")
    planned = payload["planned_repairs"]
    print(f"  planned   targets={planned['targets']} jobs={planned['jobs']} "
          f"posts={planned['posts']} campaigns={planned['campaigns']} "
          f"campaign_not_ready={payload.get('campaign_not_ready', 0)}")
    violations = payload.get("state_violations") or {}
    if violations and not violations.get("ok", True):
        print(f"  ILLEGAL   {violations['violations']} state violation(s) -- run --json for detail")
    guidance = payload.get("failure_guidance") or []
    if guidance:
        print("  failures ")
        for item in guidance:
            label = item["code"] if item["category"] else "unclassified"
            print(f"    {item['rows']:>4} {item['status']:<13} {label:<40} "
                  f"[{item['owner']}] {item['next_action'][:78]}")
    due = payload["unclaimable_due"]
    print(f"  due now   {len(due)}")
    for item in due[:15]:
        print(f"    #{item['target_id']} {item['schedule_at']} -> {', '.join(item['reasons'])}")
    if len(due) > 15:
        print(f"    ... and {len(due) - 15} more")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Reconcile publication projections")
    parser.add_argument("--db", type=Path, default=DB_PATH)
    parser.add_argument("--apply", action="store_true", help="write the repairs")
    parser.add_argument("--dry-run", action="store_true", help="with --apply, show the plan only")
    parser.add_argument("--json", action="store_true", help="print JSON")
    parser.add_argument("--journal-dir", type=Path, default=JOURNAL_DIR)
    args = parser.parse_args(argv)

    if not args.db.exists():
        print(f"database not found: {args.db}", file=sys.stderr)
        return 2

    now = _now()
    read_only = not args.apply
    conn = _connect(args.db, read_only=read_only)
    try:
        payload = report(conn, now)
        if args.json:
            print(json.dumps(payload, indent=2, ensure_ascii=False))
        else:
            _print_human(payload)
        if args.apply:
            result = apply_repairs(conn, journal_dir=args.journal_dir, dry_run=args.dry_run)
            if args.json:
                print(json.dumps(result, indent=2))
            else:
                print(f"  applied   targets={result['applied']['targets']} "
                      f"campaign_not_ready={result.get('campaign_not_ready', {}).get('applied', 0)} "
                      f"jobs={result['applied']['jobs']} "
                      f"posts={result['applied']['posts']} "
                      f"campaigns={result['applied']['campaigns']} "
                      f"dry_run={result['dry_run']}")
                print(f"  journal   {result['journal']}")
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
