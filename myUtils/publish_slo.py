"""Outcome SLO: did anything actually publish?

Every other health signal in this codebase answers a process question -- is the
container up, is the worker heartbeating, is the deploy gate green. On 2026-12-04
through 12-06 all of those were green while zero posts went out.

This module answers the outcome question directly:

    are targets due, and did any of them succeed recently?

It reuses ``myUtils.jobs._claimable_clause`` rather than restating the claim rule,
so "due but unclaimable" cannot drift away from what the worker would really claim.
"""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterable

__all__ = ["check", "problems", "snapshot"]

DEFAULT_DB = Path(__file__).resolve().parent.parent / "db" / "database.db"
WINDOW_HOURS = 6
UNCLAIMABLE_GRACE = timedelta(hours=1)
#: A pending target further out than this will outlive its media, credentials
#: and platform limits. scripts/compact_queue.py enforces it.
HORIZON_DAYS = int(os.environ.get("SAU_PUBLISH_HORIZON_DAYS", "90") or 90)


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _connect(db_path: Path | str, *, read_only: bool) -> sqlite3.Connection:
    path = Path(db_path)
    if read_only:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)
    else:
        conn = sqlite3.connect(str(path), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def _ensure_state(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS ops_state ("
        "key TEXT PRIMARY KEY, value TEXT, updated_at TEXT)"
    )


def _scalar(conn: sqlite3.Connection, sql: str, params: Iterable = ()) -> int:
    row = conn.execute(sql, tuple(params)).fetchone()
    return int(row[0] or 0) if row else 0


def snapshot(db_path: Path | str = DEFAULT_DB, *, now: datetime | None = None) -> dict:
    """Collect the outcome metrics. Never raises on a missing table."""
    now = now or _now()
    now_iso = _iso(now)
    conn = _connect(db_path, read_only=True)
    try:
        due = _scalar(
            conn,
            "SELECT COUNT(*) FROM publish_job_targets "
            "WHERE status IN ('pending','retrying') "
            "AND (schedule_at IS NULL OR schedule_at = '' OR julianday(schedule_at) <= julianday(?))",
            (now_iso,),
        )
        published_6h = _scalar(
            conn,
            "SELECT COUNT(*) FROM publish_job_targets WHERE status='succeeded' "
            "AND finished_at IS NOT NULL AND julianday(finished_at) > julianday(?, ?)",
            (now_iso, f"-{WINDOW_HOURS} hours"),
        )
        published_24h = _scalar(
            conn,
            "SELECT COUNT(*) FROM publish_job_targets WHERE status='succeeded' "
            "AND finished_at IS NOT NULL AND julianday(finished_at) > julianday(?, '-24 hours')",
            (now_iso,),
        )

        unclaimable: list[dict] = []
        try:
            from myUtils import jobs  # local import: keeps this module importable alone
            clause, params = jobs._claimable_clause(now_iso)
            rows = conn.execute(
                "SELECT id, schedule_at, error_category, attempts FROM publish_job_targets "
                "WHERE status IN ('pending','retrying') "
                "AND (schedule_at IS NULL OR schedule_at = '' OR julianday(schedule_at) <= julianday(?)) "
                f"AND NOT ({clause}) ORDER BY schedule_at LIMIT 500",
                (now_iso, *params),
            ).fetchall()
            unclaimable = [
                {"id": row["id"], "schedule_at": row["schedule_at"],
                 "category": row["error_category"], "attempts": row["attempts"]}
                for row in rows
            ]
        except (sqlite3.Error, ImportError, ValueError):
            unclaimable = []

        blocked = {
            str(row[0] or "(none)"): int(row[1])
            for row in conn.execute(
                "SELECT error_category, COUNT(*) FROM publish_job_targets "
                "WHERE status IN ('blocked','needs_review') GROUP BY 1 ORDER BY 2 DESC LIMIT 5"
            )
        }
        horizon_row = conn.execute(
            "SELECT MAX(schedule_at) FROM publish_job_targets WHERE status='pending'"
        ).fetchone()
        horizon_days = None
        if horizon_row and horizon_row[0]:
            try:
                newest = datetime.fromisoformat(str(horizon_row[0]).replace("Z", "+00:00"))
                if newest.tzinfo is None:
                    newest = newest.replace(tzinfo=timezone.utc)
                horizon_days = round((newest - now).total_seconds() / 86400, 1)
            except ValueError:
                horizon_days = None
        scopes: list[dict] = []
        try:
            scopes = [
                {"scope": row[0], "status": row[1], "reason": row[2]}
                for row in conn.execute(
                    "SELECT scope_key, status, reason FROM publish_dependency_states "
                    "WHERE status IN ('blocked','failed') AND COALESCE(reason,'') <> '' "
                    "ORDER BY updated_at DESC LIMIT 3"
                )
            ]
        except sqlite3.Error:
            scopes = []
    finally:
        conn.close()

    oldest = next((row["schedule_at"] for row in unclaimable if row["schedule_at"]), None)
    oldest_age_hours = None
    if oldest:
        try:
            parsed = datetime.fromisoformat(str(oldest).replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            oldest_age_hours = round((now - parsed).total_seconds() / 3600, 1)
        except ValueError:
            oldest_age_hours = None

    return {
        "generated_at": now_iso,
        "due": due,
        "published_6h": published_6h,
        "published_24h": published_24h,
        "unclaimable": len(unclaimable),
        "unclaimable_samples": unclaimable[:10],
        "oldest_unclaimable": oldest,
        "oldest_unclaimable_hours": oldest_age_hours,
        "blocked_by_category": blocked,
        "horizon_days": horizon_days,
        "dependency_scopes": scopes,
    }


def problems(snap: dict) -> list[str]:
    """Human sentences for the monitor. Empty means the outcome looks healthy."""
    out: list[str] = []
    top = next(iter(snap.get("blocked_by_category", {})), None)
    if snap["due"] and not snap["published_6h"]:
        out.append(
            f"{snap['due']} target(s) due but nothing published in {WINDOW_HOURS}h"
            + (f"; largest blocked class: {top}" if top else "")
        )
    if snap["published_24h"] == 0 and snap["due"]:
        out.append("no successful publish in 24h although targets are due")
    if snap["unclaimable"] and (snap.get("oldest_unclaimable_hours") or 0) > UNCLAIMABLE_GRACE.total_seconds() / 3600:
        out.append(
            f"{snap['unclaimable']} due target(s) cannot be claimed; oldest from "
            f"{snap['oldest_unclaimable']} ({snap['oldest_unclaimable_hours']}h)"
        )
    if snap.get("horizon_days") and snap["horizon_days"] > HORIZON_DAYS:
        out.append(
            f"queue horizon is {snap['horizon_days']:.0f} days (limit {HORIZON_DAYS}); "
            "run scripts/compact_queue.py"
        )
    # A dormant media object is only worth mentioning when work is waiting on it;
    # otherwise the same three scopes would page every six hours forever.
    if snap["due"]:
        for scope in snap.get("dependency_scopes", [])[:1]:
            out.append(f"dependency scope {scope['status']}: {scope['reason']} ({str(scope['scope'])[:40]})")
    return out[:6]


def _send_alert(subject: str, body: str) -> None:
    from myUtils import ops_alerts
    ops_alerts.send_ops_alert(subject=subject, body=body)


def check(
    db_path: Path | str = DEFAULT_DB,
    *,
    alert: Callable[[str, str], None] | None = None,
    now: datetime | None = None,
    window_hours: int = WINDOW_HOURS,
) -> dict:
    """Evaluate and alert once per window when the outcome is unhealthy."""
    now = now or _now()
    snap = snapshot(db_path, now=now)
    found = problems(snap)
    result = {"snapshot": snap, "problems": found, "alerted": False}
    if not found:
        return result

    alert = alert or _send_alert
    bucket = int(now.timestamp()) // max(1, int(window_hours) * 3600)
    key = f"slo_alert:{window_hours}h:{bucket}"
    conn = _connect(db_path, read_only=False)
    try:
        _ensure_state(conn)
        if conn.execute("SELECT 1 FROM ops_state WHERE key=?", (key,)).fetchone():
            return result
        conn.execute(
            "INSERT INTO ops_state(key, value, updated_at) VALUES(?,?,?)",
            (key, _iso(now), _iso(now)),
        )
    finally:
        conn.close()
    try:
        alert(
            "[SAU] Publishing outcome SLO is red — nothing is going out",
            "\n".join(f"- {item}" for item in found)
            + f"\n\nWindow: {window_hours}h ending {_iso(now)}Z"
            + f"\nDue: {snap['due']} · published {window_hours}h: {snap['published_6h']}"
            + f" · published 24h: {snap['published_24h']}",
        )
        result["alerted"] = True
    except Exception:  # noqa: BLE001 - an alert must never break a monitor
        result["alert_error"] = True
    return result


def _main() -> int:
    import argparse
    parser = argparse.ArgumentParser(description="Publishing outcome SLO")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--alert", action="store_true", help="send an alert if unhealthy")
    args = parser.parse_args()
    if args.alert:
        payload = check(args.db)
    else:
        snap = snapshot(args.db)
        payload = {"snapshot": snap, "problems": problems(snap)}
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
