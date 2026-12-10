"""Synthetic snapshot validation; no requests or credentials."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest

from snapshot_fetch import (
    FetchResult,
    GridScope,
    cache_path,
    fetch_snapshot,
    write_cache,
)

SCOPE = GridScope("schedule", "synthetic-station", "01/06/2026")


def grid():
    hours = "".join(f"<td>{hour:02d}00</td>" for hour in range(24))
    slots = '<td data-comment="1"></td>' * 24
    return (
        '<table id="gridAvail"><tr class="gridheader">'
        "<td>Employee</td><td>Role</td><td>Contract Hours</td><td>Skills</td>"
        f"{hours}</tr>"
        '<tr class="employee"><td>Example Crew</td><td>Role</td><td>0</td>'
        f'<td class="skillCol">Skill</td>{slots}</tr>'
        "<tr><td>Appliances</td></tr>"
        f"<tr><td>Hour</td>{hours}</tr>"
        f"<tr><td>Example Appliance</td>{slots}</tr></table>"
        "<table><tr><td>Rules</td></tr>"
        f"<tr><td>Hour</td>{hours}</tr>"
        f"<tr><td>Example Skill</td><td>Required</td>{'<td>1</td>' * 24}</tr>"
        f"<tr><td></td><td>Available</td>{'<td>0</td>' * 24}</tr></table>"
    )


def collect(tmp_path, fetch, mode=None, observe=lambda _: SCOPE):
    return fetch_snapshot(
        SCOPE,
        cache_dir=str(tmp_path),
        cache_minutes=15,
        cache_mode=mode,
        fetch=fetch,
        observe=observe,
    )


def test_valid_grid_is_cached_with_original_time(tmp_path):
    first = collect(tmp_path, Mock(return_value=grid()))
    assert first.usable and first.status == "fresh"
    network = Mock()
    second = collect(tmp_path, network, "cache-only")
    assert second.usable and second.status == "cached"
    assert second.observed_at == first.observed_at
    network.assert_not_called()


@pytest.mark.parametrize(
    "html,observer,reason",
    [
        ("<html>Signed out</html>", lambda _: SCOPE, "missing-grid"),
        (grid(), lambda _: None, "scope-unverified"),
        (
            grid(),
            lambda _: replace(SCOPE, station="wrong"),
            "scope-mismatch",
        ),
        (
            grid().replace("<td>Rules</td>", "<td>Unknown</td>"),
            lambda _: SCOPE,
            "missing-sections",
        ),
    ],
)
def test_invalid_grid_cannot_replace_cache(tmp_path, html, observer, reason):
    first = collect(tmp_path, Mock(return_value=grid()))
    assert first.usable
    path = cache_path(str(tmp_path), SCOPE)
    original = path.read_bytes()
    bad = collect(tmp_path, Mock(return_value=html), "no-cache", observer)
    assert not bad.usable and bad.reason == reason
    assert path.read_bytes() == original


def test_cache_only_miss_never_calls_network(tmp_path):
    network = Mock()
    result = collect(tmp_path, network, "cache-only")
    assert result.reason == "cache-miss"
    network.assert_not_called()


def test_no_cache_does_not_read_even_without_session(tmp_path):
    assert collect(tmp_path, Mock(return_value=grid())).usable
    result = collect(tmp_path, None, "no-cache")
    assert not result.usable and result.html is None
    assert result.reason == "no-session"


def test_stale_fallback_keeps_original_time_and_is_not_usable(tmp_path):
    old = datetime.now(timezone.utc) - timedelta(hours=1)
    path = cache_path(str(tmp_path), SCOPE)
    write_cache(path, FetchResult(SCOPE, SCOPE, "network", "fresh", old, grid()))
    result = collect(tmp_path, Mock(return_value=None))
    assert result.status == "stale" and not result.usable
    assert result.observed_at == old
    assert result.reason == "empty-response"


def test_cache_identity_includes_station_date_and_resolution(tmp_path):
    path = cache_path(str(tmp_path), SCOPE)
    for scope in (
        replace(SCOPE, station="different"),
        replace(SCOPE, booking_date="02/06/2026"),
        replace(SCOPE, resolution=30),
    ):
        assert cache_path(str(tmp_path), scope) != path
