"""No external services: fake command boundary, synthetic SQLite, disposable shell fixtures."""
from contextlib import closing, nullcontext
import io
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tarfile
from types import SimpleNamespace

import pytest

from scripts import offsite_backup as offsite, ops_watchdog as ops

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
REV = 'a' * 40
IMAGE = 'sha256:' + 'b' * 64
NOW = 1_800_000_000
BASH = r'C:\Program Files\Git\bin\bash.exe' if os.name == 'nt' else shutil.which('bash')


@pytest.fixture
def remote(tmp_path, monkeypatch):
    for folder in ('db', 'logs', 'generated'):
        (tmp_path / folder).mkdir()
    (tmp_path / 'logs/ci-watch.state').write_text(REV)
    (tmp_path / '.env').write_text('PRIVATE')
    (tmp_path / 'generated/test.mp4').write_bytes(b'media')
    with closing(sqlite3.connect(tmp_path / offsite.DB)) as conn:
        conn.executescript('''
            CREATE TABLE campaigns(status TEXT);
            CREATE TABLE publish_jobs(status TEXT);
            CREATE TABLE publish_job_targets(status TEXT);
            INSERT INTO publish_job_targets VALUES ('running'),('running'),('pending');
            CREATE TABLE campaign_artifacts(id INTEGER,local_path TEXT,remote_path TEXT);
            INSERT INTO campaign_artifacts VALUES (1,'/app/generated/test.mp4','PRIVATE');
        ''')
    fake = SimpleNamespace(objects={}, sealed={}, fault='', starts=0)
    monkeypatch.setenv('SAU_BACKUP_REMOTE', 'test:site')
    monkeypatch.setenv('SAU_AGE_RECIPIENT', 'age1' + 'a' * 58)
    monkeypatch.setenv('SAU_CONFIG_ESCROW_REF', 'PRIVATE')
    monkeypatch.setattr(offsite, 'locked', lambda path: nullcontext())
    monkeypatch.setattr(offsite, 'identity_file', lambda: tmp_path / 'fake-identity')

    def command(*args, stdin=None):
        if args[:2] == ('docker', 'inspect'):
            return (f'{IMAGE} {REV}\n' * 2).encode()
        if args[:2] == ('age', '-r'):
            if fake.fault == 'encrypt':
                raise ValueError('PRIVATE')
            data = args[-1].read_bytes()
            with tarfile.open(fileobj=io.BytesIO(data)) as tar:
                assert set(tar.getnames()) <= offsite.REQUIRED | {offsite.SAMPLE}
            # Opaque handle in place of real encryption. No key material required.
            handle = f'age-encryption.org/v1\n{len(fake.sealed)}'.encode()
            fake.sealed[handle] = data
            args[-2].write_bytes(handle)
        elif args[:2] == ('age', '-d'):
            args[-2].write_bytes(fake.sealed[args[-1].read_bytes()])
        elif args[:3] == ('rclone', 'copyto', '--immutable'):
            assert args[-1].startswith('test:site/sau-') and args[-1] not in fake.objects
            assert args[-2].read_bytes() in fake.sealed
            fake.objects[args[-1]] = args[-2].read_bytes()
        elif args[:2] == ('rclone', 'copyto'):
            data = fake.objects[args[-2]]
            if fake.fault == 'readback':
                data = data[:-1] + b'!'
            args[-1].write_bytes(data)
        elif args[:2] == ('docker', 'run'):
            assert args[args.index('--network') + 1] == 'none'
            assert args[args.index('--pull') + 1] == 'never'
            assert '--mount' not in args and '-v' not in args and '--env-file' not in args
            assert '--read-only' in args and IMAGE in args and args[-1] == REV
            compile(args[-2], 'smoke', 'exec')
            assert Path(stdin.name) != tmp_path / offsite.DB
            assert offsite.inventory(Path(stdin.name))['totals']['publish_job_targets'] == [['pending', 1], ['running', 2]]
            if fake.fault == 'startup':
                raise ValueError('PRIVATE')
            fake.starts += 1
        else:
            pytest.fail('unexpected command')

    monkeypatch.setattr(offsite, 'command', command)
    return fake


def test_backup_drill_and_freshness(tmp_path, remote):
    state = tmp_path / 'logs/ops'
    original = (tmp_path / offsite.DB).read_bytes()
    offsite.run(tmp_path, 'backup')
    offsite.run(tmp_path, 'backup')
    assert len(remote.objects) == 2
    offsite.run(tmp_path, 'drill')
    assert remote.starts == 1 and (tmp_path / offsite.DB).read_bytes() == original
    assert len(list((state / 'history').glob('*.json'))) == 3
    assert all('PRIVATE' not in p.read_text() for p in state.rglob('*.json'))
    receipt = ops.read_json(state / 'backup.json')
    assert receipt['readback'] and receipt['revision'] == REV
    assert ops.read_json(state / 'drill.json')['object'] == receipt['object']
    deadline = receipt['success'] + 36 * 3600
    assert not list(ops.recovery_alerts(state, deadline))
    assert list(ops.recovery_alerts(state, deadline + 1)) == ['backup:missing_or_stale']
    assert 'drill:missing_or_stale' in ops.recovery_alerts(state, deadline + ops.DRILL_MAX)


