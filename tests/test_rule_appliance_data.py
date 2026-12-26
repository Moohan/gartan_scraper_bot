"""Synthetic parser and storage regressions for section semantics."""

from datetime import datetime, timezone

from db_store import ingest_batch, init_db
from parse_grid import parse_grid_html
from snapshot_fetch import HOURLY_SLOTS, FetchResult, GridScope, validate_grid

DATE = "01/06/2026"


def grid():
    hours = "".join(f"<td>{slot}</td>" for slot in HOURLY_SLOTS)
    crew = '<td class="schTD"></td>' * 24
    yes = '<td title="Example (0000 - 0100) Available"></td>'
    no = '<td title="Example (0000 - 0100) Unavailable" style="background-color:#009933"></td>'
    unknown = '<td style="background-color:#abcdef"></td>'
    return (
        '<table id="gridAvail"><tr class="gridheader">'
        f"<td>Employee</td><td>Role</td><td>Contract Hours</td><td>Skills</td>{hours}</tr>"
        '<tr class="employee"><td>Example</td><td>Role</td><td>0</td>'
        f'<td class="skillCol">Skill</td>{crew}</tr>'
        f"<tr><td>Appliances</td>{hours}</tr>"
        f"<tr><td>Example A</td>{yes}{no}{unknown * 22}</tr>"
        f"<tr><td>Example B</td>{yes * 24}</tr>"
        "<tr><td>Rules</td></tr>"
        f"<tr><td>Hour</td>{hours}</tr>"
        f"<tr><td>Skill</td><td>Required</td>{'<td>2</td>' * 24}</tr>"
        f"<tr><td></td><td>Available</td><td></td>{'<td>3</td>' * 23}</tr>"
        f"<tr><td>Hour</td>{hours}</tr>"
        f"<tr><td>Skill</td><td>Required</td>{'<td>4</td>' * 24}</tr>"
        f"<tr><td></td><td>Available</td>{'<td>5</td>' * 24}</tr>"
        "</table>"
    )


def test_sections_and_semantics():
    parsed = parse_grid_html(grid(), DATE)
    appliances = parsed["appliance_availability"]
    assert set(appliances) == {"Example A", "Example B"}
    first = appliances["Example A"]
    assert list(first["availability"].values())[:3] == [True, False, None]
    assert list(first["provenance"].values())[:3] == ["text", "text", "unknown"]
    rules = parsed["skills_data"]["rules"]
    assert len(rules) == 4
    assert [row["occurrence"] for row in rules] == [0, 0, 1, 1]
    assert [row["metric"] for row in rules] == [
        "required",
        "available",
        "required",
        "available",
    ]
    assert list(rules[1]["counts"].values())[:2] == [None, 3]


def test_rule_and_appliance_status_survive_storage(tmp_path):
    html = grid()
    scope = GridScope("schedule", "synthetic", DATE)
    assert validate_grid(html, scope) is None
    snapshot = FetchResult(
        scope, scope, "network", "fresh", datetime.now(timezone.utc), html
    )
    conn = init_db(str(tmp_path / "test.db"))
    try:
        ingest_batch(conn, [(snapshot, parse_grid_html(html, DATE))])
        assert conn.execute("SELECT COUNT(*) FROM rule_slot_counts").fetchone()[0] == 96
        assert (
            conn.execute(
                "SELECT count FROM rule_slot_counts WHERE metric='available' "
                "AND occurrence=0 ORDER BY start_time LIMIT 1"
            ).fetchone()[0]
            is None
        )
        values = conn.execute(
            "SELECT available, provenance FROM appliance_slot_status "
            "WHERE appliance_id=1 ORDER BY start_time LIMIT 3"
        ).fetchall()
        assert values == [(1, "text"), (0, "text"), (None, "unknown")]
    finally:
        conn.close()
