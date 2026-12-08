"""A deploy is only green when tests ran and the revision matches.

Every case here is one the old shell gate called a success: a healthy endpoint
on an older image, a container that answered 200 while still starting, and a
deploy with no test run at all.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from myUtils import deploy_gate as gate

REV = "e348798"
NOW = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)


def _eval(**kwargs) -> gate.Verdict:
    base = dict(revision=REV, deployed_revision=REV, tests_ran=True, tests_exit=0, smoke_exit=0)
    base.update(kwargs)
    return gate.evaluate(**base)


def test_a_clean_deploy_passes():
    verdict = _eval()
    assert verdict.ok is True
    assert verdict.reason_code == gate.OK


def test_health_endpoint_alone_is_not_enough():
    assert _eval(tests_ran=False).reason_code == gate.TESTS_NOT_RUN


def test_failing_tests_block_the_deploy():
    assert _eval(tests_exit=1).reason_code == gate.TESTS_FAILED


def test_a_failing_smoke_check_blocks_the_deploy():
    assert _eval(smoke_exit=2).reason_code == gate.SMOKE_FAILED


def test_serving_an_older_revision_is_a_mismatch():
    verdict = _eval(deployed_revision="280323a")
    assert verdict.reason_code == gate.REVISION_MISMATCH
    assert "280323a" in verdict.detail


def test_an_unknown_deployed_revision_fails_closed():
    assert _eval(deployed_revision=None).reason_code == gate.REVISION_MISMATCH


def test_an_unknown_built_revision_fails_closed():
    assert _eval(revision="").reason_code == gate.REVISION_MISSING


def test_revision_comparison_ignores_surrounding_whitespace():
    assert _eval(deployed_revision="  e348798 ").ok is True


def test_tests_are_checked_before_the_smoke_result():
    assert _eval(tests_ran=False, smoke_exit=1).reason_code == gate.TESTS_NOT_RUN


@pytest.mark.parametrize("code", [1, 2, 137, -9])
def test_any_non_zero_test_exit_blocks(code):
    assert _eval(tests_exit=code).reason_code == gate.TESTS_FAILED


def test_the_heartbeat_is_written_even_when_the_gate_refuses():
    verdict = _eval(tests_ran=False)
    beat = verdict.as_heartbeat(revision=REV, now=NOW)
    assert beat["ok"] is False
    assert beat["reason_code"] == gate.TESTS_NOT_RUN
    assert beat["revision"] == REV
    assert beat["checked_at"] == "2026-12-08T12:00:00+00:00"


def test_a_passing_heartbeat_records_the_same_revision():
    beat = _eval().as_heartbeat(revision=REV, now=NOW)
    assert beat["ok"] is True and beat["reason_code"] == gate.OK
