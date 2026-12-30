"""Credential canary: notice a dead external credential before the queue does.

Why this exists
---------------
The 2026-11-26 and 2026-12-03 Drive outages were the same thing: an OAuth refresh
token that had stopped working. The worker only learns about it when a target is
claimed, and a target that cannot reach its media never calls a provider -- so no
delivery alert fires, ``/readyz`` stays green, and the queue quietly burns every
target's retry budget.

This module probes the credentials the queue depends on, records the result, and
pages on the *transition* (working -> broken), not once per target.

Design rules
------------
* A probe result is written to ``credential_probes``; a failure alerts once per
  transition. A repeated probe of the same broken credential is silent.
* A custom OAuth client is recorded as *unverified*, never as broken. rclone
  cannot tell a Testing client from a Production one, and guessing would create
  a second, wrong source of truth. The alert says what is known.
* Every entry point is best-effort. A probe that cannot run is a warning, never
  an exception that could stop publishing.
"""
from __future__ import annotations

import argparse
import configparser
import json
import logging
import os
import re
import sqlite3
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterable

from myUtils import rclone_config

__all__ = [
    "classify_error",
    "ensure_schema",
    "inspect_rclone_config",
    "problems",
    "probe_account",
    "probe_drive",
    "run_sweep",
    "status_rows",
]

