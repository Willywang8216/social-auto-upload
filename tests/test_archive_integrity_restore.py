"""Synthetic on-disk restores: no DNS, remote clients or live database."""
import hashlib
import sqlite3
from contextlib import closing

import pytest

from db import createTable
from myUtils import campaign_media_prep, media_restore, media_remote_storage, outbound_http, stage_timing

MEDIA = b'\x00\x00\x00\x18ftypmp42' + b'm' * 128
SHA = hashlib.sha256(MEDIA).hexdigest()
URL = 'https://example.invalid/file?token=synthetic'


@pytest.fixture
def source(tmp_path, monkeypatch):
    db = tmp_path / 'isolated.db'
    path = tmp_path / 'videoFile' / 'input.mp4'
    path.parent.mkdir()
    monkeypatch.setattr(campaign_media_prep, 'BASE_DIR', tmp_path)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(createTable.FILE_RECORDS)
        conn.execute(createTable.PUBLISH_DEPENDENCY_STATES)
        conn.execute('ALTER TABLE file_records ADD COLUMN storage_cdn_url TEXT')
        conn.execute('ALTER TABLE file_records ADD COLUMN storage_backend_id INTEGER')
        conn.execute('ALTER TABLE file_records ADD COLUMN storage_key TEXT')
        conn.execute('INSERT INTO file_records(filename,file_path,size_bytes,storage_cdn_url) VALUES(?,?,?,?)',
                     (path.name, str(path), len(MEDIA), URL))
    return db, path


@pytest.mark.parametrize('digest, payload', [(None, MEDIA), (SHA, MEDIA[:-1] + b'x'), (SHA, MEDIA)])
def test_campaign_restore_never_accepts_size_only_and_times_actual_download(source, monkeypatch, digest, payload):
    db, path = source
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute('UPDATE file_records SET sha256=?, file_path=?', (digest, path.name))
    events = []
    monkeypatch.setenv('SAU_STAGE_TIMING_SAMPLE_RATE', '1')
    monkeypatch.setattr(stage_timing, '_emit', lambda *args: events.append(args))

    def download(url, staging, **kwargs):
        assert digest and url == URL and staging != path and not path.exists()
        staging.write_bytes(payload)

    monkeypatch.setattr(outbound_http, 'download_public_file', download)
    restored = campaign_media_prep._download_file_from_storage(path.name, db_path=db)
    if digest == SHA and payload == MEDIA:
        assert restored == path and path.read_bytes() == MEDIA
    else:
        assert restored is None and not path.exists()
    assert [stage for stage, *_ in events] == (['download'] if digest else [])
    assert 'synthetic' not in repr(events) and not list(path.parent.glob('.*.restore'))


def test_declared_provider_checksum_must_not_mask_fresh_conflict(source, monkeypatch):
    db, path = source
    declared = {'algorithm': 'sha256', 'value': SHA}
    remote = {'backend': {'provider': 'rclone', 'bucket': 'fixture'}, 'storage_key': 'exact',
              'remote_checksum': declared, 'expected_size_bytes': len(MEDIA)}
    monkeypatch.setattr(media_restore, 'probe_source', lambda *a, **k: {
        'size_bytes': len(MEDIA), 'remote_checksum': dict(declared, value='f' * 64)})
    monkeypatch.setattr(media_remote_storage, 'download_from_backend', lambda b, k, p, **kw: p.write_bytes(MEDIA))
    with pytest.raises(media_restore.PrerequisiteUnavailable) as caught:
        media_restore.restore_artifact(path, {}, [remote], db_path=db, reserve_bytes=0)
    assert caught.value.details['dependencyCategory'] == 'integrity'
    assert not path.exists()


@pytest.mark.parametrize('mode', ['fresh', 'repair', 'racing', 'wrong-stream'])
def test_install_preserves_prior_and_racing_generations(source, monkeypatch, mode):
    db, path = source
    if mode == 'repair':
        path.write_bytes(b'old existing bytes')

    def download(url, staging, **kwargs):
        staging.write_bytes(MEDIA)
        if mode == 'racing':
            path.write_bytes(b'concurrent writer')
        if mode == 'wrong-stream':
            kwargs['facts'].update(sha256='a' * 64, size_bytes=len(MEDIA))

    monkeypatch.setattr(outbound_http, 'download_public_file', download)
    args = (path, {'sha256': SHA}, [{'public_url': URL}])
    if mode in {'racing', 'wrong-stream'}:
        with pytest.raises(media_restore.PrerequisiteUnavailable):
            media_restore.restore_artifact(*args, db_path=db, reserve_bytes=0)
        if mode == 'racing':
            assert path.read_bytes() == b'concurrent writer'
        else:
            assert not path.exists()
    else:
        media_restore.restore_artifact(*args, db_path=db, reserve_bytes=0)
        assert path.read_bytes() == MEDIA
        retained = [p.read_bytes() for p in path.parent.glob('.*.prior')]
        assert retained == ([b'old existing bytes'] if mode == 'repair' else [])
    assert not list(path.parent.glob('.*.restore'))
