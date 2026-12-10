"""Offline tests for the deployment pause control."""

from unittest.mock import Mock

import pytest

import api_server
import run_bot
import scheduler
from config import ingestion_paused


@pytest.mark.parametrize("setting", [None, "false", "0", " FALSE "])
def test_default_compatible_pause(monkeypatch, setting):
    if setting is None:
        monkeypatch.delenv("GARTAN_INGESTION_PAUSED", raising=False)
    else:
        monkeypatch.setenv("GARTAN_INGESTION_PAUSED", setting)
    assert not ingestion_paused()


@pytest.mark.parametrize("setting", ["true", "1", "invalid", ""])
def test_pause_fails_closed(monkeypatch, setting):
    monkeypatch.setenv("GARTAN_INGESTION_PAUSED", setting)
    assert ingestion_paused()


def test_paused_scheduler_never_launches(monkeypatch):
    monkeypatch.setenv("GARTAN_INGESTION_PAUSED", "true")
    health = Mock(return_value=False)
    launch = Mock()
    monkeypatch.setattr(scheduler, "check_database_health", health)
    monkeypatch.setattr(scheduler.subprocess, "run", launch)
    scheduler.initial_data_check()
    scheduler.scheduled_scrape()
    assert scheduler.run_scraper(14) is False
    health.assert_not_called()
    launch.assert_not_called()


def test_paused_cli_never_authenticates_or_writes(monkeypatch):
    monkeypatch.setenv("GARTAN_INGESTION_PAUSED", "true")
    monkeypatch.setattr("sys.argv", ["run_bot.py", "--fresh-start"])
    login = Mock()
    database = Mock()
    monkeypatch.setattr(run_bot, "gartan_login_and_get_session", login)
    monkeypatch.setattr(run_bot, "init_db", database)
    with pytest.raises(SystemExit) as exc:
        run_bot.main()
    assert exc.value.code == 3
    login.assert_not_called()
    database.assert_not_called()


def test_paused_api_keeps_reads_available(monkeypatch):
    monkeypatch.setenv("GARTAN_INGESTION_PAUSED", "true")
    monkeypatch.setattr(
        api_server, "fetch_state", {"in_progress": False, "error": None}
    )
    launch = Mock()
    monkeypatch.setattr(api_server.threading, "Thread", launch)
    monkeypatch.setattr(api_server.subprocess, "run", launch)
    with api_server.app.test_client() as client:
        with client.session_transaction() as session:
            session["user_id"] = 1
            session["must_change_password"] = False
        assert client.post("/retrieve_more").status_code == 503
        assert client.get("/fetch_status").get_json()["paused"] is True
        assert client.get("/health").status_code == 200
    api_server.run_scraper_task(7)
    assert api_server.fetch_state["error"] == "Ingestion paused"
    launch.assert_not_called()