_log = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB = REPO_ROOT / "db" / "database.db"
DEFAULT_RCLONE_CONFIG = REPO_ROOT / "rclone-cache.conf"
EXPIRY_WARNING = timedelta(hours=48)
SWEEP_INTERVAL_SECONDS = 900
STATE_KEY = "credential_sweep"

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS credential_probes (
        scope_key   TEXT PRIMARY KEY,
        kind        TEXT NOT NULL,
        status      TEXT NOT NULL,
        checked_at  TEXT NOT NULL,
        expires_at  TEXT,
        error_class TEXT,
        detail      TEXT,
        alert_state TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ops_state (
        key        TEXT PRIMARY KEY,
        value      TEXT,
        updated_at TEXT
    )
    """,
)


# --------------------------------------------------------------------- plumbing

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds")


def _parse_datetime(value: object) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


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


def ensure_schema(db_path: Path | str = DEFAULT_DB) -> None:
    """Create the two tables if they are absent. Safe to call on every sweep."""
    conn = _connect(db_path)
    try:
        for statement in _SCHEMA:
            conn.execute(statement)
    finally:
        conn.close()


def _state_get(conn: sqlite3.Connection, key: str) -> str | None:
    try:
        row = conn.execute("SELECT value FROM ops_state WHERE key=?", (key,)).fetchone()
    except sqlite3.Error:
        return None
    return str(row[0]) if row and row[0] is not None else None


def _state_set(conn: sqlite3.Connection, key: str, value: str, now: datetime) -> None:
    conn.execute(
        "INSERT INTO ops_state(key, value, updated_at) VALUES(?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (key, value, _iso(now)),
    )


# ------------------------------------------------------------------ classifying

_AUTH_PATTERNS = re.compile(
    r"invalid_grant|invalid_token|token (?:has )?expired|unauthorized|"
    r"\b401\b|\b403\b|forbidden",
    re.IGNORECASE,
)
_QUOTA_PATTERNS = re.compile(
    r"quota|rate ?limit|userratelimitexceeded|too many requests|\b429\b",
    re.IGNORECASE,
)
_MISSING_PATTERNS = re.compile(
    r"didn't find section|not found|no such file|does not exist|unknown remote",
    re.IGNORECASE,
)


def classify_error(text: object) -> str:
    """Map rclone/provider stderr to one of auth / quota / missing / transport."""
    blob = str(text or "")
    if _QUOTA_PATTERNS.search(blob):
        return "quota"
    if _AUTH_PATTERNS.search(blob):
        return "auth"
    if _MISSING_PATTERNS.search(blob):
        return "missing"
    return "transport"


# ---------------------------------------------------------------------- probing

def inspect_rclone_config(path: Path | str) -> list[dict]:
    """Return one record per configured remote, without exposing secrets.

    ``custom_client`` is True when the section carries its own ``client_id``.
    That is the shape that dies on a Testing OAuth consent screen; whether this
    particular client is Testing cannot be read from the file, which is why the
    caller records it as *unverified* rather than *broken*.
    """
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read(str(path), encoding="utf-8")
    except (OSError, configparser.Error):
        return []
    out: list[dict] = []
    for section in parser.sections():
        data = parser[section]
        expiry = None
        token = data.get("token") or ""
        if token:
            try:
                payload = json.loads(token)
                expiry = payload.get("expiry") or payload.get("expires_in")
            except (TypeError, ValueError):
                expiry = None
        out.append({
            "remote": section,
            "type": (data.get("type") or "").strip(),
            "custom_client": bool((data.get("client_id") or "").strip()),
            "expiry": expiry,
        })
    return out


def _run(command: list[str], timeout: float) -> subprocess.CompletedProcess:
    return subprocess.run(command, capture_output=True, text=True, timeout=timeout)


def probe_drive(
    config_path: Path | str,
    remote: str,
    *,
    runner: Callable[[list[str], float], subprocess.CompletedProcess] | None = None,
    timeout: float = 20.0,
) -> dict:
    """Probe one rclone remote with ``about``; never raises."""
    runner = runner or _run
    # The mounted config usually sits in a directory the container cannot write
    # (``/app``): rclone's token refresh writes a temp file *next to* the config
    # and fails there. ``rclone_config`` hands us a writable copy in $HOME, the
    # same path the media restore uses, so a probe never trips over that.
    command = rclone_config.rclone_argv(
        "about", f"{remote}:", "--timeout", "15s", "--contimeout", "5s",
        config=str(config_path),
    )
    try:
        completed = runner(command, timeout)
    except FileNotFoundError:
        return {"status": "unknown", "error_class": "missing", "detail": "rclone binary not on PATH"}
    except subprocess.TimeoutExpired:
        return {"status": "failed", "error_class": "transport",
                "detail": f"rclone about timed out after {timeout:.0f}s"}
    except OSError as exc:
        return {"status": "unknown", "error_class": "transport",
                "detail": f"rclone could not run: {type(exc).__name__}"}
    if completed.returncode == 0:
        return {"status": "ok", "error_class": None, "detail": "rclone about succeeded"}
    stderr = (completed.stderr or completed.stdout or "").strip()
    error_class = classify_error(stderr)
    return {
        "status": "failed",
        "error_class": error_class,
        "detail": f"rclone about failed ({error_class}, exit {completed.returncode})",
    }


_ACCOUNT_EXPIRY_KEYS = ("expires_at", "expiresAt", "expiry", "token_expires_at", "tokenExpiry")
_ACCOUNT_RECONNECT_KEYS = ('_needsReconnect', 'needs_reconnect', 'needsReconnect', 'reconnect_required')


def probe_account(row: sqlite3.Row, *, now: datetime | None = None) -> dict:
    """Classify one account's stored token lifetime without contacting a provider."""
    now = now or _now()
    try:
        config = json.loads(row["config_json"] or "{}")
    except (TypeError, ValueError):
        config = {}
    if not isinstance(config, dict):
        config = {}
    state = config.get('_nativeCredentialState')
    if state == 'reconnect_required' or any(config.get(key) for key in _ACCOUNT_RECONNECT_KEYS):
        return {'status': 'failed', 'error_class': 'auth', 'expires_at': None,
                'detail': 'account is flagged for reconnect'}
    # This is a stored deadline check, not proof of identity or publish access.
    # Never need to decrypt credentials to determine that rotation is configured.
    platform = row['platform'] if 'platform' in row.keys() else None
    renewable = platform in ('twitter', 'youtube', 'tiktok') and bool(
        config.get('refreshToken') or config.get('refreshTokenEnv'))
    access = None
    if config.get('accessTokenExpiryMode') != 'never':
        access = _parse_datetime(config.get('accessTokenExpiresAt'))
        if 'accessTokenExpiresAt' not in config:
            access = next((t for key in _ACCOUNT_EXPIRY_KEYS if (t := _parse_datetime(config.get(key)))), None)
    deadlines = [('refresh token', 'refreshTokenExpiresAt'), ('data access', 'dataAccessExpiresAt'),
                 ('Meta user data access', 'metaUserDataAccessExpiresAt')]
    if config.get('metaTokenExpiryMode') != 'never':
        deadlines.append(('Meta user token', 'metaUserAccessTokenExpiresAt'))
    hard = [(t, name) for name, key in deadlines if (t := _parse_datetime(config.get(key)))]
    if access and not renewable:
        hard.append((access, 'access token'))
    deadline, name = min(hard, default=(None, None))
    earliest = min((t for t in (access, deadline) if t), default=None)
    if deadline and deadline <= now:
        return {'status': 'failed', 'error_class': 'auth', 'expires_at': deadline,
                'detail': f'{name} expired at {_iso(deadline)}Z'}
    if state == 'configuration_required':
        return {'status': 'failed', 'error_class': 'configuration', 'expires_at': earliest,
                'detail': 'check the native OAuth application configuration'}
    if access and access <= now:
        return {'status': 'warning', 'error_class': 'renewal', 'expires_at': access,
                'detail': 'access expired; check automatic renewal in Accounts'}
    if deadline and deadline - now <= EXPIRY_WARNING:
        return {'status': 'warning', 'error_class': 'expiry', 'expires_at': deadline,
                'detail': f'{name} expires in {(deadline - now).total_seconds() / 3600:.1f}h'}
    if state == 'warning' or config.get('_maintenanceFailures') or config.get('_tokenSelfCheckFailures'):
        return {'status': 'warning', 'error_class': 'renewal', 'expires_at': earliest,
                'detail': 'last credential check was inconclusive; check renewal status in Accounts'}
    if not earliest or (not access and config.get('accessTokenExpiryMode') != 'never'):
        return {'status': 'unknown', 'error_class': None, 'expires_at': earliest,
                'detail': 'no known access token expiry; validity not inferred'}
    return {'status': 'ok', 'error_class': None, 'expires_at': earliest,
            'detail': f'next stored deadline {_iso(earliest)}Z; not a live grant check'}


# ------------------------------------------------------------------ persistence

def _previous(conn: sqlite3.Connection, scope: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM credential_probes WHERE scope_key=?", (scope,)).fetchone()


def _persist(conn: sqlite3.Connection, scope: str, kind: str, result: dict,
             now: datetime) -> sqlite3.Row | None:
    before = _previous(conn, scope)
    conn.execute(
        """
        INSERT INTO credential_probes
            (scope_key, kind, status, checked_at, expires_at, error_class, detail, alert_state)
        VALUES (?,?,?,?,?,?,?,?)
        ON CONFLICT(scope_key) DO UPDATE SET
            kind=excluded.kind, status=excluded.status, checked_at=excluded.checked_at,
            expires_at=excluded.expires_at, error_class=excluded.error_class,
            detail=excluded.detail, alert_state=excluded.alert_state
        """,
        (
            scope, kind, result["status"], _iso(now),
            _iso(result["expires_at"]) if result.get("expires_at") else None,
            result.get("error_class"), str(result.get("detail") or "")[:300], result["status"],
        ),
    )
    return before


def _send_alert(subject: str, body: str) -> None:
    try:
        from myUtils import ops_alerts
        ops_alerts.send_ops_alert(subject=subject, body=body)
    except Exception as exc:  # noqa: BLE001 - alerting must never break a probe
        _log.warning('credential canary: alert could not be sent: %s', type(exc).__name__)


def run_sweep(
    db_path: Path | str = DEFAULT_DB,
    *,
    interval: int = SWEEP_INTERVAL_SECONDS,
    force: bool = False,
    runner: Callable[[list[str], float], subprocess.CompletedProcess] | None = None,
    alert: Callable[[str, str], None] | None = None,
    now: datetime | None = None,
    config_path: Path | str | None = None,
) -> dict:
    """Probe every credential the queue depends on and alert on transitions.

    The sweep throttles itself through ``ops_state`` so it can be called from
    both the worker loop and the 15-minute monitor without probing twice.
    """
    now = now or _now()
    alert = alert or _send_alert
    db_path = Path(db_path)
    ensure_schema(db_path)
    conn = _connect(db_path)
    transitions: list[dict] = []
    checked = 0
    try:
        # Atomically reserve this interval across the worker and monitor.
        # Release SQLite before rclone, provider calls or notifications.
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            last = _parse_datetime(_state_get(conn, STATE_KEY))
            if not force and last is not None and timedelta(0) <= now - last < timedelta(seconds=interval):
                return {'skipped': True, 'checked': 0, 'transitions': []}
            _state_set(conn, STATE_KEY, _iso(now), now)

        config_path = Path(config_path or os.environ.get("RCLONE_CONFIG") or DEFAULT_RCLONE_CONFIG)
        remotes = [r for r in inspect_rclone_config(config_path) if r["type"] == "drive"]
        for remote in remotes[:1]:
            scope = f"rclone:{remote['remote']}"
            result = probe_drive(config_path, remote["remote"], runner=runner)
            if remote["custom_client"] and result["status"] == "ok":
                result = {
                    "status": "warning",
                    "error_class": "unverified_client",
                    "detail": ("custom OAuth client: if it is a Testing client its refresh "
                               "token dies in ~7 days; rclone cannot verify which"),
                }
            before = _persist(conn, scope, "drive", result, now)
            checked += 1
            if before is None or before["status"] != result["status"]:
                transitions.append({"scope": scope, "from": before["status"] if before else None,
                                    "to": result["status"], "detail": result.get("detail")})
                if result["status"] == "failed":
                    alert(
                        f"[SAU] Drive credential failed ({result['error_class']}) — publishing will stop",
                        f"Scope: {scope}\nChecked: {_iso(now)}Z\n"
                        f"Class: {result['error_class']}\nDetail: {result['detail']}\n\n"
                        "Every target that needs this media will be deferred before any provider "
                        "call. Replace the credential (a Production-status OAuth client, or "
                        "rclone's built-in client) and re-run the canary.",
                    )
                elif result["status"] == "warning":
                    alert(
                        f"[SAU] Drive credential is unverified ({result['error_class']})",
                        f"Scope: {scope}\nChecked: {_iso(now)}Z\nDetail: {result['detail']}\n\n"
                        "A Testing-status OAuth client loses its refresh token in about 7 days. "
                        "This is the cause of both the Nov-26 and Dec-3 outages.",
                    )
                elif result["status"] == "ok" and before is not None and before["status"] == "failed":
                    alert("[SAU] Drive credential recovered",
                          f"Scope: {scope}\nDetail: {result['detail']}")

        fields = {r[1] for r in conn.execute('PRAGMA table_info(accounts)')}
        mode = 'auth_type' if 'auth_type' in fields else 'NULL AS auth_type'
        accounts = conn.execute(f'SELECT id, platform, {mode}, config_json FROM accounts WHERE enabled=1 ORDER BY id').fetchall()
        for account in accounts:
            scope = f"account:{account['id']}"
            result = probe_account(account, now=now)
            if result['status'] == 'unknown' and account['auth_type'] != 'oauth' and _previous(conn, scope) is None:
                continue
            before = _persist(conn, scope, str(account["platform"]), result, now)
            checked += 1
            if before is not None and before['status'] == result['status'] and before['error_class'] == result['error_class']:
                continue
            transitions.append({"scope": scope, "from": before["status"] if before else None,
                                "to": result["status"], "detail": result.get("detail")})
            if result['status'] in ('failed', 'warning'):
                category = result['error_class']
                title = {'renewal': 'renewal needs attention', 'configuration': 'configuration required',
                         'expiry': 'credential expires soon', 'auth': 'credential failed'}[category]
                alert(f"[SAU] {account['platform']} account {account['id']} {title}",
                      f"Scope: {scope}\nDetail: {result['detail']}\nCheck the native connection in Accounts.")
        return {"skipped": False, "checked": checked, "transitions": transitions}
    finally:
        conn.close()


def status_rows(db_path: Path | str = DEFAULT_DB) -> list[dict]:
    path = Path(db_path)
    if not path.is_file():
        return []
    try:
        conn = _connect(path, read_only=True)
    except sqlite3.Error:
        return []
    try:
        rows = conn.execute(
            "SELECT scope_key, kind, status, checked_at, expires_at, error_class, detail "
            "FROM credential_probes WHERE scope_key NOT LIKE 'account:%' OR EXISTS "
            "(SELECT 1 FROM accounts WHERE enabled=1 AND id=CAST(substr(scope_key,9) AS INTEGER)) "
            "ORDER BY status <> 'ok' DESC, kind, scope_key"
        ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        conn.close()
    return [dict(row) for row in rows]


def problems(db_path: Path | str = DEFAULT_DB) -> list[str]:
    """Short, bounded strings for the pipeline monitor."""
    out = []
    for row in status_rows(db_path):
        if row["status"] != "failed":
            continue
        label = row["error_class"] or row["status"]
        out.append(f"{row['scope_key']}: {row['status']} ({label}) — {row['detail']}"[:300])
    return out[:6]


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Probe the credentials publishing depends on")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--config", type=Path, default=None)
    parser.add_argument("--sweep", action="store_true", help="run a probe now (respecting the throttle)")
    parser.add_argument("--force", action="store_true", help="ignore the throttle")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.sweep:
        result = run_sweep(args.db, force=args.force, config_path=args.config)
        print(json.dumps(result, indent=2))
        return 0 if not any(t["to"] == "failed" for t in result.get("transitions", [])) else 1
    rows = status_rows(args.db)
    if args.json:
        print(json.dumps(rows, indent=2))
    else:
        for row in rows:
            print(f"{row['scope_key']:<70} {row['status']:<8} {row['checked_at']}  "
                  f"{(row['error_class'] or '')}: {(row['detail'] or '')[:100]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
