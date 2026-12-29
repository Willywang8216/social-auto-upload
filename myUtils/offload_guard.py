"""Fail-closed decisions shared by the Drive planner and the final eviction fence.

Host cron uses system Python: keep imports stdlib-only apart from the canonical
layout and integrity helpers. No remote work while holding an application lock.
"""
from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import sqlite3
import stat
import subprocess
import tempfile
import time
from contextlib import closing
from pathlib import Path

from myUtils import drive_layout, media_integrity


class Deferred(Exception):
    """Provider could not prove this object; retry at the next cron tick."""


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON keys")
    return result


def _object(raw):
    value = json.loads(raw, object_pairs_hook=_unique)
    if not isinstance(value, dict):
        raise ValueError("expected JSON object")
    return value


def live_keys(conn):
    """Pin ALL outstanding work, regardless of date, URL or mapping hints.

    Keep the transfer-root-relative exclusion format (a collision across roots
    conservatively pins both). Also follow campaign and original record IDs:
    an encoded part's path alone does not protect its raw input.
    """
    keys, records, campaigns = set(), set(), set()

    def pin(value):
        if value is None or value == "":
            return
        if not isinstance(value, str) or any(ord(c) < 32 for c in value):
            raise ValueError("invalid live path")
        path = posixpath.normpath(value.strip().replace("\\", "/"))
        if path.startswith("campaign_post:"):
            post = conn.execute("SELECT campaign_id, file_record_ids_json FROM campaign_posts WHERE id=?",
                                (int(path.split(":", 1)[1]),)).fetchone()
            if post:
                campaigns.add(post[0])
                visit({"fileRecordIds": json.loads(post[1] or "[]")})
            return
        if path.startswith("../") or path == "..":
            raise ValueError("ambiguous live path")
        # Use the FIRST media root, even for paths containing another root.
        match = re.search(r"(?:^|/)(?:videoFile|generated|uploads)/(.+)$", path)
        keys.add(match[1] if match else path)
        if not path.startswith("/"):
            keys.add(path)  # legacy bare key, including nested media markers

    def visit(data):
        if not isinstance(data, dict):
            raise ValueError("invalid live media descriptor")
        for key, value in data.items():
            if value is None:
                continue
            if key in {"local_path", "localPath", "file_ref", "fileRef", "thumbnail", "file_path", "filePath"}:
                pin(value)
            elif key in {"file_record_id", "source_file_record_id", "fileRecordId", "sourceFileRecordId"}:
                records.add(int(value))
            elif key in {"campaignId", "campaign_id"}:
                campaigns.add(int(value))
            elif key in {"mediaFilePaths", "threadFileRefs", "fileRefs", "fileRecordIds", "artifacts"}:
                if not isinstance(value, list):
                    raise ValueError("invalid live media list")
                for item in value:
                    if key == "artifacts":
                        visit(item)
                    elif key == "fileRecordIds":
                        records.add(int(item))
                    else:
                        pin(item)
            elif isinstance(value, dict):
                visit(value)
            elif isinstance(value, list):
                for item in value:
                    if isinstance(item, dict):
                        visit(item)

    rows = conn.execute("""
        SELECT j.payload_json, t.file_ref, t.checkpoint_json
        FROM publish_job_targets t LEFT JOIN publish_jobs j ON j.id=t.job_id
        WHERE t.status NOT IN ('succeeded','failed','cancelled') OR t.status IS NULL
           OR NOT json_valid(COALESCE(t.checkpoint_json,'{}'))
           OR (COALESCE(t.delivery_state,'') <> 'delivered' AND (
                 json_extract(t.checkpoint_json,'$.submission_started')=1
              OR json_extract(t.checkpoint_json,'$.provider_receipt') IS NOT NULL
              OR t.id IN (SELECT target_id FROM sociamonials_delivered_assets)))
    """)
    for payload, ref, checkpoint in rows:
        pin(ref)
        visit(_object(payload))
        if checkpoint is not None:
            visit(_object(checkpoint))
    campaigns.update(row[0] for row in conn.execute(
        "SELECT id FROM campaigns WHERE status IN ('preparing','needs_review','draft')"))
    for campaign_id in campaigns.copy():
        row = conn.execute("SELECT metadata_json,media_group_id FROM campaigns WHERE id=?", (campaign_id,)).fetchone()
        if not row:
            continue
        prep = _object(row[0]).get("prepRequest")
        if prep is not None:
            visit(prep)
        for local_path, source in conn.execute(
                "SELECT local_path,source_file_record_id FROM campaign_artifacts WHERE campaign_id=?", (campaign_id,)):
            pin(local_path)
            if source is not None:
                records.add(source)
        records.update(r[0] for r in conn.execute(
            "SELECT file_record_id FROM media_group_items WHERE media_group_id=? UNION "
            "SELECT primary_video_file_id FROM media_groups WHERE id=?", (row[1], row[1])) if r[0] is not None)
    for record_id in records:
        row = conn.execute("SELECT file_path FROM file_records WHERE id=?", (record_id,)).fetchone()
        if row:
            pin(row[0])
    return keys


