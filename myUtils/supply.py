"""Read-only projections for publish health; no verification, recovery or I/O on media."""
from __future__ import annotations

import os
from datetime import datetime, timezone
from itertools import groupby
from pathlib import Path

from myUtils import jobs
from scripts import ops_watchdog


_HOURS = (24, 168)


def _bucket(row, profile, reconnect, invalid):
    """Give each scheduled target exactly one disposition, never infer readiness."""
    account = row['account_id']
    if (not account or row['account_enabled'] != 1 or row['account_profile'] != profile
            or row['account_platform'] != row['platform'] or account in invalid
            or row['campaign_profile'] not in (None, profile)
            or (row['campaign_ref'] and not row['campaign_id'])):
        return 'held'
    if account in reconnect:
        return 'reconnect'
    phase = row['readiness_phase']
    if phase == 'waiting_media' or row['error_category'] in ('missing_media', 'media_missing', 'source_unrecoverable'):
        return 'missingMedia'
    if (not row['submission'] or not row['campaign_dispatchable'] or row['invalid_schedule']
            or row['delayed_past_slot'] or phase in ('preparing', 'waiting_dependency', 'waiting_capacity', 'blocked_intent')):
        return 'held'
    if not row['media_ready']:
        return 'unverified'
    # Even a fresh stage cannot turn a partially submitted operation into supply.
    if jobs._recovery_has_submission_evidence(row['checkpoint_json'] or '{}', row['delivery_state']):
        return 'held'
    return 'ready'


def counts(conn, target_cte, params, reconnect, issues):
    """Upcoming scheduled slots plus a separate snapshot of outstanding receipts.

    Supply uses the same persisted stage as the health read model, not its capped
    detail list. Runway inventory additionally includes immediate and overdue work.
    """
    profiles = dict(conn.execute('SELECT id, workspace_id FROM profiles WHERE '
                                 '(:workspace IS NULL OR workspace_id=:workspace) ORDER BY id', params))
    windows = {(profile, hours): dict(profileId=profile, hours=hours, scheduled=0, ready=0,
                                      unverified=0, reconnect=0, missingMedia=0, held=0, awaitingDelivery=0)
               for profile in profiles for hours in _HOURS}
    reconnect_ids = {account['id'] for account in reconnect}
    invalid_ids = {account['id'] for account in issues}
    # Older stores can only attribute work through its scoped destination.
    job_columns = {r[1] for r in conn.execute('PRAGMA table_info(publish_jobs)')}
    campaign_columns = {r[1] for r in conn.execute('PRAGMA table_info(campaigns)')}
    job_profile = 'j.profile_id' if 'profile_id' in job_columns else 'NULL'
    campaign_profile = 'c.profile_id' if 'profile_id' in campaign_columns else 'NULL'
    rows = conn.execute(target_cte + f"""
        SELECT f.job_workspace, {job_profile} AS job_profile, {campaign_profile} AS campaign_profile,
               f.account_id, f.account_profile, f.account_platform, f.account_enabled, f.platform,
               f.file_ref LIKE 'campaign_post:%' AS campaign_ref, f.campaign_id, f.campaign_dispatchable,
               f.submission, f.accepted_pending, f.delivery_state, f.checkpoint_json,
               f.readiness_phase, f.media_ready, f.error_category, f.invalid_schedule,
               julianday(f.next_attempt_at) > MAX(julianday(:now), COALESCE(julianday(f.schedule_at), 0)) AS delayed_past_slot,
               julianday(f.schedule_at) BETWEEN julianday(:now) AND julianday(:now, '+24 hours') AS within24,
               julianday(f.schedule_at) BETWEEN julianday(:now) AND julianday(:now, '+168 hours') AS within168
        FROM flags f JOIN publish_jobs j ON j.id=f.job_id LEFT JOIN campaigns c ON c.id=f.campaign_id
        WHERE f.accepted_pending OR (f.parent_ready AND f.status IN ('pending','retrying','blocked','needs_review')
            AND COALESCE(f.campaign_status, '') NOT IN ('failed','cancelled'))
    """, params)
    queued = verified = 0
    for row in rows:
        profile = row['job_profile'] or row['account_profile'] or row['campaign_profile']
        if profile not in profiles or profiles[profile] != row['job_workspace']:
            continue
        if row['accepted_pending']:
            # Polling is independent of the original schedule, account and media.
            for hours in _HOURS:
                windows[profile, hours]['awaitingDelivery'] += 1
            continue
        bucket = _bucket(row, profile, reconnect_ids, invalid_ids)
        queued += 1
        verified += bucket == 'ready'
        for hours in _HOURS:
            if row[f'within{hours}']:
                window = windows[profile, hours]
                window['scheduled'] += 1
                window[bucket] += 1
    return list(windows.values()), {'supplyCandidates': queued, 'verifiedSupply': verified}


