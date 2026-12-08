"""The deadline must include the refresh token; the alert must be an edge.

Both rules exist because production got them wrong: a seven-day refresh token
was invisible to every deadline calculation, and a failing canary repeated its
status forever without ever producing a second alert.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from myUtils import credential_deadline as cd

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)


def test_the_earlier_expiry_wins():
    access = NOW + timedelta(hours=1)
    refresh = NOW + timedelta(days=7)
    assert cd.deadline_for(access, refresh) == access - cd.DEFAULT_SKEW


def test_a_shorter_refresh_token_shortens_the_deadline():
    access = NOW + timedelta(days=1)
    refresh = NOW + timedelta(hours=2)
    assert cd.deadline_for(access, refresh) == refresh - cd.DEFAULT_SKEW


def test_only_one_expiry_known_still_works():
    assert cd.deadline_for(None, NOW + timedelta(days=7)) == NOW + timedelta(days=7) - cd.DEFAULT_SKEW
    assert cd.deadline_for(NOW + timedelta(hours=1), None) == NOW + timedelta(hours=1) - cd.DEFAULT_SKEW


def test_no_known_expiry_is_none_and_needs_attention():
    assert cd.deadline_for() is None
    assert cd.needs_attention(None, NOW) is True


def test_iso_strings_are_accepted():
    text = (NOW + timedelta(hours=3)).isoformat()
    assert cd.deadline_for(text) == NOW + timedelta(hours=3) - cd.DEFAULT_SKEW


def test_the_skew_pulls_the_deadline_earlier():
    strict = cd.deadline_for(NOW + timedelta(hours=2), skew=timedelta(0))
    early = cd.deadline_for(NOW + timedelta(hours=2), skew=timedelta(hours=1))
    assert early == strict - timedelta(hours=1)


def test_expiry_is_inclusive_at_the_deadline():
    deadline = NOW
    assert cd.is_expired(deadline, NOW) is True
    assert cd.is_expired(deadline, NOW - timedelta(seconds=1)) is False
    assert cd.is_expired(None, NOW) is False


def test_expires_within_is_the_t_minus_48h_warning():
    deadline = NOW + timedelta(hours=40)
    assert cd.expires_within(deadline, NOW, timedelta(hours=48)) is True
    assert cd.expires_within(deadline, NOW, timedelta(hours=24)) is False
    assert cd.expires_within(None, NOW, timedelta(hours=48)) is False


@pytest.mark.parametrize("current", cd.STATUSES)
def test_the_first_observation_never_alerts(current):
    result = cd.transition(None, current)
    assert result.alert is False
    assert result.changed is False
    assert result.reason.startswith("initial:")


def test_a_repeated_status_never_alerts_twice():
    result = cd.transition(cd.STATUS_FAILED, cd.STATUS_FAILED)
    assert result.alert is False and result.changed is False


def test_going_into_failure_alerts():
    result = cd.transition(cd.STATUS_OK, cd.STATUS_FAILED)
    assert result.alert is True and result.changed is True


def test_recovering_alerts_too():
    result = cd.transition(cd.STATUS_FAILED, cd.STATUS_OK)
    assert result.alert is True
    assert result.reason.startswith("recovered:")


def test_a_soft_degradation_changes_state_without_paging():
    result = cd.transition(cd.STATUS_OK, cd.STATUS_DEGRADED)
    assert result.changed is True
    assert result.alert is False


def test_an_unknown_status_is_rejected():
    with pytest.raises(ValueError):
        cd.transition(cd.STATUS_OK, "banana")


def test_unknown_beats_a_previous_failure_for_the_first_observation():
    # ``unknown`` is a real state, not "no observation": it must not be mistaken
    # for a recovery from failed.
    result = cd.transition(cd.STATUS_FAILED, cd.STATUS_UNKNOWN)
    assert result.changed is True
    assert result.alert is True
