"""The backfill splitter must record the interval it actually cut.

A part written without ``source_start_seconds``/``source_end_seconds`` is
refused at dispatch by ``media_compliance.select_prepared_parts`` and by
``publish_media_guard._repair_origin``. That is exactly how targets
7650 / 10678 / 11179 / 11195 ended up blocked with correct bytes and no
provable provenance, so the producer must not emit interval-less parts again.
"""
import pytest

from scripts.backfill_platform_splits import _part_interval


def test_first_part_starts_at_zero():
    assert _part_interval(300.0, 1, 3) == (0.0, 100.0)


def test_last_part_ends_at_the_source_duration():
    assert _part_interval(300.0, 3, 3) == (200.0, 300.0)


def test_intervals_are_contiguous_and_cover_the_whole_source():
    duration, count = 313.75, 3
    spans = [_part_interval(duration, index, count) for index in range(1, count + 1)]
    assert spans[0][0] == 0.0
    assert spans[-1][1] == duration
    for earlier, later in zip(spans, spans[1:]):
        assert earlier[1] == later[0], "a gap makes a part unprovable"


def test_a_non_integer_division_still_stops_at_the_duration():
    start, end = _part_interval(100.0, 7, 7)
    assert end == 100.0
    assert start < end


def test_missing_facts_are_refused_rather_than_guessed():
    with pytest.raises(ValueError):
        _part_interval(0.0, 1, 3)
    with pytest.raises(ValueError):
        _part_interval(300.0, 1, 0)
