"""Stop a broken dependency from spending every target's retry budget.

On 2026-12-03 a dead Drive token burned 8 attempts on each of ~123 targets before
the queue gave up on them one by one. The condition was one credential; the cost
was every scheduled post in that scope.

This module makes the *scope* the unit of failure. After three consecutive
non-transient failures of the same dependency scope (`auth`, `configuration`,
`missing`, `identity`, `integrity`), the scope is blocked for an hour. Targets
claimed during that hour are released immediately, without a provider call and
without consuming their prerequisite budget.

Deliberately not a second classifier: it is told the category and only decides
whether a streak of that category should stop the line.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

__all__ = ["NON_TRANSIENT", "clear", "is_blocked", "register_failure"]

DEFAULT_DB = Path(__file__).resolve().parent.parent / "db" / "database.db"
NON_TRANSIENT = frozenset({"auth", "configuration", "missing", "identity", "integrity"})
TRIP_AFTER = 3
BLOCK_FOR = timedelta(hours=1)
STREAK_WINDOW = timedelta(hours=1)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS dependency_failures (
    scope_key       TEXT PRIMARY KEY,
    streak          INTEGER NOT NULL,
    last_category   TEXT,
    last_failure_at TEXT,
    blocked_until   TEXT,
    alerted_at      TEXT
)
"""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds")


def _parse(value: object) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed


def _connect(db_path: Path | str, *, read_only: bool = False) -> sqlite3.Connection:
    path = Path(db_path)
    if read_only:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(path), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def _ensure(conn: sqlite3.Connection) -> None:
    conn.execute(_SCHEMA)


def is_blocked(db_path: Path | str = DEFAULT_DB, scope_key: str = "", *,
               now: datetime | None = None) -> bool:
    """True while a tripped scope is still inside its one-hour hold."""
    if not scope_key:
        return False
    now = now or _now()
    path = Path(db_path)
    if not path.is_file():
        return False
    try:
        conn = _connect(path, read_only=True)
    except sqlite3.Error:
        return False
    try:
        row = conn.execute(
            "SELECT blocked_until FROM dependency_failures WHERE scope_key=?", (scope_key,)
        ).fetchone()
    except sqlite3.Error:
        return False
    finally:
        conn.close()
    until = _parse(row[0]) if row else None
    return bool(until and until > now)


def register_failure(db_path: Path | str = DEFAULT_DB, scope_key: str = "", category: str = "",
                     *, retryable: bool = True, now: datetime | None = None) -> dict:
    """Record one scope failure and trip the breaker when the streak is long enough.

    Returns ``{"streak": n, "tripped": bool, "blocked_until": iso|None}``. A
    failure older than the streak window starts a new streak, so a scope heals
    by simply not failing for an hour.
    """
    now = now or _now()
    if not scope_key:
        return {"streak": 0, "tripped": False, "blocked_until": None}
    conn = _connect(db_path)
    try:
        _ensure(conn)
        row = conn.execute(
            "SELECT streak, last_failure_at, blocked_until FROM dependency_failures WHERE scope_key=?",
            (scope_key,),
        ).fetchone()
        previous = _parse(row["last_failure_at"]) if row else None
        streak = int(row["streak"]) if row and previous and (now - previous) <= STREAK_WINDOW else 0
        streak += 1
        trippable = (category in NON_TRANSIENT) or (not retryable)
        tripped = trippable and streak >= TRIP_AFTER
        blocked_until = _iso(now + BLOCK_FOR) if tripped else (row["blocked_until"] if row else None)
        if tripped or not row:
            conn.execute(
                """
                INSERT INTO dependency_failures
                    (scope_key, streak, last_category, last_failure_at, blocked_until, alerted_at)
                VALUES (?,?,?,?,?,?)
                ON CONFLICT(scope_key) DO UPDATE SET
                    streak=excluded.streak, last_category=excluded.last_category,
                    last_failure_at=excluded.last_failure_at, blocked_until=excluded.blocked_until
                """,
                (scope_key, streak, str(category)[:64], _iso(now), blocked_until,
                 _iso(now) if tripped else None),
            )
        else:
            conn.execute(
                "UPDATE dependency_failures SET streak=?, last_category=?, last_failure_at=? WHERE scope_key=?",
                (streak, str(category)[:64], _iso(now), scope_key),
            )
        return {"streak": streak, "tripped": tripped, "blocked_until": blocked_until}
    finally:
        conn.close()


def clear(db_path: Path | str = DEFAULT_DB, scope_key: str = "") -> None:
    """Forget a scope's streak (used by tests and by an explicit operator reset)."""
    if not scope_key:
        return
    conn = _connect(db_path)
    try:
        _ensure(conn)
        conn.execute("DELETE FROM dependency_failures WHERE scope_key=?", (scope_key,))
    finally:
        conn.close()