"""Admission is one decision, not three opinions.

The review found the NSFW check implemented in several places, the queue horizon
enforced nowhere, and campaign readiness re-asked at each writer. These tests pin
the composed decision, including the exact horizon boundary.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from myUtils import admission_gate as gate
from myUtils import content_rating
from sau_core import contract

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)


def _at(**kwargs) -> gate.Admission:
    base = dict(platform="x", rating="nsfw", campaign_status="ready",
                schedule_at=NOW + timedelta(hours=1), now=NOW)
    base.update(kwargs)
    return gate.evaluate(**base)


def test_a_normal_target_is_accepted():
    assert _at().accepted is True
    assert _at().as_reason() is None


@pytest.mark.parametrize("platform", ["instagram", "facebook", "threads", "youtube", "tiktok"])
@pytest.mark.parametrize("rating", ["nsfw", "", "unknown", None])
def test_non_sfw_on_a_restricted_platform_is_rejected(platform, rating):
    verdict = _at(platform=platform, rating=rating)
    assert verdict.accepted is False
    assert verdict.reason_code == gate.NSFW_BLOCKED


def test_explicit_sfw_is_accepted_on_a_restricted_platform():
    assert _at(platform="instagram", rating=content_rating.RATING_SFW).accepted is True


@pytest.mark.parametrize("status", list(contract.BLOCKED_CAMPAIGN_STATES))
def test_a_not_ready_campaign_is_rejected(status):
    verdict = _at(campaign_status=status)
    assert verdict.accepted is False
    assert verdict.reason_code == gate.CAMPAIGN_NOT_READY


def test_unknown_campaign_status_is_not_treated_as_blocked():
    # The claim clause decides liveness; the gate only refuses the states the
    # contract names. Refusing every unknown string would break new states.
    assert _at(campaign_status="queued").accepted is True


def test_a_missing_schedule_is_rejected():
    verdict = _at(schedule_at=None)
    assert verdict.reason_code == gate.SCHEDULE_MISSING


def test_the_horizon_boundary_is_exactly_fourteen_days():
    at_edge = _at(schedule_at=NOW + timedelta(days=contract.QUEUE_HORIZON_DAYS))
    past_edge = _at(schedule_at=NOW + timedelta(days=contract.QUEUE_HORIZON_DAYS, seconds=1))
    assert at_edge.accepted is True
    assert past_edge.accepted is False
    assert past_edge.reason_code == gate.HORIZON_EXCEEDED


def test_a_target_scheduled_months_out_is_rejected_with_the_distance():
    verdict = _at(schedule_at=NOW + timedelta(days=256))
    assert verdict.accepted is False
    assert "horizon is 14 days" in verdict.detail


def test_a_slightly_late_target_is_accepted():
    assert _at(schedule_at=NOW - timedelta(hours=2)).accepted is True


def test_a_target_from_last_month_is_stale_not_late():
    verdict = _at(schedule_at=NOW - timedelta(days=40))
    assert verdict.reason_code == gate.SCHEDULE_STALE


def test_schedule_may_be_an_iso_string_with_or_without_zone():
    naive = (NOW + timedelta(hours=2)).replace(tzinfo=None).isoformat()
    aware = (NOW + timedelta(hours=2)).isoformat()
    assert _at(schedule_at=naive).accepted is True
    assert _at(schedule_at=aware).accepted is True


def test_rejection_maps_onto_a_terminal_reason():
    code, detail = _at(platform="instagram", rating="nsfw").as_reason()
    assert code == "policy"
    assert "instagram" in detail


def test_the_gate_uses_the_shared_restricted_set():
    assert gate.NSFW_RESTRICTED_PLATFORMS is not None
    assert "instagram" in gate.NSFW_RESTRICTED_PLATFORMS
