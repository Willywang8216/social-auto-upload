"""Archive published inbox media back into the Drive archive, automatically.

Why this exists
---------------
`docs/gdrive-filename-convention.md` §10 says every piece of inbox media must end
up in `sau/published/videoFile/` renamed to ``<Title>_<SFW|NSFW>_<YYYYMMDD>`` with
a same-name ``.txt`` summary beside it. Until 2026-10-21 that step was **manual**:
an agent had to remember to run it after each publish, so `SAU-Inbox/` quietly
filled with already-published sources (the 2026-10-20 session found 404 objects
there, most of them long published).

This module makes it a background job:

  1. read the watcher's queue (`/home/will/sau-inbox/state.json`),
  2. for each item whose Drive object is still in the inbox, look up a campaign
     that published the same media,
  3. if that campaign finished (every target terminal, at least one succeeded),
     move the source to `sau/published/videoFile/<Title>_<RATING>_<date>.<ext>`
     and write the same-name ``.txt`` (summary + the exact per-platform copy),
  4. drop the item from the queue and mark it processed.

Before moving, pin both paths, byte count and SHA256 in a durable journal.
Interrupted moves reconcile in place; never delete, roll back or overwrite media.

Run it from cron every 15 minutes::

    python -m myUtils.inbox_archive --dry-run
    python -m myUtils.inbox_archive
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from myUtils import archive_naming, content_rating

REPO = Path(__file__).resolve().parent.parent
DEFAULT_DB = Path(os.environ.get("SAU_DB_PATH") or (REPO / "db" / "database.db"))
DEFAULT_STATE = Path(os.environ.get("SAU_WATCH_STATE") or "/home/will/sau-inbox/state.json")
LEDGER = Path(os.environ.get("SAU_INBOX_ARCHIVE_LEDGER") or (REPO / "logs" / "inbox-archive-ledger.json"))
REMOTE = os.environ.get("SAU_INBOX_DRIVE_REMOTE", "GDrive-willywang8216")
INBOX_ROOT = os.environ.get("SAU_INBOX_DRIVE_ROOT", "SAU-Inbox").strip("/")
ARCHIVE_DIR = f"{REMOTE}:sau/published/videoFile"

# Targets in these states are finished. Anything else means the media may still
# be needed (pending/running/retrying) or is deliberately parked (needs_review
# is per-target only; the campaign status carries that).
TERMINAL_TARGETS = {"succeeded", "cancelled", "failed"}
MEDIA_SUFFIXES = {
    ".mp4", ".mov", ".webm", ".mkv", ".m4v", ".avi",
    ".jpg", ".jpeg", ".png", ".webp", ".gif",
}
SAFE_NAME_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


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


def _rclone(args: Iterable[str], *, timeout: int = 900) -> subprocess.CompletedProcess:
    config = os.environ.get("SAU_INBOX_RCLONE_CONFIG", "/home/will/.config/rclone/rclone.conf")
    args = list(args)
    # Reconcile ambiguous writes before any retry, including a lost response.
    writing = args[0] in {"moveto", "copyto"}
    command = ["rclone", "--config", config, "--tpslimit", "2", "--tpslimit-burst", "2",
               "--retries", "1" if writing else "6", "--low-level-retries", "1" if writing else "20", *args]
    return subprocess.run(command, capture_output=True, text=True, timeout=timeout)


def load_ledger() -> dict:
    """An unreadable journal is NOT an empty journal: never overwrite it."""
    try:
        data = json.loads(LEDGER.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict) or not all(isinstance(v, dict) for v in data.values()):
        raise ValueError("invalid archive ledger")
    return data


def _atomic_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        if os.name == "posix":
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        Path(name).unlink(missing_ok=True)


def save_ledger(data: dict) -> None:
    _atomic_json(LEDGER, data)


def safe_name(text: str) -> str:
    cleaned = SAFE_NAME_RE.sub("-", str(text or "")).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned[:180] or "untitled"


def load_state(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"version": 1, "processed": {}, "ready": [], "pending": [], "quarantined": []}


def save_state(path: Path, state: dict) -> None:
    _atomic_json(path, state)


def published_media(db_path: Path, *, include_scheduled: bool = False) -> dict[str, dict]:
    """basename -> most recent finished campaign that used it.

    A campaign counts as finished when it has at least one target, no target is
    still live, and at least one target succeeded. With ``include_scheduled`` a
    campaign that has been fully scheduled (targets exist, none live-failed) also
    counts: the operator's drop box should only hold media the pipeline has not
    taken responsibility for yet. The basename is what the
    watcher and the inbox route both keep (the staged copy is
    ``videoFile/<original name>``), so it is the join key between the queue
    entry and the campaign without storing extra metadata.
    """
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    columns = {row[1] for row in conn.execute("PRAGMA table_info(file_records)")}
    rows = conn.execute(
        f"""
        SELECT c.id AS campaign_id,
               c.status AS campaign_status,
               c.metadata_json AS metadata_json,
               fr.filename AS filename,
               fr.id AS file_record_id,
               {"fr.sha256" if "sha256" in columns else "NULL"} AS sha256,
               {"fr.size_bytes" if "size_bytes" in columns else "NULL"} AS size_bytes,
               MIN(CASE WHEN t.status = 'succeeded' THEN t.schedule_at END) AS first_success,
               MIN(t.schedule_at) AS first_schedule,
               MAX(t.schedule_at) AS last_schedule,
               COUNT(t.id) AS targets,
               SUM(CASE WHEN t.status IN ('succeeded', 'cancelled', 'failed') THEN 1 ELSE 0 END) AS terminal,
               SUM(CASE WHEN t.status = 'succeeded' THEN 1 ELSE 0 END) AS succeeded
        FROM campaigns c
        JOIN media_group_items mgi ON mgi.media_group_id = c.media_group_id
        JOIN file_records fr ON fr.id = mgi.file_record_id
        JOIN campaign_posts cp ON cp.campaign_id = c.id
        JOIN publish_job_targets t ON t.file_ref = 'campaign_post:' || cp.id
        WHERE c.status NOT IN ('draft', 'preparing', 'needs_review')
        GROUP BY c.id, fr.id
        """
    ).fetchall()
    out: dict[str, dict] = {}
    for row in rows:
        if not row["targets"]:
            continue
        finished = row["terminal"] == row["targets"] and bool(row["succeeded"])
        scheduled = row["targets"] > 0
        if not finished and not (include_scheduled and scheduled):
            continue
        name = Path(str(row["filename"] or "")).name
        # Uploads made through the web UI (and the old `_inbox_cache` path) are
        # stored as ``<32-hex uuid>_<original name>``; the Drive inbox keeps the
        # original name only, so strip the prefix or every such item looks
        # unpublished forever (92 objects on 2026-10-21).
        name = re.sub(r"^[0-9a-f]{32}_", "", name, flags=re.IGNORECASE)
        if not name:
            continue
        candidate = {
            "campaign_id": row["campaign_id"],
            "status": row["campaign_status"],
            "filename": name,
            "file_record_id": row["file_record_id"],
            "sha256": row["sha256"],
            "size_bytes": row["size_bytes"],
            "first_success": row["first_success"],
            "first_schedule": row["first_schedule"],
            "last_schedule": row["last_schedule"],
            "succeeded": row["succeeded"],
            "published": finished,
            "metadata": _parse_metadata(row["metadata_json"]),
        }
        current = out.get(name)
        if current is None or int(candidate["campaign_id"]) > int(current["campaign_id"]):
            out[name] = candidate
        elif candidate["campaign_id"] == current["campaign_id"]:
            current["ambiguous"] = True
    conn.close()
    return out


def _parse_metadata(raw: str | None) -> dict:
    try:
        data = json.loads(raw or "{}")
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def campaign_copy(campaign_id: int, db_path: Path, limit: int = 12) -> list[tuple[str, str, str]]:
    """(platform, account, message) for the campaign, one row per account."""
    conn = sqlite3.connect(db_path)
    rows = conn.execute(
        """
        SELECT cp.platform,
               COALESCE(a.account_name, t.account_ref),
               json_extract(cp.draft_json, '$.message')
        FROM campaign_posts cp
        LEFT JOIN publish_job_targets t ON t.file_ref = 'campaign_post:' || cp.id
        LEFT JOIN accounts a ON 'account:' || a.id = t.account_ref
        WHERE cp.campaign_id = ?
        GROUP BY cp.platform, t.account_ref
        ORDER BY cp.platform, t.account_ref
        LIMIT ?
        """,
        (campaign_id, limit),
    ).fetchall()
    conn.close()
    return [(r[0], r[1], r[2] or "") for r in rows]


def archive_name(remote_path: str, entry: dict, campaign: dict) -> tuple[str, str]:
    """(archived filename, publish date YYYYMMDD) for one inbox object.

    A Notion-sourced item is named ``YYYYMMDD_<title>_<page id>``: the page id
    reconstructs the Notion URL, so the archived file stays traceable years
    later. An inbox upload that never came from Notion keeps the older
    ``<title>_<RATING>_<date>`` shape - there is no id to anchor on, and
    ``archive_filename`` deliberately refuses to invent one.
    """
    source = Path(remote_path)
    metadata = campaign.get("metadata") or {}
    title = str(metadata.get("title") or entry.get("topic") or entry.get("title") or "").strip()
    if not title:
        title = source.stem.split("__")[0] or source.stem
    rating = content_rating.rating_for_filename(entry.get("remotePath") or source.name).upper()
    when = (
        campaign.get("first_success")
        or campaign.get("first_schedule")
        or campaign.get("last_schedule")
        or entry.get("publishDate")
        or datetime.now().strftime("%Y-%m-%d")
    )
    date_token = str(when)[:10].replace("-", "")
    page_id = str(metadata.get("notionPageId") or entry.get("notionPageId") or "").strip()
    if page_id:
        try:
            return (
                archive_naming.archive_filename(title, when, page_id, suffix=source.suffix),
                date_token,
            )
        except ValueError:
            # An unusable date or id must never strand a file on the inbox;
            # fall through to the legacy name and let the archive complete.
            pass
    return f"{safe_name(title)}_{rating}_{date_token}{source.suffix}", date_token


def build_note(remote_path: str, entry: dict, campaign: dict, archived: str, db_path: Path) -> str:
    lines = [
        f"# {campaign['metadata'].get('title') or entry.get('topic') or Path(remote_path).stem}",
        "",
        f"Archived file: {archived}",
        f"Source: {INBOX_ROOT}/{remote_path}",
        f"Rating: {content_rating.rating_for_filename(entry.get('remotePath') or archived).upper()}",
        f"Campaign: {campaign['campaign_id']} "
        + (f"({campaign['succeeded']} target(s) succeeded)"
           if campaign.get("published")
           else "(scheduled, not published yet)"),
        f"Profiles: {entry.get('profileIds')}",
        "",
        "## Brief used for generation",
        "",
        str(campaign["metadata"].get("notes") or entry.get("brief") or "").strip() or "(none)",
        "",
        "## Per-platform copy that was queued",
        "",
    ]
    for platform, account, message in campaign_copy(int(campaign["campaign_id"]), db_path):
        lines.extend([f"### {platform} — {account}", "", message.strip(), ""])
    return "\n".join(lines)


def _drive_objects() -> list[str]:
    """Every media object currently sitting in the Drive inbox."""
    listed = _rclone(["lsjson", f"{REMOTE}:{INBOX_ROOT}", "--recursive", "--files-only"],
                     timeout=300)
    if listed.returncode != 0:
        raise RuntimeError("inbox listing failed")
    entries = json.loads(listed.stdout)
    if not isinstance(entries, list):
        raise ValueError("invalid inbox listing")
    out = []
    for entry in entries:
        path = str(entry.get("Path") or entry.get("Name") or "")
        if not path or Path(path).suffix.lower() not in MEDIA_SUFFIXES:
            continue
        if path.count("/") < 2:
            continue  # only <persona>/<kind>/<file>
        out.append(path)
    return out


def _entry_digest(entry: dict) -> str:
    return hashlib.sha256(json.dumps(entry, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def plan_archives(db_path: Path, state_path: Path, *, from_drive: bool = False,
                  include_scheduled: bool = False) -> list[dict]:
    state = load_state(state_path)
    published = published_media(db_path, include_scheduled=include_scheduled)
    ledger = load_ledger()
    candidates = {}
    for bucket in ("ready", "pending", "quarantined"):
        for entry in state.get(bucket, []):
            path = entry.get("remotePath")
            if path and Path(path).suffix.lower() in MEDIA_SUFFIXES:
                if path in candidates:
                    raise ValueError("ambiguous inbox path")
                candidates[path] = (bucket, entry)
    # A Drive-only item disappears from the listing on move. Replay the
    # recorded destination even if a date/title subsequently changed.
    for path, record in ledger.items():
        if record.get("status") in {"pending", "verified"}:
            candidates.setdefault(path, ("recovery", {"id": record.get("entry_id")}))
    if from_drive:
        paths = _drive_objects()
        if len(paths) != len(set(paths)):
            raise ValueError("ambiguous Drive path")
        for path in paths:
            candidates.setdefault(path, ("drive", {}))

    plan = []
    for path, (bucket, entry) in candidates.items():
        campaign = published.get(Path(path).name)
        if not campaign or campaign.get("ambiguous"):
            continue
        record = ledger.get(path, {})
        # The fingerprint covers claim/attempt changes without storing the
        # watcher entry (which can contain private copy) in the ledger.
        archived = record.get("archived") or archive_name(path, entry, campaign)[0]
        plan.append({
            "bucket": bucket, "remote_path": path, "entry_id": entry.get("id"),
            "entry_digest": record.get("entry_digest") if bucket == "recovery" else _entry_digest(entry),
            "published": campaign["published"], "campaign_id": campaign["campaign_id"],
            "file_record_id": campaign["file_record_id"], "archived": archived,
            "sha256": campaign["sha256"], "size_bytes": campaign["size_bytes"],
            "note": build_note(path, entry, campaign, archived, db_path),
        })
    return plan


class _ArchiveError(RuntimeError):
    """Fixed operator messages, never provider output or media identifiers."""


def _paths(path: str, name: str) -> tuple[str, str]:
    if (not INBOX_ROOT or not re.fullmatch(r"[\w. ][\w. -]*", REMOTE) or "/" in name
            or any(part in {"", ".", ".."} or re.search(r"[\\:\x00-\x1f]", part)
                   for part in (INBOX_ROOT + "/" + path + "/" + name).split("/"))
            or Path(path).suffix.lower() not in MEDIA_SUFFIXES
            or Path(path).suffix.lower() != Path(name).suffix.lower()):
        raise _ArchiveError("unsafe archive path")
    return f"{REMOTE}:{INBOX_ROOT}/{path}", f"{ARCHIVE_DIR}/{name}"


def _stat(remote: str) -> dict | None:
    """Only explicit not-found is absence. Never fall back to size/MD5."""
    result = _rclone(["lsjson", remote, "--stat", "--hash"], timeout=90)
    if result.returncode in (3, 4):  # rclone: directory / file not found
        return None
    if result.returncode:
        raise _ArchiveError("remote stat failed")
    data = json.loads(result.stdout)
    if (not isinstance(data, dict) or data.get("IsDir", False) is not False
            or (data.get("ID") is not None and not isinstance(data["ID"], str))
            or data.get("Name", remote.rsplit("/", 1)[1]) != remote.rsplit("/", 1)[1]
            or type(data.get("Size")) is not int or data["Size"] <= 0
            or not isinstance(data.get("Hashes"), dict)):
        raise _ArchiveError("invalid object evidence")
    hashes = [value for key, value in data["Hashes"].items() if key.lower() in {"sha256", "sha-256"}]
    if not hashes or not all(isinstance(v, str) and re.fullmatch(r"[A-Fa-f0-9]{64}", v)
                             and v.lower() == hashes[0].lower() for v in hashes):
        raise _ArchiveError("missing or conflicting SHA256")
    facts = {"size_bytes": data["Size"], "sha256": hashes[0].lower()}
    if data.get("ID"):
        facts["object_id"] = data["ID"]
    return facts


def _matches(actual: dict | None, expected: dict) -> bool:
    return bool(actual and type(expected.get("size_bytes")) is int
                and actual["size_bytes"] == expected["size_bytes"]
                and actual["sha256"] == expected.get("sha256")
                and ("object_id" not in expected or actual.get("object_id") == expected["object_id"]))


def _note_facts(note: bytes) -> dict:
    return {"size_bytes": len(note), "sha256": hashlib.sha256(note).hexdigest()}


def _copy_note(note: bytes, dest: str, *, refresh: bool = False) -> None:
    # A verified scheduled note may be superseded. Preserve even a racing
    # edit in a unique sibling backup directory. Initial copies never replace.
    flags = (["--checksum", "--backup-dir", f"{REMOTE}:sau/published/note-backups/{uuid.uuid4().hex}"]
             if refresh else ["--immutable", "--ignore-existing"])
    with tempfile.TemporaryDirectory() as folder:
        local = Path(folder) / "note.txt"
        local.write_bytes(note)
        if _rclone(["copyto", str(local), dest, *flags]).returncode:
            raise _ArchiveError("note upload failed")


def _now() -> str:
    return datetime.now(timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds")


def _finish_queue(item: dict, state_path: Path) -> None:
    # No transfers under the watcher's lock. Remove only the exact queue
    # generation; another item can reuse either the name or the id.
    from myUtils.inbox_autopublish import _state_lock

    with _state_lock(state_path):
        state = load_state(state_path)
        matches = [(bucket, entry) for bucket in ("ready", "pending", "quarantined")
                   for entry in state.get(bucket, []) if entry.get("remotePath") == item["remote_path"]]
        if not matches:
            return
        if (len(matches) != 1 or matches[0][1].get("id") != item.get("entry_id") or item.get("bucket") == "drive"
                or (item.get("entry_digest") and _entry_digest(matches[0][1]) != item["entry_digest"])):
            raise _ArchiveError("queue identity changed")
        bucket, entry = matches[0]
        state[bucket].remove(entry)
        state.setdefault("processed", {})[f"drive:{item['remote_path']}"] = _now()
        save_state(state_path, state)


def _reconcile(item: dict, state_path: Path) -> None:
    path, name = item["remote_path"], item["archived"]
    source, dest = _paths(path, name)
    note = item["note"].encode("utf-8")
    if not note:
        raise _ArchiveError("empty archive note")
    ledger = load_ledger()
    record = ledger.get(path)
    identity = {"source": source, "destination": dest, "archived": name,
                "campaign_id": item["campaign_id"], "file_record_id": item.get("file_record_id"),
                "entry_id": item.get("entry_id"), "entry_digest": item.get("entry_digest")}
    if record is not None and (record.get("status") not in {"pending", "verified", "complete"}
                               or any(record.get(k) != v for k, v in identity.items())):
        raise _ArchiveError("archive identity conflict")
    if any(key != path and row.get("archived") == name for key, row in ledger.items()):
        raise _ArchiveError("archive name reserved")

    original = _stat(source)
    archived = _stat(dest)
    if record is None:
        if not original or archived:
            raise _ArchiveError("missing source or occupied destination")
        record = {**identity, **original, "status": "pending", "started_at": _now(),
                  "published_at_archive": bool(item.get("published")), "note_facts": _note_facts(note)}
    if ((item.get("sha256") is not None and item["sha256"].lower() != record.get("sha256"))
            or (item.get("size_bytes") is not None and (type(item["size_bytes"]) is not int
                                                       or item["size_bytes"] != record.get("size_bytes")))):
        raise _ArchiveError("registered media conflict")
    # A scheduled campaign can finish between an ambiguous move and replay.
    # Only advance a not-yet-written note for the exact pinned campaign.
    if (record["status"] == "pending" and record.get("published_at_archive") is False
            and item.get("published") and item.get("file_record_id") is not None
            and _stat(dest + ".txt") is None and _matches(original or archived, record)):
        record.update(note_facts=_note_facts(note), published_at_archive=True)
        save_ledger(ledger)
    if original:
        if (archived or record["status"] != "pending" or not _matches(original, record)
                or _stat(dest + ".txt") or record.get("note_facts") != _note_facts(note)):
            raise _ArchiveError("source changed or destination occupied")
        if path not in ledger:
            ledger[path] = record
            save_ledger(ledger)  # durable BEFORE the first mutating command
        if not _matches(_stat(source), record):
            raise _ArchiveError("source changed before move")
        if _rclone(["moveto", source, dest, "--immutable", "--ignore-existing"]).returncode:
            raise _ArchiveError("remote move inconclusive")
        archived = _stat(dest)
        if _stat(source) is not None:
            raise _ArchiveError("source still present")
    if not _matches(archived, record):
        raise _ArchiveError("archive verification failed")

    sidecar = _stat(dest + ".txt")
    if sidecar is None and record["status"] == "pending":
        if record["note_facts"] != _note_facts(note):
            raise _ArchiveError("pending note changed")
        _copy_note(note, dest + ".txt")
        sidecar = _stat(dest + ".txt")
    if not _matches(sidecar, record["note_facts"]):
        raise _ArchiveError("archive note verification failed")
    if record["status"] == "complete":
        return
    if record["status"] == "pending":
        record.update(status="verified", archived_at=_now(), note_destination=dest + ".txt")
        save_ledger(ledger)
    _finish_queue(item, state_path)
    record["status"] = "complete"
    save_ledger(ledger)


def apply_archive(item: dict, state_path: Path, *, dry_run: bool = False) -> str | None:
    """Serialize archivers on a separate journal lock, not the watcher lock."""
    if dry_run:
        return None
    from myUtils.inbox_autopublish import _state_lock

    try:
        if LEDGER.with_suffix(".lock").resolve() == state_path.with_suffix(".lock").resolve():
            raise _ArchiveError("archive and watcher locks must be distinct")
        with _state_lock(LEDGER):
            _reconcile(item, state_path)
    except _ArchiveError as exc:
        return f"move failed: {exc}"
    except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError):
        return "move failed: archive evidence or I/O unavailable"
    return None


def refresh_published_notes(db_path: Path, *, dry_run: bool = False) -> list[str]:
    """Rewrite the note of an already-archived item once its campaign published.

    The cron archives as soon as the pipeline owns the media (``--include-scheduled``)
    so the operator's drop box stays clean, which means the first note says
    "scheduled, not published yet". When the campaign finishes, the note should
    say so — and carry the final per-platform copy.
    """
    from myUtils.inbox_autopublish import _state_lock

    snapshot = load_ledger()
    if not snapshot:
        return []
    published = published_media(db_path)  # strict: finished only
    errors: list[str] = []
    for remote_path, record in snapshot.items():
        if record.get("published_at_archive") or record.get("status", "complete") != "complete":
            continue
        campaign = published.get(Path(remote_path).name)
        if (not campaign or campaign.get("ambiguous") or record.get("campaign_id") != campaign["campaign_id"]
                or not record.get("archived")):
            continue
        if dry_run:
            print("  would refresh an archive note")
            continue
        try:
            archived = record["archived"]
            source, dest = _paths(remote_path, archived)
            note = build_note(remote_path, {}, campaign, archived, db_path).encode("utf-8")
            expected = _note_facts(note)
            with _state_lock(LEDGER):
                ledger = load_ledger()
                if ledger.get(remote_path) != record:
                    continue
                if "status" not in record:
                    # No ownership proof on legacy sidecars. Write a distinct,
                    # content-addressed note rather than overwriting them.
                    target = f"{dest}.published.{expected['sha256']}.txt"
                    _copy_note(note, target)
                else:
                    if (source != record["source"] or dest != record["destination"]
                            or not _matches(_stat(dest), record)):
                        raise _ArchiveError("archive identity conflict")
                    target = dest + ".txt"
                    previous = _stat(target)
                    if not _matches(previous, expected):
                        if not _matches(previous, record["note_facts"]):
                            raise _ArchiveError("archive note changed")
                        _copy_note(note, target, refresh=True)
                        if not _matches(_stat(target), expected):
                            raise _ArchiveError("archive note verification failed")
                ledger[remote_path].update(published_at_archive=True, note_refreshed_at=_now(),
                                           note_destination=target, note_facts=expected)
                save_ledger(ledger)
        except (_ArchiveError, OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
            errors.append("archive note refresh failed")
    return errors


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Archive published inbox media to the Drive archive")
    ap.add_argument("--db", type=Path, default=DEFAULT_DB)
    ap.add_argument("--state", type=Path, default=DEFAULT_STATE)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit", type=int, default=25, help="max objects per run")
    ap.add_argument("--include-scheduled", action="store_true",
                    help="also archive media that is scheduled but not published yet")
    ap.add_argument("--from-drive", action="store_true",
                    help="also reconcile objects that are no longer in state.json")
    args = ap.parse_args(argv)

    if not args.db.exists():
        print("database not found", file=sys.stderr)
        return 2
    try:
        plan = plan_archives(args.db, args.state, from_drive=args.from_drive,
                             include_scheduled=args.include_scheduled)
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, subprocess.SubprocessError):
        print("archive plan unavailable; check state, journal and listing", file=sys.stderr)
        return 1
    if not plan:
        print("nothing to archive")
        return 0
    print(f"{len(plan)} published inbox object(s) to archive")
    errors: list[str] = []
    for item in plan[: args.limit]:
        print("  checking archive item")
        if args.dry_run:
            continue
        error = apply_archive(item, args.state)
        if error:
            print(f"    ERROR: {error}", file=sys.stderr)
            errors.append(error)
    refresh_errors = refresh_published_notes(args.db, dry_run=args.dry_run)
    errors.extend(refresh_errors)
    if errors:
        _alert(errors)
        return 1
    return 0


def _alert(errors: list[str]) -> None:
    try:
        _load_dotenv()
        from myUtils import ops_alerts

        ops_alerts.send_ops_alert(
            subject="⚠️ inbox archive 失敗（Drive 收件匣會堆積）",
            body="\n".join(errors[:5]),
        )
    except Exception:  # noqa: BLE001 - alerting must never mask the failure code
        pass


if __name__ == "__main__":
    raise SystemExit(main())
