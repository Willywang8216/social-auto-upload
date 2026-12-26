"""Offline supply audit against migrated SQLite copies and synthetic receipts."""
from __future__ import annotations

import json
import shutil
import socket
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest

from db.createTable import bootstrap
from myUtils import pipeline_monitor as monitor, publish_health as health
from scripts import ops_watchdog as watchdog

NOW = datetime(2030, 4, 5, 12)


def stamp(**delta):
    return (NOW + timedelta(**delta)).isoformat() + 'Z'


def proof(**changes):
    return {**dict(phase='ready', verifiedAt=stamp(seconds=-5), provider='direct',
                   artifactFingerprint='a' * 64, destinationFingerprint='d' * 64), **changes}


@pytest.fixture(scope='module')
def template(tmp_path_factory):
    db = tmp_path_factory.mktemp('supply-schema') / 'schema.db'
    bootstrap(db)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.executemany('INSERT INTO profiles(id, name, slug, workspace_id) VALUES (?,?,?,?)',
                         [(1, 'one', 'one', 'a'), (2, 'two', 'two', 'a'), (3, 'other', 'other', 'b')])
        conn.executemany('''INSERT INTO accounts
            (id, profile_id, platform, account_name, cookie_path, enabled, status, config_json, workspace_id)
            VALUES (?, ?, 'telegram', ?, '', ?, 0, ?, ?)''', [
                (11, 1, 'primary', 1, '{}', 'a'), (12, 1, 'hidden', 1, '{"_needsReconnect":true}', 'a'),
                (13, 1, 'off', 0, '{"_needsReconnect":true}', 'a'), (14, 1, 'bad', 1, '{broken', 'a'),
                (31, 3, 'foreign', 1, '{"_needsReconnect":true}', 'b')])
        conn.execute("INSERT INTO media_groups (id, name) VALUES (1,'media')")
    return db


