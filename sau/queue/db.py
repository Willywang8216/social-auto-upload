"""Connection, bootstrap and clock helpers for the queue database.

The queue is one SQLite file in WAL mode: many readers, a single writer, and a
``busy_timeout`` long enough that a poller waiting behind a checkpointer retries
instead of raising. ``isolation_level=None`` puts the driver in autocommit mode
so :func:`transaction` owns every explicit ``BEGIN IMMEDIATE`` itself.

``IMMEDIATE`` is not a detail. A deferred transaction that reads and then writes
upgrades its snapshot at the first write, and in WAL that upgrade fails with
SQLITE_BUSY_SNAPSHOT if any other connection committed in between: a worker that
had already been accepted by a provider would lose the ability to record it.
Taking the write lock at BEGIN makes the read-then-write block atomic instead.

Timestamps are naive UTC ISO-8601 strings with second precision. They are fixed
width, so ``<`` and ``<=`` comparisons in SQL sort correctly and a lease can be
compared without parsing it in Python. :func:`normalise_iso` is the only way a
caller-supplied instant may enter the database: ``Z``, ``+00:00`` and fractional
seconds all collapse to that one format.
"""
from __future__ import annotations

import datetime as dt
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

#: ``schema.sql`` ships beside this module, not in the caller's working directory.
SCHEMA_PATH = Path(__file__).resolve().with_name("schema.sql")

#: Milliseconds a writer waits for the database lock before raising.
BUSY_TIMEOUT_MS = 15_000

#: How long one claim protects a publication before it may be reaped.
LEASE_SECONDS = 180

#: Farthest a publication may be scheduled ahead of its admission.
HORIZON = dt.timedelta(days=14)

_UTC = dt.timezone.utc


def connect(path: str | Path) -> sqlite3.Connection:
    """Open ``path`` under the pragmas every queue process must run with."""
    conn = sqlite3.connect(str(path), isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=%d" % BUSY_TIMEOUT_MS)
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def bootstrap(path: str | Path) -> sqlite3.Connection:
    """Create the schema if it is missing and return a ready connection."""
    conn = connect(path)
    conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
    return conn


def format_iso(moment: dt.datetime) -> str:
    """Naive UTC ISO seconds: the only timestamp format the queue stores."""
    if moment.tzinfo is not None:
        moment = moment.astimezone(_UTC).replace(tzinfo=None)
    return moment.replace(microsecond=0).isoformat(timespec="seconds")


def now_iso() -> str:
    """The current instant as a naive UTC ISO second."""
    return format_iso(dt.datetime.now(_UTC))


def parse_iso(value: str | dt.datetime) -> dt.datetime:
    """Inverse of :func:`format_iso`; an offset, if present, is normalised away."""
    if isinstance(value, dt.datetime):
        moment = value
    else:
        moment = dt.datetime.fromisoformat(str(value).strip())
    if moment.tzinfo is not None:
        moment = moment.astimezone(_UTC).replace(tzinfo=None)
    return moment


def normalise_iso(value: str | dt.datetime) -> str:
    """Parse anything timestamp-shaped and re-emit it in the stored format.

    Callers hand in ``Z``, ``+00:00`` or fractional seconds; the database stores
    fixed-width naive UTC seconds. A raw caller string must never reach a
    comparison or an ``updated_at`` column, because ``2026-12-08T09:00:00Z`` sorts
    after ``2026-12-08T09:03:00`` as text.
    """
    return format_iso(parse_iso(value))


def shift_iso(value: str | dt.datetime, seconds: float) -> str:
    """``value`` moved by ``seconds`` (negative allowed), as ISO seconds."""
    return format_iso(parse_iso(value) + dt.timedelta(seconds=seconds))


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Run the block inside one ``BEGIN IMMEDIATE`` transaction.

    A nested call joins the transaction already open on ``conn``: the outermost
    owner commits or rolls back, so one helper may call another. ``IMMEDIATE``
    takes the write lock up front, which is what makes a read-then-write block
    (load the row, check the state machine, update) safe against a second worker;
    a deferred begin would upgrade its snapshot at the ``UPDATE`` and could fail
    with SQLITE_BUSY_SNAPSHOT after the provider had already accepted the post.
    """
    if conn.in_transaction:
        yield conn
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    if conn.in_transaction:
        conn.execute("COMMIT")
