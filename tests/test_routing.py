"""One route predicate, pinned against the expressions it replaces."""
from __future__ import annotations

import pytest

from sau_core import routing


@pytest.mark.parametrize("config,expected", [
    ({}, "direct"),
    ({"publishingProvider": ""}, "direct"),
    ({"publishingProvider": None}, "direct"),
    ({"publishingProvider": "direct"}, "direct"),
    ({"publishingProvider": "Direct"}, "direct"),
    ({"publishingProvider": "  direct  "}, "direct"),
    ({"publishingProvider": "sociamonials"}, "sociamonials"),
    ({"publishingProvider": "Sociamonials"}, "sociamonials"),
    ({"publishingProvider": " SOCIAMONIALS "}, "sociamonials"),
    ({"publishingProvider": "bundle"}, "bundle"),
])
def test_configured_provider_normalises(config, expected):
    assert routing.configured_provider(config) == expected


@pytest.mark.parametrize("config", [None, [], "sociamonials", 3])
def test_non_mapping_configuration_means_native(config):
    assert routing.configured_provider(config) == "direct"
    assert routing.is_native(config) is True
    assert routing.is_managed(config) is False


def test_is_managed_and_is_native_are_complements_for_known_routes():
    for config in ({"publishingProvider": "direct"}, {"publishingProvider": "sociamonials"}):
        assert routing.is_managed(config) != routing.is_native(config)


def test_an_unknown_provider_is_neither_route():
    config = {"publishingProvider": "bundle"}
    assert routing.is_managed(config) is False
    assert routing.is_native(config) is False


def test_require_known_rejects_an_unknown_provider():
    with pytest.raises(routing.UnsupportedRoute):
        routing.require_known({"publishingProvider": "bundle"})


@pytest.mark.parametrize("provider", [None, "direct", "Sociamonials"])
def test_require_known_accepts_configured_routes(provider):
    config = {} if provider is None else {"publishingProvider": provider}
    assert routing.require_known(config) in {"direct", "sociamonials"}


@pytest.mark.parametrize("provider", ["direct", "sociamonials", None])
def test_equivalent_to_the_legacy_expressions(provider):
    """For every value production actually stores, the old tests agree."""
    config = {} if provider is None else {"publishingProvider": provider}
    legacy_managed_strip = (
        str(config.get("publishingProvider") or "direct").strip().lower() == "sociamonials"
    )
    legacy_managed_raw = str(config.get("publishingProvider") or "direct") == "sociamonials"
    legacy_native_lower = str(config.get("publishingProvider") or "direct").lower() == "direct"
    assert routing.is_managed(config) == legacy_managed_strip == legacy_managed_raw
    assert routing.is_native(config) == legacy_native_lower
