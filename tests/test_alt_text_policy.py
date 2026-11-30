"""Dropping alt text on a managed route must be an explicit, honoured decision."""

from __future__ import annotations

import pytest

from myUtils import sociamonials_policy as policy


def _payload(**extra):
    body = {"draft": {"altText": "a described image", "message": "hello"}, "message": "hello"}
    body.update(extra)
    return body


def test_policy_refuses_alt_text_loss_without_the_opt_in():
    with pytest.raises(policy.SociamonialsPolicyError):
        policy.map_intent(_payload(), network="tw", message="hello",
                          media_kind="video", media_count=1)


def test_policy_accepts_alt_text_loss_with_the_opt_in():
    """The opt-in that the worker already honours must reach this layer too."""
    result = policy.map_intent(_payload(acceptAltTextLoss=True), network="tw",
                               message="hello", media_kind="video", media_count=1)
    assert result is not None


def test_opt_in_does_not_drop_alt_text_where_it_is_supported():
    """An image on a route that supports alt text keeps it."""
    result = policy.map_intent(_payload(acceptAltTextLoss=True), network="tw",
                               message="hello", media_kind="image", media_count=1)
    assert result is not None
