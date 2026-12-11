"""Cancel targets scheduled beyond the queue horizon.

A queue that reaches years into the future is a queue of future failures: the
media bytes, Drive links, OAuth tokens and platform limits a target was validated
against do not survive that long. The scheduler books the next free slot per
account, so without a bound the tail grows every time content is submitted.

This tool cancels (never deletes) pending targets beyond the horizon, with a
reason and a journal entry, and settles their jobs. Re-preparing a campaign
re-creates its targets, so nothing is lost that cannot be rebuilt.

Usage::

    python -m scripts.compact_queue                 # report only
    python -m scripts.compact_queue --apply         # journaled cancellation
    python -m scripts.compact_queue --max-days 180 --apply
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from myUtils import campaign_delivery, jobs

REPO_ROOT = Path(__file__).resolve().parent.parent
DB_PATH = Path(os.environ.get("SAU_DB_PATH") or (REPO_ROOT / "db" / "database.db"))
JOURNAL_DIR = REPO_ROOT / "logs" / "queue-doctor"
DEFAULT_DAYS = int(os.environ.get("SAU_PUBLISH_HORIZON_DAYS", "90") or 90)

_SQL = """
SELECT t.id, t.job_id, t.schedule_at, t.account_ref, t.delivery_state,
       t.checkpoint_json,
       (SELECT c.id FROM campaign_posts cp JOIN campaigns c ON c.id = cp.campaign_id
         WHERE ('campaign_post:' || cp.id) = t.file_ref) AS campaign_id
  FROM publish_job_targets t
 WHERE t.status = 'pending'
   AND t.schedule_at IS NOT NULL AND t.schedule_at <> ''
   AND julianday(t.schedule_at) > julianday(?)
 ORDER BY t.schedule_at, t.id
"""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds")


def _connect(db_path: Path, *, read_only: bool) -> sqlite3.Connection:
    if read_only:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=30)
    else:
        conn = sqlite3.connect(str(db_path), timeout=60, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=60000")
    return conn


#: Delivery states that mean a provider *may* have seen the post. ``failed`` is
#: deliberately absent: a definitively failed delivery is not ambiguous, and
#: treating it as evidence stranded eight stale 2028 targets as ``pending``.
_EVIDENCE_STATES = {"awaiting_delivery", "submission_started", "unknown"}


def _has_submission_evidence(checkpoint_json: object, delivery_state: object) -> bool:
    """Any hint that a provider may have seen this target makes it untouchable."""
    if str(delivery_state or "").strip().lower() in _EVIDENCE_STATES:
        return True
    try:
        data = json.loads(checkpoint_json or "{}")
    except (TypeError, ValueError):
        return True  # unreadable checkpoint: fail closed
    if not isinstance(data, dict):
        return True
    if data.get("provider_receipt") or data.get("submission_started") is True:
        return True
    delivery = data.get("_delivery")
    if isinstance(delivery, dict) and (delivery.get("receipt") or delivery.get("routes")):
        return True
    return False


def plan(conn: sqlite3.Connection, *, max_days: int, now: datetime | None = None) -> tuple[list[dict], int]:
    """Return (cancellable changes, skipped-with-evidence count)."""
    now = now or _now()
    cutoff = _iso(now + timedelta(days=max_days))
    changes: list[dict] = []
    skipped = 0
    for row in conn.execute(_SQL, (cutoff,)):
        if _has_submission_evidence(row["checkpoint_json"], row["delivery_state"]):
            skipped += 1
            continue
        changes.append({
            "target_id": row["id"],
            "job_id": row["job_id"],
            "campaign_id": row["campaign_id"],
            "account_ref": row["account_ref"],
            "schedule_at": row["schedule_at"],
        })
    return changes, skipped


def apply(conn: sqlite3.Connection, changes: list[dict], *, journal_dir: Path,
          max_days: int, dry_run: bool) -> dict:
    journal_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    path = journal_dir / f"compact-queue-{stamp}.jsonl"
    reason = (
        f"cancelled: scheduled beyond the {max_days}-day queue horizon; "
        "re-prepare the campaign when this content is near its publish window"
    )
    applied = 0
    with path.open("a", encoding="utf-8") as handle:
        if not dry_run:
            conn.execute("BEGIN IMMEDIATE")
        try:
            for change in changes:
                handle.write(json.dumps({"at": _iso(_now()), "action": "beyond_horizon", **change}) + "\n")
                if dry_run:
                    continue
                cursor = conn.execute(
                    "UPDATE publish_job_targets SET status='cancelled', "
                    "error_category='beyond_horizon', last_error=?, finished_at=?, "
                    "next_attempt_at=NULL, lease_owner=NULL, lease_token=NULL, "
                    "lease_expires_at=NULL WHERE id=? AND status='pending'",
                    (reason, _iso(_now()), change["target_id"]),
                )
                applied += cursor.rowcount
                if cursor.rowcount:
                    jobs._recount_job(conn, change["job_id"])
            if not dry_run:
                touched = {c["campaign_id"] for c in changes if c["campaign_id"]}
                for campaign_id in sorted(touched):
                    campaign_delivery.sync_campaign_delivery(conn, campaign_id)
                conn.execute("COMMIT")
        except Exception:
            if not dry_run:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise
    return {"applied": applied, "planned": len(changes), "dry_run": dry_run,
            "journal": str(path), "max_days": max_days}


def _month(change: dict) -> str:
    return str(change.get("schedule_at") or "")[:7]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Cancel targets beyond the queue horizon")
    parser.add_argument("--db", type=Path, default=DB_PATH)
    parser.add_argument("--max-days", type=int, default=DEFAULT_DAYS)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--journal-dir", type=Path, default=JOURNAL_DIR)
    args = parser.parse_args(argv)

    if args.max_days < 1:
        parser.error("--max-days must be positive")
    if not args.db.exists():
        print(f"database not found: {args.db}")
        return 2
    conn = _connect(args.db, read_only=not args.apply)
    try:
        changes, skipped = plan(conn, max_days=args.max_days)
        result = apply(conn, changes, journal_dir=args.journal_dir,
                       max_days=args.max_days, dry_run=not args.apply or args.dry_run)
    finally:
        conn.close()
    result["skipped_with_evidence"] = skipped
    result["by_month"] = sorted({_month(change) for change in changes})
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(f"horizon   {args.max_days} days")
        print(f"planned   {len(changes)} target(s) beyond it"
              + (f"; {skipped} left alone (submission evidence)" if skipped else ""))
        print(f"months    {', '.join(result['by_month']) or '-'}")
        print(f"applied   {result['applied']} (dry_run={result['dry_run']})")
        print(f"journal   {result['journal']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())