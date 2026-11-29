"""Daily publish-schedule digest.

Once a day an operator wants a single short summary of everything the publish
queue still has scheduled for *today* — not a sprawling dashboard, just the
destinations, accounts, status and times, with a link to act on. This module
builds that summary from the ``publish_job_targets`` / ``publish_jobs`` tables
and delivers it through :func:`myUtils.ops_alerts.send_ops_alert`, so it lands
on whichever channel (Telegram / webhook / SMTP) the operator already
configured for alerts.

Two windows
-----------
``today`` (default)
    What is due today, exactly as before. The crontab entry that exists today
    (``python -m myUtils.publish_digest``) keeps producing this.
``t1``
    The day-ahead notice: what is due **tomorrow** in Asia/Shanghai. Publishing
    stays automatic, so the message is written to be read as *"this goes out
    unless you object"* — every listed target carries a deep link into the
    publish centre so objecting is one tap, not a hunt. A second, later cron
    entry runs ``--window t1``; the two windows never contend for the same slot.

Design notes
------------
* **Asia/Shanghai local day.** ``schedule_at`` is stored as a tz-naive UTC ISO
  string (see ``jobs._now_iso`` / ``publish_orchestrator``), but operators think
  in their own wall clock. The digest window is the Asia/Shanghai calendar day,
  so it contains everything from 00:00 to 23:59 in UTC+8. The offset is fixed
  (China has had no DST since 1991), which keeps the window deterministic and
  free of a system tzdata dependency. The ``t1`` window is that same day shifted
  by exactly one calendar day.
* **Pending/retrying only.** Succeeded, failed and cancelled targets are
  history, not schedule; they are excluded.
* **Grouped by campaign media group.** A campaign fans out into one job per
  platform/post, all sharing a ``media_group_id``. When a target's payload
  carries a ``campaignId`` we resolve it to the campaign's media group and fold
  every target of that group into a single entry. Legacy jobs without a
  campaign id are grouped per job.
* **Links only from a configured origin.** ``SAU_PUBLIC_APP_URL`` (or the CLI's
  ``--app-url``) wins, falling back to the app's own ``SAU_PUBLIC_BASE_URL``. A
  guessed hostname reads as a working link and silently sends the operator
  nowhere, so when neither is configured the digest simply omits the links (the
  ``t1`` body then contains no URL at all, rather than a relative one that would
  resolve against the alert client).
* **At most one send per window per local day.** A small ``publish_digest_log``
  table with ``UNIQUE(local_date)`` plus a ``BEGIN IMMEDIATE`` reservation
  transaction makes concurrent invocations (cron overlap, a manual run next to
  the scheduled one) safe: exactly one caller wins the reservation and sends.
  The reservation is only marked *sent* after the sender reports success; a
  failure or a false return releases it so the next run can retry.
* **Window namespacing without a migration.** The log row key stays the single
  ``local_date`` column, so no ``ALTER TABLE`` is needed on existing databases.
  Rather than adding a ``window`` column with a composite unique, the key is
  prefixed for non-default windows: the ``today`` digest keeps the bare
  ``YYYY-MM-DD`` it has always written, and ``t1`` writes ``t1:YYYY-MM-DD``.
  ``UNIQUE(local_date)`` therefore still enforces one row per (window, day),
  the two windows cannot collide, and every pre-existing row keeps its meaning
  (a bare date *is* the today window) —
  :func:`parse_reservation_key` reads both shapes.

There is intentionally no built-in scheduler: run ``python -m
myUtils.publish_digest`` from whatever timer the operator already uses. Docs and
cron wiring are out of scope for this module.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterator
from urllib.parse import quote

from myUtils import jobs as job_runtime
from myUtils import ops_alerts

# A Drive search link is the same "open the asset" affordance the queue uses for
# archived media (sau_backend._entity_media_item), so the digest and the app
# point an operator at the same place without exposing the storage layout.
_DRIVE_SEARCH = "https://drive.google.com/drive/search?q="

# Asia/Shanghai is a fixed UTC+8 offset (no DST since 1991). Using a fixed
# offset keeps the day window deterministic and avoids depending on the host
# tzdata database.
SHANGHAI_TZ = timezone(timedelta(hours=8), "Asia/Shanghai")

DIGEST_TABLE = "publish_digest_log"

# Reservation states for a local date.
STATE_SENDING = "sending"
STATE_SENT = "sent"
STATE_FAILED = "failed"

# Digest windows. ``today`` is the historical (and default) behaviour; ``t1`` is
# the day-ahead notice for tomorrow.
WINDOW_TODAY = "today"
WINDOW_T1 = "t1"
WINDOWS = (WINDOW_TODAY, WINDOW_T1)

# Only these target states are still "scheduled".
SCHEDULED_TARGET_STATUSES = (job_runtime.TARGET_PENDING, job_runtime.TARGET_RETRYING)

# SPA route fragments (hash history). ``entity=media-group:<id>`` identifies the
# shared media of a campaign; ``job=<id>`` is the per-job fallback for legacy
# jobs that never had a campaign.
_MEDIA_GROUP_ROUTE = "#/publish/queue?entity=mg-{ident}"
_JOB_ROUTE = "#/publish/queue?job={ident}"

# Day-ahead notices link straight at the target being announced: the operator's
# only action is "object", so the link has to land on the thing they may object
# to. Kept as a single template so a route change is a one-line edit.
#
# The router uses createWebHashHistory() and has no server-side catch-all, so a
# path URL like "/publish-center?target=<id>" is a hard 404 - and the old
# "/publish-center" redirect dropped the query anyway, so even the SPA landed on
# the compose page with no target. Use the real hash route, alongside
# _MEDIA_GROUP_ROUTE/_JOB_ROUTE above.
_T1_TARGET_ROUTE = "#/publish/compose?target={ident}"

_CREATE_TABLE_SQL = f"""
CREATE TABLE IF NOT EXISTS {DIGEST_TABLE} (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    local_date TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL DEFAULT '{STATE_SENDING}',
    groups_count INTEGER NOT NULL DEFAULT 0,
    targets_count INTEGER NOT NULL DEFAULT 0,
    subject TEXT,
    body TEXT,
    last_error TEXT,
    reserved_at DATETIME,
    sent_at DATETIME
)
"""


# --------------------------------------------------------------------------- #
# plumbing
# --------------------------------------------------------------------------- #


def _resolve_db_path(db_path: Path | str | None) -> Path:
    """Resolve the DB path lazily.

    Explicit argument wins, then ``SAU_DB_PATH`` (matching the CLI/migration
    convention), then the shared app default (``jobs.DB_PATH``, which tests can
    rebind via monkeypatch).
    """

    if db_path is not None:
        return Path(db_path)
    env = str(os.environ.get("SAU_DB_PATH", "") or "").strip()
    if env:
        return Path(env)
    return job_runtime.DB_PATH


@contextmanager
def _connect(db_path: Path | str | None = None) -> Iterator[sqlite3.Connection]:
    resolved = _resolve_db_path(db_path)
    resolved.parent.mkdir(parents=True, exist_ok=True)
    # isolation_level=None gives us explicit transaction control (BEGIN
    # IMMEDIATE / COMMIT) instead of sqlite3's implicit DML transactions.
    conn = sqlite3.connect(resolved, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def _now_iso() -> str:
    return datetime.now(tz=timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds")


def _ensure_table(conn: sqlite3.Connection) -> None:
    conn.execute(_CREATE_TABLE_SQL)


def _to_local_date(now: datetime | None) -> date:
    """Return the Asia/Shanghai calendar date for ``now``.

    ``now`` is interpreted as UTC when naive (the project's canonical shape);
    ``None`` means "right now".
    """

    if now is None:
        moment = datetime.now(tz=timezone.utc)
    elif now.tzinfo is None:
        moment = now.replace(tzinfo=timezone.utc)
    else:
        moment = now
    return moment.astimezone(SHANGHAI_TZ).date()


def _normalise_window(window: str | None) -> str:
    """Validate a window name, so a typo fails loudly instead of silently
    falling back to ``today`` and announcing the wrong day."""

    text = str(window or "").strip().lower()
    if text not in WINDOWS:
        raise ValueError(
            f"unknown digest window {window!r}; expected one of {', '.join(WINDOWS)}"
        )
    return text


def _window_date(window: str, now: datetime | None) -> date:
    """The Shanghai calendar day a window is *about*.

    ``today`` → the local day of ``now``; ``t1`` → the day after it.
    """

    local_day = _to_local_date(now)
    return local_day + timedelta(days=1) if window == WINDOW_T1 else local_day


def _reservation_key(window: str, local_date: date) -> str:
    """The ``publish_digest_log.local_date`` value for one (window, day).

    The default window keeps the historical bare ``YYYY-MM-DD`` so existing rows
    stay readable and the pre-existing ``today`` behaviour is byte-identical;
    every other window is prefixed (``t1:YYYY-MM-DD``) so ``UNIQUE(local_date)``
    keeps meaning "one send per window per day" without a schema change.
    """

    day = local_date.isoformat()
    return day if window == WINDOW_TODAY else f"{window}:{day}"


def parse_reservation_key(key: str) -> tuple[str, date]:
    """Inverse of :func:`_reservation_key`, tolerating every row shape.

    A bare ``YYYY-MM-DD`` is the ``today`` window (that is what every row written
    before the T-1 window existed means); ``<window>:YYYY-MM-DD`` names its
    window explicitly.
    """

    text = str(key or "").strip()
    if not text:
        raise ValueError("empty digest reservation key")
    window, sep, day = text.partition(":")
    if not sep:
        return WINDOW_TODAY, date.fromisoformat(text)
    return _normalise_window(window), date.fromisoformat(day)


def _parse_schedule(value: object) -> datetime | None:
    """Parse a stored ``schedule_at`` into an aware UTC datetime.

    Accepts the canonical tz-naive UTC ISO shape plus offset-aware values
    (``Z`` / ``+08:00``) the legacy file-scheduling path produced. Non-ISO
    legacy values return ``None`` — they cannot be placed in a day window.
    """

    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _app_base(app_url: str | None) -> str:
    """The configured public origin, or ``""`` — never an invented domain.

    ``SAU_PUBLIC_APP_URL`` if set, else ``SAU_PUBLIC_BASE_URL`` (the app's own
    public origin); see :func:`myUtils.ops_alerts.public_app_origin`.
    """

    return ops_alerts.public_app_origin(app_url)


def _deep_link(base: str, kind: str, ident: object) -> str | None:
    if not base:
        return None
    fragment = (
        _MEDIA_GROUP_ROUTE.format(ident=ident)
        if kind == "media-group"
        else _JOB_ROUTE.format(ident=ident)
    )
    return f"{base}/{fragment}"


def _target_link(base: str, target_id: object) -> str | None:
    """Deep link straight at one scheduled target, or ``None`` without an origin."""

    if not base:
        return None
    # ``base`` carries no trailing slash and already includes the scheme and
    # host; compose exactly like _link() so the route fragment joins with "/".
    fragment = _T1_TARGET_ROUTE.format(ident=quote(str(target_id), safe=""))
    return f"{base}/{fragment}"


# --------------------------------------------------------------------------- #
# digest construction
# --------------------------------------------------------------------------- #


def _load_campaigns(conn: sqlite3.Connection, campaign_ids: set[int]) -> dict[int, dict]:
    if not campaign_ids:
        return {}
    placeholders = ",".join("?" * len(campaign_ids))
    rows = conn.execute(
        f"""
        SELECT c.id AS id, c.media_group_id AS media_group_id,
               mg.name AS media_group_name
        FROM campaigns c
        LEFT JOIN media_groups mg ON mg.id = c.media_group_id
        WHERE c.id IN ({placeholders})
        """,
        sorted(campaign_ids),
    ).fetchall()
    return {
        int(row["id"]): {
            "media_group_id": row["media_group_id"],
            "media_group_name": row["media_group_name"],
        }
        for row in rows
    }


def _load_group_assets(conn: sqlite3.Connection, media_group_ids: set[int]) -> dict[int, dict]:
    """One representative asset per media group, for the digest's asset link.

    Prefers a public CDN URL (``storage_cdn_url``); otherwise falls back to a
    Drive *search* link built from the filename, exactly like the queue UI. Never
    exposes a storage key or the local path.
    """

    if not media_group_ids:
        return {}
    placeholders = ",".join("?" * len(media_group_ids))
    try:
        rows = conn.execute(
            f"""
            SELECT mgi.media_group_id AS media_group_id,
                   fr.filename AS filename,
                   fr.storage_cdn_url AS cdn_url
            FROM media_group_items mgi
            JOIN file_records fr ON fr.id = mgi.file_record_id
            WHERE mgi.media_group_id IN ({placeholders})
            ORDER BY mgi.media_group_id ASC,
                     (mgi.role = 'video') DESC,
                     mgi.sort_order ASC,
                     mgi.id ASC
            """,
            sorted(media_group_ids),
        ).fetchall()
    except sqlite3.OperationalError:
        # A minimal/legacy schema without the media tables still gets a digest,
        # just without the asset link.
        return {}
    assets: dict[int, dict] = {}
    for row in rows:
        mgid = int(row["media_group_id"])
        if mgid in assets:
            continue  # first row per group is the representative
        filename = str(row["filename"] or "").strip()
        cdn = str(row["cdn_url"] or "").strip()
        if cdn.startswith("http"):
            url = cdn
        elif filename:
            url = _DRIVE_SEARCH + quote(filename)
        else:
            url = None
        assets[mgid] = {"name": filename or None, "url": url}
    return assets


def _campaign_id_from_payload(payload_text: object) -> int | None:
    try:
        payload = json.loads(payload_text) if payload_text else {}
    except (json.JSONDecodeError, TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    raw = payload.get("campaignId")
    if raw is None or raw == "":
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _collect_groups(
    local_date: date,
    *,
    db_path: Path | str | None = None,
    base: str = "",
) -> tuple[list[dict], list[str], int]:
    """Fold everything scheduled for ``local_date`` into display groups.

    Pure read: it never sends anything and never touches the reservation table,
    which makes it the natural preview path for the CLI's ``--dry-run``. Returns
    ``(groups, platforms, target_count)`` with the groups ordered by first
    scheduled time.
    """

    with _connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        placeholders = ",".join("?" * len(SCHEDULED_TARGET_STATUSES))
        rows = conn.execute(
            f"""
            SELECT t.id AS target_id, t.job_id AS job_id,
                   t.account_ref AS account_ref, t.file_ref AS file_ref,
                   t.schedule_at AS schedule_at, t.status AS status,
                   j.platform AS platform, j.payload_json AS payload_json
            FROM publish_job_targets t
            JOIN publish_jobs j ON j.id = t.job_id
            WHERE t.schedule_at IS NOT NULL AND t.schedule_at != ''
              AND t.status IN ({placeholders})
            ORDER BY t.schedule_at ASC, t.id ASC
            """,
            SCHEDULED_TARGET_STATUSES,
        ).fetchall()

        parsed_rows: list[dict] = []
        campaign_ids: set[int] = set()
        for row in rows:
            when = _parse_schedule(row["schedule_at"])
            if when is None:
                continue
            if when.astimezone(SHANGHAI_TZ).date() != local_date:
                continue
            campaign_id = _campaign_id_from_payload(row["payload_json"])
            if campaign_id is not None:
                campaign_ids.add(campaign_id)
            parsed_rows.append(
                {
                    "target_id": int(row["target_id"]),
                    "job_id": int(row["job_id"]),
                    "account_ref": str(row["account_ref"]),
                    "status": str(row["status"]),
                    "platform": str(row["platform"]),
                    "campaign_id": campaign_id,
                    "when_utc": when,
                    "when_local": when.astimezone(SHANGHAI_TZ),
                }
            )

        campaigns = _load_campaigns(conn, campaign_ids)

    groups: dict[tuple[str, object], dict] = {}
    for item in parsed_rows:
        kind = "job"
        ident: object = item["job_id"]
        label = f"job #{item['job_id']}"
        campaign_id = item["campaign_id"]
        if campaign_id is not None:
            campaign = campaigns.get(campaign_id)
            media_group_id = campaign["media_group_id"] if campaign else None
            if media_group_id is not None:
                kind = "media-group"
                ident = int(media_group_id)
                name = campaign.get("media_group_name") if campaign else None
                label = name or f"media group #{media_group_id}"

        key = (kind, ident)
        group = groups.get(key)
        if group is None:
            group = {
                "key": f"{kind}:{ident}",
                "kind": kind,
                "id": ident,
                "label": label,
                "url": _deep_link(base, kind, ident),
                "targets": [],
            }
            groups[key] = group
        group["targets"].append(item)

    ordered_groups = sorted(
        groups.values(), key=lambda g: (g["targets"][0]["when_utc"], g["key"])
    )

    mg_ids = {
        int(g["id"])
        for g in ordered_groups
        if g["kind"] == "media-group" and g["id"] is not None
    }
    if mg_ids:
        with _connect(db_path) as conn:
            assets = _load_group_assets(conn, mg_ids)
        for group in ordered_groups:
            if group["kind"] == "media-group" and group["id"] is not None:
                group["asset"] = assets.get(int(group["id"]))

    platforms: set[str] = set()
    target_count = 0
    for group in ordered_groups:
        group["platforms"] = sorted({t["platform"] for t in group["targets"]})
        platforms.update(group["platforms"])
        target_count += len(group["targets"])

    return ordered_groups, sorted(platforms), target_count


def build_digest(
    local_date: date,
    *,
    db_path: Path | str | None = None,
    app_url: str | None = None,
    window: str = WINDOW_TODAY,
) -> dict:
    """Build the digest subject/body and grouping summary for ``local_date``.

    ``window`` selects the wording and the link shape, not the day: the caller
    passes the day the window is *about* (see :func:`_window_date`). The default
    ``today`` render is the historical one, unchanged.
    """

    window = _normalise_window(window)
    base = _app_base(app_url)

    ordered_groups, platform_list, target_count = _collect_groups(
        local_date, db_path=db_path, base=base
    )
    group_count = len(ordered_groups)

    if window == WINDOW_T1:
        # The day-ahead notice is about *acting* on a specific target, so each
        # target carries its own link and the group header points at the first
        # one rather than at the queue (the queue hides the individual entry).
        for group in ordered_groups:
            for target in group["targets"]:
                target["url"] = _target_link(base, target["target_id"])
            group["url"] = group["targets"][0]["url"] if group["targets"] else None
        subject, body = _render_t1(
            local_date, ordered_groups, group_count, target_count, platform_list
        )
    else:
        subject, body = _render(
            local_date, ordered_groups, group_count, target_count, platform_list
        )

    return {
        "window": window,
        "local_date": local_date.isoformat(),
        "reservation_key": _reservation_key(window, local_date),
        "group_count": group_count,
        "target_count": target_count,
        "platforms": platform_list,
        "groups": ordered_groups,
        "subject": subject,
        "body": body,
    }


def build_daily_digest(
    local_date: date,
    *,
    db_path: Path | str | None = None,
    app_url: str | None = None,
) -> dict:
    """Build the digest for ``local_date`` (the historical ``today`` window).

    Kept as its own name because it is the entry point existing callers and
    tests already use.
    """

    return build_digest(
        local_date, db_path=db_path, app_url=app_url, window=WINDOW_TODAY
    )


def build_t1_digest(
    target_date: date,
    *,
    db_path: Path | str | None = None,
    app_url: str | None = None,
) -> dict:
    """Build the day-ahead notice for ``target_date`` (the day posts are due)."""

    return build_digest(target_date, db_path=db_path, app_url=app_url, window=WINDOW_T1)


def _render(
    local_date: date,
    groups: list[dict],
    group_count: int,
    target_count: int,
    platforms: list[str],
) -> tuple[str, str]:
    day = local_date.isoformat()
    if group_count == 0:
        subject = f"[SAU] Publish schedule {day} — nothing scheduled"
        body = (
            f"Daily publish schedule for {day} (Asia/Shanghai)\n\n"
            "No publishes scheduled for today."
        )
        return subject, body

    plural = "s" if group_count != 1 else ""
    subject = (
        f"[SAU] Publish schedule {day} — "
        f"{group_count} group{plural} · {target_count} target{'' if target_count == 1 else 's'}"
    )

    lines = [
        f"Daily publish schedule for {day} (Asia/Shanghai)",
        "",
        f"{group_count} group{plural} · {target_count} target"
        f"{'' if target_count == 1 else 's'} · {len(platforms)} platform"
        f"{'' if len(platforms) == 1 else 's'}",
    ]
    for group in groups:
        lines.append("")
        lines.append(
            f"[{group['key']}] {group['label']} ({', '.join(group['platforms'])})"
        )
        for target in group["targets"]:
            lines.append(
                f"  - {target['when_local'].strftime('%H:%M')} · {target['platform']}"
                f" · {target['account_ref']} · {target['status']}"
            )
        asset = group.get("asset") or {}
        if asset.get("url"):
            lines.append(f"  asset: {asset.get('name') or 'asset'}")
            lines.append(f"         {asset['url']}")
        if group["url"]:
            lines.append(f"  edit:  {group['url']}")
    return subject, "\n".join(lines)


def _render_t1(
    target_date: date,
    groups: list[dict],
    group_count: int,
    target_count: int,
    platforms: list[str],
) -> tuple[str, str]:
    """The day-ahead wording: "this goes out, object if you disagree".

    Kept separate from :func:`_render` so the ``today`` text is untouched by the
    T-1 feature.
    """

    day = target_date.isoformat()
    if group_count == 0:
        subject = f"SAU: nothing scheduled for {day} (auto-publish unless you object)"
        body = (
            f"Publish schedule for {day} (Asia/Shanghai) — day-ahead notice\n\n"
            f"No publishes scheduled for {day}."
        )
        return subject, body

    plural = "s" if group_count != 1 else ""
    subject = (
        f"SAU: {target_count} post{'' if target_count == 1 else 's'} "
        f"scheduled for {day} (auto-publish unless you object)"
    )

    lines = [
        f"Publish schedule for {day} (Asia/Shanghai) — due tomorrow",
        "These publish automatically. Open a link only if you want to change or stop one.",
        "",
        f"{group_count} group{plural} · {target_count} post{'' if target_count == 1 else 's'}"
        f" · {len(platforms)} platform{'' if len(platforms) == 1 else 's'}",
    ]
    for group in groups:
        lines.append("")
        lines.append(
            f"[{group['key']}] {group['label']} ({', '.join(group['platforms'])})"
        )
        for target in group["targets"]:
            lines.append(
                f"  - {target['when_local'].strftime('%H:%M')} · {target['platform']}"
                f" · {target['account_ref']} · {target['status']}"
            )
            if target.get("url"):
                lines.append(f"    open:  {target['url']}")
    return subject, "\n".join(lines)


# --------------------------------------------------------------------------- #
# send + idempotence
# --------------------------------------------------------------------------- #


def _default_sender(*, subject: str, body: str) -> bool:
    return bool(ops_alerts.send_ops_alert(subject=subject, body=body))


def _reserve(conn: sqlite3.Connection, local_date: str, *, stale_after_seconds: int = 900) -> bool:
    """Claim the send slot for one reservation key; reclaim a stale one.

    ``local_date`` is the namespaced key from :func:`_reservation_key`, not a
    bare date: ``UNIQUE(local_date)`` then separates the windows.
    """


    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            f"SELECT status FROM {DIGEST_TABLE} WHERE local_date = ?", (local_date,)
        ).fetchone()
        if row is not None:
            reserved_row = conn.execute(
                f"SELECT reserved_at FROM {DIGEST_TABLE} WHERE local_date = ?", (local_date,)
            ).fetchone()
            reserved_at = _parse_schedule(reserved_row["reserved_at"] if reserved_row else None)
            reservation_is_stale = (
                reserved_at is None
                or (datetime.now(timezone.utc) - reserved_at).total_seconds() > stale_after_seconds
            )
            if row["status"] == STATE_SENT or (row["status"] == STATE_SENDING and not reservation_is_stale):
                conn.execute("COMMIT")
                return False
            conn.execute(
                f"UPDATE {DIGEST_TABLE} SET status = ?, last_error = NULL, "
                f"reserved_at = ? WHERE local_date = ?",
                (STATE_SENDING, _now_iso(), local_date),
            )
        else:
            conn.execute(
                f"INSERT INTO {DIGEST_TABLE} (local_date, status, reserved_at) "
                f"VALUES (?, ?, ?)",
                (local_date, STATE_SENDING, _now_iso()),
            )
        conn.execute("COMMIT")
        return True
    except Exception:
        conn.execute("ROLLBACK")
        raise


def _mark_sent(conn: sqlite3.Connection, local_date: str, digest: dict) -> None:
    conn.execute(
        f"UPDATE {DIGEST_TABLE} SET status = ?, sent_at = ?, groups_count = ?, "
        f"targets_count = ?, subject = ?, body = ?, last_error = NULL "
        f"WHERE local_date = ?",
        (
            STATE_SENT,
            _now_iso(),
            digest["group_count"],
            digest["target_count"],
            digest["subject"],
            digest["body"],
            local_date,
        ),
    )


def _release(conn: sqlite3.Connection, local_date: str, error: str) -> None:
    """Release the reservation so a later run can retry this digest."""

    conn.execute(
        f"UPDATE {DIGEST_TABLE} SET status = ?, last_error = ? WHERE local_date = ?",
        (STATE_FAILED, error[:2000], local_date),
    )


def send_daily_digest(
    now: datetime | None = None,
    db_path: Path | str | None = None,
    sender: Callable[..., bool] | None = None,
    app_url: str | None = None,
    window: str = WINDOW_TODAY,
) -> dict:
    """Send one schedule digest, at most once per window per Shanghai day.

    Args:
        now: Moment used to pick the local day (naive values are treated as
            UTC). Defaults to the current time.
        db_path: SQLite path; falls back to ``SAU_DB_PATH`` then ``jobs.DB_PATH``.
        sender: Callable ``sender(subject=..., body=...) -> truthy``. Defaults to
            :func:`myUtils.ops_alerts.send_ops_alert`. Injecting one keeps the
            function unit-testable without any alert channel configured.
        app_url: Overrides ``SAU_PUBLIC_APP_URL`` for building links. When both
            are empty the digest carries no links.
        window: ``today`` (default) for what is due today, ``t1`` for the
            day-ahead notice about tomorrow. Each window has its own once-per-day
            reservation, so running both never suppresses the other.

    Returns:
        A dict with ``status`` (``sent`` / ``skipped`` / ``failed``), ``reason``,
        ``window``, ``local_date`` (the day the digest is about),
        ``reservation_key``, ``group_count``, ``target_count``, ``platforms`` and
        ``sent`` — deliberately plain so the CLI and operators can read it.
    """

    window = _normalise_window(window)
    target_date = _window_date(window, now)
    local_date = target_date.isoformat()
    reservation_key = _reservation_key(window, target_date)

    digest = build_digest(
        target_date, db_path=db_path, app_url=app_url, window=window
    )

    result_base = {
        "window": window,
        "local_date": local_date,
        "reservation_key": reservation_key,
        "group_count": digest["group_count"],
        "target_count": digest["target_count"],
        "platforms": digest["platforms"],
    }

    send = sender or _default_sender

    with _connect(db_path) as conn:
        _ensure_table(conn)
        if not _reserve(conn, reservation_key):
            return {
                **result_base,
                "status": "skipped",
                "sent": False,
                "reason": (
                    f"already sent or in progress for the {window} window on {local_date}"
                ),
            }

        try:
            delivered = bool(send(subject=digest["subject"], body=digest["body"]))
        except Exception as exc:  # noqa: BLE001 — release + report, never crash a timer
            _release(conn, reservation_key, f"sender raised: {exc!r}")
            return {
                **result_base,
                "status": "failed",
                "sent": False,
                "reason": f"sender raised: {exc!r}",
            }

        if not delivered:
            _release(conn, reservation_key, "sender returned false")
            return {
                **result_base,
                "status": "failed",
                "sent": False,
                "reason": "sender returned false",
            }

        _mark_sent(conn, reservation_key, digest)
        return {**result_base, "status": "sent", "sent": True, "reason": "delivered"}


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m myUtils.publish_digest",
        description=(
            "Send (or preview) the Asia/Shanghai publish-schedule digest. "
            "Run it from your own timer; this module does not schedule itself."
        ),
    )
    parser.add_argument("--db-path", default=None, help="SQLite DB (default: SAU_DB_PATH or the app DB)")
    parser.add_argument("--app-url", default=None, help="Public app origin override (default: SAU_PUBLIC_APP_URL, else SAU_PUBLIC_BASE_URL)")
    parser.add_argument(
        "--window",
        choices=WINDOWS,
        default=WINDOW_TODAY,
        help=(
            "Which schedule to digest: 'today' (default) or 't1' — the day-ahead "
            "notice for tomorrow's posts"
        ),
    )
    parser.add_argument("--dry-run", action="store_true", help="Build and print without sending")
    parser.add_argument(
        "--date",
        default=None,
        help="Date the digest is about, YYYY-MM-DD (dry-run preview)",
    )
    args = parser.parse_args(argv)

    if args.dry_run:
        preview_date = (
            date.fromisoformat(args.date)
            if args.date
            else _window_date(args.window, None)
        )
        digest = build_digest(
            preview_date, db_path=args.db_path, app_url=args.app_url, window=args.window
        )
        print(f"Subject: {digest['subject']}")
        print()
        print(digest["body"])
        return 0

    result = send_daily_digest(
        db_path=args.db_path, app_url=args.app_url, window=args.window
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["status"] in ("sent", "skipped") else 1


if __name__ == "__main__":  # pragma: no cover - exercised via subprocess/manual run
    sys.exit(main())
