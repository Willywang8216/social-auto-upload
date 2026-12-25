"""The capability matrix and the adapter registry must agree.

A row that advertises ``dm`` without a module to send it is the failure this
suite exists for: it would surface as a 500 at the worst moment instead of a
docstring at review time.
"""

from __future__ import annotations

import pytest

from myUtils.social.adapters import ADAPTERS, adapter_for, registered
from myUtils.social.base import Unsupported
from myUtils.social.capabilities import (
    CAPABILITIES,
    UNKNOWN,
    capability_for,
    dm_platforms,
    platform_matrix,
    reply_platforms,
)


def test_every_advertised_action_is_implemented_and_nothing_else_is():
    implemented = registered()
    for platform, capability in CAPABILITIES.items():
        kinds = set(implemented.get(platform, []))
        if capability.reply:
            assert "reply" in kinds, f"{platform} advertises reply without an adapter"
        else:
            assert "reply" not in kinds, f"{platform} has a reply adapter but the matrix says no"
        if capability.dm:
            assert "dm" in kinds, f"{platform} advertises dm without an adapter"
        else:
            assert "dm" not in kinds, f"{platform} has a dm adapter but the matrix says no"


def test_every_registered_adapter_belongs_to_a_known_platform():
    for platform, _kind in ADAPTERS:
        assert platform in CAPABILITIES, f"adapter for unknown platform {platform}"


def test_meta_platforms_carry_the_customer_service_window():
    for platform in ("facebook", "instagram"):
        capability = capability_for(platform)
        assert capability.dm is True
        assert capability.dm_window_hours == 24.0
        assert capability.dm_window_tag == "human_agent"


def test_threads_and_dcard_have_no_dm_and_say_why():
    threads = capability_for("threads")
    assert threads.reply is True and threads.dm is False
    assert "no dm" in (threads.note or "").lower()

    dcard = capability_for("dcard")
    assert (dcard.publish, dcard.reply, dcard.dm) == (False, False, False)
    assert dcard.note


def test_unimplemented_platforms_refuse_instead_of_pretending():
    with pytest.raises(Unsupported):
        adapter_for("dcard", "reply")
    with pytest.raises(Unsupported):
        adapter_for("threads", "dm")


def test_unknown_platform_is_reported_not_crashed():
    capability = capability_for("MySpace")
    assert capability.publish is False and capability.dm is False
    assert capability.platform == "myspace"
    assert UNKNOWN.platform == "unknown"


def test_matrix_is_json_ready_and_sorted():
    matrix = platform_matrix()
    assert [row["platform"] for row in matrix] == sorted(row["platform"] for row in matrix)
    assert set(dm_platforms()) == {"facebook", "instagram"}
    assert "threads" in reply_platforms()
    import json

    json.dumps(matrix)