@pytest.mark.parametrize(('job', 'fault'), [('backup', 'encrypt'), ('backup', 'readback'),
                                            ('drill', 'readback'), ('drill', 'startup')])
def test_failure_never_replaces_good_evidence(tmp_path, remote, job, fault):
    state = tmp_path / 'logs/ops'
    offsite.run(tmp_path, 'backup')
    offsite.run(tmp_path, 'drill')
    before = (state / f'{job}.json').read_bytes()
    remote.fault = fault
    with pytest.raises(ValueError):
        offsite.run(tmp_path, job)
    assert (state / f'{job}.json').read_bytes() == before
    assert ops.read_json(state / f'{job}-attempt.json')['status'] == 'failed'
    assert remote.starts == 1
    if fault == 'encrypt':
        assert len(remote.objects) == 1


@pytest.mark.parametrize('damage', ['inventory', 'sample', 'snapshot'])
def test_drill_rejects_internal_mismatch(tmp_path, remote, monkeypatch, damage):
    offsite.run(tmp_path, 'backup')
    unpack = offsite.unpack

    def damage_bundle(archive, work):
        result = unpack(archive, work)
        if damage == 'inventory':
            result['inventory']['totals']['publish_job_targets'] = []
        elif damage == 'sample':
            (work / offsite.SAMPLE).write_bytes(b'other')
        else:
            (work / offsite.DB).write_bytes(b'bad')
        return result

    monkeypatch.setattr(offsite, 'unpack', damage_bundle)
    with pytest.raises((ValueError, offsite.db.BackupError)):
        offsite.run(tmp_path, 'drill')
    assert not (tmp_path / 'logs/ops/drill.json').exists() and not remote.starts


def test_no_sample_keeps_database_but_not_a_passing_drill(tmp_path, remote):
    (tmp_path / 'generated/test.mp4').unlink()
    offsite.run(tmp_path, 'backup')
    with pytest.raises(ValueError):
        offsite.run(tmp_path, 'drill')
    receipt = ops.read_json(tmp_path / 'logs/ops/backup.json')
    assert 'backup:no_media_sample' in ops.recovery_alerts(tmp_path / 'logs/ops', receipt['success'])


@pytest.mark.parametrize(('job', 'threshold'), [('ci', 600), ('gate', 3900)])
def test_tick_clock_and_false_success(tmp_path, job, threshold):
    ops.beat(tmp_path, job, 'start', '', NOW)
    ops.beat(tmp_path, job, 'success', REV, NOW + 1)
    assert not list(ops.job_alerts(tmp_path, job, NOW + threshold))
    assert f'{job}:missing_tick' in ops.job_alerts(tmp_path, job, NOW + threshold + 1)
    ops.beat(tmp_path, job, 'locked', '', NOW + 10)
    ops.beat(tmp_path, job, 'locked', '', NOW + threshold + 11)
    assert f'{job}:lock_stalled' in ops.job_alerts(tmp_path, job, NOW + threshold + 12)
    ops.beat(tmp_path, job, 'start', '', NOW + threshold + 20)
    ops.beat(tmp_path, job, 'fetch_failed', '', NOW + threshold + 21)
    assert f'{job}:fetch_failed' in ops.job_alerts(tmp_path, job, NOW + threshold + 22)
    assert ops.read_json(tmp_path / f'{job}.json')['success'] == NOW + 1


def test_waiting_gate_and_backend_progress(tmp_path):
    ops.beat(tmp_path, 'gate', 'start', '', NOW)
    ops.beat(tmp_path, 'gate', 'wait-backend-3.12', REV, NOW + 1)
    assert not list(ops.job_alerts(tmp_path, 'gate', NOW + 42 * 60))
    ops.beat(tmp_path, 'gate', 'locked', '', NOW + 3600)
    assert not list(ops.job_alerts(tmp_path, 'gate', NOW + 5500))
    assert list(ops.job_alerts(tmp_path, 'gate', NOW + 5800)) == ['gate:stalled']
    assert ops.read_json(tmp_path / 'gate.json')['target'] == REV
    for elapsed in (0, 42 * 60, 14500):
        ops.beat(tmp_path, 'ci', 'start', '', NOW + elapsed)
        ops.beat(tmp_path, 'ci', 'waiting_gate', REV, NOW + elapsed + 1)
        assert bool(list(ops.job_alerts(tmp_path, 'ci', NOW + elapsed + 2))) == (elapsed > 14400)
    assert ops.read_json(tmp_path / 'ci.json')['success'] is None