def history(conn, params):
    """Count cancellation gaps by target; count contradictory and empty jobs separately."""
    totals = dict(conn.execute("""
        SELECT COUNT(*) FILTER (WHERE trim(COALESCE(last_error,''), char(9)||char(10)||char(13)||' ')='') AS missingReasons,
               COUNT(*) FILTER (WHERE trim(COALESCE(error_category,''))='') AS unclassified,
               COUNT(*) FILTER (WHERE error_category='operator_cancelled') AS operatorCancelled,
               COUNT(*) FILTER (WHERE error_category='source_unrecoverable') AS sourceUnrecoverable,
               COUNT(*) FILTER (WHERE julianday(t.finished_at) IS NULL) AS missingFinishedAt
        FROM publish_job_targets t JOIN publish_jobs j ON j.id=t.job_id
        WHERE t.status='cancelled' AND (:workspace IS NULL OR j.workspace_id=:workspace)
    """, params).fetchone())
    rows = conn.execute("""
        SELECT j.id, j.status, t.status AS target_status, COUNT(t.id) AS n
        FROM publish_jobs j LEFT JOIN publish_job_targets t ON t.job_id=j.id
        WHERE (:workspace IS NULL OR j.workspace_id=:workspace)
        GROUP BY j.id, t.status ORDER BY j.id
    """, params)
    empty = contradictions = 0
    for (_, status), targets in groupby(rows, lambda row: (row['id'], row['status'])):
        states = {row['target_status']: row['n'] for row in targets if row['n']}
        if not states:
            empty += 1
        elif status in jobs.JOB_TERMINAL:
            # The timestamp is immaterial to status comparison. Do not infer or
            # write a completion time, even for a missing historical timestamp.
            state = jobs.aggregate_job_state({'status': status, 'finished_at': None}, states)
            contradictions += 'terminal_contradiction' in state['review_reasons']
    return dict(missingReasons=totals['missingReasons'], contradictions=contradictions, emptyJobs=empty), totals


_PHASES = frozenset({
    'start', 'fetch', 'identity', 'paused', 'waiting_gate', 'local_gates', 'deploying', 'cleanup',
    'building', 'verifying', 'drain', 'snapshot', 'migration', 'activation', 'publish_receipts',
    'success', 'failed', 'fetch_failed', 'diverged',
    *(f'{phase}-{component}' for phase in ('launch', 'wait')
      for component in ('frontend', 'backend-3.12', 'backend-3.13')),
})
_ALERTS = frozenset({
    'missing_tick', 'invalid_state', 'lock_stalled', 'waiting_over_4h', 'stalled',
    'missing_or_stale', 'no_media_sample', 'failed', 'fetch_failed', 'diverged',
})


def operations(now: datetime) -> dict:
    """Project only receipt times and enumerated states, never paths, revisions or errors."""
    directory = Path(os.environ.get('SAU_LOG_DIR') or Path(__file__).resolve().parents[1] / 'logs') / 'ops'
    epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    result = {name: {'at': None, 'status': 'unknown'} for name in ('ci', 'gate', 'backup', 'drill')}
    try:
        if not directory.is_dir() or directory.is_symlink():
            return result
        for name in result:
            suffix = 'tick' if name in ops_watchdog.TICK else 'attempt'
            for path in (directory / f'{name}.json', directory / f'{name}-{suffix}.json'):
                if path.is_symlink() or (path.exists() and (not path.is_file() or path.stat().st_size > 65536)):
                    return result
        # Delegate freshness, lock/wait, backup readback and restore proof to the
        # same read-only checks as cron. No watchdog CLI, writes or disk probes.
        alerts = list(ops_watchdog.recovery_alerts(directory, epoch))
        for name in ('ci', 'gate'):
            alerts.extend(ops_watchdog.job_alerts(directory, name, epoch))
        for name in result:
            receipt = ops_watchdog.read_json(directory / f'{name}.json')
            problems = [entry.split(':', 1)[1] for entry in alerts if entry.startswith(name + ':')]
            if name in ops_watchdog.TICK:
                status, at = receipt.get('phase'), receipt.get('progress')
                if not isinstance(status, str) or status not in _PHASES:
                    continue
                if problems:
                    status = problems[0]
            else:
                status, at = 'success', receipt.get('success')
                attempt = ops_watchdog.read_json(directory / f'{name}-attempt.json')
                if attempt.get('status') in ('failed', 'running'):
                    status, at = attempt['status'], attempt.get('start')
                    if 'stalled' in problems:
                        status = 'stalled'
                elif problems:
                    status = problems[0]
            if ops_watchdog.stale(at, epoch, epoch) or status not in _PHASES | _ALERTS | {'running'}:
                continue
            result[name] = {'at': datetime.fromtimestamp(at, tz=timezone.utc).isoformat().replace('+00:00', 'Z'),
                            'status': status}
    except (OSError, ValueError, RecursionError, OverflowError):
        pass  # A missing or damaged optional receipt cannot take down queue health.
    return result
