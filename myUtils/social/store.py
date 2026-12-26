"""SQLite persistence for the social inbox.

The tables are created by ``migrations/versions/0033_social_inbox.py`` in
production and by :func:`ensure_schema` in tests; both call the same DDL
constant here, so the schema cannot exist in two versions.

Timestamps are ISO-8601 UTC strings with an explicit offset, because every
window decision (the Meta 24-hour rule) is a subtraction between two of them and
a naive local time would be wrong twice a year.

Nothing in this module sends anything.  ``validated → sent`` is written by
:mod:`myUtils.social.approval` only.
"""
from __future__ import annotations

import hashlib
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from myUtils.sqlite_utils import connect as _sqlite_connect

__all__ = [
    "SCHEMA_SQL",
    "connect",
    "db_path",
    "ensure_schema",
    "now_iso",
    "parse_iso",
    "sha256_text",
    "upsert_thread",
    "get_thread",
    "record_message",
    "list_messages",
    "window_state",
    "create_draft",
    "get_draft",
    "get_draft_by_key",
    "approve_draft",
    "mark_draft",
    "log_send",
    "sent_today",
    "list_inbox",
    "list_accounts",
]

UTC = timezone.utc

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS social_threads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    profile_id INTEGER NOT NULL,
    account_id INTEGER NOT NULL,
    platform TEXT NOT NULL,
    remote_thread_id TEXT NOT NULL,
    contact_id TEXT,
    contact_name TEXT,
    state TEXT NOT NULL DEFAULT 'open',
    last_inbound_at TEXT,
    last_outbound_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (account_id, remote_thread_id)
);

CREATE INDEX IF NOT EXISTS idx_social_threads_scope
    ON social_threads (profile_id, platform, state);

CREATE TABLE IF NOT EXISTS social_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_id INTEGER NOT NULL REFERENCES social_threads (id) ON DELETE CASCADE,
    direction TEXT NOT NULL,
    kind TEXT NOT NULL,
    remote_id TEXT,
    body TEXT,
    body_sha256 TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_social_messages_thread
    ON social_messages (thread_id, id);

