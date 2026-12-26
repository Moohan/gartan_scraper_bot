"""HTML parsing and availability aggregation utilities.

Transforms raw schedule grid HTML into structured availability blocks for
crew and appliances, plus helper summarization (next available windows etc.).
"""

import re
from datetime import datetime as dt
from typing import Any, Dict, List, Optional, Tuple, TypedDict, Union

from bs4 import BeautifulSoup, NavigableString, Tag  # type: ignore

from time_model import as_utc, slot_intervals, slot_start
from utils import LONDON_TZ, get_now, log_debug, parse_uk_date

# Type aliases for clarity
GridElement = Union[Tag, NavigableString]
GridTable = Tag
GridCell = Tag
AvailabilityDict = Dict[str, Union[str, List[str], Dict[str, bool]]]
TimeBlock = Dict[str, Union[str, List[str]]]


class GridResult(TypedDict):
    """Structured result from grid HTML parsing."""

    date: Optional[str]
    crew_availability: List[AvailabilityDict]
    appliance_availability: Dict[str, AvailabilityDict]
    skills_data: Dict[str, Any]


def safe_find_one(element: Tag, name: str, **kwargs) -> Optional[Tag]:
    """Safely find one element, ensuring it is a Tag."""
    result = element.find(name, **kwargs)
    return result if isinstance(result, Tag) else None


def safe_find_all(element: Union[Tag, BeautifulSoup], name: str, **kwargs) -> List[Tag]:
    """Safely find all elements, ensuring they are Tags."""
    results = element.find_all(name, **kwargs)
    return [r for r in results if isinstance(r, Tag)]


def _calculate_availability_summary(
    slot_tuples: list[tuple[dt, bool]], now: dt, resolution: int = 60
) -> dict:
    """Summarise verified half-open intervals using elapsed UTC time."""
    _, positive = slot_intervals(dict(slot_tuples), resolution)
    now = as_utc(now)
    available_now = any(start <= now < end for start, end in positive)
    next_block = next(((s, e) for s, e in positive if e > now), None)
    next_start = next_end = available_for = None
    if next_block:
        start, end = next_block
        next_start = max(start, now)
        next_end = end
        hours = (end - next_start).total_seconds() / 3600
        available_for = ">72h" if hours >= 72 else f"{round(hours, 2)}h"

    def display(value):
        return value.astimezone(LONDON_TZ).strftime("%d/%m/%Y %H:%M") if value else None

    return {
        "available_now": available_now,
        "next_available": display(next_start),
        "next_available_until": display(next_end),
        "available_for": available_for,
    }


def _merge_appliance_data(
    appliance_dict: Dict[str, Dict], appliance: str, data: Dict
) -> None:
    """Merge availability data for a single appliance."""
    if appliance not in appliance_dict:
        appliance_dict[appliance] = {"appliance": appliance, "availability": {}}
    appliance_dict[appliance]["availability"].update(data.get("availability", {}))


def aggregate_appliance_availability(
    daily_appliance_lists: List[Dict[str, AvailabilityDict]],
    crew_list_agg: Optional[List[Dict[str, Any]]] = None,
) -> List[AvailabilityDict]:
    """Aggregate appliance availability across multiple days."""
    appliance_dict = {}
    # Merge all slot availabilities for each appliance
    for daily in daily_appliance_lists:
        for appliance, data in daily.items():
            _merge_appliance_data(appliance_dict, appliance, data)

    # Now recalculate summary fields for each appliance
    now = get_now()
    for entry in appliance_dict.values():
        availability = entry["availability"]
        slot_tuples = []
        for slot, avail in availability.items():
            try:
                slot_dt = slot_start(slot)
                slot_tuples.append((slot_dt, avail))
            except Exception:
                log_debug("parsing", f"Failed to parse slot: {slot}")
                continue
        slot_tuples.sort()

        summary = _calculate_availability_summary(slot_tuples, now)
        entry.update(summary)

        # Initialize empty crew list
        entry["crew"] = []

    return list(appliance_dict.values())


def _get_table_and_header(grid_html: str) -> tuple[Optional[Tag], Optional[Tag]]:
    """Extract main table and header row."""
    soup = BeautifulSoup(grid_html, "html.parser")
    table = safe_find_one(soup, "table", attrs={"id": "gridAvail"})
    if not table:
        return None, None

    for tr in safe_find_all(table, "tr", recursive=False):
        tr_class = tr.attrs.get("class", [])
        if isinstance(tr_class, list) and "gridheader" in tr_class:
            return table, tr
    return table, None


def _get_slot_datetimes(availability: dict) -> list[tuple[dt, bool]]:
    """Convert dict of slots to sorted list of datetime tuples."""
    slot_datetimes = []
    for slot, is_avail in availability.items():
        try:
            slot_dt = slot_start(slot)
            slot_datetimes.append((slot_dt, is_avail))
        except (ValueError, TypeError):
            log_debug("parsing", f"Failed to parse slot: {slot}")
            continue
    slot_datetimes.sort()
    return slot_datetimes