def test_separate_tmpfs_reserve_preserves_runtime_headroom(tmp_path, monkeypatch):
    scratch = tmp_path / 'tmpfs'
    monkeypatch.setenv('TMPDIR', str(scratch))
    monkeypatch.delenv('SAU_BUILD_MIN_GIB', raising=False)
    monkeypatch.delenv('SAU_BUILD_TMP_MIN_GIB', raising=False)
    free = {scratch: 11, tmp_path: 23}

    def usage(path):
        total = 12 if path == scratch else 97
        available = free.get(path, 23)
        return SimpleNamespace(total=total * ops.GIB, used=(total-available) * ops.GIB,
                               free=available * ops.GIB)

    monkeypatch.setattr(shutil, 'disk_usage', usage)
    report, alerts = ops.disk(tmp_path)
    assert report['tmp']['reserve'] == 2 * ops.GIB
    assert report['runtime']['reserve'] == report['docker']['reserve'] == 15 * ops.GIB
    assert not any(a.endswith(':below_reserve') for a in alerts)
    free[tmp_path] = 14
    free[scratch] = 1
    assert {'runtime:below_reserve', 'tmp:below_reserve'} <= set(ops.disk(tmp_path)[1])
    monkeypatch.setenv('SAU_BUILD_TMP_MIN_GIB', '0')
    with pytest.raises(ValueError, match='invalid reserve'):
        ops.disk(tmp_path)


def test_low_space_blocks_before_build(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, 'argv', ['ops_watchdog.py', str(tmp_path), 'preflight'])
    monkeypatch.setattr(shutil, 'disk_usage', lambda path: SimpleNamespace(total=100, used=77, free=14 * ops.GIB))
    monkeypatch.delenv('SAU_BUILD_SHADOW', raising=False)
    monkeypatch.delenv('SAU_BUILD_MIN_GIB', raising=False)
    assert ops.main() == 1
    assert not list(tmp_path.iterdir())
    monkeypatch.setenv('SAU_BUILD_MIN_GIB', '14')
    assert ops.main() == 0
    assert 'runtime:disk_warning' in ops.disk(tmp_path)[1]
    source = (SCRIPTS / 'deploy-local.sh').read_text(encoding='utf-8')
    guard = source.index('  build_preflight\n', source.index('Image has no matching gate/build receipt.'))
    assert guard < source.index('docker build -f') < source.index('PAUSE_OWNED=1')
    for name, action in [('vps-ops.sh', 'docker tag'), ('vps-gates.sh', 'docker run')]:
        source = (SCRIPTS / name).read_text(encoding='utf-8')
        assert source.index(' preflight') < source.index(action)


@pytest.mark.skipif(not BASH, reason='requires Bash')
def test_dry_run_copies_do_not_touch_any_state(tmp_path):
    scripts = tmp_path / 'scripts'
    scripts.mkdir()
    env = dict(os.environ, SAU_PROJECT_DIR=str(tmp_path), SAU_RELEASE_PYTHON=Path(sys.executable).as_posix())
    jobs = ['ci-watch.sh', 'gate-new-revision.sh', 'restore.sh', 'backup.sh', 'sau-daily-backup.sh']
    for name in jobs + ['offsite_backup.py', 'ops_watchdog.py', 'sqlite_backup.py']:
        shutil.copyfile(SCRIPTS / name, scripts / name)
    before = set(tmp_path.rglob('*'))
    for job in jobs:
        subprocess.run([BASH, 'scripts/' + job, '--dry-run'], check=True, env=env, cwd=tmp_path, timeout=10)
    subprocess.run([sys.executable, 'scripts/offsite_backup.py', 'drill', '--dry-run'],
                   check=True, env=env, cwd=tmp_path, timeout=10)
    assert set(tmp_path.rglob('*')) == before


@pytest.mark.skipif(not BASH, reason='requires Bash')
@pytest.mark.parametrize(('job', 'script'), [('gate', 'gate-new-revision.sh'), ('ci', 'ci-watch.sh')])
def test_zero_exit_shell_paths_are_not_success(tmp_path, job, script):
    scripts = tmp_path / 'scripts'
    scripts.mkdir()
    for name in (script, 'ops_watchdog.py'):
        shutil.copyfile(SCRIPTS / name, scripts / name)
    (scripts / 'release_checks.py').write_text(f'print({REV!r})\n')
    env = dict(os.environ, SAU_RELEASE_PYTHON=Path(sys.executable).as_posix(),
               CI_WATCH_TEST_ALERT='0', CI_WATCH_DRY_RUN='0', CI_WATCH_LOG=str(tmp_path / 'watch.log'))
    state = tmp_path / 'logs/ops'
    ops.beat(state, job, 'start', '', 1)
    ops.beat(state, job, 'success', REV, 2)
    harness = '''
script=$1
shift
flock() { [[ "$MODE" != locked ]]; }
git() { return 1; }
docker() { return 98; }
source "scripts/$script"
'''
    for mode in ('locked', 'fetch_failed'):
        subprocess.run([BASH, '-c', harness, 'test', script], env=dict(env, MODE=mode),
                       cwd=tmp_path, timeout=15, check=True)
        owner = ops.read_json(state / f'{job}.json')
        assert owner['success'] == 2
        if mode == 'locked':
            assert owner['progress'] == 2 and ops.read_json(state / f'{job}-tick.json')['locked_since']
        else:
            assert owner['phase'] == mode
