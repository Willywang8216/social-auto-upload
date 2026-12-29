"""Local-only Drive eviction and worker restore exercise. No subprocess is executed."""
import hashlib
import json
import os
import sqlite3
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from db.createTable import bootstrap
from myUtils import media_restore, offload_guard as guard


@pytest.fixture
def drive(tmp_path, monkeypatch):
    db = tmp_path / 'test.db'
    bootstrap(db)
    root = tmp_path / 'generated'
    key = 'nested/clip [1].mp4'
    source = root / key
    source.parent.mkdir(parents=True)
    content = b'\x00\x00\x00\x18ftypisom' + bytes(128)
    source.write_bytes(content)
    os.utime(source, (time.time() - 900,) * 2)
    sha = hashlib.sha256(content).hexdigest()
    endpoint = 'sau/inbox/generated'
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO storage_backends (slug,provider,bucket,region,endpoint,access_key,secret_key,enabled) "
                     "VALUES ('fixture','rclone','offline','',?,'','',1)", (endpoint,))
        conn.execute('INSERT INTO file_records (filename,filesize,file_path) VALUES (?,?,?)',
                     (source.name, len(content), 'generated/' + key))
    args = db, 'offline:sau', root, key, endpoint, 'fake', 'empty', tmp_path / 'evidence.db'
    env = SimpleNamespace(db=db, source=source, args=args, sha=sha, key=key, content=content,
                          remote=None, fault='', checks=0, stats=0, unlinks=0)

    def pin():
        with sqlite3.connect(db) as conn:
            job = conn.execute("INSERT INTO publish_jobs(idempotency_key,platform,payload_json) VALUES('fixture','tiktok',?)",
                               (json.dumps({'artifacts': [{'local_path': '/app/generated/' + key}]}),)).lastrowid
            conn.execute("INSERT INTO publish_job_targets(job_id,account_ref,file_ref,status,schedule_at) "
                         "VALUES(?,'account:1','other.mp4','pending','2100-01-01T00:00:00')", (job,))
    env.pin = pin

    def fake(cmd, **kwargs):
        output = b''
        if cmd[0] == 'sudo':
            assert cmd == ['sudo', '-n', 'rm', '--', str(source)]
            env.unlinks += 1
            source.unlink()
        elif cmd[3] == 'copyto':
            assert '--immutable' in cmd and '--ignore-existing' in cmd
            assert cmd[5] == 'offline:' + endpoint + '/' + key
            if env.remote is None:
                env.remote = source.read_bytes()
            if env.fault == 'changed':
                source.write_bytes(b'changed')
        elif cmd[3] == 'lsjson':
            if '--stat' in cmd:
                env.stats += 1
                if env.stats == 3:
                    if env.fault == 'interrupt':
                        raise subprocess.TimeoutExpired(cmd, 1)
                    if env.fault == 'late_job':
                        pin()
                    if env.fault == 'mapping':
                        with sqlite3.connect(db) as conn:
                            conn.execute("UPDATE file_records SET storage_key='other'")
            obj = dict(Name=source.name, Size=len(env.remote), ID='id-1', IsDir=False,
                       Hashes={'SHA-256': hashlib.sha256(env.remote).hexdigest()})
            if env.fault == 'missing':
                obj['Hashes'] = {}
            if env.fault == 'replaced' and env.stats > 1:
                obj['ID'] = 'id-2'
            siblings = [obj, obj] if env.fault == 'duplicate' else [obj]
            output = json.dumps(obj if '--stat' in cmd else siblings).encode()
        else:
            assert cmd[3] == 'check' and '--download' in cmd and '--files-from-raw' in cmd
            env.checks += 1
            output = b'' if env.fault == 'empty_match' else kwargs['input']
        return SimpleNamespace(stdout=output)
    monkeypatch.setattr(guard, 'subprocess', SimpleNamespace(run=fake, TimeoutExpired=subprocess.TimeoutExpired,
        CalledProcessError=subprocess.CalledProcessError, PIPE=subprocess.PIPE, DEVNULL=subprocess.DEVNULL))
    return env


@pytest.mark.parametrize('fault', ['missing', 'duplicate', 'changed', 'replaced', 'empty_match', 'mapping', 'conflict', 'unknown'])
def test_unsafe_eviction_keeps_source(drive, fault):
    drive.fault = fault
    if fault == 'conflict':
        drive.remote = bytes(len(drive.content))
    if fault == 'unknown':
        with sqlite3.connect(drive.db) as conn:
            conn.execute('UPDATE storage_backends SET enabled=0')
    assert guard.main(drive.args) != 0
    assert drive.source.exists() and drive.unlinks == 0
    if fault == 'unknown':
        assert drive.remote is None


@pytest.mark.parametrize('before', [True, False])
def test_queued_media_pinned_even_after_mapping_commit(drive, before):
    if before:
        drive.pin()
    else:
        drive.fault = 'late_job'
    assert guard.offload(*drive.args) == 'pinned'
    assert drive.source.read_bytes() == drive.content and drive.unlinks == 0
    assert (drive.remote is None) == before


def test_restart_requires_fresh_check_and_restores_exact_bytes(drive, monkeypatch):
    drive.fault = 'interrupt'
    assert guard.main(drive.args) == 75 and drive.source.exists()
    with sqlite3.connect(drive.db) as conn:
        conn.row_factory = sqlite3.Row
        record = dict(conn.execute('SELECT * FROM file_records').fetchone())
        backend = dict(conn.execute('SELECT * FROM storage_backends WHERE id=?', (record['storage_backend_id'],)).fetchone())
    assert record['sha256'] == drive.sha and record['storage_key'] == drive.key
    drive.fault = ''
    assert guard.offload(*drive.args).startswith('evicted')
    assert drive.checks == 2 and drive.unlinks == 1 and not drive.source.exists()
    def download(route, key, temporary, **kwargs):
        assert route['endpoint'] == 'sau/inbox/generated' and key == drive.key
        temporary.write_bytes(drive.remote)
    monkeypatch.setattr(media_restore.media_remote_storage, 'download_from_backend', download)
    monkeypatch.setattr(media_restore, 'probe_source', lambda *a, **kw: {'size_bytes': len(drive.remote)})
    artifact = {'file_record_id': record['id'], 'sha256': drive.sha, 'size_bytes': len(drive.content)}
    media_restore.restore_artifact(drive.source, artifact, [{'backend': backend, 'storage_key': record['storage_key']}],
                                   db_path=drive.db, reserve_bytes=0, required_checksum=True)
    assert drive.source.read_bytes() == drive.content


def test_cron_uses_guard_and_preserves_recovery_copies():
    main = (Path(__file__).parents[1] / 'offload_to_drive.sh').read_text(encoding='utf8').split('offload start')[-1]
    assert 'myUtils.offload_guard' in main and 'purge_verified_sources' not in main
    assert not any(guard.safe_key('generated', name) for name in ('../clip', 'clip.prior', '.tmp', 'clip\nother'))
