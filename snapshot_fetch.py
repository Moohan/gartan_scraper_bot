"""Scoped snapshot validation and cache policy, independent of authentication."""

import hashlib
import json
import os
import re
import tempfile
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Literal

from bs4 import BeautifulSoup

from parse_grid import parse_grid_html
from time_model import slot_start

HOURLY_SLOTS = tuple(f"{hour:02d}00" for hour in range(24))


@dataclass(frozen=True)
class GridScope:
    source: str
    station: str
    booking_date: str
    resolution: int = 60


@dataclass(frozen=True)
class FetchResult:
    requested: GridScope
    observed: GridScope | None
    source: Literal["network", "cache", "none"]
    status: Literal["fresh", "cached", "stale", "partial", "failed"]
    observed_at: datetime | None = None
    html: str | None = None
    reason: str | None = None

    @property
    def usable(self) -> bool:
        return (
            self.status in ("fresh", "cached")
            and self.observed == self.requested
            and self.observed_at is not None
            and self.observed_at.utcoffset() is not None
            and self.html is not None
        )


ScopeObserver = Callable[[str], GridScope | None]

# Change only in the approved adapter implementation, not via environment.
LIVE_SCOPE_VERIFIED = False


def observe_schedule_scope(html: str) -> GridScope | None:
    """No production response scope markers have been verified yet.

    Do not substitute the request parameters for independent response evidence.
    A verified adapter is required before enabling live ingestion.
    """
    return None


def validate_grid(html: str, scope: GridScope) -> str | None:
    """Return a sanitised reason when the supported hourly grid is incomplete."""
    if scope.resolution != 60:
        return "unsupported-resolution"
    try:
        for slot in HOURLY_SLOTS:
            slot_start(f"{scope.booking_date} {slot}")
    except ValueError:
        # The source's clock-change layout has not been verified.
        return "unverified-clock-change-layout"
    soup = BeautifulSoup(html, "html.parser")
    table = soup.find("table", id="gridAvail")
    if table is None:
        return "missing-grid"
    header = table.find("tr", class_="gridheader")
    if header is None:
        return "missing-header"
    slots = tuple(
        cell.get_text(strip=True)
        for cell in header.find_all("td")
        if re.fullmatch(r"\d{4}", cell.get_text(strip=True))
    )
    if slots != HOURLY_SLOTS:
        return "unsupported-or-incomplete-slots"
    labels = {
        row.find("td").get_text(strip=True).casefold()
        for row in soup.find_all("tr")
        if row.find("td") is not None
    }
    if not {"appliances", "rules"} <= labels:
        return "missing-sections"
    crew_rows = table.find_all("tr", class_="employee")
    if not crew_rows:
        return "missing-crew"
    for row in crew_rows:
        cells = row.find_all("td")
        skills = next(
            (i for i, cell in enumerate(cells) if "skillCol" in cell.get("class", [])),
            3,
        )
        if len(cells[skills + 1 :]) != len(HOURLY_SLOTS):
            return "incomplete-crew-row"
    try:
        parsed = parse_grid_html(html, scope.booking_date)
        crew = parsed["crew_availability"]
        appliances = parsed["appliance_availability"]
        if len(crew) != len(crew_rows) or not appliances:
            return "incomplete-parsed-grid"
        rules = parsed["skills_data"].get("rules", [])
        if not rules:
            return "missing-rule-series"
        expected = {f"{scope.booking_date} {slot}" for slot in HOURLY_SLOTS}
        if any(set(row["counts"]) != expected for row in rules):
            return "incomplete-rule-slots"
        pairs = {}
        for row in rules:
            key = (row["label"], row["occurrence"])
            pairs.setdefault(key, set()).add(row["metric"])
        if any(metrics != {"required", "available"} for metrics in pairs.values()):
            return "unpaired-rule-series"
        entities = [*crew, *appliances.values()]
        if any(len(item["availability"]) != len(HOURLY_SLOTS) for item in entities):
            return "incomplete-parsed-slots"
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        return "grid-parse-failed"
    return None


def cache_path(cache_dir: str, scope: GridScope) -> Path:
    key = hashlib.sha256(
        json.dumps(asdict(scope), sort_keys=True).encode("utf-8")
    ).hexdigest()
    return Path(cache_dir) / f"snapshot_{key}.json"


def read_cache(
    path: Path, scope: GridScope, observe: ScopeObserver
) -> FetchResult | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if payload["version"] != 1 or GridScope(**payload["scope"]) != scope:
            return None
        html = payload["html"]
        observed_at = datetime.fromisoformat(payload["observed_at"])
        if observed_at.tzinfo is None or observed_at > datetime.now(timezone.utc):
            return None
        if observe(html) != scope or validate_grid(html, scope) is not None:
            return None
        return FetchResult(scope, scope, "cache", "cached", observed_at, html)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None


def write_cache(path: Path, result: FetchResult) -> None:
    """Replace a cache entry atomically only after successful validation."""
    if not result.usable or result.observed_at is None:
        raise ValueError("Cannot cache an unvalidated snapshot")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        ) as handle:
            temporary = Path(handle.name)
            json.dump(
                {
                    "version": 1,
                    "scope": asdict(result.requested),
                    "observed_at": result.observed_at.isoformat(),
                    "html": result.html,
                },
                handle,
            )
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def fetch_snapshot(
    scope: GridScope,
    *,
    cache_dir: str,
    cache_minutes: int,
    cache_mode: str | None,
    fetch: Callable[[], str | None] | None,
    observe: ScopeObserver = observe_schedule_scope,
) -> FetchResult:
    """Resolve cache policy before network access; never relabel stale data."""
    if cache_mode not in (None, "cache-only", "cache-first", "no-cache"):
        raise ValueError("Unknown cache mode")
    path = cache_path(cache_dir, scope)
    cached = None if cache_mode == "no-cache" else read_cache(path, scope, observe)
    if cached is not None and cached.observed_at is not None:
        age = datetime.now(timezone.utc) - cached.observed_at
        if cache_minutes == -1 or age.total_seconds() < cache_minutes * 60:
            return cached
        cached = replace(cached, status="stale", reason="cache-expired")
        if cache_mode in ("cache-only", "cache-first"):
            return cached

    def fail(reason: str, partial: bool = False) -> FetchResult:
        if cached is not None:
            return replace(cached, status="stale", reason=reason)
        return FetchResult(
            scope,
            None,
            "none",
            "partial" if partial else "failed",
            reason=reason,
        )

    if cache_mode == "cache-only":
        return fail("cache-miss")
    if fetch is None:
        return fail("no-session")
    try:
        html = fetch()
        if not html:
            return fail("empty-response")
        observed = observe(html)
        if observed != scope:
            result = fail(
                "scope-unverified" if observed is None else "scope-mismatch",
                partial=True,
            )
            if result.source != "cache":
                result = replace(result, observed=observed, source="network")
            return result
        reason = validate_grid(html, scope)
        if reason:
            result = fail(reason, partial=True)
            if result.source != "cache":
                result = replace(result, observed=observed, source="network")
            return result
    except Exception:
        return fail("fetch-or-validation-error")

    result = FetchResult(
        scope, observed, "network", "fresh", datetime.now(timezone.utc), html
    )
    try:
        write_cache(path, result)
    except OSError:
        # A valid response is still usable; it must not be reported as cached.
        result = replace(result, reason="cache-write-failed")
    return result
