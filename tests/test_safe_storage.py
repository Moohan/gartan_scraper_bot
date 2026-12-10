"""Synthetic transaction and coverage regression tests."""

import sqlite3
from datetime import datetime, timezone

import pytest

from db_store import ingest_batch, init_db
from snapshot_fetch import HOURLY_SLOTS, FetchResult, GridScope
from utils import parse_uk_datetime


def batch_day(date, available=False, crew_names=("Example Crew",)):
    scope = GridScope("schedule", "synthetic", date)
    snapshot = FetchResult(
        scope, scope, "network", "fresh", datetime.now(timezone.utc), "synthetic"
    )

    def slots():
        return {f"{date} {slot}": available for slot in HOURLY_SLOTS}

    return (
        snapshot,
        {
            "date": date,
            "crew_availability": [
                {"name": name, "availability": slots()} for name in crew_names
            ],
            "appliance_availability": {"Example Appliance": {"availability": slots()}},
        },
    )


def seed(conn):
    with conn:
        conn.execute("INSERT INTO crew (name) VALUES ('Example Crew')")
        conn.execute("INSERT INTO appliance (name) VALUES ('Example Appliance')")
        conn.execute(
            "INSERT INTO users (username, password_hash) VALUES ('example', 'hash')"
        )
        for table, id_column in (
            ("crew_availability", "crew_id"),
            ("appliance_availability", "appliance_id"),
        ):
            conn.execute(
                f"INSERT INTO {table} ({id_column}, start_time, end_time) VALUES (1, ?, ?)",
                (
                    parse_uk_datetime("01/06/2026 1200"),
                    parse_uk_datetime("04/06/2026 1200"),
                ),
            )


def blocks(conn, table):
    return conn.execute(
        f"SELECT start_time, end_time FROM {table} ORDER BY start_time"
    ).fetchall()


def test_gap_and_cross_boundary_tails_preserved(tmp_path):
    conn = init_db(str(tmp_path / "existing.db"))
    seed(conn)
    ingest_batch(conn, [batch_day("01/06/2026"), batch_day("03/06/2026")])
    expected = [
        (parse_uk_datetime("02/06/2026 0000"), parse_uk_datetime("03/06/2026 0000")),
        (parse_uk_datetime("04/06/2026 0000"), parse_uk_datetime("04/06/2026 1200")),
    ]
    assert blocks(conn, "crew_availability") == expected
    assert blocks(conn, "appliance_availability") == expected
    assert conn.execute("SELECT COUNT(*) FROM entity_coverage").fetchone()[0] == 4
    conn.close()


def test_both_tails_of_crossing_block_survive(tmp_path):
    conn = init_db(str(tmp_path / "existing.db"))
    seed(conn)
    ingest_batch(conn, [batch_day("02/06/2026")])
    expected = [
        (parse_uk_datetime("01/06/2026 1200"), parse_uk_datetime("02/06/2026 0000")),
        (parse_uk_datetime("03/06/2026 0000"), parse_uk_datetime("04/06/2026 1200")),
    ]
    assert blocks(conn, "crew_availability") == expected
    conn.close()


def test_omitted_entity_keeps_availability_and_coverage(tmp_path):
    conn = init_db(str(tmp_path / "existing.db"))
    ingest_batch(
        conn,
        [batch_day("01/06/2026", True, ("Example Crew", "Second Crew"))],
    )
    prior = conn.execute(
        "SELECT * FROM entity_coverage WHERE kind='crew' AND entity_id=2"
    ).fetchall()
    ingest_batch(conn, [batch_day("01/06/2026", False)])
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM crew_availability WHERE crew_id=2"
        ).fetchone()[0]
        == 1
    )
    assert (
        conn.execute(
            "SELECT * FROM entity_coverage WHERE kind='crew' AND entity_id=2"
        ).fetchall()
        == prior
    )
    conn.close()


@pytest.mark.parametrize("reset", [False, True])
def test_failed_transaction_rolls_back_data_metadata_and_users(tmp_path, reset):
    conn = init_db(str(tmp_path / "existing.db"))
    seed(conn)
    before = blocks(conn, "crew_availability")
    with conn:
        conn.execute("""
            CREATE TRIGGER fail_appliance BEFORE INSERT ON appliance_availability
            BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END;
            """)
    with pytest.raises(sqlite3.IntegrityError):
        ingest_batch(conn, [batch_day("05/06/2026", True)], reset=reset)
    assert blocks(conn, "crew_availability") == before
    assert blocks(conn, "appliance_availability") == before
    assert conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 1
    conn.close()


def test_rebuild_preserves_users_and_replaces_availability(tmp_path):
    conn = init_db(str(tmp_path / "existing.db"))
    seed(conn)
    ingest_batch(conn, [batch_day("02/06/2026", True)], reset=True)
    assert blocks(conn, "crew_availability") == [
        (parse_uk_datetime("02/06/2026 0000"), parse_uk_datetime("03/06/2026 0000"))
    ]
    assert conn.execute("SELECT username FROM users").fetchall() == [("example",)]
    conn.close()


def test_migration_preserves_legacy_rows_without_claiming_coverage(tmp_path):
    path = str(tmp_path / "legacy.db")
    conn = init_db(path)
    seed(conn)
    prior = blocks(conn, "crew_availability")
    with conn:
        conn.execute("DROP TABLE snapshots")
        conn.execute("DROP TABLE entity_coverage")
    conn.close()
    conn = init_db(path)
    assert blocks(conn, "crew_availability") == prior
    assert conn.execute("SELECT COUNT(*) FROM entity_coverage").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 1
    conn.close()


def test_invalid_rebuild_cannot_change_existing_db(tmp_path):
    conn = init_db(str(tmp_path / "existing.db"))
    seed(conn)
    snapshot, grid = batch_day("02/06/2026", True)
    grid["crew_availability"][0]["availability"].pop("02/06/2026 2300")
    before = blocks(conn, "crew_availability")
    with pytest.raises(ValueError):
        ingest_batch(conn, [(snapshot, grid)], reset=True)
    assert blocks(conn, "crew_availability") == before
    assert conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 1
    conn.close()


def test_unknown_slot_preserves_older_coverage_and_availability(tmp_path):
    conn = init_db(str(tmp_path / "existing.db"))
    first = batch_day("01/06/2026", True)
    ingest_batch(conn, [first])
    second = batch_day("01/06/2026", False)
    second[1]["crew_availability"][0]["availability"]["01/06/2026 1200"] = None
    ingest_batch(conn, [second])
    assert blocks(conn, "crew_availability") == [
        (parse_uk_datetime("01/06/2026 1200"), parse_uk_datetime("01/06/2026 1300"))
    ]
    assert (
        conn.execute(
            "SELECT observed_at FROM entity_coverage WHERE kind='crew' AND start_time=?",
            (parse_uk_datetime("01/06/2026 1200").astimezone(timezone.utc),),
        ).fetchone()[0]
        == first[0].observed_at.isoformat()
    )
    conn.close()
