"""The unverified source adapter must not contact the upstream service."""

from unittest.mock import Mock

import pytest

import gartan_fetch


def test_unverified_scope_blocks_all_network_entry_points(monkeypatch):
    network = Mock()
    monkeypatch.setattr(gartan_fetch.requests, "Session", network)
    with pytest.raises(gartan_fetch.AuthenticationError, match="not verified"):
        gartan_fetch.gartan_login_and_get_session()
    network.assert_not_called()

    session = Mock()
    assert gartan_fetch.fetch_grid_html_for_date(session, "01/06/2026") is None
    assert gartan_fetch.fetch_station_feed_html(session) is None
    session.get.assert_not_called()
    session.post.assert_not_called()
