"""Locating and preparing the SQLite database.

The monolith owns *where* the database is -- ``SAU_DB_PATH`` or ``BASE_DIR/db``
-- because a test patches ``sau_backend._get_legacy_db_path`` to redirect it to a
temporary file. Keeping that resolution in the monolith preserves the seam.

What moves here is the *logic*: is the schema present, and bootstrap it if not.
This is the cluster that blocked every route group from leaving the monolith, so
it takes the resolved path as an argument and has no opinion about the
environment.
"""
from __future__ import annotations

from pathlib import Path

from myUtils.sqlite_utils import connect

__all__ = ["REQUIRED_TABLES", "missing_required_tables", "ensure_ready"]

#: Tables whose absence means the file is not a usable database yet.
REQUIRED_TABLES = frozenset({"user_info", "file_records"})


def missing_required_tables(db_path: Path) -> bool:
    with connect(db_path) as conn:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name IN (?, ?)",
            tuple(sorted(REQUIRED_TABLES)),
        ).fetchall()
    existing = {row[0] for row in rows}
    return not REQUIRED_TABLES.issubset(existing)


def ensure_ready(db_path: Path) -> Path:
    """Create the database/schema on first run, or after a partial init."""
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if not db_path.exists() or missing_required_tables(db_path):
        from myUtils.db_bootstrap import bootstrap

        bootstrap(db_path)
    return db_path