def safe_key(root, key):
    return (root in drive_layout.MEDIA_ROOTS and key and key == key.strip()
            and not re.search(r"[\\:\x00-\x1f\x7f]", key) and len(key.splitlines()) == 1
            and all(part not in {"", ".", ".."} for part in key.split("/"))
            and not any(part.startswith('.') or '.prior' in part or part.endswith(('.part', '.tmp'))
                        for part in key.split('/'))
            and not (root == "videoFile" and key.startswith("_library/")))


def _stamp(path):
    s = path.lstat()
    if not stat.S_ISREG(s.st_mode) or path.resolve(strict=True) != path.absolute():
        raise ValueError("non-regular or aliased source")
    return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns


def _database(db):
    conn = sqlite3.connect(Path(db).resolve().as_uri() + "?mode=rw", uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def _mapping(conn, dst, root, key, endpoint, size, sha):
    """Require one unambiguous worker-visible row and one enabled backend."""
    remote, prefix = dst.split(":", 1)
    if (not safe_key(root, key) or not remote or prefix != "sau" or endpoint not in
            {f"sau/{root}", f"sau/inbox/{root}", f"sau/published/{root}"}):
        raise ValueError("invalid restore route")
    backends = conn.execute("SELECT id FROM storage_backends WHERE provider='rclone' AND bucket=? "
                            "AND endpoint=? AND enabled=1", (remote, endpoint)).fetchall()
    if len(backends) != 1 or not backends[0][0]:
        raise ValueError("missing or ambiguous backend")
    backend = backends[0][0]
    aliases = [f"{root}/{key}", f"/app/{root}/{key}"]
    if root == "videoFile" and not key.startswith(("videoFile/", "uploads/", "generated/")):
        aliases.append(key)
    placeholders = ",".join("?" for _ in aliases)
    rows = conn.execute(f"SELECT id,file_path,sha256,size_bytes,storage_key,storage_backend_id FROM file_records "
                        f"WHERE file_path IN ({placeholders}) OR (storage_backend_id=? AND storage_key=?)",
                        (*aliases, backend, key)).fetchall()
    if len(rows) != 1 or rows[0]["file_path"] not in aliases:
        raise ValueError("missing or ambiguous file registration")
    row = dict(rows[0])
    if row["storage_backend_id"] is not None:
        old = conn.execute("SELECT provider,bucket,endpoint,enabled FROM storage_backends WHERE id=?",
                           (row["storage_backend_id"],)).fetchone()
        if (not old or old[0] != "rclone" or old[1] != remote or old[3] != 1
                or drive_layout.split_endpoint(old[2])[1] != root or row["storage_key"] != key):
            raise ValueError("conflicting prior registration")
    elif row["storage_key"]:
        raise ValueError("orphan storage key")
    if (media_integrity.expected_sha256(row) not in (None, sha) or row["size_bytes"] not in (None, size)):
        raise ValueError("registered byte conflict")
    return row, backend


def _write_mapping(conn, record_id, backend, key, size, sha):
    changed = conn.execute("UPDATE file_records SET filesize=?, storage_key=?, storage_backend_id=?, "
                           "sha256=?, size_bytes=? WHERE id=?", (size, key, backend, sha, size, record_id))
    if changed.rowcount != 1:
        raise ValueError("registration changed")


def register(db, dst, source_root, key, size, endpoint, sha, verified_path):
    """Registration only. Never grants eviction authority."""
    path = Path(verified_path)
    if path != Path(source_root) / key or not safe_key(Path(source_root).name, key):
        raise ValueError("invalid source")
    before = _stamp(path)
    facts = media_integrity.verify_artifact(path, {"sha256": sha or None, "size_bytes": int(size)})
    with closing(_database(db)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row, backend = _mapping(conn, dst, Path(source_root).name, key, endpoint, int(size), facts["sha256"])
        if _stamp(path) != before:
            raise ValueError("source changed")
        _write_mapping(conn, row["id"], backend, key, int(size), facts["sha256"])


def _provider(rc, spec, key, size, sha, local):
    response = rc("lsjson", spec, "--stat", "--hash", timeout=60)
    try:
        data = _object(response)
        name = key.rsplit("/", 1)[-1]
        # Drive permits duplicate names. A stat by path alone can arbitrarily
        # select one of them; the restore client might receive a different one.
        siblings = json.loads(rc('lsjson', spec.rsplit('/', 1)[0], '--max-depth', '1', timeout=60),
                              object_pairs_hook=_unique)
        if not isinstance(siblings, list) or not all(isinstance(o, dict) and isinstance(o.get('Name'), str)
                                                     for o in siblings):
            raise Deferred('directory_listing')
        matches = [o for o in siblings if o['Name'].casefold() == name.casefold()]
        if (len(matches) != 1 or matches[0]['Name'] != name or matches[0].get('IsDir') is not False
                or matches[0].get('ID') != data.get('ID') or matches[0].get('Size') != size):
            raise Deferred('ambiguous_object')
        if (data.get("IsDir") is not False or data.get("Name") != name
                or data.get("Path", name) not in (name, key, spec.split(":", 1)[1])
                or type(data.get("Size")) is not int or data["Size"] != size
                or not isinstance(data.get("ID"), str) or not re.fullmatch(r"[\w-]+", data["ID"])
                or not isinstance(data.get("Hashes"), dict)):
            raise Deferred("identity")
        hashes = {}
        for label, digest in data["Hashes"].items():
            algorithm = label.lower().replace("-", "")
            if algorithm not in ("sha256", "md5", "sha1"):
                continue
            if not isinstance(digest, str) or hashes.setdefault(algorithm, digest.lower()) != digest.lower():
                raise Deferred("conflicting_hashes")
            if algorithm != 'sha256' and not re.fullmatch('[a-f0-9]{%d}' % (32 if algorithm == 'md5' else 40), digest.lower()):
                raise Deferred('invalid_hash')
        if hashes.get("sha256") != sha:
            raise Deferred("sha256")
        for algorithm in ('md5', 'sha1'):
            if algorithm in hashes:
                media_integrity.verify_provider_checksum(local, {'algorithm': algorithm, 'value': hashes[algorithm]})
        return hashlib.sha256(data["ID"].encode()).hexdigest()
    except (TypeError, ValueError) as exc:
        raise Deferred("malformed_proof") from exc


def _evidence(path, spec, identity, record_id, sha, size):
    """Durable, redacted receipt. Replay still requires a fresh download check."""
    if path.is_symlink():
        raise ValueError("unsafe evidence ledger")
    key = hashlib.sha256(spec.encode()).hexdigest()
    facts = identity, record_id, sha, size
    with closing(sqlite3.connect(path, timeout=5)) as ledger, ledger:
        ledger.execute("PRAGMA synchronous=FULL")
        ledger.execute("CREATE TABLE IF NOT EXISTS verified(route TEXT PRIMARY KEY, object_id_hash TEXT, "
                       "record_id INTEGER, sha256 TEXT, size_bytes INTEGER, verified_at TEXT)")
        ledger.execute("INSERT OR IGNORE INTO verified VALUES (?,?,?,?,?,CURRENT_TIMESTAMP)", (key, *facts))
        if ledger.execute("SELECT object_id_hash,record_id,sha256,size_bytes FROM verified WHERE route=?",
                          (key,)).fetchone() != facts:
            raise ValueError("provider identity changed since verification")
        ledger.execute("UPDATE verified SET verified_at=CURRENT_TIMESTAMP WHERE route=?", (key,))


def _restorable(path):
    # Match media_restore._accepted_media without importing application/network
    # dependencies into system Python. An arbitrary successful upload is not a
    # recoverable media object (e.g. a JSON error saved as .mp4).
    with path.open("rb") as stream:
        header = stream.read(32)
    return (header.startswith((b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n", b"GIF87a", b"GIF89a",
                               b"\x1aE\xdf\xa3", b"OggS", b"ID3", b"BM")) or
            (len(header) >= 12 and header[4:8] == b"ftyp") or
            (header.startswith(b"RIFF") and header[8:12] in {b"WEBP", b"AVI ", b"WAVE"}))


def offload(db, dst, source_root, key, endpoint, binary, config, evidence):
    root = Path(source_root).name
    if not safe_key(root, key):
        raise ValueError("unsafe path")
    source = Path(source_root) / key
    stamp = _stamp(source)
    size = stamp[2]
    if not 0 < size <= 512 * 1024 * 1024 or time.time_ns() - stamp[3] < 600_000_000_000:
        raise ValueError("outside restore size or age bounds")
    spec = drive_layout.remote_spec(dst.split(":", 1)[0], endpoint, key)
    deadline = time.monotonic() + 600

    def rc(*args, timeout=240, stdin=None):
        budget = min(timeout, deadline - time.monotonic())
        if budget <= 0:
            raise Deferred("deadline")
        command = [binary, "--config", config, *args, "--contimeout", "10s", "--timeout", "45s",
                   "--retries", "1", "--low-level-retries", "2"]
        try:
            return subprocess.run(command, input=stdin, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                  timeout=budget, check=True).stdout
        except subprocess.TimeoutExpired as exc:
            raise Deferred(f"{args[0]}_timeout") from exc
        except subprocess.CalledProcessError as exc:
            raise Deferred(f"{args[0]}_rc{exc.returncode}") from exc

    with tempfile.TemporaryDirectory(prefix="sau-offload-") as temp, closing(_database(db)) as conn:
        if key in live_keys(conn):
            return "pinned"
        local = source
        if not os.access(source, os.R_OK):
            local = Path(temp) / key
            local.parent.mkdir(parents=True, exist_ok=True)
            with local.open("xb") as output:
                subprocess.run(["sudo", "-n", "cat", "--", str(source)], stdout=output,
                               stderr=subprocess.DEVNULL, timeout=60, check=True)
        if not _restorable(local):
            raise ValueError("unsupported restore signature")
        sha = media_integrity.verify_artifact(local, {"size_bytes": size})["sha256"]
        route = dst, root, key, endpoint, size, sha
        row, backend = _mapping(conn, *route)
        if _stamp(source) != stamp:
            raise ValueError("source changed before copy")
        rc("copyto", str(local), spec, "--immutable", "--ignore-existing")
        identity = _provider(rc, spec, key, size, sha, local)
        # Do not accept a zero exit from a filter that matched NOTHING.
        literal = (key + "\n").encode()
        match = rc("check", str(Path(temp) if local != source else source_root), spec.removesuffix("/" + key),
                   "--download", "--one-way", "--files-from-raw", "-", "--match", "-", stdin=literal)
        if match != literal:
            raise Deferred("download_match")
        if _provider(rc, spec, key, size, sha, local) != identity:
            raise Deferred("object_changed")
        if media_integrity.sha256_file(local) != sha or _stamp(source) != stamp:
            raise ValueError("source changed during check")
        _evidence(Path(evidence), spec, identity, row["id"], sha, size)
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            if key in live_keys(conn):
                return "pinned"
            if _mapping(conn, *route) != (row, backend) or _stamp(source) != stamp:
                raise ValueError("registration raced")
            _write_mapping(conn, row["id"], backend, key, size, sha)
        # The mapping is durable BEFORE unlink. Re-read after commit: a crash,
        # trigger or concurrent writer cannot turn a stale proof into permission.
        if _provider(rc, spec, key, size, sha, local) != identity:
            raise Deferred("object_changed")
        if local != source:
            result = subprocess.run(["sudo", "-n", "sha256sum", "--", str(source)], stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, timeout=60, check=True)
            actual = result.stdout.split()[0].decode()
        else:
            actual = media_integrity.sha256_file(source)
        if actual != sha:
            raise ValueError("source changed after commit")
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            if key in live_keys(conn):
                return "pinned"
            expected = dict(row, storage_key=key, storage_backend_id=backend, sha256=sha, size_bytes=size)
            if _mapping(conn, *route) != (expected, backend) or _stamp(source) != stamp:
                raise ValueError("restore mapping or source changed")
            subprocess.run(["sudo", "-n", "rm", "--", str(source)], stderr=subprocess.DEVNULL, timeout=5, check=True)
            if os.path.lexists(source):
                raise ValueError("source still present")
        return f"evicted record={row['id']} size={size} sha256={sha} object_id_hash={identity}"


def main(args):
    # No provider stderr, secrets or raw command lines in cron logs.
    try:
        print(offload(*args))
    except Deferred as exc:
        print(f'deferred: {exc}')
        return 75
    except Exception as exc:
        print(f'offload refused: {type(exc).__name__}')
        return 1
    return 0


if __name__ == '__main__':
    import sys
    raise SystemExit(main(sys.argv[1:]))
