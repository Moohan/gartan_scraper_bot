"""Database storage functions for Gartan Scraper Bot."""

import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List

from config import config
from snapshot_fetch import HOURLY_SLOTS
from utils import ensure_london, parse_uk_datetime

# Configure sqlite3 datetime adapters for Python 3.12+ compatibility
sqlite3.register_adapter(datetime, lambda dt: dt.isoformat())
sqlite3.register_converter(
    "datetime", lambda dt: ensure_london(datetime.fromisoformat(dt.decode("utf-8")))
)

CREW_DETAILS_TABLE = """
CREATE TABLE IF NOT EXISTS crew (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    role TEXT,
    skills TEXT,
    contract_hours TEXT
);
"""

APPLIANCE_META_TABLE = """
CREATE TABLE IF NOT EXISTS appliance (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE
);
"""
sqlite3.register_converter(
    "DATETIME", lambda b: ensure_london(datetime.fromisoformat(b.decode()))
)

DB_PATH = config.db_path

CREW_TABLE = """
CREATE TABLE IF NOT EXISTS crew_availability (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    crew_id INTEGER NOT NULL,
    start_time DATETIME NOT NULL,
    end_time DATETIME NOT NULL,
    FOREIGN KEY (crew_id) REFERENCES crew(id)
);
"""

APPLIANCE_TABLE = """
CREATE TABLE IF NOT EXISTS appliance_availability (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    appliance_id INTEGER NOT NULL,
    start_time DATETIME NOT NULL,
    end_time DATETIME NOT NULL,
    FOREIGN KEY (appliance_id) REFERENCES appliance(id)
);
"""