def _extract_time_slots(header_row: Tag) -> list[str]:
    """Extract time slot labels."""
    header_cells = header_row.find_all("td")
    import re

    slot_start_idx = 0
    for i, cell in enumerate(header_cells):
        text = cell.get_text(strip=True)
        if re.match(r"^\d{4}$", text):
            slot_start_idx = i
            break
    return [cell.get_text(strip=True) for cell in header_cells[slot_start_idx:]]


def _extract_crew_availability(
    date: Optional[str], table: Tag, time_slots: List[str]
) -> Dict[str, list]:
    """Extract crew availability."""
    date_prefix = _normalize_date(date)
    now = get_now()
    crew_data = []
    for tr in _extract_crew_rows(table):
        crew_data.append(_parse_crew_row(tr, time_slots, date_prefix, now))
    return {"crew_availability": crew_data}


def _extract_crew_rows(table: Tag) -> List[Tag]:
    """Get crew rows with class 'employee'."""
    return [
        tr
        for tr in safe_find_all(table, "tr")
        if tr.attrs.get("class") and "employee" in tr.attrs["class"]
    ]


def _parse_crew_row(
    tr: Tag, time_slots: List[str], date_prefix: str, now: dt
) -> Dict[str, Any]:
    """Parse crew row into structured data."""
    tds = safe_find_all(tr, "td")

    # Parse crew metadata
    name = tds[0].get_text(strip=True)
    role = tds[1].get_text(strip=True) if len(tds) > 1 else None
    contract_hours = tds[2].get_text(strip=True) if len(tds) > 2 else None
    skills = None

    # Find skill column
    slot_start_idx = -1
    for i, td in enumerate(tds):
        if td.attrs.get("class") and "skillCol" in td.attrs["class"]:
            skills = td.get_text(strip=True).replace("&nbsp;", " ").strip()
            slot_start_idx = i + 1
            break

    if slot_start_idx == -1:
        slot_start_idx = 4

    avail_cells = tds[slot_start_idx : slot_start_idx + len(time_slots)]
    availability = _parse_availability_cells(
        avail_cells, time_slots, date_prefix, entity_type="crew"
    )
    slot_datetimes = _get_slot_datetimes(availability)
    summary = _calculate_availability_summary(slot_datetimes, now)

    return {
        "name": name,
        "role": role,
        "contract_hours": contract_hours,
        "skills": skills,
        "availability": availability,
        **summary,
    }


def _normalize_date(date: Optional[str]) -> str:
    """Normalize date to dd/mm/yyyy format."""
    if not date:
        return ""

    try:
        date_obj = parse_uk_date(str(date))
        return date_obj.strftime("%d/%m/%Y")
    except ValueError:
        return str(date)


def _section_rows(soup, section):
    """Yield rows in a named section, bounded by the next known section."""
    for table in soup.find_all("table"):
        active = False
        for row in table.find_all("tr"):
            if row.find_parent("table") is not table:
                continue
            cells = row.find_all(["td", "th"], recursive=False)
            if not cells:
                continue
            label = cells[0].get_text(strip=True).casefold()
            if label in {"appliances", "rules", "employee", "employees"}:
                active = label == section
            if active:
                yield cells


def _header_slots(cells):
    return [
        cell.get_text(strip=True).replace(":", "")
        for cell in cells
        if re.fullmatch(r"\d{2}:?\d{2}", cell.get_text(strip=True))
        and "gridheader" in cell.parent.get("class", [])
    ] or [
        cell.get_text(strip=True).replace(":", "")
        for cell in cells
        if re.fullmatch(r"\d{2}:?\d{2}", cell.get_text(strip=True))
    ]


def _slot_cells(cells, slots):
    """Use the right-aligned time columns; reject spans inside slot data."""
    if len(cells) <= len(slots):
        raise ValueError("Missing row metadata or time columns")
    values = cells[-len(slots) :]
    if any(cell.get("colspan", "1") != "1" for cell in values):
        raise ValueError("Unexpected span inside time columns")
    return cells[: -len(slots)], values


