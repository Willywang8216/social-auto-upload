"""Pins the time conventions the new core replaces.

Two of these tests record behaviour that looks wrong on purpose: the legacy
application really does read one naive string as UTC in one module and as
operator wall time in another. Changing that silently would reinterpret live
credential expiries, so the split is pinned here and can only be removed
together with a data migration.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from sau_core import timeframe


def test_naive_value_is_utc():
    assert timeframe.parse_utc("2026-12-01T01:00:00") == datetime(
        2026, 12, 1, 1, 0, tzinfo=timezone.utc
    )


@pytest.mark.parametrize(
    "value",
    ["2026-12-01T01:00:00Z", "2026-12-01T01:00:00+00:00", "2026-12-01 01:00:00"],
)
def test_utc_forms_agree(value):
    assert timeframe.parse_utc(value) == datetime(2026, 12, 1, 1, 0, tzinfo=timezone.utc)


def test_offset_is_converted_not_dropped():
    assert timeframe.parse_utc("2026-12-01T09:00:00+08:00") == datetime(
        2026, 12, 1, 1, 0, tzinfo=timezone.utc
    )


@pytest.mark.parametrize("value", ["", "2026-12-01", "tomorrow", "2026-13-01T00:00:00"])
def test_invalid_values_are_rejected_with_the_legacy_message(value):
    with pytest.raises(ValueError, match="scheduleAt must be a valid ISO datetime"):
        timeframe.parse_utc(value, field="scheduleAt")


def test_legacy_local_reads_naive_as_operator_wall_time():
    moment = timeframe.parse_legacy_local("2026-12-01T09:00:00")
    assert moment == datetime(2026, 12, 1, 1, 0, tzinfo=timezone.utc)


def test_operator_zone_is_configurable(monkeypatch):
    monkeypatch.setenv(timeframe.OPERATOR_TZ_ENV, "UTC")
    assert timeframe.parse_legacy_local("2026-12-01T09:00:00") == datetime(
        2026, 12, 1, 9, 0, tzinfo=timezone.utc
    )


def test_unknown_operator_zone_falls_back_to_the_default(monkeypatch):
    monkeypatch.setenv(timeframe.OPERATOR_TZ_ENV, "Not/AZone")
    assert timeframe.operator_tz().key == timeframe.DEFAULT_OPERATOR_TZ


def test_storage_form_is_canonical():
    assert timeframe.to_storage("2026-12-01 09:00:00+08:00") == "2026-12-01T01:00:00"


def test_operator_rendering_names_its_zone():
    assert timeframe.format_operator("2026-12-01T01:00:00") == "2026-12-01 09:00 (Asia/Taipei)"


def test_the_two_legacy_readings_really_differ_by_one_operator_offset():
    # The seam this module exists to make visible. If someone unifies these
    # without migrating stored expiries, this test fails first.
    raw = "2026-12-01T09:00:00"
    assert timeframe.parse_legacy_local(raw) - timeframe.parse_utc(raw) == timedelta(hours=-8)