CREATE TABLE IF NOT EXISTS social_drafts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_id INTEGER NOT NULL REFERENCES social_threads (id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    platform TEXT NOT NULL,
    body TEXT NOT NULL,
    body_sha256 TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'draft',
    idempotency_key TEXT NOT NULL UNIQUE,
    approved_by TEXT,
    approved_at TEXT,
    sent_at TEXT,
    result_code TEXT,
    result_detail TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_social_drafts_state
    ON social_drafts (state, kind);

CREATE TABLE IF NOT EXISTS social_windows (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_id INTEGER NOT NULL UNIQUE REFERENCES social_threads (id) ON DELETE CASCADE,
    opened_at TEXT,
    expires_at TEXT,
    human_agent_until TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS social_send_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    draft_id INTEGER,
    account_id INTEGER NOT NULL,
    platform TEXT NOT NULL,
    kind TEXT NOT NULL,
    action TEXT NOT NULL,
    outcome TEXT NOT NULL,
    code TEXT,
    at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_social_send_log_day
    ON social_send_log (account_id, kind, at);
"""


def now_iso(moment: datetime | None = None) -> str:
    """ISO-8601 UTC, second resolution, explicit ``+00:00``."""

    value = moment or datetime.now(UTC)
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat(timespec="seconds")


def parse_iso(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def sha256_text(value: str) -> str:
    return hashlib.sha256(str(value or "").encode("utf-8")).hexdigest()


def db_path(explicit: str | os.PathLike[str] | None = None) -> Path:
    """Resolve the database file the same way the rest of the app does."""

    if explicit:
        return Path(explicit)
    env = os.environ.get("SAU_DB_PATH")
    if env:
        return Path(env)
    try:  # the app's own resolver; absent in a bare test checkout
        from utils.conf_defaults import default_db_path

        return Path(default_db_path())
    except Exception:
        repo_root = Path(__file__).resolve().parents[2]
        return repo_root / "db" / "database.db"


def connect(database: str | os.PathLike[str] | None = None) -> sqlite3.Connection:
    conn = _sqlite_connect(str(database or db_path()))
    conn.row_factory = sqlite3.Row
    return conn


@contextmanager
def transaction(conn):
    """Own a short write unit. Never hold it across a provider call."""
    conn.execute('BEGIN IMMEDIATE')
    try:
        yield
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA_SQL)
    conn.commit()


# --------------------------------------------------------------------------- threads


def upsert_thread(
    conn: sqlite3.Connection,
    *,
    profile_id: int,
    account_id: int,
    platform: str,
    remote_thread_id: str,
    contact_id: str | None = None,
    contact_name: str | None = None,
    last_inbound_at: str | None = None,
) -> int:
    ts = now_iso()
    cursor = conn.execute(
        """
        INSERT INTO social_threads (
            profile_id, account_id, platform, remote_thread_id, contact_id,
            contact_name, state, last_inbound_at, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, 'open', ?, ?, ?)
        ON CONFLICT (account_id, remote_thread_id) DO UPDATE SET
            contact_id = COALESCE(excluded.contact_id, social_threads.contact_id),
            contact_name = COALESCE(excluded.contact_name, social_threads.contact_name),
            last_inbound_at = COALESCE(excluded.last_inbound_at, social_threads.last_inbound_at),
            updated_at = excluded.updated_at
        WHERE excluded.profile_id = social_threads.profile_id AND excluded.platform = social_threads.platform
          AND (excluded.contact_id IS NULL OR social_threads.contact_id IS NULL
               OR excluded.contact_id = social_threads.contact_id)
        """,
        (
            int(profile_id),
            int(account_id),
            str(platform),
            str(remote_thread_id),
            contact_id,
            contact_name,
            last_inbound_at,
            ts,
            ts,
        ),
    )
    if cursor.rowcount != 1:
        conn.rollback()
        raise ValueError('thread recipient or profile changed')
    conn.commit()
    row = conn.execute(
        "SELECT id FROM social_threads WHERE account_id = ? AND remote_thread_id = ?",
        (int(account_id), str(remote_thread_id)),
    ).fetchone()
    if row is None:  # pragma: no cover - the insert above guarantees it
        raise RuntimeError("thread vanished after upsert")
    return int(row["id"])


def get_thread(conn: sqlite3.Connection, thread_id: int) -> dict | None:
    row = conn.execute("SELECT * FROM social_threads WHERE id = ?", (int(thread_id),)).fetchone()
    return dict(row) if row else None


def record_message(
    conn: sqlite3.Connection,
    thread_id: int,
    *,
    direction: str,
    kind: str,
    body: str,
    remote_id: str | None = None,
    now: datetime | None = None,
    commit: bool = True,
) -> int:
    ts = now_iso(now)
    cursor = conn.execute(
        """
        INSERT INTO social_messages (thread_id, direction, kind, remote_id, body, body_sha256, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (int(thread_id), direction, kind, remote_id, body, sha256_text(body), ts),
    )
    column = "last_inbound_at" if direction == "inbound" else "last_outbound_at"
    conn.execute(
        f"UPDATE social_threads SET {column} = ?, updated_at = ? WHERE id = ?",  # noqa: S608 - fixed column
        (ts, ts, int(thread_id)),
    )
    if commit:
        conn.commit()
    return int(cursor.lastrowid or 0)


def list_messages(conn: sqlite3.Connection, thread_id: int, *, limit: int = 100) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM social_messages WHERE thread_id = ? ORDER BY id DESC LIMIT ?",
        (int(thread_id), max(1, int(limit))),
    ).fetchall()
    return [dict(row) for row in reversed(rows)]


# --------------------------------------------------------------------------- windows


def window_state(
    conn: sqlite3.Connection,
    thread_id: int,
    *,
    hours: float | None,
    now: datetime | None = None,
) -> dict:
    """Whether an outbound DM is inside the platform's messaging window.

    ``open`` False is a valid, expected answer: the caller must stop and ask a
    human to answer, or attach the platform's human-agent tag deliberately.
    """

    thread = get_thread(conn, thread_id)
    if thread is None:
        raise LookupError(f"unknown thread {thread_id}")
    moment = now or datetime.now(UTC)
    last_inbound = parse_iso(thread.get("last_inbound_at"))
    window = conn.execute(
        "SELECT * FROM social_windows WHERE thread_id = ?", (int(thread_id),)
    ).fetchone()
    human_agent_until = parse_iso(window["human_agent_until"]) if window else None
    if human_agent_until is not None and human_agent_until > moment:
        return {
            "open": True,
            "reason": "human_agent",
            "expires_at": now_iso(human_agent_until),
            "last_inbound_at": thread.get("last_inbound_at"),
        }
    if last_inbound is None:
        return {
            "open": False,
            "reason": "no_inbound_message",
            "expires_at": None,
            "last_inbound_at": None,
        }
    if hours is None:
        return {
            "open": True,
            "reason": "no_window",
            "expires_at": None,
            "last_inbound_at": now_iso(last_inbound),
        }
    expires = last_inbound + timedelta(hours=float(hours))
    opened = moment < expires
    return {
        "open": opened,
        "reason": "inside_window" if opened else "window_closed",
        "expires_at": now_iso(expires),
        "last_inbound_at": now_iso(last_inbound),
    }


def set_human_agent_window(conn: sqlite3.Connection, thread_id: int, until: datetime) -> None:
    """Record an operator's decision to use the platform's human-agent tag."""

    ts = now_iso()
    conn.execute(
        """
        INSERT INTO social_windows (thread_id, human_agent_until, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT (thread_id) DO UPDATE SET
            human_agent_until = excluded.human_agent_until,
            updated_at = excluded.updated_at
        """,
        (int(thread_id), now_iso(until), ts),
    )
    conn.commit()


# --------------------------------------------------------------------------- drafts


def create_draft(
    conn: sqlite3.Connection,
    *,
    thread_id: int,
    kind: str,
    platform: str,
    body: str,
    idempotency_key: str,
) -> dict:
    """Insert a draft; a repeated key returns the original row unchanged."""

    ts = now_iso()
    try:
        cursor = conn.execute(
            """
            INSERT INTO social_drafts (
                thread_id, kind, platform, body, body_sha256, state,
                idempotency_key, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 'draft', ?, ?, ?)
            """,
            (
                int(thread_id),
                str(kind),
                str(platform),
                str(body),
                sha256_text(body),
                str(idempotency_key),
                ts,
                ts,
            ),
        )
    except sqlite3.IntegrityError:
        conn.rollback()
        existing = get_draft_by_key(conn, idempotency_key)
        if existing is None:  # pragma: no cover - unique violation without a row
            raise
        if (existing['thread_id'], existing['kind'], existing['platform'], existing['body']) != (
                int(thread_id), kind, platform, body):
            raise ValueError('idempotency key already belongs to a different draft')
        return existing
    conn.commit()
    created = get_draft(conn, int(cursor.lastrowid or 0))
    if created is None:  # pragma: no cover
        raise RuntimeError("draft vanished after insert")
    return created


def get_draft(conn: sqlite3.Connection, draft_id: int) -> dict | None:
    row = conn.execute("SELECT * FROM social_drafts WHERE id = ?", (int(draft_id),)).fetchone()
    return dict(row) if row else None


def get_draft_by_key(conn: sqlite3.Connection, idempotency_key: str) -> dict | None:
    row = conn.execute(
        "SELECT * FROM social_drafts WHERE idempotency_key = ?", (str(idempotency_key),)
    ).fetchone()
    return dict(row) if row else None


def approve_draft(conn: sqlite3.Connection, draft_id: int, approved_by: str, *, now=None, commit=True) -> dict:
    draft = get_draft(conn, draft_id)
    if draft is None:
        raise LookupError(f"unknown draft {draft_id}")
    if draft["state"] == "sent":
        return draft
    if draft["state"] != "draft":
        raise ValueError(f"draft {draft_id} is {draft['state']}, not draft")
    approver = str(approved_by or "").strip()
    if not approver:
        raise ValueError("approved_by is required")
    ts = now_iso(now)
    changed = conn.execute(
        "UPDATE social_drafts SET state='approved', approved_by=?, approved_at=?, updated_at=? "
        "WHERE id=? AND state='draft' AND body_sha256=?",
        (approver, ts, ts, int(draft_id), draft['body_sha256']),
    ).rowcount
    if commit:
        conn.commit()
    if changed != 1:
        raise ValueError('draft changed; reload before approving')
    return get_draft(conn, draft_id) or draft


CLAIM_STALE_SECONDS = 600


def claim_draft(
    conn: sqlite3.Connection,
    draft_id: int,
    *,
    now: datetime | None = None,
    commit: bool = True,
) -> bool:
    """Age alone cannot establish that a provider never received the request."""
    cursor = conn.execute(
        "UPDATE social_drafts SET state='sending', updated_at=? WHERE id=? AND state='approved'",
        (now_iso(now), int(draft_id)),
    )
    if commit:
        conn.commit()
    return cursor.rowcount == 1


def mark_draft(
    conn: sqlite3.Connection,
    draft_id: int,
    state: str,
    *,
    code: str | None = None,
    detail: str | None = None,
    now: datetime | None = None,
    expected: str = 'sending',
) -> None:
    if not conn.in_transaction:
        raise RuntimeError('draft outcome requires a transaction')
    ts = now_iso(now)
    changed = conn.execute(
        'UPDATE social_drafts SET state=?, result_code=?, result_detail=?, updated_at=?, '
        'sent_at=COALESCE(?, sent_at) WHERE id=? AND state=?',
        (state, code, (detail or '')[:1000], ts, ts if state == 'sent' else None, draft_id, expected),
    ).rowcount
    if changed != 1:
        raise ValueError('draft is no longer owned by this send attempt')


# --------------------------------------------------------------------------- accounting


def log_send(
    conn: sqlite3.Connection,
    *,
    account_id: int,
    platform: str,
    kind: str,
    action: str,
    outcome: str,
    draft_id: int | None = None,
    code: str | None = None,
    now: datetime | None = None,
    commit: bool = True,
) -> int:
    cursor = conn.execute(
        """
        INSERT INTO social_send_log (draft_id, account_id, platform, kind, action, outcome, code, at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (draft_id, int(account_id), str(platform), str(kind), str(action), str(outcome), code, now_iso(now)),
    )
    if commit:
        conn.commit()
    return int(cursor.lastrowid)


def sent_today(
    conn: sqlite3.Connection, account_id: int, kind: str, *, now: datetime | None = None
) -> int:
    day = now_iso(now).split("T", 1)[0]
    row = conn.execute(
        """
        SELECT COUNT(*) AS n FROM social_send_log
         WHERE account_id = ? AND kind = ? AND outcome IN ('sent','sending','unknown') AND substr(at, 1, 10) = ?
        """,
        (int(account_id), str(kind), day),
    ).fetchone()
    return int(row["n"] if row else 0)


# --------------------------------------------------------------------------- reads


def list_inbox(
    conn: sqlite3.Connection,
    *,
    profile_id: int | None = None,
    platform: str | None = None,
    limit: int = 50,
) -> list[dict]:
    clauses = ["t.state = 'open'"]
    params: list[Any] = []
    if profile_id is not None:
        clauses.append("t.profile_id = ?")
        params.append(int(profile_id))
    if platform:
        clauses.append("t.platform = ?")
        params.append(str(platform))
    params.append(max(1, min(int(limit), 200)))
    rows = conn.execute(
        f"""
        SELECT t.*,
               (SELECT COUNT(*) FROM social_messages m WHERE m.thread_id = t.id) AS message_count,
               (SELECT d.id FROM social_drafts d
                 WHERE d.thread_id = t.id AND d.state IN ('draft', 'approved')
                 ORDER BY d.id DESC LIMIT 1) AS open_draft_id
          FROM social_threads t
         WHERE {' AND '.join(clauses)}
         ORDER BY COALESCE(t.last_inbound_at, t.updated_at) DESC
         LIMIT ?
        """,  # noqa: S608 - clauses are fixed strings, values are parameters
        tuple(params),
    ).fetchall()
    return [dict(row) for row in rows]


def list_accounts(
    conn: sqlite3.Connection, *, profile_id: int | None = None
) -> list[dict]:
    """Accounts joined to their profile, without touching credential columns."""

    clauses = ["a.enabled = 1"]
    params: list[Any] = []
    if profile_id is not None:
        clauses.append("a.profile_id = ?")
        params.append(int(profile_id))
    rows = conn.execute(
        f"""
        SELECT a.id, a.profile_id, a.platform, a.account_name, a.auth_type, a.status,
               a.nickname, p.name AS profile_name, p.slug AS profile_slug
          FROM accounts a
          LEFT JOIN profiles p ON p.id = a.profile_id
         WHERE {' AND '.join(clauses)}
         ORDER BY p.name, a.platform, a.id
        """,  # noqa: S608 - clauses are fixed strings, values are parameters
        tuple(params),
    ).fetchall()
    return [dict(row) for row in rows]