@pytest.fixture
def db(tmp_path, template, monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.replace(tzinfo=tz)

    monkeypatch.setattr(health, 'datetime', Clock)
    monkeypatch.setattr(monitor, '_now', lambda: NOW)
    monkeypatch.setattr(socket.socket, 'connect', Mock(side_effect=AssertionError('no network')))
    monkeypatch.setenv('SAU_LOG_DIR', str(tmp_path / 'logs'))
    path = tmp_path / 'supply.db'
    shutil.copyfile(template, path)
    return path


def add(conn, *, account=11, workspace='a', profile=1, parent='pending', status='pending',
        stage=None, checkpoint=None, schedule=stamp(hours=1), file='file:1', **extra):
    payload = {'publishReadiness': stage} if stage else {}
    job = conn.execute('''INSERT INTO publish_jobs
        (idempotency_key, workspace_id, profile_id, platform, payload_json, status, created_at)
        VALUES (hex(randomblob(16)), ?, ?, 'telegram', ?, ?, ?)''',
        (workspace, profile, json.dumps(payload), parent, stamp(hours=-1))).lastrowid
    if status is not None:
        fields = dict(job_id=job, account_ref=f'account:{account}', status=status, schedule_at=schedule,
                      file_ref=file, checkpoint_json=json.dumps(checkpoint or {}), **extra)
        conn.execute(f"INSERT INTO publish_job_targets ({','.join(fields)}) VALUES ({','.join('?' for _ in fields)})",
                     tuple(fields.values()))
    return job


def snapshot(db, workspace='a'):
    return health.publish_health_snapshot(db, workspace_id=workspace)


def test_windows_partition_and_zero_rows_are_scoped_and_fresh(db):
    with closing(sqlite3.connect(db)) as conn, conn:
        add(conn, stage=proof(verifiedAt=stamp(seconds=-899)), schedule=stamp(hours=24))
        add(conn, stage=proof(), profile=None, status='retrying', schedule=stamp(hours=168))
        add(conn, stage=proof(), schedule=stamp(hours=168, seconds=1))
        add(conn, schedule=stamp(seconds=-1))
        add(conn, stage=proof(), checkpoint={'readiness': proof(phase='waiting_media')})
        add(conn, account=12, stage=proof())
        add(conn, account=13, stage=proof())
        add(conn, account=14, stage=proof())
        add(conn, account=31, stage=proof())  # foreign reference, never exposes the other tenant
        add(conn, stage=proof(phase='waiting_dependency'))
        add(conn, stage=proof(), next_attempt_at=stamp(hours=2))
        add(conn, stage=proof(), checkpoint={'submission_started': True})
        add(conn, profile=3, account=31, workspace='b', stage=proof())
        for stage in (None, proof(verifiedAt=stamp(seconds=-900)), proof(verifiedAt=stamp(seconds=1)),
                      proof(artifactFingerprint=''), proof(destinationFingerprint=None), proof(evidenceFresh=False),
                      proof(phase='pending'), proof(provider='')):
            add(conn, stage=stage, schedule='2030-04-06T01:00:00+08:00')
    view = snapshot(db)
    supply = view.to_dict()['supply']
    assert supply['asOf'] == stamp()
    first, second, empty, week = supply['windows']
    assert first == dict(hours=24, profileId=1, scheduled=17, ready=1, unverified=8,
                         reconnect=1, missingMedia=1, held=6, awaitingDelivery=0)
    assert second == {**first, 'hours': 168, 'scheduled': 18, 'ready': 2}
    assert empty == dict(hours=24, profileId=2, scheduled=0, ready=0, unverified=0,
                         reconnect=0, missingMedia=0, held=0, awaitingDelivery=0)
    assert week == {**empty, 'hours': 168}
    assert snapshot(db, 'none').supply['windows'] == []
    assert len(snapshot(db, None).supply['windows']) == 6
    assert [a['id'] for a in view.accounts_needing_reconnect] == [12]
    alerts = str(monitor._publishing_problems(view)['account-reconnect'])
    assert 'profile 1' in alerts and 'telegram account #12' in alerts and 'hidden' not in alerts
    assert 'foreign' not in json.dumps(view.to_dict())


def test_admission_expiry_shortens_but_never_extends_fifteen_minute_proof(db):
    with closing(sqlite3.connect(db)) as conn, conn:
        for expires in (stamp(seconds=-1), stamp(), 'invalid', None, stamp(seconds=1)):
            add(conn, stage=proof(ready=True, reasonCode='ready', expiresAt=expires))
        add(conn, stage=proof(verifiedAt=stamp(minutes=-15), expiresAt=stamp(minutes=10)))
        add(conn, stage=proof())  # Legacy proof without explicit expiry.
    view = snapshot(db)
    assert view.queue['verifiedMediaReady'] == view.queue['verifiedSupply'] == 2
    for window in view.supply['windows'][:2]:
        assert window['ready'] == 2 and window['unverified'] == 5
    assert all(t['reasonCode'] != 'ready' for t in view.readiness['targets'] if not t['evidenceFresh'])


def test_terminal_campaigns_and_inactive_parents_excluded_receipts_still_visible(db):
    with closing(sqlite3.connect(db)) as conn, conn:
        for i, status in enumerate(('cancelled', 'failed', 'preparing'), 1):
            conn.execute('INSERT INTO campaigns(id,profile_id,media_group_id,status) VALUES (?,1,1,?)', (i, status))
            conn.execute("INSERT INTO campaign_posts(id,campaign_id,platform) VALUES (?,?,'telegram')", (i, i))
            add(conn, stage=proof(), file=f'campaign_post:{i}')
        for parent in ('cancelled', 'succeeded', 'failed', 'needs_review'):
            add(conn, parent=parent, stage=proof())
        add(conn, status='cancelled', stage=proof())
        add(conn, status='awaiting_delivery', file='campaign_post:1', account=12, schedule=stamp(days=90))
        add(conn, status='running', delivery_state='awaiting_delivery', schedule=None)
        add(conn, status='retrying', stage=proof(), checkpoint={'provider_receipt': {'id': 'SECRET'}})
    view = snapshot(db)
    assert view.queue['deliveryPollsDue'] == 1
    assert view.queue['verifiedSupply'] == 0
    for window in view.supply['windows'][:2]:
        assert window['scheduled'] == window['held'] == 1
        assert window['ready'] == 0 and window['awaitingDelivery'] == 3
    assert 'SECRET' not in json.dumps(view.to_dict())


def test_unsampled_media_shortfall_and_verified_runway(db):
    with closing(sqlite3.connect(db)) as conn, conn:
        add(conn, status='succeeded', parent='succeeded', finished_at=stamp(days=-2))
        assert monitor._check_runway(conn) == []
        for _ in range(153):
            add(conn, stage=proof(phase='waiting_media'))
        assert '0 verified of 153' in monitor._check_runway(conn)[0]
        conn.commit()
        view = snapshot(db)
        assert len(view.readiness['targets']) == 100
        assert view.supply['windows'][0]['missingMedia'] == 153
        assert view.supply['windows'][0]['ready'] == 0
        for _ in range(14):
            add(conn)
        assert '0 verified of 167' in monitor._check_runway(conn)[0]
        add(conn, stage=proof(), schedule=None)
        assert monitor._check_runway(conn) == []  # 1 verified, 1 historical success / 90d


def test_history_is_read_only_distinct_from_delivery_and_tenant_scoped(db):
    with closing(sqlite3.connect(db)) as conn, conn:
        add(conn, parent='failed', status='cancelled', last_error=' \t\n', checkpoint={'provider_receipt': {'id': 'kept'}})
        add(conn, parent='cancelled', status='cancelled', last_error='reason', error_category='operator_cancelled',
            finished_at=stamp(hours=-1))
        add(conn, parent='failed', status='succeeded', delivery_state='delivered', finished_at=stamp(hours=-2))
        add(conn, parent='succeeded', status='succeeded', finished_at=stamp(days=-5))
        add(conn, parent='cancelled', status=None)
        add(conn, workspace='b', parent='succeeded', status='cancelled', profile=3, account=31)
    before = db.read_bytes()
    for _ in range(2):
        view = snapshot(db)
        assert view.supply['history'] == dict(missingReasons=1, contradictions=2, emptyJobs=1)
        assert view.totals['cancellations'] == dict(missingReasons=1, unclassified=1, operatorCancelled=1,
                                                    sourceUnrecoverable=0, missingFinishedAt=1)
        assert view.totals['overallSuccessRate'] == view.totals['lifetimeSuccessRate'] == 1
        assert view.totals['deliveryRate'] == .25 and view.recent['deliveryRate'] == .5
        assert view.recent['cancelled'] == view.recent['delivered'] == 1
        assert view.supply['windows'][0]['awaitingDelivery'] == 0
    assert db.read_bytes() == before


def test_watchdog_receipts_are_checked_and_allowlisted(db, tmp_path):
    ops = tmp_path / 'logs' / 'ops'
    epoch = int(NOW.replace(tzinfo=timezone.utc).timestamp())
    assert all(op == {'at': None, 'status': 'unknown'} for op in snapshot(db).supply['operations'].values())
    assert not ops.exists()
    watchdog.beat(ops, 'ci', 'start', '', epoch-40)
    watchdog.beat(ops, 'ci', 'waiting_gate', 'a' * 40, epoch-30)
    watchdog.beat(ops, 'gate', 'start', '', epoch-2520)
    watchdog.beat(ops, 'gate', 'wait-backend-3.12', '', epoch-2510)
    receipt = dict(readback=True, bytes=100, object='sau-123-' + 'a'*32 + '.tar.gz.age', sha256='b'*64,
                   image='sha256:' + 'c'*64, revision='d'*40, sampled=True, success=epoch-300, extra='SECRET')
    watchdog.write_json(ops / 'backup.json', receipt)
    watchdog.write_json(ops / 'drill.json', receipt)  # not a verified restore
    operations = snapshot(db).supply['operations']
    assert operations == {
        'ci': {'status': 'waiting_gate', 'at': stamp(seconds=-30)},
        'gate': {'status': 'wait-backend-3.12', 'at': stamp(seconds=-2510)},
        'backup': {'status': 'success', 'at': stamp(seconds=-300)},
        'drill': {'status': 'missing_or_stale', 'at': stamp(seconds=-300)},
    }
    watchdog.write_json(ops / 'ci-tick.json', dict(start=epoch-601))
    watchdog.write_json(ops / 'backup-attempt.json', dict(start=epoch-40, status='failed'))
    watchdog.write_json(ops / 'drill.json', dict(receipt, startup=True, integrity='ok', totals_verified=True))
    watchdog.write_json(ops / 'gate.json', dict(progress=epoch, start=epoch, phase='PRIVATE_SECRET'))
    watchdog.write_json(ops / 'PRIVATE_SECRET.json', dict(progress=epoch, phase='success'))
    operations = snapshot(db).supply['operations']
    assert operations['ci']['status'] == 'missing_tick'
    assert operations['backup'] == {'status': 'failed', 'at': stamp(seconds=-40)}
    assert operations['drill']['status'] == 'success'
    assert operations['gate'] == {'status': 'unknown', 'at': None}
    assert 'SECRET' not in json.dumps(operations)