def parse_skills_table(grid_html: str, date: Optional[str] = None) -> Dict[str, Any]:
    """Retain required/available series separately, including unknown counts."""
    soup = BeautifulSoup(grid_html, "html.parser")
    prefix = _normalize_date(date)
    slots = []
    label = None
    occurrences = {}
    series = []
    for cells in _section_rows(soup, "rules"):
        header = _header_slots(cells)
        if header:
            slots = header
            continue
        if not slots or cells[0].get_text(strip=True).casefold() == "rules":
            continue
        metadata, values = _slot_cells(cells, slots)
        parts = [cell.get_text(strip=True) for cell in metadata]
        markers = [part.casefold() for part in parts]
        metrics = [part for part in markers if part in {"required", "available"}]
        if len(metrics) != 1:
            raise ValueError("Unrecognised rule row kind")
        metric = metrics[0]
        names = [
            part
            for part in parts
            if part and part.casefold() not in {"required", "available"}
        ]
        if names:
            label = " / ".join(names)
        if not label:
            raise ValueError("Rule row has no preceding label")
        key = (label, metric)
        occurrence = occurrences.get(key, 0)
        occurrences[key] = occurrence + 1
        counts = {}
        for slot, cell in zip(slots, values):
            raw = cell.get_text(strip=True)
            counts[f"{prefix} {slot}"] = int(raw) if raw.isdecimal() else None
        series.append(
            {
                "label": label,
                "metric": metric,
                "occurrence": occurrence,
                "counts": counts,
            }
        )
    return {"rules": series} if series else {}


def _appliance_slot(cell):
    """Normalise semantic status when present; never infer a negative from absence."""
    title = cell.get("title", "")
    text = cell.get_text(strip=True)
    semantic = []
    for value in (title, text):
        if not isinstance(value, str):
            continue
        match = re.search(
            r"(?:^|\)\s*)(not available|unavailable|available)\s*$",
            value,
            flags=re.IGNORECASE,
        )
        if match:
            semantic.append(match.group(1).casefold() == "available")
    if semantic:
        if len(set(semantic)) != 1:
            return None, "conflicting-text"
        return semantic[0], "text"
    if has_available_style(cell):
        return True, "colour"
    return None, "unknown"


def parse_appliance_availability(
    grid_html: str, date: Optional[str] = None
) -> Dict[str, Dict[str, Any]]:
    """Parse all appliance rows within their section, independent of identifiers."""
    soup = BeautifulSoup(grid_html, "html.parser")
    prefix = _normalize_date(date)
    slots = []
    appliances = {}
    for cells in _section_rows(soup, "appliances"):
        header = _header_slots(cells)
        if header:
            slots = header
            continue
        if not slots or cells[0].get_text(strip=True).casefold() == "appliances":
            continue
        metadata, values = _slot_cells(cells, slots)
        name = metadata[0].get_text(strip=True)
        if not name or name in appliances:
            raise ValueError("Missing or duplicate appliance label")
        availability = {}
        provenance = {}
        for slot, cell in zip(slots, values):
            key = f"{prefix} {slot}"
            availability[key], provenance[key] = _appliance_slot(cell)
        appliances[name] = {"availability": availability, "provenance": provenance}
    return appliances


def safe_get_text(cell: Optional[Tag]) -> str:
    """Return stripped text for a Tag or empty string otherwise."""
    if isinstance(cell, Tag):
        return cell.get_text(strip=True)
    return ""


def has_available_style(cell: Optional[Tag]) -> bool:
    """Detect the availability style used for appliances (green background)."""
    if not isinstance(cell, Tag):
        return False
    style = cell.get("style", "")
    if not isinstance(style, str):
        return False
    style_str = style.replace(" ", "").lower()
    # Support multiple green shades found in different Gartan versions
    return any(color in style_str for color in ["#009933", "#4ea72e"])


def parse_time_slot(cell: Optional[Tag]) -> str:
    """Parse a time label from a header cell, falling back to text content.

    Returns HHMM like '0900' or empty string on failure.
    """
    if not isinstance(cell, Tag):
        return ""
    title = cell.get("title", "") or ""
    if isinstance(title, str) and "(" in title:
        import re

        match = re.search(r"\((\d{4})", str(title))
        if match:
            return match.group(1)
    text = safe_get_text(cell)
    return text.replace(":", "")


def aggregate_crew_availability(
    daily_crew_lists: List[List[Dict[str, Any]]],
) -> List[Dict[str, Any]]:
    """Aggregate crew availability across multiple days."""
    crew_dict = {}
    log_debug(
        "crew",
        f"Aggregating crew availability from {len(daily_crew_lists)} daily lists.",
    )

    # Merge all crew data
    for crew_list in daily_crew_lists:
        for crew in crew_list:
            name = crew["name"]
            if name not in crew_dict:
                crew_dict[name] = {
                    "name": name,
                    "role": crew.get("role"),
                    "skills": crew.get("skills"),
                    "contract_hours": crew.get("contract_hours"),
                    "availability": {},
                    "_all_slots": [],
                }
            for slot, avail in crew["availability"].items():
                crew_dict[name]["availability"][slot] = avail
                crew_dict[name]["_all_slots"].append((slot, avail))

    # Calculate summaries
    now = get_now()
    log_debug("crew", f"Aggregated into {len(crew_dict)} unique crew members.")

    for crew in crew_dict.values():
        slot_tuples = []
        for slot, avail in crew["_all_slots"]:
            try:
                slot_dt = slot_start(slot)
                slot_tuples.append((slot_dt, avail))
            except Exception:
                log_debug("parsing", f"Failed to parse slot: {slot}")
                continue
        slot_tuples.sort()

        summary = _calculate_availability_summary(slot_tuples, now)
        crew.update(summary)
        del crew["_all_slots"]

    return list(crew_dict.values())


