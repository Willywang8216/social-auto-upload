"""Opt-in, low-cardinality wall times for offline stage percentiles.

Set SAU_STAGE_TIMING_SAMPLE_RATE to a fraction (e.g. 0.01); missing, zero or
invalid values disable sampling. Use ``with stage_timing.measure('lock_wait'):``
around just the blocking operation. Times are inclusive, not additive. No job,
account, path, command, provider response or exception text is accepted as a tag.
"""
from __future__ import annotations

import os
import random
import time
from contextlib import nullcontext
from functools import lru_cache
from queue import Queue
from threading import Thread

_STAGES = frozenset({'lock_wait', 'prep', 'download', 'encode', 'provider', 'poll'})
_FAILURES = {
    'CancelledError': 'cancelled', 'TimeoutExpired': 'timeout',
    'DeliveryPending': 'pending', 'DeliveryUnknown': 'unconfirmed',
    'ProviderConfirmedFailure': 'rejected', 'LeaseLost': 'lease_lost',
    'MediaIntegrityError': 'integrity', 'CalledProcessError': 'subprocess',
}
_DEPENDENCIES = frozenset({'quota', 'auth', 'missing', 'transport', 'integrity',
                           'identity', 'capacity', 'configuration', 'verification'})
_SKIP = nullcontext()
_draw = random.Random().random  # don't change the worker's scheduling/retry RNG


def _reason(exc: BaseException | None) -> str:
    if exc is None:
        return 'ok'
    if isinstance(exc, TimeoutError):
        return 'timeout'
    if getattr(exc, 'sqlite_errorname', None) in ('SQLITE_BUSY', 'SQLITE_LOCKED'):
        return 'contention'
    details = getattr(exc, 'details', None)
    category = details.get('dependencyCategory') if type(details) is dict else None
    if type(category) is str and category in _DEPENDENCIES:
        return category
    kind = _FAILURES.get(type(exc).__name__)
    if kind:
        return kind
    retryable = getattr(exc, 'retryable', None)
    return 'retryable' if retryable is True else 'permanent' if retryable is False else 'error'


def _log(stage: str, elapsed_ns: int, reason: str) -> None:
    # Use the existing worker sink, without importing utils.log (creates files)
    # or attaching the current exception/traceback to this event.
    from loguru import logger
    # Strip even contextualized extras inherited from the caller.
    logger.patch(lambda record: record.update(extra={'business_name': 'worker'})).info(
        'stage_timing stage={} elapsed_ms={:.3f} outcome={}', stage, elapsed_ns / 1e6, reason)


@lru_cache(maxsize=1)
def _lock_sink(pid: int) -> Queue:
    """Never run the file/console sink while holding a newly acquired SQL lock.

    One lazy queue per process. Excess samples may be dropped under pressure
    or at shutdown; never wait for log I/O or queue an exception object.
    """
    events = Queue(maxsize=128)

    def drain():
        while True:
            event = events.get()
            try:
                _log(*event)
            except Exception:
                pass
            finally:
                events.task_done()

    Thread(target=drain, name='stage-timing', daemon=True).start()
    return events


def _emit(stage: str, elapsed_ns: int, reason: str) -> None:
    if stage == 'lock_wait':
        _lock_sink(os.getpid()).put_nowait((stage, elapsed_ns, reason))
    else:
        _log(stage, elapsed_ns, reason)


class _Sample:
    __slots__ = ('stage', 'start')

    def __init__(self, stage: str):
        self.stage = stage
        if stage == 'lock_wait':
            _lock_sink(os.getpid())  # start before the blocking SQL operation
        self.start = time.perf_counter_ns()

    def __enter__(self):
        return None

    def __exit__(self, exc_type, exc, tb):
        try:
            _emit(self.stage, time.perf_counter_ns() - self.start, _reason(exc))
        except Exception:
            pass  # telemetry must never mask the real failure or fail a job


def measure(stage: str):
    """Return a synchronous context manager, safe across await and exceptions."""
    try:
        raw = os.environ.get('SAU_STAGE_TIMING_SAMPLE_RATE')
        if raw and type(stage) is str and stage in _STAGES:
            rate = float(raw)
            if 0 < rate <= 1 and (rate == 1 or _draw() < rate):
                return _Sample(stage)
    except Exception:
        pass
    return _SKIP
