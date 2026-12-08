"""The backlog half of LAYOUT#4: what happens to rows already queued.

Admission stops new far-future targets. This policy settles the ones already in
the table, which is where the 2,378 out-of-horizon rows live.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from myUtils import backlog_policy as policy
from sau_core import contract

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)


def _classify(**kwargs) -> policy.BacklogItem:
    base = dict(target_id=1, schedule_at=NOW + timedelta(days=3), now=NOW)
    base.update(kwargs)
    return policy.classify(**base)


def test_a_target_inside_the_horizon_is_left_alone():
    item = _classify()
    assert item.action is policy.BacklogAction.KEEP
    assert item.changes_anything is False
    assert item.reason_code == ""


def test_the_horizon_edge_is_kept_not_deferred():
    assert _classify(schedule_at=NOW + timedelta(days=contract.QUEUE_HORIZON_DAYS)).action is policy.BacklogAction.KEEP


def test_one_second_past_the_horizon_is_deferred():
    item = _classify(schedule_at=NOW + timedelta(days=contract.QUEUE_HORIZON_DAYS, seconds=1))
    assert item.action is policy.BacklogAction.DEFER
    assert item.reason_code == policy.HORIZON_EXCEEDED


def test_a_256_day_target_is_deferred_not_cancelled():
    # The operator asked for this content. Deferring keeps the intent; cancelling
    # would throw away a decision that was valid when it was made.
    item = _classify(schedule_at=NOW + timedelta(days=256))
    assert item.action is policy.BacklogAction.DEFER
    assert "256" not in item.detail or "days out" in item.detail


def test_a_missing_schedule_is_cancelled_with_a_reason():
    item = _classify(schedule_at=None)
    assert item.action is policy.BacklogAction.CANCEL
    assert item.reason_code == policy.SCHEDULE_MISSING


@pytest.mark.parametrize("days", [1, 7, 29])
def test_a_late_target_within_the_stale_window_is_kept(days):
    assert _classify(schedule_at=NOW - timedelta(days=days)).action is policy.BacklogAction.KEEP


@pytest.mark.parametrize("days", [31, 40, 365])
def test_a_stuck_target_is_cancelled(days):
    item = _classify(schedule_at=NOW - timedelta(days=days))
    assert item.action is policy.BacklogAction.CANCEL
    assert item.reason_code == policy.SCHEDULE_STALE


@pytest.mark.parametrize("status", list(contract.BLOCKED_CAMPAIGN_STATES))
def test_a_not_ready_campaign_goes_to_review(status):
    item = _classify(campaign_status=status)
    assert item.action is policy.BacklogAction.REVIEW
    assert item.reason_code == policy.CAMPAIGN_NOT_READY


def test_campaign_readiness_dominates_the_schedule():
    # Re-laying the date would hide the real problem.
    item = _classify(campaign_status="needs_review", schedule_at=NOW + timedelta(days=300))
    assert item.action is policy.BacklogAction.REVIEW


def test_a_ready_campaign_with_a_good_schedule_is_kept():
    assert _classify(campaign_status="ready").action is policy.BacklogAction.KEEP


def test_schedule_may_be_an_iso_string():
    text = (NOW + timedelta(days=2)).isoformat()
    assert _classify(schedule_at=text).action is policy.BacklogAction.KEEP


def test_summarise_counts_every_action_including_zeroes():
    items = [
        _classify(target_id=1),
        _classify(target_id=2, schedule_at=None),
        _classify(target_id=3, schedule_at=NOW + timedelta(days=100)),
        _classify(target_id=4, campaign_status="draft"),
    ]
    counts = policy.summarise(items)
    assert counts == {"keep": 1, "defer": 1, "cancel": 1, "review": 1}


def test_the_stale_window_is_longer_than_the_horizon():
    # Otherwise a target could be cancelled for being late before it is ever old
    # enough to matter; 30 days is deliberately well past 14.
    assert policy.STALE_SCHEDULE_DAYS > contract.QUEUE_HORIZON_DAYS
