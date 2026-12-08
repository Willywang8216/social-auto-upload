"""Every failure kind has a policy, and retryability is consistent."""
from sau.core import failure


def test_every_kind_has_a_policy():
    assert failure.missing_policies() == []


def test_retryable_kinds_have_attempts_and_backoff():
    for kind, rule in failure.POLICY.items():
        if rule.retryable:
            assert rule.max_attempts > 1, kind
            assert rule.backoff_s, kind
        else:
            assert rule.max_attempts == 1, kind


def test_definitive_non_delivery_is_never_retryable():
    for kind in failure.DEFINITIVE_NON_DELIVERY:
        assert failure.POLICY[kind].retryable is False, kind


def test_auth_pauses_the_credential_scope():
    rule = failure.policy_for(failure.FailureKind.AUTH)
    assert rule.scope_action == "pause_credential"
    assert rule.alert == "on_scope_transition"


def test_unknown_pauses_the_platform_and_alerts_immediately():
    rule = failure.policy_for("unknown")
    assert rule.scope_action == "pause_platform"
    assert rule.alert == "immediate"
