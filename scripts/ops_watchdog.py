#!/usr/bin/env python3
"""Read-only watchdog and build reserve check; only `beat` writes state."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import time


TICK = {"ci": 600, "gate": 3900}
BACKUP_MAX = 36 * 3600
DRILL_MAX = 35 * 86400
GIB = 1024 ** 3


def write_json(path: Path, data: dict):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='ascii') as stream:
            json.dump(data, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding='ascii'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def beat(directory, job, phase, target, now):
    # Contenders have their own file. They must never refresh the owner's
    # progress, replace its target, or turn a skipped invocation into success.
    tick = directory / f'{job}-tick.json'
    if not re.fullmatch('[a-f0-9]{40}', target):
        target = ''
    path = directory / f'{job}.json'
    if phase in ('locked', 'start'):
        previous = read_json(tick)
        since = (previous.get('locked_since') or now) if phase == 'locked' else None
        write_json(tick, dict(start=now, locked_since=since))
        if phase == 'locked':
            return
    state = read_json(path)
    if phase == 'start':
        state = dict(start=now, success=state.get('success'), waiting=state.get('waiting'),
                     waiting_for=state.get('waiting_for'))
    elif phase == 'success':
        state.update(success=now, waiting=None, waiting_for=None)
    elif phase == 'waiting_gate' and state.get('waiting_for') != target:
        state.update(waiting=now, waiting_for=target)
    state.update(progress=now, phase=phase, target=target)
    write_json(path, state)


def stale(value, now, bound):
    return type(value) is not int or value <= 0 or not 0 <= now - value <= bound


def job_alerts(directory, job, now):
    tick = read_json(directory / f'{job}-tick.json')
    state = read_json(directory / f'{job}.json')
    phase = state.get('phase')
    if stale(tick.get('start'), now, TICK[job]):
        yield f'{job}:missing_tick'
    if (not isinstance(phase, str) or not phase or stale(state.get('start'), now, now)
            or stale(state.get('progress'), now, now)
            or (phase == 'success' and state.get('success') != state.get('progress'))):
        yield f'{job}:invalid_state'
    elif phase in ('failed', 'fetch_failed', 'diverged'):
        yield f'{job}:{phase}'
    elif phase in ('success', 'waiting_gate', 'paused'):
        if tick.get('locked_since') is not None and stale(tick['locked_since'], now, TICK[job]):
            yield f'{job}:lock_stalled'
        if phase == 'waiting_gate' and stale(state.get('waiting'), now, 4 * 3600):
            yield f'{job}:waiting_over_4h'
    else:
        # Stage changes, never timers or process liveness, count as progress.
        budget = 600 if phase in ('start', 'fetch', 'identity') else 5700
        if phase == 'local_gates':
            budget = 3 * 5700
        if stale(state.get('progress'), now, budget):
            yield f'{job}:stalled'


def valid_backup(data):
    return (data.get('readback') is True
            and type(data.get('bytes')) is int and data['bytes'] > 0
            and re.fullmatch(r'sau-[0-9]+-[0-9a-f]{32}\.tar\.gz\.age', str(data.get('object')))
            and re.fullmatch('[a-f0-9]{64}', str(data.get('sha256')))
            and re.fullmatch('[a-f0-9]{40}', str(data.get('revision')))
            and re.fullmatch('sha256:[a-f0-9]{64}', str(data.get('image'))))


def recovery_alerts(directory, now):
    for job, limit in [('backup', BACKUP_MAX), ('drill', DRILL_MAX)]:
        last = read_json(directory / f'{job}.json')
        if (not valid_backup(last) or stale(last.get('success'), now, limit)
                or (job == 'drill' and (last.get('startup') is not True or last.get('integrity') != 'ok'
                                        or last.get('totals_verified') is not True or last.get('sampled') is not True))):
            yield f'{job}:missing_or_stale'
        elif job == 'backup' and last.get('sampled') is not True:
            yield 'backup:no_media_sample'
        attempt = read_json(directory / f'{job}-attempt.json')
        if attempt.get('status') == 'failed':
            yield f'{job}:failed'
        if attempt.get('status') == 'running' and stale(attempt.get('start'), now, 4 * 3600):
            yield f'{job}:stalled'


def disk(root):
    minimum = int(os.environ.get('SAU_BUILD_MIN_GIB', '15'))
    temporary = int(os.environ.get('SAU_BUILD_TMP_MIN_GIB', '2'))
    if minimum <= 0 or temporary <= 0:
        raise ValueError('invalid reserve')
    paths = {'runtime': root, 'tmp': Path(os.environ.get('TMPDIR') or '/tmp'),
             'docker': Path(os.environ.get('SAU_DOCKER_DATA') or '/var/lib/docker')}
    for folder in ('db', 'backups', 'ops'):
        if (root / folder).exists():
            paths[folder] = root / folder
    report, alerts = {}, []
    for name, path in paths.items():
        try:
            usage = shutil.disk_usage(path)
        except OSError:
            alerts.append(f'{name}:disk_unknown')
            continue
        percent = usage.used * 100 // usage.total
        # /tmp may be a small independent tmpfs. Shared volumes are still
        # checked under the stricter runtime/docker/db reserve separately.
        reserve = (temporary if name == 'tmp' else minimum) * GIB
        report[name] = dict(free=usage.free, used_pct=percent, reserve=reserve)
        if usage.free < reserve:
            alerts.append(f'{name}:below_reserve')
        if percent >= 75:
            alerts.append(f'{name}:disk_{"critical" if percent >= 85 else "warning"}')
    return report, alerts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    actions = parser.add_subparsers(dest='action', required=True)
    writer = actions.add_parser('beat')
    writer.add_argument('job', choices=TICK)
    writer.add_argument('phase')
    writer.add_argument('target', nargs='?', default='')
    actions.add_parser('preflight')
    actions.add_parser('check').add_argument('--shadow', action='store_true')
    args = parser.parse_args()
    now = int(time.time())
    directory = args.root / 'logs/ops'
    if args.action == 'beat':
        beat(directory, args.job, args.phase, args.target, now)
        return 0
    report, alerts = disk(args.root)
    if args.action == 'preflight':
        blocked = any(a.endswith((':below_reserve', ':disk_unknown')) for a in alerts)
        shadow = os.environ.get('SAU_BUILD_SHADOW') == '1'
        print(json.dumps(dict(disk=report, alerts=alerts, shadow=shadow)), file=sys.stderr)
        return int(blocked and not shadow)
    for job in TICK:
        alerts.extend(job_alerts(directory, job, now))
    alerts.extend(recovery_alerts(directory, now))
    print(json.dumps(dict(checked=now, alerts=alerts, disk=report, shadow=args.shadow)))
    return int(bool(alerts) and not args.shadow)


if __name__ == '__main__':
    sys.exit(main())