def parse_grid_html(grid_html: str, date: Optional[str] = None) -> GridResult:
    """Parse grid HTML into structured crew/appliance availability data."""
    table, header_row = _get_table_and_header(grid_html)

    result: GridResult = {
        "date": date,
        "crew_availability": [],
        "appliance_availability": {},
        "skills_data": {},
    }

    if table and header_row:
        time_slots = _extract_time_slots(header_row)
        crew_result = _extract_crew_availability(date, table, time_slots)
        result["crew_availability"] = crew_result.get("crew_availability", [])

    appliance_availability = parse_appliance_availability(grid_html, date)
    if appliance_availability:
        result["appliance_availability"] = appliance_availability

    skills_data = parse_skills_table(grid_html, date)
    if skills_data:
        result["skills_data"] = skills_data

    return result


def parse_station_feed_html(html_content: str) -> Dict[str, Dict[str, Any]]:
    """
    Parses the HTML from the station feed to extract appliance availability.

    Args:
        html_content: The HTML content of the station feed page.

    Returns:
        A dictionary with appliance names as keys and their availability data.
        Example:
        {
            "P22P6": {"availability": True},
        }
    """
    soup = BeautifulSoup(html_content, "html.parser")
    availability_data = {}

    # This parsing is based on the specific structure of the ScheduleDisplay.aspx page.
    # It looks for a table with a specific structure to find appliance status.
    table = soup.find("table", {"id": "tblSchedule"})
    if table and isinstance(table, Tag):
        rows = safe_find_all(table, "tr")
        for row in rows:
            cells = safe_find_all(row, "td")
            if len(cells) > 1:
                appliance_name_tag = cells[0].find("span")
                if appliance_name_tag:
                    appliance_name = appliance_name_tag.get_text(strip=True)
                    # The availability is indicated by the background color of the second cell.
                    # Green indicates available, Red indicates unavailable.
                    status_cell = cells[1]
                    style = status_cell.get("style", "")
                    if isinstance(style, str):
                        style = style.lower()
                        if "background-color:green" in style.replace(" ", ""):
                            availability_data[appliance_name] = {"availability": True}
                        elif "background-color:red" in style.replace(" ", ""):
                            availability_data[appliance_name] = {"availability": False}

    return availability_data


def _is_crew_available_in_cell(cell: Optional[Tag]) -> Optional[bool]:
    """Check if crew member is available based on cell content."""
    if cell is None:
        return None

    style = cell.get("style", "")
    cell_text = cell.get_text(strip=True)

    # Check unavailable codes
    if cell_text == "O":  # Off
        return False
    elif cell_text == "W":  # Working
        return False
    elif cell_text == "F":  # Fire call
        return False
    elif cell_text in ["S", "SL", "AL", "H"]:  # Leave types
        return False
    elif cell_text in ["T", "TR", "C"]:  # Training
        return False
    elif isinstance(style, str) and "background-color" in style.lower():
        style_str = style.replace(" ", "").lower()
        # Unavailable colors
        if any(
            color in style_str for color in ["#ff0000", "#ff6666", "#ffcccc", "red"]
        ):
            return False
        elif any(
            color in style_str
            for color in ["#cccccc", "#999999", "#d8dde1", "gray", "grey"]
        ):
            return False

    # If the cell has class 'schTD_off', it's unavailable
    classes = cell.get("class", [])
    if isinstance(classes, list) and "schTD_off" in classes:
        return False

    # If the cell is 'schTD' and doesn't have a specific text code, assume available
    # Our earlier data check showed empty schTD cells are available slots.
    if isinstance(classes, list) and "schTD" in classes and cell_text == "":
        return True

    # An unrecognised code or blank unclassified cell is not a verified negative.
    return None


def _parse_availability_cells(
    avail_cells: List[Tag],
    time_slots: List[str],
    date_prefix: str,
    entity_type: str = "crew",
) -> Dict[str, Optional[bool]]:
    """Parse availability cells for crew/appliance row."""
    availability = {}
    for i, slot in enumerate(time_slots):
        cell = avail_cells[i] if i < len(avail_cells) else None
        slot_key = f"{date_prefix} {slot}"

        is_available = None
        if entity_type == "crew":
            is_available = _is_crew_available_in_cell(cell)
        elif entity_type == "appliance" and cell is not None:
            is_available, _ = _appliance_slot(cell)

        availability[slot_key] = is_available

    return availability
