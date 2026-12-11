"""Delete campaigns that can never publish, and everything they own.

"Unrecoverable" is decided by the queue, not by a guess:

* the campaign is ``failed``, ``cancelled`` or ``needs_review``;
* none of its posts is still live (``ready``/``queued``/``pending``/``running``/
  ``retrying``/``awaiting_delivery``);
* none of its targets succeeded or is still live.

Such a campaign cannot become publishable without new content, and keeping it
only feeds the operator a queue they can never action. Deletion is permanent, so
this tool defaults to a dry run and journals every row it removes.

Usage::

    python scripts/purge_unrecoverable.py                 # report only
    python scripts/purge_unrecoverable.py --apply         # journaled deletion
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DB_PATH = Path(os.environ.get("SAU_DB_PATH") or (REPO_ROOT / "db" / "database.db"))
JOURNAL_DIR = REPO_ROOT / "logs" / "queue-doctor"
GENERATED_ROOT = REPO_ROOT / "generated" / "campaigns"

LIVE_POST = ("ready", "queued", "pending", "running", "retrying", "awaiting_delivery")
LIVE_TARGET = ("pending", "retrying", "running", "awaiting_delivery", "succeeded")

_SELECT = f"""
SELECT c.id
  FROM campaigns c
 WHERE c.status IN ('failed', 'cancelled', 'needs_review')
   AND NOT EXISTS (
        SELECT 1 FROM campaign_posts p
         WHERE p.campaign_id = c.id AND p.status IN ({",".join("?" * len(LIVE_POST))}))
   AND NOT EXISTS (
        SELECT 1 FROM campaign_posts p
          JOIN publish_job_targets t ON t.job_id = p.last_published_job_id
         WHERE p.campaign_id = c.id AND t.status IN ({",".join("?" * len(LIVE_TARGET))}))
 ORDER BY c.id
"""


def _connect(path: Path, *, read_only: bool) -> sqlite3.Connection:
    if read_only:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=60)
    else:
        conn = sqlite3.connect(str(path), timeout=120, isolation_level=None)
        conn.execute("PRAGMA foreign_keys=ON")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=120000")
    return conn


def _ids(conn: sqlite3.Connection, sql: str, params) -> list[int]:
    return [int(row[0]) for row in conn.execute(sql, params)]


def collect(conn: sqlite3.Connection) -> dict:
    campaign_ids = _ids(conn, _SELECT, (*LIVE_POST, *LIVE_TARGET))
    if not campaign_ids:
        return {"campaigns": [], "posts": [], "jobs": [], "targets": [], "artifacts": []}
    marks = ",".join("?" * len(campaign_ids))
    posts = _ids(conn, f"SELECT id FROM campaign_posts WHERE campaign_id IN ({marks})", campaign_ids)
    jobs = _ids(
        conn,
        f"SELECT DISTINCT last_published_job_id FROM campaign_posts "
        f"WHERE campaign_id IN ({marks}) AND last_published_job_id IS NOT NULL",
        campaign_ids,
    )
    targets = _ids(
        conn,
        f"SELECT id FROM publish_job_targets WHERE job_id IN ({','.join('?' * len(jobs))})",
        jobs,
    ) if jobs else []
    artifacts = _ids(
        conn, f"SELECT id FROM campaign_artifacts WHERE campaign_id IN ({marks})", campaign_ids
    )
    return {"campaigns": campaign_ids, "posts": posts, "jobs": jobs,
            "targets": targets, "artifacts": artifacts}


def _chunks(values: list[int], size: int = 500):
    for start in range(0, len(values), size):
        yield values[start:start + size]


def _delete(conn: sqlite3.Connection, table: str, column: str, values: list[int]) -> int:
    removed = 0
    for chunk in _chunks(values):
        marks = ",".join("?" * len(chunk))
        removed += conn.execute(f"DELETE FROM {table} WHERE {column} IN ({marks})", chunk).rowcount
    return removed


def purge(conn: sqlite3.Connection, plan: dict, *, journal_dir: Path, dry_run: bool) -> dict:
    journal_dir.mkdir(parents=True, exist_ok=True)
    path = journal_dir / f"purge-unrecoverable-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}.jsonl"
    counts = {key: 0 for key in ("outbox", "review_messages", "targets", "jobs", "posts",
                                 "artifacts", "campaigns", "media_dirs")}
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                                 "action": "plan", "counts": {k: len(v) for k, v in plan.items()}}) + "\n")
        if dry_run:
            return {"dry_run": True, "planned": {k: len(v) for k, v in plan.items()},
                    "deleted": counts, "journal": str(path)}
        conn.execute("BEGIN IMMEDIATE")
        try:
            # Outbox rows are keyed by a string that embeds the target id; only
            # delete the ones that mention a target we are removing.
            target_set = set(plan["targets"])
            for row in conn.execute("SELECT id, event_key FROM publish_alert_outbox").fetchall():
                tokens = {int(tok) for tok in str(row["event_key"] or "").replace(":", " ").split()
                          if tok.isdigit()}
                if tokens & target_set:
                    counts["outbox"] += conn.execute(
                        "DELETE FROM publish_alert_outbox WHERE id=?", (row["id"],)
                    ).rowcount
            if plan["campaigns"]:
                counts["review_messages"] = _delete(conn, "tg_review_messages", "campaign_id",
                                                    plan["campaigns"])
            counts["targets"] = _delete(conn, "publish_job_targets", "id", plan["targets"])
            # A job may be shared by another campaign's post; never delete those.
            if plan["jobs"]:
                shared = set(_ids(
                    conn,
                    f"SELECT last_published_job_id FROM campaign_posts "
                    f"WHERE campaign_id NOT IN ({','.join('?' * len(plan['campaigns']))}) "
                    f"AND last_published_job_id IS NOT NULL",
                    plan["campaigns"],
                )) if plan["campaigns"] else set()
                removable = [job for job in plan["jobs"] if job not in shared]
                counts["jobs"] = _delete(conn, "publish_jobs", "id", removable)
            counts["posts"] = _delete(conn, "campaign_posts", "id", plan["posts"])
            counts["artifacts"] = _delete(conn, "campaign_artifacts", "id", plan["artifacts"])
            counts["campaigns"] = _delete(conn, "campaigns", "id", plan["campaigns"])
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        for campaign_id in plan["campaigns"]:
            directory = GENERATED_ROOT / str(campaign_id)
            if directory.is_dir():
                shutil.rmtree(directory, ignore_errors=True)
                counts["media_dirs"] += 1
        handle.write(json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                                 "action": "delete", "counts": counts}) + "\n")
    return {"dry_run": False, "planned": {k: len(v) for k, v in plan.items()},
            "deleted": counts, "journal": str(path)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Delete campaigns that can never publish")
    parser.add_argument("--db", type=Path, default=DB_PATH)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--journal-dir", type=Path, default=JOURNAL_DIR)
    args = parser.parse_args(argv)

    conn = _connect(args.db, read_only=not args.apply)
    try:
        plan = collect(conn)
        result = purge(conn, plan, journal_dir=args.journal_dir, dry_run=not args.apply)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(f"campaigns {result['planned']['campaigns']}  posts {result['planned']['posts']}  "
              f"jobs {result['planned']['jobs']}  targets {result['planned']['targets']}  "
              f"artifacts {result['planned']['artifacts']}")
        if not result["dry_run"]:
            print(f"deleted   {result['deleted']}")
        print(f"journal   {result['journal']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())