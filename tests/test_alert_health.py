"""The alert chain needs its own heartbeat.

A gate that can shout is useless if the shouting path is deaf. These tests pin
the three facts an operator can scrape off the outbox: a stuck flusher, a dead
alert, and how fresh the whole chain is.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from myUtils import alert_health as health

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)


def _row(state: str, *, created=None, **extra):
    row = {"state": state, "created_at": created}
    row.update(extra)
    return row


def _ago(**kwargs) -> str:
    return (NOW - timedelta(**kwargs)).isoformat()


def test_an_empty_outbox_is_healthy():
    result = health.assess([], now=NOW)
    assert result.ok is True
    assert result.pending == 0 and result.dead == 0
    assert result.oldest_pending_age is None


def test_a_fresh_pending_alert_is_healthy():
    result = health.assess([_row("pending", created=_ago(minutes=2))], now=NOW)
    assert result.ok is True
    assert result.pending == 1
    assert result.oldest_pending_age == timedelta(minutes=2)


def test_a_pending_alert_older_than_the_bound_means_the_flusher_stopped():
    result = health.assess([_row("pending", created=_ago(minutes=90))], now=NOW)
    assert result.ok is False
    assert result.reason_code == health.ALERTS_STUCK


def test_the_bound_is_inclusive_at_the_edge():
    inside = health.assess([_row("pending", created=_ago(minutes=60))], now=NOW)
    outside = health.assess([_row("pending", created=_ago(minutes=61))], now=NOW)
    assert inside.ok is True
    assert outside.ok is False


def test_one_dead_alert_fails_health_even_if_everything_else_is_fine():
    rows = [_row("pending", created=_ago(minutes=1)), _row("dead", created=_ago(days=3))]
    result = health.assess(rows, now=NOW)
    assert result.ok is False
    assert result.reason_code == health.ALERTS_DEAD
    assert result.dead == 1


def test_dead_wins_over_stuck():
    rows = [_row("pending", created=_ago(hours=5)), _row("dead", created=_ago(days=1))]
    assert health.assess(rows, now=NOW).reason_code == health.ALERTS_DEAD


def test_sent_rows_are_ignored():
    rows = [_row("sent", created=_ago(days=9)), _row("pending", created=_ago(minutes=1))]
    result = health.assess(rows, now=NOW)
    assert result.ok is True
    assert result.pending == 1


def test_the_oldest_pending_row_sets_the_age():
    rows = [
        _row("pending", created=_ago(minutes=5)),
        _row("pending", created=_ago(minutes=40)),
        _row("pending", created=_ago(minutes=10)),
    ]
    assert health.assess(rows, now=NOW).oldest_pending_age == timedelta(minutes=40)


def test_a_row_without_a_timestamp_counts_but_does_not_fake_an_age():
    result = health.assess([_row("pending", created=None)], now=NOW)
    assert result.pending == 1
    assert result.oldest_pending_age is None
    assert result.ok is True


def test_a_clock_skewed_row_is_not_negative_age():
    future = (NOW + timedelta(minutes=30)).isoformat()
    result = health.assess([_row("pending", created=future)], now=NOW)
    assert result.oldest_pending_age == timedelta(0)


def test_the_payload_is_scrapeable():
    payload = health.assess([_row("pending", created=_ago(minutes=30))], now=NOW).as_dict()
    assert payload["ok"] is True
    assert payload["oldest_pending_seconds"] == 1800
    assert set(payload) == {"ok", "reason_code", "pending", "dead", "oldest_pending_seconds"}


def test_a_malformed_row_does_not_crash_the_assessment():
    assert health.assess([object(), {"state": None}], now=NOW).ok is True
