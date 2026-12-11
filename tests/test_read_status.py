"""Exercise actual authenticated routes with synthetic snapshot coverage."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

import api_server
import scheduler
from db_store import ingest_batch, init_db
from tests.test_safe_storage import batch_day

NOW = datetime(2026, 6, 1, 10, 30, tzinfo=timezone.utc)


@pytest.fixture
def client_and_db(tmp_path, monkeypatch):
    path = str(tmp_path / "status.db")
    conn = init_db(path)
    monkeypatch.setattr(api_server, "DB_PATH", path)
    monkeypatch.setattr(api_server, "get_now", lambda: NOW)
    with api_server.app.test_client() as client:
        with client.session_transaction() as session:
            session["user_id"] = 1
            session["must_change_password"] = False
        yield client, conn
    conn.close()


def ingest(conn, minutes, available):
    snapshot, grid = batch_day("01/06/2026", available)
    ingest_batch(
        conn,
        [(replace(snapshot, observed_at=NOW - timedelta(minutes=minutes)), grid)],
    )


def test_fresh_negative_is_not_unknown(client_and_db):
    client, conn = client_and_db
    ingest(conn, 5, False)
    data = client.get("/crew/1/status").get_json()
    assert data["freshness"] == "fresh"
    assert data["available"] is False
    assert data["duration_seconds"] is None
    assert client.get("/ready").status_code == 200
    assert client.get("/health").status_code == 200


def test_stale_and_legacy_missing_coverage(client_and_db):
    client, conn = client_and_db
    ingest(conn, 30, True)
    data = client.get("/crew/1/status").get_json()
    assert data["freshness"] == "stale"
    assert data["available"] is None
    assert data["last_known_available"] is True
    assert client.get("/ready").status_code == 503
    with conn:
        conn.execute("DELETE FROM entity_coverage")
    data = client.get("/crew/1/status").get_json()
    assert data["freshness"] == "unknown"
    assert data["available"] is None
    assert client.get("/crew/999/status").status_code == 404
    assert client.get("/station/now").status_code == 410


def test_current_verified_positive_duration(client_and_db):
    client, conn = client_and_db
    ingest(conn, 1, True)
    data = client.get("/appliances/Example%20Appliance/status").get_json()
    assert data["available"] is True
    assert data["freshness"] == "fresh"
    assert data["duration_seconds"] == 45000
    assert data["end_time"] == "2026-06-01T23:00:00+00:00"


def test_unknown_appliance_slot_cannot_reuse_old_positive(client_and_db):
    client, conn = client_and_db
    ingest(conn, 5, True)
    snapshot, grid = batch_day("01/06/2026", True)
    grid["appliance_availability"]["Example Appliance"]["availability"][
        "01/06/2026 1100"
    ] = None
    ingest_batch(conn, [(replace(snapshot, observed_at=NOW), grid)])
    data = client.get("/appliances/Example%20Appliance/status").get_json()
    assert data["freshness"] == "unknown"
    assert data["available"] is None
    assert client.get("/ready").status_code == 503


def test_scheduler_and_api_agree_on_readiness(client_and_db, monkeypatch):
    client, conn = client_and_db
    monkeypatch.setattr(scheduler, "DB_PATH", api_server.DB_PATH)
    monkeypatch.setattr(scheduler, "get_now", lambda: NOW)
    ingest(conn, 5, False)
    assert scheduler.check_database_health()
    assert client.get("/ready").status_code == 200


def test_legacy_combined_duration_stops_at_rule_boundary(client_and_db, monkeypatch):
    client, conn = client_and_db
    ingest(conn, 5, True)
    # Generic synthetic predicate: one test member is needed, not a real rule.
    monkeypatch.setattr(
        api_server, "check_rules", lambda crew: {"rules_pass": bool(crew)}
    )
    with conn:
        conn.execute("UPDATE appliance SET name='P22P6' WHERE id=1")
        conn.execute(
            "UPDATE crew_availability SET end_time=?",
            (NOW + timedelta(hours=1),),
        )
    assert client.get("/appliances/P22P6/available").get_json() is True
    assert client.get("/appliances/P22P6/duration").get_json() == "1.00h"
    assert client.get("/appliances/P22P6/status").get_json()["duration_seconds"] > 3600


def test_horizon_includes_verified_negative_days(client_and_db):
    client, conn = client_and_db
    snapshot, grid = batch_day("07/06/2026", False)
    ingest_batch(conn, [(replace(snapshot, observed_at=NOW), grid)])
    with api_server.app.app_context():
        assert api_server.get_current_max_days() == 7


def test_status_routes_hold_a_read_transaction(client_and_db, monkeypatch):
    client, conn = client_and_db
    ingest(conn, 5, True)
    original = api_server.entity_status

    def checked(connection, *args):
        assert connection.in_transaction
        return original(connection, *args)

    monkeypatch.setattr(api_server, "entity_status", checked)
    assert client.get("/crew/1/status").status_code == 200
    assert client.get("/appliances/Example%20Appliance/status").status_code == 200
    assert client.get("/").status_code == 200


def test_readiness_only_checks_current_snapshot_members(client_and_db):
    client, conn = client_and_db
    ingest(conn, 5, True)
    previous, grid = batch_day("31/05/2026", True, ("Historical only",))
    ingest_batch(conn, [(replace(previous, observed_at=NOW), grid)])
    assert client.get("/ready").status_code == 200


def test_readiness_rejects_expected_member_with_all_unknown_slots(client_and_db):
    client, conn = client_and_db
    ingest(conn, 5, True)
    snapshot, grid = batch_day("01/06/2026", True, ("Example Crew", "Unknown"))
    unknown = grid["crew_availability"][1]["availability"]
    for slot in unknown:
        unknown[slot] = None
    ingest_batch(conn, [(replace(snapshot, observed_at=NOW), grid)])
    assert client.get("/ready").status_code == 503


def test_readiness_does_not_infer_membership_for_legacy_snapshots(client_and_db):
    client, conn = client_and_db
    ingest(conn, 5, True)
    with conn:
        conn.execute("DELETE FROM snapshot_members")
    assert client.get("/crew/1/status").get_json()["available"] is True
    assert client.get("/ready").status_code == 503
