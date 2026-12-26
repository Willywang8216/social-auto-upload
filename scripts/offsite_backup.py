#!/usr/bin/env python3
"""Verified encrypted backup or isolated restore drill. See docs/ops-reliability.md."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid

if __name__ == '__main__':
    sys.dont_write_bytecode = True

if __package__:
    from . import ops_watchdog as ops, sqlite_backup as db
else:
    import ops_watchdog as ops
    import sqlite_backup as db

DB = 'db/database.db'
REQUIRED = {DB, DB + '.sha256', 'manifest.json'}
SAMPLE = 'media.sample'


def require(condition):
    if not condition:
        raise ValueError('verification failed')


def command(*args, stdin=subprocess.DEVNULL):
    # Never forward remote output, application logs, exception text or rows.
    return subprocess.run(args, check=True, timeout=1800, stdin=stdin,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL).stdout


@contextmanager
def locked(path):
    import fcntl  # same Linux lock as deploy and restore
    with path.open('ab') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def live_version(root):
    revision = (root / 'logs/ci-watch.state').read_text(encoding='ascii').strip()
    require(re.fullmatch('[a-f0-9]{40}', revision))
    fmt = '{{.Image}} {{index .Config.Labels "org.opencontainers.image.revision"}}'
    roles = command('docker', 'inspect', '-f', fmt, 'social-auto-upload',
                    'social-auto-upload-worker').decode('ascii').splitlines()
    require(len(roles) == 2 and roles[0] == roles[1])
    image, label = roles[0].split()
    require(label == revision and re.fullmatch('sha256:[0-9a-f]{64}', image))
    return dict(revision=revision, image=image)


def inventory(path):
    with db.read_connection(path) as conn:
        schema = [list(row) for row in conn.execute('SELECT type,name,sql FROM sqlite_master ORDER BY type,name')]
        totals = {}
        for table in ('campaigns', 'publish_jobs', 'publish_job_targets'):
            totals[table] = [list(row) for row in conn.execute(
                f'SELECT status,count(*) FROM {table} GROUP BY status ORDER BY status')]
        sources = [list(row) for row in conn.execute(
            'SELECT id,local_path,remote_path FROM campaign_artifacts ORDER BY id DESC')]
    return dict(schema=hashlib.sha256(json.dumps(schema).encode()).hexdigest(),
                totals=totals, sources=sources)


def sample(root, sources, output):
    for key, local, _remote in sources:
        if not local:
            continue
        path = root / local.removeprefix('/app/')
        if not path.is_relative_to(root) or '..' in path.parts or path.resolve() != path:
            continue
        if path.relative_to(root).parts[:1] not in (('videoFile',), ('uploads',), ('generated',)):
            continue
        if path.suffix.lower() not in ('.mp4', '.mov', '.jpg', '.jpeg', '.png', '.webp', '.webm', '.mp3'):
            continue
        if path.is_file() and 0 < path.stat().st_size <= 256 * 1024 ** 2:
            digest = db.sha256(path)
            shutil.copyfile(path, output)
            require(digest == db.sha256(output))
            return dict(artifact=key, sha256=digest, size=output.stat().st_size)
    return None  # still protect the DB, but never claim a sampled drill


def download(remote, receipt, dest):
    command('rclone', 'copyto', remote + receipt['object'], dest)
    require(dest.stat().st_size == receipt['bytes'] and db.sha256(dest) == receipt['sha256'])


def backup(root, work, remote, phase):
    recipient = os.environ['SAU_AGE_RECIPIENT']
    escrow = os.environ['SAU_CONFIG_ESCROW_REF']
    require(re.fullmatch('age1[a-z0-9]{58}', recipient) and re.fullmatch('[A-Za-z0-9._-]{1,128}', escrow))
    phase('snapshot')
    # Only pin the release while consulting live state, never for remote I/O.
    with locked(root / 'logs/ci-watch.lock'):
        version = live_version(root)
        snapshot_at = int(time.time())
        snapshot = db.snapshot(root / DB, work / DB)
    db.verify_restore(work / DB, temp_parent=work)
    phase('manifest')
    info = inventory(work / DB)
    media = sample(root, info['sources'], work / SAMPLE)
    manifest = dict(**version, config_escrow=escrow, snapshot=snapshot, media=media, inventory=info)
    ops.write_json(work / 'manifest.json', manifest)
    archive = work / 'private.tar.gz'
    with tarfile.open(archive, 'w:gz') as tar:
        for name in sorted(REQUIRED | ({SAMPLE} if media else set())):
            tar.add(work / name, arcname=name, recursive=False)
    phase('encrypt')
    cipher = work / f'sau-{snapshot_at}-{uuid.uuid4().hex}.tar.gz.age'
    command('age', '-r', recipient, '-o', cipher, archive)
    with cipher.open('rb') as stream:
        require(stream.readline(32) == b'age-encryption.org/v1\n')
    receipt = dict(**version, object=cipher.name, snapshot_at=snapshot_at, sha256=db.sha256(cipher),
                   bytes=cipher.stat().st_size, sampled=bool(media))
    phase('upload')
    command('rclone', 'copyto', '--immutable', cipher, remote + cipher.name)
    phase('readback')
    download(remote, receipt, work / 'readback.age')
    return dict(receipt, readback=True)


def unpack(archive, work):
    seen = set()
    with tarfile.open(archive, 'r:gz') as tar:
        for member in tar:
            name = member.name
            require(member.isfile() and name in REQUIRED | {SAMPLE} and name not in seen)
            seen.add(name)
            dest = work / name
            dest.parent.mkdir(exist_ok=True)
            with dest.open('xb') as output, tar.extractfile(member) as source:
                shutil.copyfileobj(source, output)
    require(REQUIRED <= seen)
    return ops.read_json(work / 'manifest.json')


SMOKE = '''
import os, pathlib, shutil, sys, threading
path = pathlib.Path(os.environ['SAU_DB_PATH'])
with path.open('xb') as out:
    shutil.copyfileobj(sys.stdin.buffer, out)
if os.environ.get('SAU_BUILD_REVISION') != sys.argv[1]:
    sys.exit(1)
before = set(threading.enumerate())
from myUtils.health_checks import database_ready
if not database_ready(path)[1]:
    sys.exit(1)
import wsgi
if not callable(wsgi.app) or set(threading.enumerate()) != before:
    sys.exit(1)
'''


def identity_file():
    identity = Path(os.environ['SAU_AGE_IDENTITY'])
    require(identity.is_absolute() and identity.is_file() and not identity.is_symlink()
            and not identity.stat().st_mode & 0o077)
    return identity


def drill(root, work, remote, phase):
    receipt = ops.read_json(root / 'logs/ops/backup.json')
    require(ops.valid_backup(receipt) and not ops.stale(receipt.get('success'), int(time.time()), ops.BACKUP_MAX))
    identity = identity_file()
    phase('download')
    cipher = work / 'download.age'
    download(remote, receipt, cipher)
    phase('decrypt')
    archive = work / 'private.tar.gz'
    command('age', '-d', '-i', identity, '-o', archive, cipher)
    phase('integrity')
    manifest = unpack(archive, work)
    for key in ('image', 'revision'):
        require(manifest[key] == receipt[key])
    require(manifest['config_escrow'] and manifest['snapshot'] == db.verify_snapshot(work / DB))
    restored = work / 'isolated/database.db'
    db.restore(work / DB, restored, offline=True)
    with db.read_connection(restored) as conn:
        require([tuple(row) for row in conn.execute('PRAGMA integrity_check')] == [('ok',)])
    info = inventory(restored)
    require(info == manifest['inventory'])
    phase('media')
    media = manifest['media']
    require(media and any(row[0] == media['artifact'] for row in info['sources']))
    require((work / SAMPLE).stat().st_size == media['size'] > 0 and db.sha256(work / SAMPLE) == media['sha256'])
    phase('startup')
    # Copy via stdin to disposable tmpfs, no host mounts or production environment.
    with restored.open('rb') as stream:
        command('docker', 'run', '--rm', '-i', '--pull', 'never', '--network', 'none', '--read-only',
                '--no-healthcheck', '--log-driver', 'none', '--cap-drop', 'ALL', '--user', '65534:65534',
                '--security-opt', 'no-new-privileges', '--tmpfs', '/tmp:rw,nosuid,nodev,mode=1777',
                '--tmpfs', '/app/logs:rw,nosuid,nodev,mode=1777', '--tmpfs', '/app/cookies:rw,nosuid,nodev,mode=1777',
                '-e', 'HOME=/tmp', '-e', 'SAU_TESTING=1', '-e', 'APP_ENV=testing', '-e', 'SAU_PROCESS_ROLE=web',
                '-e', 'SAU_DB_PATH=/tmp/database.db', '--entrypoint', 'python', receipt['image'],
                '-B', '-c', SMOKE, receipt['revision'], stdin=stream)
    return dict(receipt, backup_success=receipt['success'], startup=True, schema=info['schema'],
                integrity='ok', totals_verified=True, sampled=True)


def run(root, job):
    directory = root / 'logs/ops'
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    attempt = directory / f'{job}-attempt.json'
    started = int(time.time())
    state = dict(start=started, status='running')

    def phase(name):
        state.update(phase=name)
        ops.write_json(attempt, state)

    with locked(directory / f'{job}.lock'):
        try:
            phase('config')
            remote = os.environ['SAU_BACKUP_REMOTE'].rstrip('/') + '/'
            require(re.fullmatch(r'[A-Za-z0-9][\w.-]+:[\w./-]+/', remote) and '..' not in remote)
            with tempfile.TemporaryDirectory(prefix='sau-private-') as temp:
                action = backup if job == 'backup' else drill
                result = action(root, Path(temp), remote, phase)
            phase('receipt')
            result.update(start=started, success=int(time.time()))
            result['duration_s'] = result['success'] - started
            ops.write_json(directory / 'history' / f'{job}-{uuid.uuid4().hex}.json', result)
            ops.write_json(directory / f'{job}.json', result)
        except Exception:
            ops.write_json(attempt, dict(state, status='failed'))
            raise
        ops.write_json(attempt, dict(state, status='success'))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('job', choices=('backup', 'drill'))
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args()
    if args.dry_run:
        print('DRY RUN: would perform', args.job, 'with encrypted offsite storage; no actions taken')
        return 0
    os.umask(0o077)
    try:
        root = Path(os.environ.get('SAU_PROJECT_DIR', Path(__file__).resolve().parents[1])).resolve(strict=True)
        run(root, args.job)
    except Exception:
        print(f'{args.job} failed or locked; inspect logs/ops/{args.job}-attempt.json', file=sys.stderr)
        return 1
    print(f'{args.job} verified; receipt in logs/ops/{args.job}.json')
    return 0


if __name__ == '__main__':
    sys.exit(main())
