"""Shared half-open availability intervals, expressed as UTC instants."""

from datetime import datetime, timedelta, timezone

from utils import LONDON_TZ


def as_utc(value: datetime) -> datetime:
    """Convert an instant, interpreting legacy naive values as UK wall time."""
    if value.tzinfo is None:
        value = local_slot(value)
    return value.astimezone(timezone.utc)


def local_slot(value: datetime) -> datetime:
    """Reject wall labels that cannot identify exactly one instant."""
    candidates = set()
    for fold in (0, 1):
        local = value.replace(tzinfo=LONDON_TZ, fold=fold)
        instant = local.astimezone(timezone.utc)
        if instant.astimezone(LONDON_TZ).replace(tzinfo=None) == value:
            candidates.add(instant)
    if len(candidates) != 1:
        raise ValueError("Ambiguous or nonexistent UK wall time")
    return candidates.pop()


def slot_start(label: str) -> datetime:
    """Parse a UK slot label or an explicitly offset-aware ISO timestamp."""
    for fmt in ("%d/%m/%Y %H%M", "%Y-%m-%d %H%M"):
        try:
            value = datetime.strptime(label, fmt)
        except ValueError:
            continue
        return local_slot(value)
    value = datetime.fromisoformat(label)
    if value.tzinfo is None:
        raise ValueError("ISO slot must include an offset")
    return as_utc(value)


def merge_intervals(intervals):
    merged = []
    for start, end in sorted((as_utc(s), as_utc(e)) for s, e in intervals):
        if start >= end:
            raise ValueError("Invalid interval")
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def slot_intervals(availability, resolution=60):
    """Return observed coverage and positive intervals, never bridging gaps."""
    if resolution not in (15, 30, 60):
        raise ValueError("Unsupported resolution")
    coverage = []
    positive = []
    for label, available in availability.items():
        if available is None:
            continue
        if not isinstance(available, bool):
            raise ValueError("Availability must be a boolean or unknown")
        start = slot_start(label) if isinstance(label, str) else as_utc(label)
        interval = (start, start + timedelta(minutes=resolution))
        coverage.append(interval)
        if available:
            positive.append(interval)
    return merge_intervals(coverage), merge_intervals(positive)


def week_bounds(now):
    local = as_utc(now).astimezone(LONDON_TZ)
    monday = (local - timedelta(days=local.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return monday, monday + timedelta(days=7)


def sqlite_epoch(value):
    """Compare legacy local and new UTC SQLite timestamps by instant."""
    if value is None:
        return None
    try:
        return as_utc(datetime.fromisoformat(value)).timestamp()
    except (TypeError, ValueError):
        # An ambiguous legacy timestamp must not claim current coverage.
        return None


def register_time_functions(conn):
    conn.create_function("utc_epoch", 1, sqlite_epoch, deterministic=True)
