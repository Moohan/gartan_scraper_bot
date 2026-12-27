"""Read verified snapshot coverage without performing upstream requests."""

from datetime import datetime, timedelta

from time_model import as_utc, merge_intervals
from utils import LONDON_TZ

CURRENT_MAX_AGE = timedelta(minutes=15)


def _instant(value):
    return as_utc(datetime.fromisoformat(value) if isinstance(value, str) else value)


def _fresh(observed_at, now):
    age = as_utc(now) - as_utc(datetime.fromisoformat(observed_at))
    return timedelta(0) <= age <= CURRENT_MAX_AGE


def _current_snapshot(conn, now):
    date = as_utc(now).astimezone(LONDON_TZ).strftime("%d/%m/%Y")
    rows = conn.execute(
        "SELECT source, station, booking_date, resolution, observed_at "
        "FROM snapshots WHERE booking_date=? AND resolution=60",
        (date,),
    ).fetchall()
    return rows[0] if len(rows) == 1 else None


def entity_status(conn, kind, entity_id, now):
    """Separate verified current values, stale values and unknown coverage."""
    now = as_utc(now)
    result = {
        "freshness": "unknown",
        "available": None,
        "last_known_available": None,
        "observed_at": None,
        "duration_seconds": None,
        "end_time": None,
    }
    snapshot = _current_snapshot(conn, now)
    if snapshot is None:
        return result
    key = tuple(snapshot[:4])
    observed = snapshot[4]
    rows = conn.execute(
        """SELECT start_time, end_time, observed_at FROM entity_coverage
        WHERE kind=? AND entity_id=? AND source=? AND station=?
          AND booking_date=? AND resolution=?""",
        (kind, entity_id, *key),
    ).fetchall()
    coverage = merge_intervals(
        (_instant(start), _instant(end))
        for start, end, stamp in rows
        if stamp == observed
    )
    current = next(((s, e) for s, e in coverage if s <= now < e), None)
    if current is None:
        return result
    result["observed_at"] = observed
    if kind == "appliance":
        status = conn.execute(
            """SELECT available FROM appliance_slot_status
            WHERE source=? AND station=? AND booking_date=? AND resolution=?
              AND appliance_id=? AND observed_at=?
              AND utc_epoch(start_time) <= utc_epoch(?)
              AND utc_epoch(start_time) + resolution * 60 > utc_epoch(?)""",
            (*key, entity_id, observed, now, now),
        ).fetchone()
        if status is None or status[0] is None:
            return result
        available = bool(status[0])
        sql = (
            "SELECT start_time, end_time FROM appliance_availability "
            "WHERE appliance_id=?"
        )
    elif kind == "crew":
        available = None
        sql = "SELECT start_time, end_time FROM crew_availability WHERE crew_id=?"
    else:
        raise ValueError("Invalid entity kind")
    blocks = merge_intervals(
        (_instant(start), _instant(end))
        for start, end in conn.execute(sql, (entity_id,))
    )
    positive = next(((s, e) for s, e in blocks if s <= now < e), None)
    if available is not None and available != (positive is not None):
        return result
    available = positive is not None
    result["last_known_available"] = available
    if not _fresh(observed, now):
        result["freshness"] = "stale"
        return result
    result["freshness"] = "fresh"
    result["available"] = available
    if positive:
        end = min(positive[1], current[1])
        result["end_time"] = end.isoformat()
        result["duration_seconds"] = (end - now).total_seconds()
    return result


def readiness(conn, now):
    snapshot = _current_snapshot(conn, now)
    if snapshot is None:
        return {"ready": False, "freshness": "unknown", "observed_at": None}
    observed = snapshot[4]
    if not _fresh(observed, now):
        return {"ready": False, "freshness": "stale", "observed_at": observed}
    key = tuple(snapshot[:4])
    for kind in ("crew", "appliance"):
        entities = conn.execute(
            """SELECT entity_id FROM snapshot_members
            WHERE source=? AND station=? AND booking_date=? AND resolution=?
              AND kind=?""",
            (*key, kind),
        ).fetchall()
        if not entities or any(
            entity_status(conn, kind, row[0], now)["freshness"] != "fresh"
            for row in entities
        ):
            return {"ready": False, "freshness": "unknown", "observed_at": observed}
    return {"ready": True, "freshness": "fresh", "observed_at": observed}
