"""Alert the operator when the publishing pipeline breaks, instead of waiting
for them to notice nothing was posted.

Runs from cron every 15 minutes and checks the things that have actually failed
silently on this box:

  * the app container / ``/healthz`` (deploys, OOM, bad image),
  * the offload-to-Drive run (a non-zero rc means media can no longer move out
    of the VPS, which eventually fills the disk),
  * publish targets that failed recently (grouped by error, so "platform
    disabled" is one line, not fifty),
  * campaigns stuck in ``needs_review`` (prep failed — nothing will publish),
  * work overdue after both its schedule and retry delay, not future posts,
  * blocked/manual-review targets, expired leases and overdue delivery polls,
  * publisher and inbox watcher heartbeats.

Every alert is deduplicated per signature for ``--cooldown`` seconds and sent
through :func:`myUtils.ops_alerts.send_ops_alert` (Telegram / webhook / SMTP).

    python -m myUtils.pipeline_monitor            # check + alert
    python -m myUtils.pipeline_monitor --status   # print, never alert
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from myUtils.publish_health import _date, publish_health_snapshot, safe_text, supply_inventory

REPO = Path(__file__).resolve().parent.parent
DEFAULT_DB = Path(os.environ.get("SAU_DB_PATH") or (REPO / "db" / "database.db"))
STATE_PATH = REPO / "logs" / "pipeline-monitor-state.json"
HEALTH_URL = os.environ.get("SAU_HEALTH_URL", "http://127.0.0.1:5409/readyz")
DISK_WARN_PCT = 75.0
DISK_CRIT_PCT = 85.0
WATCH_STALE_MIN = 20.0


def _load_dotenv() -> None:
    """Pick up SAU_ALERT_* from the repo .env when run outside the container.

    Cron runs this with the host interpreter, where ``env_file`` (docker
    compose) has not been applied, so without this every alert would silently
    no-op for "Telegram not configured".
    """
    env_file = REPO / ".env"
    try:
        lines = env_file.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key.startswith("SAU_ALERT_"):
            os.environ.setdefault(key, value.strip().strip('"').strip("'"))


def _now() -> datetime:
    return datetime.now(tz=timezone.utc).replace(tzinfo=None)


def _iso(value: datetime) -> str:
    return value.replace(microsecond=0).isoformat()


def _load_state() -> dict:
    try:
        state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        return state if isinstance(state, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save_state(state: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_name(f"{STATE_PATH.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STATE_PATH)


def _connect(db: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)
    conn.row_factory = sqlite3.Row
    return conn


def _check_healthz(timeout: float = 10.0) -> str | None:
    try:
        with urllib.request.urlopen(HEALTH_URL, timeout=timeout) as resp:
            if resp.status != 200:
                return f"HTTP {resp.status} from the application health endpoint"
    except Exception as exc:  # noqa: BLE001
        return safe_text(f"{type(exc).__name__}: {exc}")
    return None


def _check_failed_targets(conn: sqlite3.Connection, minutes: int) -> list[str]:
    cutoff = _iso(_now() - timedelta(minutes=minutes))
    conn.create_function("monitor_error", 1, lambda text: safe_text(text, 90))
    rows = conn.execute(
        "SELECT monitor_error(last_error) AS err, COUNT(*) AS n, MAX(finished_at) AS last "
        "FROM publish_job_targets WHERE status = 'failed' "
        "AND julianday(finished_at) >= julianday(?) AND julianday(finished_at) <= julianday(?) "
        "GROUP BY err ORDER BY n DESC LIMIT 6", (cutoff, _iso(_now())),
    ).fetchall()
    return [f"{r['n']}× {r['err']} (last {safe_text(r['last'], 40)})" for r in rows
            if "disabled by the operator" not in str(r["err"])]


def _check_needs_review(conn: sqlite3.Connection, hours: int) -> list[str]:
    cutoff = _iso(_now() - timedelta(hours=hours))
    rows = conn.execute(
        """
        SELECT id, profile_id, COALESCE(last_error, '') AS err,
               COALESCE(prepared_at, created_at) AS at
        FROM campaigns
        WHERE status = 'needs_review' AND julianday(COALESCE(prepared_at, created_at)) >= julianday(?)
        ORDER BY id DESC LIMIT 8
        """,
        (cutoff,),
    ).fetchall()
    return [f"campaign {r['id']} (profile {r['profile_id']}): {safe_text(r['err'], 90)}" for r in rows]


def _check_overdue(conn: sqlite3.Connection, overdue_min: int) -> list[str]:
    # Share eligibility/date handling with the API; old code ignored immediate
    # work and called retries overdue even while their durable backoff ran.
    db_path = Path(conn.execute("PRAGMA database_list").fetchone()[2])
    snapshot = publish_health_snapshot(db_path, stale_threshold_minutes=overdue_min)
    return _publishing_problems(snapshot).get("overdue", [])


def _check_disk(path: Path, *, warn_pct: float = DISK_WARN_PCT, crit_pct: float = DISK_CRIT_PCT) -> list[str]:
    """Warn before the disk fills: a full disk breaks publishing *silently*.

    On 2026-10-21 the box hit 99% (Docker build cache + service images) and
    nobody knew until an agent happened to look. It happened again on 2026-11-19
    and 2026-11-28: the worker logged ``database or disk is full`` (SQLITE_FULL)
    and the inbox watcher died with ``[Errno 28] No space left on device``, which
    stopped publishing for six days while this check - warning only from 85% -
    stayed quiet. Thresholds are therefore 75% warn / 85% critical.
    """
    try:
        if hasattr(os, "statvfs"):
            stats = os.statvfs(str(path))
            total = stats.f_blocks * stats.f_frsize
            free = stats.f_bavail * stats.f_frsize
        else:
            usage = shutil.disk_usage(path)
            total, free = usage.total, usage.free
    except OSError as exc:
        return [safe_text(f"cannot stat disk: {exc}")]
    if total <= 0:
        return []
    used_pct = 100.0 * (total - free) / total
    if used_pct >= crit_pct:
        return [f"disk {used_pct:.0f}% full ({free/1e9:.1f} GB free) — publishing will start failing"]
    if used_pct >= warn_pct:
        return [f"disk {used_pct:.0f}% full ({free/1e9:.1f} GB free) — prune Docker build cache"]
    return []


#: Worker log lines that mean the host refused a write. Scanned from the live
#: log so a transient ENOSPC that already healed still gets reported inside the
#: window - which is exactly why the 2026-11 outage stayed invisible: the disk
#: read healthy again long before anyone looked.
_STORAGE_ERROR_MARKERS: tuple[str, ...] = (
    "database or disk is full",
    "no space left on device",
    "disk quota exceeded",
)
#: ``2026-11-28 11:06:43.263 | ERROR | ...`` and the ``T`` variant.
_LOG_STAMP = re.compile(r"^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})")


def _check_storage_errors(repo: Path, *, minutes: int = 180) -> list[str]:
    """Recent host write failures from the worker log, even if space came back.

    A full disk stops the worker (SQLITE_FULL) *and* the inbox watcher
    (``Errno 28``), then heals by itself once something frees space. By the time
    a percentage-based disk check runs, the evidence is only in the log. This
    reports the newest occurrence per marker inside the window.
    """

    log_path = repo / "logs" / "worker.log"
    window = max(1, int(minutes))
    cutoff = _now() - timedelta(minutes=window)
    if not log_path.exists():
        # A fresh checkout has no worker log; that is not a storage failure.
        return []
    newest: dict[str, str] = {}
    try:
        with log_path.open("rb") as handle:
            # Only the tail can hold the window, and a corrupted/interleaved log
            # must never be read whole into memory.
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - 2_000_000))
            text = handle.read().decode("utf-8", "replace")
    except OSError as exc:
        return [safe_text(f"cannot read worker log: {type(exc).__name__}: {exc}")]
    for line in text.splitlines():
        marker = next((m for m in _STORAGE_ERROR_MARKERS if m in line.lower()), None)
        if marker is None:
            continue
        match = _LOG_STAMP.match(line)
        if match is None:
            continue
        try:
            stamp = datetime.fromisoformat(f"{match.group(1)}T{match.group(2)}")
        except ValueError:
            continue
        if stamp < cutoff:
            continue
        newest[marker] = stamp.isoformat(sep=" ", timespec="seconds")
    if not newest:
        return []
    detail = "; ".join(f"{marker} @ {when}" for marker, when in sorted(newest.items()))
    return [safe_text(
        f"host write failures in the last {window} min: {detail} - "
        "free space and re-check df -h / and docker system df", 400)]


def _check_stt(*, timeout: float = 60.0) -> list[str]:
    """Is the speech-to-text gateway actually usable?

    It is the one dependency whose failure is invisible: transcription is
    best-effort, so a dead gateway just means every new upload gets a generic,
    content-free brief instead of an error. On 2026-10-27 it answered
    401 "invalid token" / 503 "No available channel for model mimo-v2.6-flash"
    for hours. One 1-second silent WAV per run is enough to tell.
    """
    import base64
    import struct
    import urllib.request

    # The app container reaches the STT sidecar by service name; the monitor runs
    # on the host (cron), where that name does not resolve — it needs the
    # loopback port the sidecar also publishes. SAU_STT_HOST_BASE_URL says so
    # explicitly rather than guessing.
    base = (os.environ.get("SAU_STT_HOST_BASE_URL") or os.environ.get("SAU_STT_BASE_URL") or "").strip()
    key = (os.environ.get("SAU_STT_API_KEY") or "").strip()
    model = (os.environ.get("SAU_STT_MODEL") or "mimo-v2.6-flash").strip()
    if not base or not key:
        return []  # not configured: nothing to check
    # 1 s of 16 kHz mono silence
    samples = 16000
    wav = (b"RIFF" + struct.pack("<I", 36 + samples * 2) + b"WAVEfmt "
           + struct.pack("<IHHIIHH", 16, 1, 1, 16000, 32000, 2, 16)
           + b"data" + struct.pack("<I", samples * 2) + b"\x00\x00" * samples)
    body = json.dumps({
        "model": model,
        "temperature": 0,
        "messages": [{"role": "user", "content": [
            {"type": "input_audio",
             "input_audio": {"data": base64.b64encode(wav).decode(), "format": "wav"}},
            {"type": "text", "text": "Reply with the single word: ok"},
        ]}],
    }).encode("utf-8")
    request = urllib.request.Request(
        f"{base.rstrip('/')}/v1/chat/completions", data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {key}",
            "User-Agent": "claude-cli/1.0.0 (external, cli)",
            "x-app": "cli",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            response.read(200)
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = safe_text(exc.read(4096).decode("utf-8", "replace"), 160)
        except Exception:  # noqa: BLE001
            pass
        return [safe_text(f"STT gateway rejected the probe: HTTP {exc.code} {detail} "
                          "— new uploads will get generic copy until this is fixed", 300)]
    except Exception as exc:  # noqa: BLE001
        return [safe_text(f"STT gateway unreachable: {type(exc).__name__}: {exc}")]
    return []


def _check_routing(conn: sqlite3.Connection, *, limit: int = 5) -> list[str]:
    """Content that is queued for an audience whose language does not match.

    Invisible in the draft (the copy is localised per account), so the operator
    only notices when an English video shows up on a Chinese account — which is
    exactly what happened on 2026-10-27 (83 queued targets, 8 already published).
    """
    try:
        from myUtils import routing_audit

        violations = routing_audit.pending_violations(conn)
    except Exception as exc:  # noqa: BLE001 — a broken audit must not hide other alerts
        return [safe_text(f"routing audit failed: {type(exc).__name__}: {exc}")]
    if not violations:
        return []
    videos = [v for v in violations if v["media_kind"] == "video"]
    detail = ", ".join(
        f"{safe_text(v['account_name'], 80)} gets {safe_text(v['content_language'], 20)} {safe_text(v['media_kind'], 20)}"
        for v in violations[:limit]
    )
    return [
        f"{len(violations)} pending target(s) route content to the wrong audience "
        f"({len(videos)} video): {detail} — run scripts/audit_language_routing.py --apply"
    ]


def _check_offload(repo: Path) -> list[str]:
    log = repo / "logs" / "offload.log"
    try:
        lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return [f"offload log missing: {log}"]
    for line in reversed(lines):
        if "offload done" in line:
            if "rc=0" in line:
                # A deferred file is safely still local and retried next run; it
                # is only news when it keeps happening (the script pages itself
                # after 3 consecutive deferrals) or when the backlog is large.
                match = re.search(r"deferred=(\d+)", line)
                deferred = int(match.group(1)) if match else 0
                if deferred >= 5:
                    return [f"last offload deferred {deferred} file(s): {safe_text(line, 1000)[-140:]}"]
                return []
            return [f"last offload run failed: {safe_text(line, 1000)[-160:]}"]
    return ["no completed offload run found in offload.log"]


def _watch_data(path: Path, max_bytes: int = 64 * 1024) -> dict:
    """Only read watcher metadata locally. Never include raw state in reports."""
    try:
        if not path.is_file() or path.is_symlink():
            return {}
        with path.open('rb') as stream:
            data = stream.read(max_bytes + 1)
        obj = json.loads(data) if len(data) <= max_bytes else None
        return obj if isinstance(obj, dict) else {}
    except (OSError, ValueError, RecursionError):
        return {}


def _check_inbox_health(inbox: Path, stale_min: float, *, health=None) -> list[str]:
    if health is None:
        health = _watch_data(inbox / '.watch-health.json')
    if not health:
        return ['inbox watcher health missing or unreadable']
    last = health.get('last_success_epoch')
    if type(last) not in (int, float) or not 0 < last < 253402300800:
        return ['inbox watcher has no valid successful scan recorded']
    age_min = (_now().replace(tzinfo=timezone.utc).timestamp() - last) / 60
    if age_min < 0:
        return ['inbox watcher successful scan is in the future']
    if age_min > stale_min:
        return [f'inbox watcher last succeeded {age_min:.0f} min ago']
    return []


def _brands(item: dict) -> list[str]:
    ids = item.get('profileIds') or [item.get('profileId')]
    if isinstance(ids, list):
        valid = {value for value in ids if type(value) is int and 0 < value < 2**63}
        if valid:
            return [f'profile {value}' for value in sorted(valid)]
    # Pending entries have only the watcher's persona. Do not echo arbitrary
    # state strings (topics, paths, error text) into operator alerts.
    persona = item.get('persona')
    return [persona if persona in ('nw', 'sw', 'both', 'teaching', 'msl') else 'unassigned']


def _check_intake(conn: sqlite3.Connection, inbox: Path, *, stale_hours: float = 48.0,
                  idle_days: float = 30.0, health=None, information=None) -> list[str]:
    """Age actual waiting items, not the last campaign on an unrelated brand.

    A fresh heartbeat is required. Counts without creation times are inventory,
    not proof of a stall. A long explicit veto window overrides the normal SLA.
    """
    if health is None:
        health = _watch_data(inbox / '.watch-health.json')
        if _check_inbox_health(inbox, WATCH_STALE_MIN, health=health):
            return []
    now = _now()
    state = _watch_data(inbox / 'state.json', 16 * 1024 * 1024)
    overdue = {}
    inventory = {}
    for kind in ('ready', 'pending'):
        items = state.get(kind)
        inventory[kind] = len(items) if isinstance(items, list) else health.get(kind)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            entered = _date(item.get('createdAt') or item.get('at'))
            deadline = _date(item.get('autoPublishAt'))
            if item.get('autoPublishAt') and (not deadline or deadline >= now):
                continue
            entered = entered or deadline
            if not entered or (now - entered).total_seconds() <= stale_hours * 3600:
                continue
            for brand in _brands(item):
                count, oldest = overdue.get((brand, kind), (0, entered))
                overdue[brand, kind] = count + 1, min(oldest, entered)

    if information is not None and all(type(n) is int and n >= 0 for n in inventory.values()):
        if any(inventory.values()):
            information.append(f"inbox ready={inventory['ready']} pending={inventory['pending']}")
        else:
            last = _date(conn.execute('SELECT MAX(datetime(created_at)) FROM campaigns').fetchone()[0])
            if last and (now - last).total_seconds() > idle_days * 86400:
                information.append(f'inbox empty; idle, not failing (last campaign {_iso(last)}Z)')
            else:
                information.append('inbox empty; no input waiting')

    return [f'{brand}: {count} overdue {kind} inbox item(s); oldest {_iso(oldest)}Z'
            for (brand, kind), (count, oldest) in sorted(overdue.items(), key=lambda pair: pair[1][1])]


def _check_runway(conn: sqlite3.Connection, *, min_days: float = 7.0,
                  rate_window_days: float = 90.0, queue: dict | None = None) -> list[str]:
    """Verified inventory / historical throughput, not an estimate of delivery.

    Include legacy successes in the workload baseline, not in confirmed delivery.
    Empty input is not a fault. Unusable queued work is not an empty inbox.
    """
    now = _now()
    if queue is None:
        queue = supply_inventory(conn, now)
    pending, verified = queue['supplyCandidates'], queue['verifiedSupply']
    if not pending:
        return []
    window = max(float(rate_window_days), 1.0)
    published = conn.execute(
        "SELECT COUNT(*) FROM publish_job_targets WHERE status='succeeded' "
        "AND julianday(finished_at) BETWEEN julianday(?) - ? AND julianday(?)",
        (now.isoformat(), window, now.isoformat()),
    ).fetchone()[0]
    if not published:
        # No measurable rate: "days of supply" is undefined, and a stalled
        # pipeline is already reported by _check_intake. Inventing a floor here
        # would report a runway for a brand-new or idle installation.
        return []
    rate = published / window
    days = verified / rate
    if days < float(min_days):
        return [f"runway {days:.1f} days: {verified} verified of {pending} queued at {rate:.1f}/day "
                f"(threshold {float(min_days):.0f} days)"]
    return []


def _publishing_problems(snapshot) -> dict[str, list[str]]:
    """Bounded alerts from the same delivery/eligibility metrics as the API."""
    problems: dict[str, list[str]] = {}
    failures = [f"{f.count}× {f.platform}: {f.error_pattern} (last {f.last_seen})"
                for f in snapshot.recent_failures if "disabled by the operator" not in f.error_pattern]
    if failures:
        problems["publish-failures"] = failures[:6]
    for platform in snapshot.platforms:
        queue = platform.queue
        if queue["overdue"]:
            problems.setdefault("overdue", []).append(
                f"{queue['overdue']} overdue submissions on {platform.platform} "
                f"(oldest due {queue['oldestDueAt']})")
        if queue["overdueDeliveryPolls"]:
            problems.setdefault("awaiting-delivery", []).append(
                f"{queue['overdueDeliveryPolls']} overdue receipt polls on {platform.platform}; "
                "accepted by provider, NOT confirmed delivered")
        if platform.blocked or platform.needs_review:
            problems.setdefault("action-needed", []).append(
                f"{platform.platform}: {platform.blocked} blocked, {platform.needs_review} need manual review")
        if queue["invalidSchedule"]:
            problems.setdefault("action-needed", []).append(
                f"{platform.platform}: {queue['invalidSchedule']} invalid schedule/retry timestamps")
        if queue["staleRunning"]:
            problems.setdefault("stale-leases", []).append(
                f"{platform.platform}: {queue['staleRunning']} stale executions "
                f"({queue['expiredLeases']} expired, {queue['orphanedLeases']} orphaned leases); "
                "reconcile before resubmission")
    # Only explicit current prerequisite holds generate notices. Do not backfill
    # alerts or automatically retry legacy/unverified backlog records.
    for target in getattr(snapshot, 'readiness', {}).get('targets', []):
        if target.get('phase') not in {'waiting_dependency', 'waiting_capacity', 'blocked_intent'}:
            continue
        reset = target.get('nextAttemptAt')
        problems.setdefault('publish-readiness', []).append(safe_text(
            f"target {target.get('targetId')} / {target.get('provider', 'unverified')}: "
            f"{target.get('phase')} — {target.get('reasonCode') or 'prerequisite_hold'} "
            f"{target.get('reason') or ''}" + (f"; next retry/reset {reset}" if reset else ''), 300))
    if not snapshot.worker_health.get("ok"):
        problems["workers"] = [
            "No fresh, non-draining publisher heartbeat within "
            f"{snapshot.worker_health.get('maxAgeSeconds', 90)} seconds"]
    if snapshot.totals.get("accountsNeedingReconnect"):
        problems["account-reconnect"] = [f"{snapshot.totals['accountsNeedingReconnect']} accounts need reconnect"]
        for account in snapshot.accounts_needing_reconnect[:5]:
            problems['account-reconnect'].append(
                f"profile {account['profileId']}: {account['platform']} account #{account['id']} flagged; "
                'verify, reconnect or disable in account settings')
    if snapshot.totals.get("accountConfigIssues"):
        problems["account-config"] = [f"{snapshot.totals['accountConfigIssues']} accounts have invalid configuration"]
    return {area: items[:6] for area, items in problems.items()}


def _bounded_problems(problems) -> dict[str, list[str]]:
    return {safe_text(area, 60): [safe_text(item, 300) for item in items[:6]]
            for area, items in list(problems.items())[:20] if items}


def collect_problems(db: Path, repo: Path, inbox: Path, *, overdue_min: int = 45,
                     failed_minutes: int = 120, review_hours: int = 24,
                     watch_stale_min: float = WATCH_STALE_MIN, disk_warn: float = DISK_WARN_PCT,
                     disk_crit: float = DISK_CRIT_PCT, information: list[str] | None = None,
                     check_credentials: bool = False) -> dict[str, list[str]]:
    problems: dict[str, list[str]] = {}
    health = _check_healthz()
    if health:
        problems["app"] = [health]
    watcher = _watch_data(inbox / '.watch-health.json')
    inbox_problems = _check_inbox_health(inbox, watch_stale_min, health=watcher)
    if inbox_problems:
        problems['inbox-watcher'] = inbox_problems
    else:
        quarantined = watcher.get('quarantined')
        if type(quarantined) is int and quarantined > 0:
            problems['inbox-quarantine'] = [f'{quarantined} quarantined inbox item(s); review source and reason']
    if not db.exists():
        problems["database"] = [f"missing database {db}"]
        return _bounded_problems(problems)
    conn = None
    try:
        conn = _connect(db)
        try:
            snapshot = publish_health_snapshot(db, failure_window_hours=failed_minutes / 60,
                                               stale_threshold_minutes=overdue_min)
            problems.update(_publishing_problems(snapshot))
            runway = _check_runway(conn, queue=snapshot.queue)
            if runway:
                problems['runway'] = runway
            if information is not None:
                for row in snapshot.supply['windows']:
                    information.append(
                        f"profile {row['profileId']} {row['hours']}h: {row['ready']} verified of {row['scheduled']} "
                        f"scheduled; {row['missingMedia']} missing media, {row['awaitingDelivery']} awaiting delivery")
        except (sqlite3.Error, OSError, ValueError) as exc:
            # A broken target snapshot must not hide an independent prep fault.
            problems["database"] = [safe_text(f"publish health unavailable: {type(exc).__name__}: {exc}")]
        review = _check_needs_review(conn, review_hours)
        if review:
            problems["needs-review"] = review
        routing = _check_routing(conn)
        if routing:
            problems["language-routing"] = routing
        if not inbox_problems:
            intake = _check_intake(conn, inbox, health=watcher, information=information)
            if intake:
                problems['intake'] = intake
        # The canary alerts on the credential transition itself; adding its
        # findings to `problems` would mail the same failure every 15 minutes.
        try:
            if check_credentials:
                from myUtils import credential_health
                credential_health.run_sweep(db)
        except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
            problems.setdefault("ops-checks", []).append(
                safe_text(f"credential check unavailable: {type(exc).__name__}: {exc}"))
    except (sqlite3.Error, OSError, ValueError) as exc:
        problems["database"] = [safe_text(f"publish health unavailable: {type(exc).__name__}: {exc}")]
    finally:
        if conn is not None:
            conn.close()
    disk = _check_disk(repo, warn_pct=disk_warn, crit_pct=disk_crit)
    if disk:
        problems["disk"] = disk
    # A disk-full episode heals itself, so the percentage check above can read
    # healthy while publishing has already been down for hours. The log is the
    # only remaining evidence, so surface it in the same area.
    storage = _check_storage_errors(repo)
    if storage:
        problems["disk"] = problems.get("disk", []) + storage
    stt = _check_stt()
    if stt:
        problems["stt"] = stt
    offload = _check_offload(repo)
    if offload:
        problems["offload"] = offload
    return _bounded_problems(problems)


def _render(problems: dict[str, list[str]]) -> tuple[str, str]:
    subject = f"🚨 SAU pipeline: {len(problems)} area(s) need attention"
    lines = []
    for area, items in _bounded_problems(problems).items():
        lines.append(f"• {area}")
        lines.extend(f"    {item}" for item in items)
    lines.append("")
    lines.append("Logs: /home/will/social-auto-upload/logs/{worker,offload,ci-watch}.log")
    lines.append("/home/will/sau-inbox/watch.log · db/database.db")
    return subject, "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="SAU pipeline monitor")
    ap.add_argument("--db", type=Path, default=DEFAULT_DB)
    ap.add_argument("--repo", type=Path, default=REPO)
    ap.add_argument("--inbox", type=Path, default=Path("/home/will/sau-inbox"))
    ap.add_argument("--overdue-min", type=int, default=45)
    ap.add_argument("--failed-minutes", type=int, default=120)
    ap.add_argument("--review-hours", type=int, default=24)
    ap.add_argument('--watch-stale-min', type=float, default=WATCH_STALE_MIN)
    ap.add_argument('--disk-warn', type=float, default=DISK_WARN_PCT)
    ap.add_argument('--disk-crit', type=float, default=DISK_CRIT_PCT)
    ap.add_argument("--cooldown", type=int, default=3600)
    ap.add_argument("--status", action="store_true", help="print, never alert")
    args = ap.parse_args(argv)
    if not 0 < args.disk_warn < args.disk_crit <= 100:
        ap.error('expected 0 < --disk-warn < --disk-crit <= 100')
    if not math.isfinite(args.watch_stale_min) or args.watch_stale_min <= 0:
        ap.error('--watch-stale-min must be finite and positive')
    if not args.status:
        _load_dotenv()
    information = []

    problems = collect_problems(
        args.db, args.repo, args.inbox,
        overdue_min=args.overdue_min,
        failed_minutes=args.failed_minutes,
        review_hours=args.review_hours,
        watch_stale_min=args.watch_stale_min,
        disk_warn=args.disk_warn, disk_crit=args.disk_crit,
        information=information if args.status else None, check_credentials=not args.status,
    )
    # Keep the machine-readable problem map and exit status free of idle notices.
    for notice in information:
        print(safe_text(notice), file=sys.stderr)
    problems = _bounded_problems(problems)
    payload = dict(problems)
    print(json.dumps(payload, ensure_ascii=False, indent=2) if payload else "healthy")
    if args.status or not problems:
        return 0 if not problems else 1

    state = _load_state()
    alerts = dict(state.get("alerts") or {})
    now = time.time()
    sent: list[str] = []
    for area, items in problems.items():
        # Never persist raw error text in state. Timestamps/elapsed ages change
        # every poll; normalize them so one outage cannot evade its cooldown.
        stable = re.sub(r"\d{4}-\d\d-\d\d[T ][0-9:.+Z-]+", "<time>", "|".join(sorted(items)))
        stable = re.sub(r"\b\d+(?:\.\d+)?\s*(?:min(?:utes)?|seconds|hours)\b", "<age>", stable)
        signature = f"{area}:" + hashlib.sha256(stable.encode("utf-8")).hexdigest()[:24]
        last = float(alerts.get(signature) or 0)
        if now - last < args.cooldown:
            continue
        subject, body = _render({area: items})
        try:
            from myUtils import ops_alerts

            if ops_alerts.send_ops_alert(subject=subject, body=body):
                alerts[signature] = now
                sent.append(area)
        except Exception as exc:  # noqa: BLE001
            print(safe_text(f"alert failed for {area}: {exc}"), file=sys.stderr)
    retained = ((k, v) for k, v in alerts.items() if now - float(v or 0) < 7 * 86400)
    state["alerts"] = dict(sorted(retained, key=lambda item: float(item[1]), reverse=True)[:1024])
    state["checked_at"] = _iso(_now())
    _save_state(state)
    print(f"alerted: {sent or 'none (cooldown or send failure)'}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
