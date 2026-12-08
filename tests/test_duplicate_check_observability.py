"""A duplicate check that cannot look must not answer "not queued" silently.

``_already_queued_for_media`` catches database errors and returns False, so the
caller believes the content is not queued. That compromise stays (legacy call
sites depend on it), but it is now counted, and newer call sites have a strict
variant that raises instead of guessing.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from myUtils import publish_orchestrator as orch


def test_a_missing_database_returns_false_but_is_counted(tmp_path: Path):
    before = orch.degraded_duplicate_checks()
    result = orch._already_queued_for_media(1, 1, db_path=tmp_path / "nope.db")
    assert result is False, "the legacy contract stays fail-soft"
    assert orch.degraded_duplicate_checks() == before + 1


def test_the_counter_only_grows(tmp_path: Path):
    first = orch.degraded_duplicate_checks()
    orch._already_queued_for_media(1, 1, db_path=tmp_path / "a.db")
    second = orch.degraded_duplicate_checks()
    orch._already_queued_for_media(1, 1, db_path=tmp_path / "b.db")
    assert second > first
    assert orch.degraded_duplicate_checks() > second


def test_the_strict_variant_refuses_to_guess(tmp_path: Path):
    with pytest.raises(FileNotFoundError):
        orch._already_queued_for_media_strict(1, 1, db_path=tmp_path / "nope.db")
