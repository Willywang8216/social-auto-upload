"""O2 timing is opt-in, bounded, de-identified, and never a worker decision."""
import asyncio
import os
import sqlite3
import subprocess
import threading
from contextlib import nullcontext
from types import SimpleNamespace

import pytest
from loguru import logger

from db import createTable
from myUtils import campaign_media_prep, delivery, jobs, media_pipeline, media_prep, stage_timing, worker

RATE = 'SAU_STAGE_TIMING_SAMPLE_RATE'


@pytest.fixture
def events(monkeypatch):
    seen = []
    monkeypatch.setenv(RATE, '1')
    monkeypatch.setattr(stage_timing, '_emit', lambda *args: seen.append(args))
    return seen


@pytest.mark.parametrize('value', [None, '', '0', '-1', 'NaN', 'inf', '2', 'true', 'TOKEN=secret'])
def test_disabled_or_invalid_skips_clock_and_randomness(events, monkeypatch, value):
    if value is None:
        monkeypatch.delenv(RATE)
    else:
        monkeypatch.setenv(RATE, value)
    monkeypatch.setattr(stage_timing, '_draw', lambda: pytest.fail('unexpected draw'))
    monkeypatch.setattr(stage_timing, 'time', SimpleNamespace(perf_counter_ns=lambda: pytest.fail('clock read')))
    with stage_timing.measure('lock_wait'):
        pass
    assert not events


def test_sample_before_clock_and_record_only_elapsed_time(events, monkeypatch):
    monkeypatch.setenv(RATE, '0.01')
    monkeypatch.setattr(stage_timing, '_draw', iter((0.01, 0.009)).__next__)
    monkeypatch.setattr(stage_timing, 'time', SimpleNamespace(perf_counter_ns=iter((1000, 9000)).__next__))
    with stage_timing.measure('download'):
        pass
    with stage_timing.measure('encode'):
        pass
    assert events == [('encode', 8000, 'ok')]


def test_log_allowlist_does_not_leak_even_on_error(monkeypatch):
    monkeypatch.setenv(RATE, '1')
    monkeypatch.setattr(stage_timing, 'time', SimpleNamespace(perf_counter_ns=iter((0, 1234000)).__next__))
    records = []
    sink = logger.add(lambda msg: records.append(msg.record), filter=lambda rec: rec['name'] == stage_timing.__name__)
    try:
        secret = 'https://invalid/path?token=test PRIVATE BODY /tmp/name'
        exc = ValueError(secret)
        exc.details = {'dependencyCategory': secret, 'body': secret}
        exc.retryable = True
        with stage_timing.measure(secret):
            pass
        with logger.contextualize(private=secret), pytest.raises(ValueError) as caught:
            with stage_timing.measure('provider'):
                raise exc
        assert caught.value is exc
    finally:
        logger.remove(sink)
    record, = records
    assert record['message'] == 'stage_timing stage=provider elapsed_ms=1.234 outcome=retryable'
    assert record['exception'] is None and secret not in repr(record)


def test_lock_wait_never_logs_synchronously_under_sql_lock(monkeypatch):
    monkeypatch.setenv(RATE, '1')
    records = []
    monkeypatch.setattr(stage_timing, '_log', lambda *args: records.append((threading.get_ident(), args)))
    exc = sqlite3.OperationalError('private database path')
    exc.sqlite_errorname = 'SQLITE_BUSY'
    with pytest.raises(sqlite3.OperationalError), stage_timing.measure('lock_wait'):
        raise exc
    stage_timing._lock_sink(os.getpid()).join()
    (thread_id, (stage, elapsed, outcome)), = records
    assert thread_id != threading.get_ident() and elapsed >= 0
    assert (stage, outcome) == ('lock_wait', 'contention')


def test_instrumentation_failures_cannot_replace_outcome(monkeypatch):
    monkeypatch.setenv(RATE, '1')

    def broken(*args):
        raise OSError('broken telemetry')

    monkeypatch.setattr(stage_timing, '_emit', broken)
    with stage_timing.measure('poll'):
        pass
    cancelled = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError) as caught, stage_timing.measure('poll'):
        raise cancelled
    assert caught.value is cancelled
    monkeypatch.setattr(stage_timing, 'time', SimpleNamespace(perf_counter_ns=broken))
    with stage_timing.measure('prep'):
        pass


def test_encode_both_runners_without_logging_argv_or_timing_probes(events, monkeypatch):
    result = subprocess.CompletedProcess([], 0)
    monkeypatch.setattr(media_prep, 'encode_slot', nullcontext)
    monkeypatch.setattr(media_prep, '_run', lambda *a, **kw: result)
    monkeypatch.setattr(media_pipeline.subprocess, 'run', lambda *a, **kw: result)
    for run in (media_pipeline.run_subprocess, campaign_media_prep._bounded_media_runner):
        assert run(['ffprobe', 'private.mp4']) is result
        assert run(['ffmpeg', '-i', 'private.mp4', 'target.mp4']) is result
    assert [(stage, reason) for stage, _, reason in events] == [('encode', 'ok')] * 2


def test_worker_prep_and_receipt_are_distinct_and_preserve_exceptions(events, monkeypatch, tmp_path):
    async def poll(*args):
        raise delivery.DeliveryPending('private provider reply')

    instance = worker.PublishWorker(poll, db_path=tmp_path / 'isolated.db')
    monkeypatch.setattr(worker, '_prepare_target_prerequisites', lambda *a, **kw: 'fixture')
    target = SimpleNamespace(account_ref='fixture')
    job = SimpleNamespace(platform='fake')
    payload = {'_delivery': {'provider_budget_baseline': 0, 'provider_receipt': {'provider': 'fake', 'id': 'private'}}}
    assert asyncio.run(instance._prepare_before_dispatch(target, job, payload)) == 'fixture'
    with pytest.raises(delivery.DeliveryPending):
        asyncio.run(instance._reconcile_target(target, job, payload, None))
    assert [(stage, reason) for stage, _, reason in events] == [('prep', 'ok'), ('poll', 'pending')]


def test_provider_sample_preserves_worker_success(events, tmp_path):
    db = tmp_path / 'fixture.db'
    createTable.bootstrap(db)
    spec = jobs.JobSpec(platform='douyin', payload={'title': 'synthetic'}, targets=[('acct', 'file', None)],
                        idempotency_key='synthetic-only')
    job = jobs.enqueue_job(spec, db_path=db)

    async def executor(*args):
        await asyncio.sleep(0)

    instance = worker.PublishWorker(executor, config=worker.WorkerConfig(poll_interval=0.001), db_path=db)
    asyncio.run(instance.drain())
    assert jobs.get_job(job.id, db_path=db).status == jobs.JOB_SUCCEEDED
    assert [(stage, reason) for stage, _, reason in events if stage != 'lock_wait'] == [('provider', 'ok')]