USERS_TABLE = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    must_change_password INTEGER DEFAULT 1
);
"""


SNAPSHOT_TABLE = """
CREATE TABLE IF NOT EXISTS snapshots (
    source TEXT NOT NULL,
    station TEXT NOT NULL,
    booking_date TEXT NOT NULL,
    resolution INTEGER NOT NULL,
    observed_at TEXT NOT NULL,
    fetch_origin TEXT NOT NULL,
    PRIMARY KEY (source, station, booking_date, resolution)
);
"""

COVERAGE_TABLE = """
CREATE TABLE IF NOT EXISTS entity_coverage (
    kind TEXT NOT NULL CHECK (kind IN ('crew', 'appliance')),
    entity_id INTEGER NOT NULL,
    source TEXT NOT NULL,
    station TEXT NOT NULL,
    booking_date TEXT NOT NULL,
    resolution INTEGER NOT NULL,
    start_time DATETIME NOT NULL,
    end_time DATETIME NOT NULL,
    observed_at TEXT NOT NULL,
    PRIMARY KEY (kind, entity_id, source, station, booking_date,
                 resolution, start_time, end_time)
);
"""

ENTITY_TABLES = {
    "crew": ("crew_availability", "crew_id"),
    "appliance": ("appliance_availability", "appliance_id"),
}


def init_db(db_path: str = DB_PATH, reset: bool = False):
    """Create or migrate the schema without deleting existing data or users."""
    if reset:
        raise ValueError("Rebuilds require a validated batch; use ingest_batch")
    conn = sqlite3.connect(db_path, detect_types=sqlite3.PARSE_DECLTYPES)
    c = conn.cursor()
    # (Re)create tables if missing
    c.execute(CREW_DETAILS_TABLE)
    c.execute(APPLIANCE_META_TABLE)
    c.execute(CREW_TABLE)
    c.execute(APPLIANCE_TABLE)
    c.execute(USERS_TABLE)
    c.execute(SNAPSHOT_TABLE)
    c.execute(COVERAGE_TABLE)
    # Idempotent indexes to prevent duplicate block inserts
    c.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_crew_block ON crew_availability(crew_id,start_time,end_time)"
    )
    c.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_appliance_block ON appliance_availability(appliance_id,start_time,end_time)"
    )
    # ⚡ Performance: Add a composite index on (crew_id, start_time, end_time).
    # This is the most effective indexing strategy for the common API query
    # pattern, which filters by crew member and a specific time range.
    c.execute(
        "CREATE INDEX IF NOT EXISTS idx_crew_availability_crew_times ON crew_availability(crew_id, start_time, end_time)"
    )
    c.execute(
        "CREATE INDEX IF NOT EXISTS idx_appliance_availability_times ON appliance_availability(appliance_id, start_time, end_time)"
    )
    conn.commit()
    return conn


def _convert_slots_to_blocks(
    availability: Dict[str, bool],
) -> List[Dict[str, datetime]]:
    """Converts a dictionary of slots into a list of continuous availability blocks.

    Dynamically detects the resolution (e.g. 15m or 60m) and correctly handles
    time gaps between blocks.
    """
    from logging_config import get_logger

    logger = get_logger()

    if not availability:
        return []

    # Sort availability by timestamp
    sorted_slots = sorted(
        [
            (parse_uk_datetime(slot), is_available)
            for slot, is_available in availability.items()
        ]
    )

    # 1. Determine Resolution (default to 60m if not detectable, as seen in Gartan)
    resolution = timedelta(minutes=60)
    if len(sorted_slots) > 1:
        # Find the most common difference between adjacent slots
        diffs = []
        for i in range(len(sorted_slots) - 1):
            diff = sorted_slots[i + 1][0] - sorted_slots[i][0]
            if diff > timedelta(0):
                diffs.append(diff)

        if diffs:
            # Simple heuristic: use the minimum positive difference as the resolution
            resolution = min(diffs)
            logger.debug(f"Detected slot resolution: {resolution}")

    blocks = []
    in_block = False
    block_start = None
    prev_slot_time = None

    for i, (slot_time, is_available) in enumerate(sorted_slots):
        if is_available:
            if not in_block:
                # Start new block
                in_block = True
                block_start = slot_time
            else:
                # Already in a block, check for gaps
                if prev_slot_time and (slot_time - prev_slot_time) > resolution:
                    # Gap detected! Close previous block and start new one
                    blocks.append(
                        {
                            "start_time": block_start,
                            "end_time": prev_slot_time + resolution,
                        }
                    )
                    block_start = slot_time
        else:
            if in_block:
                # Available -> Unavailable transition. Close block at the current unavailable slot.
                blocks.append({"start_time": block_start, "end_time": slot_time})
                in_block = False
                block_start = None

        prev_slot_time = slot_time

    # Close the last block if still open
    if in_block and block_start and prev_slot_time:
        blocks.append(
            {"start_time": block_start, "end_time": prev_slot_time + resolution}
        )

    logger.debug(
        f"Converted {len(availability)} slots into {len(blocks)} blocks using {resolution} resolution."
    )
    return blocks


def _utc(value: datetime) -> datetime:
    return ensure_london(value).astimezone(timezone.utc)


def _merge_intervals(intervals):
    merged = []
    for start, end in sorted(intervals):
        if start >= end:
            raise ValueError("Invalid interval")
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def _slot_intervals(availability, resolution=60):
    """Exact coverage of observed slots and its positive subset."""
    coverage = []
    positive = []
    for slot, available in availability.items():
        if available is None:
            continue
        if not isinstance(available, bool):
            raise ValueError("Availability must be a boolean or unknown")
        start = _utc(parse_uk_datetime(slot))
        end = start + timedelta(minutes=resolution)
        interval = (start, end)
        coverage.append(interval)
        if available:
            positive.append(interval)
    return _merge_intervals(coverage), _merge_intervals(positive)


def _subtract(interval, coverage):
    """Preserve the parts of an old block outside refreshed intervals."""
    tails = [interval]
    for cover_start, cover_end in coverage:
        remaining = []
        for start, end in tails:
            if end <= cover_start or start >= cover_end:
                remaining.append((start, end))
                continue
            if start < cover_start:
                remaining.append((start, cover_start))
            if end > cover_end:
                remaining.append((cover_end, end))
        tails = remaining
    return tails


def _replace_entity(conn, kind, entity_id, coverage, positive):
    if not coverage:
        return
    table, id_column = ENTITY_TABLES[kind]
    rows = conn.execute(
        f"SELECT id, start_time, end_time FROM {table} WHERE {id_column} = ?",
        (entity_id,),
    ).fetchall()
    previous = [(row_id, (_utc(start), _utc(end))) for row_id, start, end in rows]
    desired = set(
        _merge_intervals(
            [
                *positive,
                *(
                    tail
                    for _, interval in previous
                    for tail in _subtract(interval, coverage)
                ),
            ]
        )
    )
    # Keep unchanged rows; remove only blocks whose boundaries have changed.
    existing = {interval for _, interval in previous}
    for row_id, interval in previous:
        if interval not in desired:
            conn.execute(f"DELETE FROM {table} WHERE id = ?", (row_id,))
    for start, end in sorted(desired - existing):
        conn.execute(
            f"INSERT INTO {table} ({id_column}, start_time, end_time) VALUES (?, ?, ?)",
            (entity_id, ensure_london(start), ensure_london(end)),
        )


def _upsert_crew(conn, crew):
    name = crew["name"]
    if not name:
        raise ValueError("Empty crew name")
    conn.execute(
        """
        INSERT INTO crew (name, role, skills, contract_hours) VALUES (?, ?, ?, ?)
        ON CONFLICT(name) DO UPDATE SET role=excluded.role, skills=excluded.skills,
            contract_hours=excluded.contract_hours
        """,
        (name, crew.get("role"), crew.get("skills"), crew.get("contract_hours")),
    )
    return conn.execute("SELECT id FROM crew WHERE name=?", (name,)).fetchone()[0]


def _upsert_appliance(conn, name):
    if not name:
        raise ValueError("Empty appliance name")
    conn.execute("INSERT OR IGNORE INTO appliance (name) VALUES (?)", (name,))
    return conn.execute("SELECT id FROM appliance WHERE name=?", (name,)).fetchone()[0]


def _stage_batch(batch, reset):
    """Validate the entire replacement before beginning any transaction."""
    if not batch:
        raise ValueError("No validated snapshots")
    staged = []
    scopes = set()
    station_sources = set()
    for snapshot, grid in batch:
        scope = snapshot.requested
        if (
            not snapshot.usable
            or scope.resolution != 60
            or grid["date"] != scope.booking_date
        ):
            raise ValueError("Snapshot scope or completeness is invalid")
        if reset and snapshot.source != "network":
            raise ValueError("Rebuild requires fresh network snapshots")
        if scope in scopes:
            raise ValueError("Duplicate snapshot scope")
        scopes.add(scope)
        station_sources.add((scope.source, scope.station))
        expected = {f"{scope.booking_date} {slot}" for slot in HOURLY_SLOTS}
        crew = grid["crew_availability"]
        appliances = grid["appliance_availability"]
        if not crew or not appliances:
            raise ValueError("Snapshot is missing entities")
        names = [row["name"] for row in crew]
        if len(set(names)) != len(names):
            raise ValueError("Ambiguous crew identity in snapshot")
        entities = []
        for kind, name, info in [
            *(("crew", row["name"], row) for row in crew),
            *(("appliance", name, info) for name, info in appliances.items()),
        ]:
            availability = info["availability"]
            if not name or set(availability) != expected:
                raise ValueError("Entity slot coverage is incomplete")
            if reset and any(value is None for value in availability.values()):
                raise ValueError("Rebuild cannot replace unknown slots")
            coverage, positive = _slot_intervals(availability, scope.resolution)
            entities.append((kind, name, info, coverage, positive))
        staged.append((snapshot, entities))
    if len(station_sources) != 1:
        raise ValueError("The existing database supports only one station/source")
    return staged, next(iter(station_sources))


def _record_snapshot(conn, snapshot):
    scope = snapshot.requested
    observed_at = snapshot.observed_at.astimezone(timezone.utc).isoformat()
    key = (scope.source, scope.station, scope.booking_date, scope.resolution)
    prior = conn.execute(
        """
        SELECT observed_at FROM snapshots
        WHERE source=? AND station=? AND booking_date=? AND resolution=?
        """,
        key,
    ).fetchone()
    if prior is not None and datetime.fromisoformat(prior[0]) > snapshot.observed_at:
        raise ValueError("Snapshot is older than the last stored observation")
    conn.execute(
        """
        INSERT INTO snapshots VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(source, station, booking_date, resolution) DO UPDATE SET
            observed_at=excluded.observed_at, fetch_origin=excluded.fetch_origin
        """,
        (*key, observed_at, snapshot.source),
    )
    return key, observed_at


def _replace_coverage(conn, kind, entity_id, key, observed_at, coverage):
    """Retain the original observation time outside newly verified coverage."""
    if not coverage:
        return
    entity_key = (kind, entity_id, *key)
    prior = conn.execute(
        """
        SELECT start_time, end_time, observed_at FROM entity_coverage
        WHERE kind=? AND entity_id=? AND source=? AND station=?
            AND booking_date=? AND resolution=?
        """,
        entity_key,
    ).fetchall()
    remaining = [
        (*tail, timestamp)
        for start, end, timestamp in prior
        for tail in _subtract((_utc(start), _utc(end)), coverage)
    ]
    conn.execute(
        """
        DELETE FROM entity_coverage
        WHERE kind=? AND entity_id=? AND source=? AND station=?
            AND booking_date=? AND resolution=?
        """,
        entity_key,
    )
    conn.executemany(
        "INSERT INTO entity_coverage VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (*entity_key, ensure_london(start), ensure_london(end), timestamp)
            for start, end, timestamp in [
                *remaining,
                *((start, end, observed_at) for start, end in coverage),
            ]
        ],
    )


def ingest_batch(conn, batch, reset=False):
    """Atomically replace only verified entity coverage; preserve users.

    A rebuild stages all data first and removes old availability inside the
    same transaction as the replacement. Any error rolls the whole batch back.
    """
    staged, station_source = _stage_batch(batch, reset)
    crew_names = set()
    appliance_names = set()
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        prior_sources = set(
            conn.execute("SELECT DISTINCT source, station FROM snapshots")
        )
        if not reset and prior_sources - {station_source}:
            raise ValueError("Database contains a different station/source")
        if reset:
            for table in (
                "entity_coverage",
                "snapshots",
                "crew_availability",
                "appliance_availability",
                "crew",
                "appliance",
            ):
                conn.execute(f"DELETE FROM {table}")
        entity_updates = {}
        for snapshot, entities in staged:
            key, observed_at = _record_snapshot(conn, snapshot)
            for kind, name, info, coverage, positive in entities:
                if kind == "crew":
                    entity_id = _upsert_crew(conn, info)
                    crew_names.add(name)
                else:
                    entity_id = _upsert_appliance(conn, name)
                    appliance_names.add(name)
                group = entity_updates.setdefault((kind, entity_id), ([], []))
                group[0].extend(coverage)
                group[1].extend(positive)
                _replace_coverage(conn, kind, entity_id, key, observed_at, coverage)
        for (kind, entity_id), (coverage, positive) in entity_updates.items():
            _replace_entity(
                conn,
                kind,
                entity_id,
                _merge_intervals(coverage),
                _merge_intervals(positive),
            )
    return len(crew_names), len(appliance_names)


def insert_crew_details(crew_list: list, db_conn=None):
    """Legacy helper for offline utilities; does not establish verified coverage."""
    conn = db_conn if db_conn is not None else init_db()
    try:
        with conn:
            for crew in crew_list:
                _upsert_crew(conn, crew)
    finally:
        if db_conn is None:
            conn.close()


def insert_crew_availability(crew_list: List[Dict[str, Any]], db_conn=None):
    """Replace only the actual supplied hourly slots for each crew member."""
    conn = db_conn if db_conn is not None else init_db()
    try:
        with conn:
            for crew in crew_list:
                entity_id = _upsert_crew(conn, crew)
                coverage, positive = _slot_intervals(crew["availability"])
                _replace_entity(conn, "crew", entity_id, coverage, positive)
    finally:
        if db_conn is None:
            conn.close()


def insert_appliance_availability(appliance_obj: Dict[str, Any], db_conn=None):
    """Replace only the actual supplied hourly slots for each appliance."""
    conn = db_conn if db_conn is not None else init_db()
    try:
        with conn:
            for name, info in appliance_obj.items():
                entity_id = _upsert_appliance(conn, name)
                coverage, positive = _slot_intervals(info["availability"])
                _replace_entity(conn, "appliance", entity_id, coverage, positive)
    finally:
        if db_conn is None:
            conn.close()


def defrag_availability(db_conn=None):
    """Merge touching or overlapping availability blocks in the database.

    This joins blocks like [08:00, 10:00] and [10:00, 12:00] into [08:00, 12:00].
    """
    from logging_config import get_logger

    logger = get_logger()

    if db_conn is not None:
        conn = db_conn
        should_close = False
    else:
        conn = sqlite3.connect(DB_PATH, detect_types=sqlite3.PARSE_DECLTYPES)
        should_close = True
    c = conn.cursor()

    try:
        for table in ["crew_availability", "appliance_availability"]:
            id_col = "crew_id" if table == "crew_availability" else "appliance_id"

            # Simple iterative merging logic:
            # 1. Select all blocks sorted by id and start_time
            c.execute(
                f"SELECT id, {id_col}, start_time, end_time FROM {table} ORDER BY {id_col}, start_time"
            )
            rows = c.fetchall()

            if not rows:
                continue

            merged_count = 0
            prev_id, _, prev_end, prev_row_id = (
                rows[0][1],
                rows[0][2],
                rows[0][3],
                rows[0][0],
            )

            for i in range(1, len(rows)):
                curr_row_id, curr_id, curr_start, curr_end = rows[i]

                # Check for touch or overlap
                if curr_id == prev_id and curr_start <= prev_end:
                    # Overlap! Merge curr into prev
                    new_end = max(prev_end, curr_end)
                    if new_end != prev_end:
                        # Update prev block
                        c.execute(
                            f"UPDATE {table} SET end_time = ? WHERE id = ?",
                            (new_end, prev_row_id),
                        )
                        prev_end = new_end

                    # Delete current block
                    c.execute(f"DELETE FROM {table} WHERE id = ?", (curr_row_id,))
                    merged_count += 1
                else:
                    # Move to next block
                    prev_id, _, prev_end, prev_row_id = (
                        curr_id,
                        curr_start,
                        curr_end,
                        curr_row_id,
                    )

            if merged_count > 0:
                logger.info(f"Merged {merged_count} blocks in {table}")

        conn.commit()
    finally:
        if should_close:
            conn.close()


def ensure_admin_user(username, password, db_conn=None):
    """Ensure the default admin user exists in the database.
    If the user exists but hasn't changed their password yet, sync it with the provided password.
    """
    from werkzeug.security import generate_password_hash

    from logging_config import get_logger

    logger = get_logger()

    if db_conn is not None:
        conn = db_conn
        should_close = False
    else:
        conn = sqlite3.connect(DB_PATH, detect_types=sqlite3.PARSE_DECLTYPES)
        conn.row_factory = sqlite3.Row
        should_close = True

    try:
        c = conn.cursor()
        c.execute(
            "SELECT id, must_change_password FROM users WHERE username = ?", (username,)
        )
        user = c.fetchone()

        if not user:
            logger.info(f"Creating default admin user: {username}")
            password_hash = generate_password_hash(password)
            c.execute(
                "INSERT INTO users (username, password_hash, must_change_password) VALUES (?, ?, 1)",
                (username, password_hash),
            )
            conn.commit()
        elif user["must_change_password"]:
            # If they haven't changed it yet, allow updating it via env var
            logger.info(f"Syncing default admin password for: {username}")
            password_hash = generate_password_hash(password)
            c.execute(
                "UPDATE users SET password_hash = ? WHERE id = ?",
                (password_hash, user["id"]),
            )
            conn.commit()
    finally:
        if should_close:
            conn.close()
