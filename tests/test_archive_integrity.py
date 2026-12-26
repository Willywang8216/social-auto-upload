"""Archive journal fault injection. All Drive objects live in this process."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
import threading
from contextlib import closing
from pathlib import Path

import pytest

from myUtils import inbox_archive as archive, inbox_autopublish
from tests.test_inbox_archive import _campaign, _db

PATH = 'group/video/input.mp4'
SOURCE = 'fixture:inbox/' + PATH
DEST = 'fixture:archive/Clip_NSFW_20261022.mp4'
CONTENT = b'synthetic media'
SHA = hashlib.sha256(CONTENT).hexdigest()


class Drive:
    def __init__(self):
        self.objects = {SOURCE: CONTENT}
        self.calls = []
        self.fail = None
        self.override = {}
        self.copied = threading.Event()

    def __call__(self, args, **kwargs):
        cmd, path = args[:2]
        self.calls.append(cmd)
        result = subprocess.CompletedProcess(args, 0, stdout='', stderr='private operator data')
        if cmd == 'lsjson':
            assert '--stat' in args and '--hash' in args
            if path not in self.objects:
                result.returncode = 4
            else:
                data = self.objects[path]
                facts = {'Name': path.split('/')[-1], 'ID': 'id1', 'IsDir': False, 'Size': len(data),
                         'Hashes': {'SHA-256': hashlib.sha256(data).hexdigest().upper()}}
                result.stdout = json.dumps({**facts, **self.override.get(path, {})})
        elif cmd == 'moveto':
            record = json.loads(archive.LEDGER.read_text(encoding='utf-8'))[PATH]
            assert record['status'] == 'pending'
            assert record['source'] == path == SOURCE and record['destination'] == args[2] == DEST
            assert record['sha256'] == SHA and record['size_bytes'] == len(CONTENT)
            assert '--immutable' in args and '--ignore-existing' in args and DEST not in self.objects
            if self.fail == 'before':
                result.returncode = 1
                return result
            self.objects[DEST] = self.objects.pop(SOURCE)
            if self.fail == 'move':
                raise subprocess.TimeoutExpired(args, 1)
            if self.fail == 'both':
                self.objects[SOURCE] = CONTENT
        elif cmd == 'copyto':
            assert args[2] == DEST + '.txt'
            if args[2] in self.objects:
                assert '--backup-dir' in args
            else:
                assert '--immutable' in args and '--ignore-existing' in args
            if self.fail == 'note':
                result.returncode = 1
                return result
            self.objects[args[2]] = Path(path).read_bytes()
            self.copied.set()
            if self.fail == 'after-note':
                raise KeyboardInterrupt
        else:
            pytest.fail('unexpected command')
        return result


@pytest.fixture
def case(tmp_path, monkeypatch):
    drive = Drive()
    monkeypatch.setattr(archive, '_rclone', drive)
    monkeypatch.setattr(archive, 'REMOTE', 'fixture')
    monkeypatch.setattr(archive, 'INBOX_ROOT', 'inbox')
    monkeypatch.setattr(archive, 'ARCHIVE_DIR', 'fixture:archive')
    monkeypatch.setattr(archive, 'LEDGER', tmp_path / 'ledger.json')
    state = tmp_path / 'watcher.json'
    db = tmp_path / 'synthetic.db'
    _db(db)
    _campaign(db, campaign_id=3, filename='input.mp4', title='Clip', statuses=['succeeded'])
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute('ALTER TABLE file_records ADD COLUMN sha256 TEXT')
        conn.execute('ALTER TABLE file_records ADD COLUMN size_bytes INTEGER')
        conn.execute('UPDATE file_records SET sha256=?, size_bytes=?', (SHA, len(CONTENT)))
    state.write_text(json.dumps({'ready': [{'id': '1', 'remotePath': PATH}], 'processed': {}}))
    item, = archive.plan_archives(db, state)
    return drive, state, db, item


def test_durable_before_move_verified_before_queue_and_repeat_safe(case, monkeypatch):
    drive, state, _, item = case
    save = archive.save_state

    def observe(path, data):
        assert archive.load_ledger()[PATH]['status'] == 'verified'
        assert DEST + '.txt' in drive.objects
        save(path, data)

    monkeypatch.setattr(archive, 'save_state', observe)
    assert archive.apply_archive(item, state, dry_run=True) is None
    assert not archive.LEDGER.exists() and not drive.calls
    assert archive.apply_archive(item, state) is None
    record = archive.load_ledger()[PATH]
    assert record['status'] == 'complete' and record['file_record_id'] == 30
    assert 'hello copy' not in json.dumps(record)
    assert 'drive:' + PATH in archive.load_state(state)['processed']
    assert archive.load_state(state)['ready'] == []
    assert archive.apply_archive(item, state) is None
    assert drive.calls.count('moveto') == drive.calls.count('copyto') == 1


@pytest.mark.parametrize('evidence', [
    {'Size': True}, {'Size': 0}, {'Size': '15'}, {'IsDir': True}, {'Name': 'other.mp4'},
    {'Hashes': {}}, {'Hashes': {'md5': 'a' * 32}}, {'Hashes': {'SHA256': 'q' * 64}},
    {'Hashes': {'sha256': SHA, 'SHA-256': 'a' * 64}}, {'Hashes': {'sha256': '0' * 64}},
])
def test_missing_weak_malformed_or_unregistered_evidence_cannot_move(case, evidence):
    drive, state, _, item = case
    drive.override[SOURCE] = evidence
    assert archive.apply_archive(item, state)
    assert not archive.LEDGER.exists() and 'moveto' not in drive.calls
    assert drive.objects == {SOURCE: CONTENT} and archive.load_state(state)['ready']


@pytest.mark.parametrize('collision', [DEST, DEST + '.txt'])
def test_no_blind_overwrite_even_with_identical_bytes(case, collision):
    drive, state, _, item = case
    drive.objects[collision] = CONTENT
    assert archive.apply_archive(item, state)
    assert 'moveto' not in drive.calls and 'copyto' not in drive.calls
    assert drive.objects == {SOURCE: CONTENT, collision: CONTENT}


@pytest.mark.parametrize('failure', ['move', 'note', 'after-note'])
def test_resume_does_not_repeat_move_or_overwrite_note(case, failure):
    drive, state, db, item = case
    drive.fail = failure
    if failure == 'after-note':
        with pytest.raises(KeyboardInterrupt):
            archive.apply_archive(item, state)
    else:
        error = archive.apply_archive(item, state)
        assert error and 'private' not in error and PATH not in error
    assert archive.load_state(state)['ready'] and archive.load_ledger()[PATH]['status'] == 'pending'
    drive.fail = None
    assert archive.apply_archive(archive.plan_archives(db, state)[0], state) is None
    assert drive.calls.count('moveto') == 1
    assert drive.calls.count('copyto') == (2 if failure == 'note' else 1)
    assert drive.objects[DEST] == CONTENT and not archive.load_state(state)['ready']


def test_drive_only_recovery_after_original_disappears(case, monkeypatch):
    drive, state, db, _ = case
    state.write_text('{}')
    monkeypatch.setattr(archive, '_drive_objects', lambda: [PATH] if SOURCE in drive.objects else [])
    item, = archive.plan_archives(db, state, from_drive=True)
    drive.fail = 'move'
    assert archive.apply_archive(item, state)
    retry, = archive.plan_archives(db, state, from_drive=True)
    assert retry['bucket'] == 'recovery'
    assert archive.apply_archive(retry, state) is None
    assert drive.calls.count('moveto') == 1 and archive.load_ledger()[PATH]['status'] == 'complete'


@pytest.mark.parametrize('change', [{'Size': 1}, {'Hashes': {'sha256': 'e' * 64}}, {'ID': 'other'}])
def test_post_move_mismatch_never_completes_or_rolls_back(case, change):
    drive, state, _, item = case
    drive.override[DEST] = change
    for _ in range(2):
        assert archive.apply_archive(item, state)
        assert archive.load_state(state)['ready'] and archive.load_ledger()[PATH]['status'] == 'pending'
    assert 'copyto' not in drive.calls and drive.calls.count('moveto') == 1
    assert drive.objects == {DEST: CONTENT}


@pytest.mark.parametrize('failure', ['before', 'both'])
def test_conflicting_or_reused_source_is_fenced_on_retry(case, failure):
    drive, state, _, item = case
    drive.fail = failure
    assert archive.apply_archive(item, state)
    if failure == 'before':
        drive.objects[SOURCE] = b'X' * len(CONTENT)
    assert archive.apply_archive(item, state)
    assert 'copyto' not in drive.calls and drive.calls.count('moveto') == 1
    assert archive.load_state(state)['ready'] and archive.load_ledger()[PATH]['sha256'] == SHA


def test_no_move_when_journal_corrupt_or_write_fails(case, monkeypatch):
    drive, state, _, item = case
    archive.LEDGER.write_text('{not JSON')
    assert archive.apply_archive(item, state)
    assert archive.LEDGER.read_text() == '{not JSON' and not drive.calls
    monkeypatch.setattr(archive, 'LEDGER', state.parent / 'fresh.json')
    monkeypatch.setattr(archive.os, 'fsync', lambda *a: (_ for _ in ()).throw(OSError()))
    assert archive.apply_archive(item, state)
    assert drive.objects == {SOURCE: CONTENT} and 'moveto' not in drive.calls


def test_verified_replay_after_state_write_failure(case, monkeypatch):
    drive, state, db, item = case
    with monkeypatch.context() as m:
        m.setattr(archive, 'save_state', lambda *a: (_ for _ in ()).throw(OSError()))
        assert archive.apply_archive(item, state)
    assert archive.load_ledger()[PATH]['status'] == 'verified' and archive.load_state(state)['ready']
    assert archive.apply_archive(archive.plan_archives(db, state)[0], state) is None
    assert drive.calls.count('moveto') == drive.calls.count('copyto') == 1
    assert not archive.load_state(state)['ready']


@pytest.mark.parametrize('replaced', [False, True])
def test_shared_state_lock_preserves_concurrent_claim(case, replaced):
    drive, state, _, item = case
    result = []
    thread = threading.Thread(target=lambda: result.append(archive.apply_archive(item, state)), daemon=True)
    with inbox_autopublish._state_lock(state):
        thread.start()
        assert drive.copied.wait(3) and not result
        data = archive.load_state(state)
        if replaced:
            data['ready'][0]['autoPublishState'] = 'publishing'
        other = {'id': '2', 'remotePath': 'other.mp4', 'autoPublishAttempts': 4}
        data['ready'].append(other)
        archive.save_state(state, data)
    thread.join(5)
    assert not thread.is_alive() and len(result) == 1
    assert bool(result[0]) == replaced
    assert archive.load_state(state)['ready'] == (data['ready'] if replaced else [other])


def test_pending_note_not_refreshed_and_manual_edit_preserved(case):
    drive, state, db, item = case
    item.update(published=False, note='scheduled')
    drive.fail = 'note'
    assert archive.apply_archive(item, state)
    drive.fail = None
    assert archive.refresh_published_notes(db) == []
    assert DEST + '.txt' not in drive.objects
    assert archive.apply_archive(item, state) is None
    drive.objects[DEST + '.txt'] = b'operator edit'
    assert archive.refresh_published_notes(db)
    assert drive.objects[DEST + '.txt'] == b'operator edit'
    assert not archive.load_ledger()[PATH]['published_at_archive']


def test_verified_scheduled_note_refresh_does_not_change_media_proof(case):
    drive, state, db, item = case
    item.update(published=False, note='scheduled')
    assert archive.apply_archive(item, state) is None
    assert archive.refresh_published_notes(db) == []
    record = archive.load_ledger()[PATH]
    assert record['published_at_archive'] and record['sha256'] == SHA
    assert record['note_facts']['sha256'] == hashlib.sha256(drive.objects[DEST + '.txt']).hexdigest()


def test_publication_between_move_and_replay_recovers_the_pinned_destination(case):
    drive, state, db, item = case
    drive.fail = 'move'
    assert archive.apply_archive(dict(item, published=False, note='scheduled'), state)
    retry, = archive.plan_archives(db, state)
    assert archive.apply_archive(retry, state) is None
    assert drive.objects[DEST + '.txt'] == item['note'].encode('utf-8')
    assert drive.calls.count('moveto') == 1 and archive.load_ledger()[PATH]['published_at_archive']
