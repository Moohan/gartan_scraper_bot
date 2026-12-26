"""Synthetic interval, timezone and clock-change regressions."""

from datetime import datetime, timedelta, timezone

import pytest

from db_store import _convert_slots_to_blocks
from parse_grid import _calculate_availability_summary
from snapshot_fetch import GridScope, validate_grid
from time_model import as_utc, slot_intervals, slot_start, week_bounds


def test_hourly_blocks_do_not_bridge_missing_slot():
    blocks = _convert_slots_to_blocks(
        {"01/06/2026 0800": True, "01/06/2026 1000": False}
    )
    assert len(blocks) == 1
    assert blocks[0]["end_time"] - blocks[0]["start_time"] == timedelta(hours=1)


@pytest.mark.parametrize("minutes", [15, 30, 60])
def test_explicit_resolution(minutes):
    start = datetime(2026, 6, 1, tzinfo=timezone.utc)
    coverage, positive = slot_intervals({start: True}, minutes)
    assert coverage == positive == [(start, start + timedelta(minutes=minutes))]


def test_future_expired_and_gap_are_not_current():
    start = datetime(2026, 6, 1, 8, tzinfo=timezone.utc)
    slots = [(start, True), (start + timedelta(hours=2), True)]
    for now in (
        start - timedelta(minutes=1),
        start + timedelta(hours=1),
        start + timedelta(hours=3),
    ):
        assert not _calculate_availability_summary(slots, now)["available_now"]
    assert _calculate_availability_summary(slots, start)["available_for"] == "1.0h"


def test_midnight_adjacent_slots_merge():
    coverage, positive = slot_intervals(
        {"01/06/2026 2300": True, "02/06/2026 0000": True}
    )
    assert coverage == positive
    assert len(positive) == 1
    assert positive[0][1] - positive[0][0] == timedelta(hours=2)


@pytest.mark.parametrize(
    "label,date",
    [("29/03/2026 0100", "29/03/2026"), ("25/10/2026 0100", "25/10/2026")],
)
def test_unverified_transition_day_is_rejected(label, date):
    with pytest.raises(ValueError):
        slot_start(label)
    scope = GridScope("schedule", "synthetic", date)
    assert validate_grid("", scope) == "unverified-clock-change-layout"


@pytest.mark.parametrize("month,day,hours", [(3, 29, 167), (10, 25, 169)])
def test_week_duration_across_clock_changes(month, day, hours):
    now = datetime(2026, month, day, 12, tzinfo=timezone.utc)
    start, end = week_bounds(now)
    assert start.weekday() == end.weekday() == 0
    assert (as_utc(end) - as_utc(start)).total_seconds() / 3600 == hours


def test_offset_aware_fall_back_slots_are_distinct():
    coverage, positive = slot_intervals(
        {"2026-10-25T01:00:00+01:00": True, "2026-10-25T01:00:00+00:00": True}
    )
    assert coverage == positive
    assert positive[0][1] - positive[0][0] == timedelta(hours=2)
