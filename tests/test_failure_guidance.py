"""Every failure an operator can see must say who acts and what to do next."""
from __future__ import annotations

import pytest

from sau_core import failure


def test_known_category_returns_its_guidance():
    g = failure.guidance("prerequisite_identity")
    assert g.code == "prerequisite_identity"
    assert g.owner == failure.OPERATOR
    assert "Reconnect" in g.next_action


@pytest.mark.parametrize("value", [None, "", "something_new", 42])
def test_unknown_category_is_explicitly_unclassified(value):
    g = failure.guidance(value)
    assert g is failure.UNCLASSIFIED
    assert g.owner == failure.OPERATOR


@pytest.mark.parametrize("value", [" Provider_Media_Mismatch ", "PROVIDER_MEDIA_MISMATCH"])
def test_lookup_is_normalised(value):
    assert failure.guidance(value).code == "provider_media_mismatch"


def test_every_category_observed_in_production_is_known():
    # Pinned from the live database on 2026-12-01. A new category appearing in
    # production should fail here, because it means nobody decided what an
    # operator should do about it.
    observed = {
        "prerequisite_exhausted",
        "prerequisite_configuration",
        "prerequisite_identity",
        "prerequisite_explicit_recovery_required",
        "provider_media_mismatch",
    }
    missing = observed - set(failure.known_categories())
    assert not missing, f"no guidance for {sorted(missing)}"


def test_system_owned_categories_need_no_human():
    for code in ("prerequisite_capacity", "provider_quota"):
        assert failure.guidance(code).owner == failure.SYSTEM


def test_known_categories_are_sorted_and_unique():
    codes = failure.known_categories()
    assert list(codes) == sorted(set(codes))
