"""The state machine must be total, terminal-safe and evidence-aware."""
try:
    import pytest
except ImportError:  # pragma: no cover - pytest-free host smoke run
    class _Raises:
        def __init__(self, exc):
            self.exc = exc

        def __enter__(self):
            return self

        def __exit__(self, et, ev, tb):
            if et is None:
                raise AssertionError("expected %s" % self.exc.__name__)
            return issubclass(et, self.exc)

    class _Pytest:
        raises = _Raises

    pytest = _Pytest()

from sau.core import transitions as t
from sau.core.failure import FailureKind


def test_every_state_is_terminal_or_has_a_transition():
    for state in t.STATES:
        if state in t.TERMINAL:
            assert t.outgoing(state) == (), state
        else:
            assert t.outgoing(state), state


def test_no_transition_targets_an_unknown_state():
    for (src, dst) in t.TRANSITIONS:
        assert src in t.STATES and dst in t.STATES, (src, dst)


def test_terminal_states_never_leave():
    for state in t.TERMINAL:
        for dst in t.STATES:
            assert not t.can(state, dst), (state, dst)


def test_submission_evidence_blocks_retry_states():
    for dst in ("failed", "scheduled", "blocked", "cancelled"):
        with pytest.raises(t.TransitionRefused):
            t.check("submitted", dst, has_submission_evidence=True)


def test_submission_evidence_allows_review_and_delivery():
    t.check("submitted", "needs_review", has_submission_evidence=True)
    t.check("submitted", "delivered", has_submission_evidence=True)


def test_failed_requires_a_definitive_kind():
    t.check("claimed", "failed", failure_kind=FailureKind.AUTH)
    with pytest.raises(t.TransitionRefused):
        t.check("claimed", "failed", failure_kind=FailureKind.TRANSPORT)


def test_unlisted_transitions_are_refused():
    with pytest.raises(t.TransitionRefused):
        t.check("admitted", "delivered")


def test_only_scheduled_is_claimable():
    assert t.CLAIMABLE == frozenset({"scheduled"})


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print("transition tests ok")

def test_failed_without_a_kind_is_refused():
    with pytest.raises(t.TransitionRefused):
        t.check("claimed", "failed")


def test_an_operator_can_cancel_a_blocked_row():
    t.check("blocked", "cancelled")
    t.check("admitted", "cancelled")
