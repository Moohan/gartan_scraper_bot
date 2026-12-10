#!/usr/bin/env python3
"""Simplified Flask API server for Gartan availability."""

import logging
import os
import shlex
import sqlite3
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

from flask import (
    Flask,
    flash,
    g,
    jsonify,
    redirect,
    render_template_string,
    request,
    session,
    url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash

from config import config, ingestion_paused
from db_store import ensure_admin_user
from read_status import entity_status, readiness
from time_model import as_utc, merge_intervals, register_time_functions, week_bounds
from utils import ensure_london, get_now, is_auth_locked

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Global state for background fetch
fetch_lock = threading.Lock()
fetch_state = {"in_progress": False, "error": None}

# Initialize Database and Admin User
from db_store import init_db

init_db()
ensure_admin_user(config.default_admin_user, config.default_admin_pass)

app = Flask(__name__, static_url_path="/static", static_folder="static")

app.secret_key = config.flask_secret_key
app.permanent_session_lifetime = timedelta(days=365)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SECURE=os.environ.get("RENDER")
    is not None,  # Set to True in production with HTTPS
    SESSION_COOKIE_SAMESITE="Lax",
)


@app.before_request
def require_login():
    # Allow-list static assets and health check
    if request.path.startswith("/static") or request.path.rstrip("/") in (
        "/health",
        "/ready",
    ):
        return

    if request.endpoint in ("login", "static", "health", "ready"):
        return

    if "user_id" not in session:
        return redirect(url_for("login"))

    if session.get("must_change_password") and request.endpoint != "change_password":
        flash("You must change your password before continuing.", "warning")
        return redirect(url_for("change_password"))


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form.get("username")
        password = request.form.get("password")

        with get_db() as conn:
            user = conn.execute(
                "SELECT * FROM users WHERE username = ?", (username,)
            ).fetchone()
            if user and check_password_hash(user["password_hash"], password):
                session.permanent = True
                session["user_id"] = user["id"]
                session["username"] = user["username"]
                session["must_change_password"] = bool(user["must_change_password"])
                logger.info(f"Successful login for user: {username}")
                return redirect(url_for("root"))
            else:
                logger.warning(f"Failed login attempt for user: {username}")
                flash("Invalid username or password", "error")

    return render_template_string(LOGIN_TEMPLATE)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/change-password", methods=["GET", "POST"])
def change_password():
    if "user_id" not in session:
        return redirect(url_for("login"))

    if request.method == "POST":
        new_password = request.form.get("new_password")
        confirm_password = request.form.get("confirm_password")

        if not new_password:
            flash("Password cannot be empty", "error")
        elif new_password != confirm_password:
            flash("Passwords do not match", "error")
        else:
            hashed = generate_password_hash(new_password)
            with get_db() as conn:
                conn.execute(
                    "UPDATE users SET password_hash = ?, must_change_password = 0 WHERE id = ?",
                    (hashed, session["user_id"]),
                )
                conn.commit()
            session["must_change_password"] = False
            flash("Password updated successfully", "success")
            return redirect(url_for("root"))

    return render_template_string(CHANGE_PASSWORD_TEMPLATE)


# Database configuration
DB_PATH = config.db_path
sqlite3.register_adapter(datetime, lambda dt: dt.isoformat())
sqlite3.register_converter(
    "DATETIME", lambda b: ensure_london(datetime.fromisoformat(b.decode()))
)
sqlite3.register_converter(
    "datetime", lambda b: ensure_london(datetime.fromisoformat(b.decode()))
)


def get_db():
    """Get database connection, reusing if in Flask request context."""
    try:
        if g:
            if "db" not in g:
                g.db = sqlite3.connect(DB_PATH, detect_types=sqlite3.PARSE_DECLTYPES)
                register_time_functions(g.db)
                g.db.row_factory = sqlite3.Row
            return g.db
    except RuntimeError:
        # Working outside of application context
        pass
    # Fallback for non-request context (e.g. benchmarking)
    conn = sqlite3.connect(DB_PATH, detect_types=sqlite3.PARSE_DECLTYPES)
    register_time_functions(conn)
    conn.row_factory = sqlite3.Row
    return conn


@app.teardown_appcontext
def close_db(error):
    """Close database connection at end of request."""
    if "db" in g:
        g.db.close()


def parse_dt(val):
    if isinstance(val, datetime):
        return ensure_london(val)
    if isinstance(val, str):
        return ensure_london(datetime.fromisoformat(val))
    return val


# --- Data Helpers ---


def get_week_boundaries() -> Tuple[datetime, datetime]:
    return week_bounds(get_now())


def merge_periods(
    periods: List[Tuple[datetime, datetime]],
) -> List[Tuple[datetime, datetime]]:
    return merge_intervals(periods)


def format_hours(minutes: Optional[int]) -> Optional[str]:
    if minutes is None or minutes <= 0:
        return None
    return f"{minutes / 60.0:.2f}h"


def get_availability(target_id: int, table: str, now: datetime) -> Dict:
    """Get current availability for a crew or appliance."""
    with get_db() as conn:
        if table == "crew_availability":
            row = conn.execute(
                "SELECT end_time FROM crew_availability WHERE crew_id = ? AND utc_epoch(start_time) <= utc_epoch(?) AND utc_epoch(end_time) > utc_epoch(?) ORDER BY utc_epoch(end_time) DESC LIMIT 1",
                (target_id, now, now),
            ).fetchone()
        elif table == "appliance_availability":
            row = conn.execute(
                "SELECT end_time FROM appliance_availability WHERE appliance_id = ? AND utc_epoch(start_time) <= utc_epoch(?) AND utc_epoch(end_time) > utc_epoch(?) ORDER BY utc_epoch(end_time) DESC LIMIT 1",
                (target_id, now, now),
            ).fetchone()
        else:
            raise ValueError(f"Invalid table for availability: {table}")

        return (
            _format_avail_info(row, now)
            if row
            else {"available": False, "duration": None, "end_time_display": None}
        )


def get_crew_list() -> List[Dict]:
    now = get_now()
    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT c.id, c.name, c.role, c.skills, c.contract_hours, ca.end_time
            FROM crew c
            LEFT JOIN crew_availability ca ON c.id = ca.crew_id
            AND utc_epoch(ca.start_time) <= utc_epoch(?) AND utc_epoch(ca.end_time) > utc_epoch(?)
            ORDER BY c.name
            """,
            (now, now),
        ).fetchall()
        return [{**dict(r), **_format_avail_info(r, now)} for r in rows]


def _format_avail_info(row, now):
    """Format availability info from a database row."""
    end_time = row["end_time"]
    if not end_time:
        return {"available": False, "duration": None, "end_time_display": None}

    # end_time is already an aware datetime due to sqlite3 converter
    dur = int((as_utc(end_time) - as_utc(now)).total_seconds() / 60)
    return {
        "available": True,
        "duration": format_hours(dur),
        "end_time_display": end_time.strftime("%H:%M on %d/%m/%Y"),
    }


def get_weekly_stats(crew_id: int) -> Dict:
    start, end = map(as_utc, get_week_boundaries())
    now = as_utc(get_now())
    with get_db() as conn:
        rows = conn.execute(
            "SELECT start_time, end_time FROM crew_availability WHERE crew_id = ? AND utc_epoch(end_time) > utc_epoch(?) AND utc_epoch(start_time) < utc_epoch(?)",
            (crew_id, start, end),
        ).fetchall()
        planned, achieved = [], []
        for r in rows:
            s, e = as_utc(parse_dt(r[0])), as_utc(parse_dt(r[1]))
            left, right = max(s, start), min(e, end)
            if left < right:
                planned.append((left, right))
                if left < min(right, now):
                    achieved.append((left, min(right, now)))

        def total_hrs(p):
            return sum((e - s).total_seconds() / 3600 for s, e in merge_periods(p))

        crew = conn.execute(
            "SELECT contract_hours FROM crew WHERE id = ?", (crew_id,)
        ).fetchone()
        if not crew:
            return {"error": "Not found"}

        achieved_val = total_hrs(achieved)
        contract_str = crew["contract_hours"] or "0"
        contract = (
            float(contract_str.split()[0])
            if contract_str and contract_str[0].isdigit()
            else 0
        )
        return {
            "hours_planned_week": round(total_hrs(planned), 2),
            "hours_achieved": round(achieved_val, 2),
            "hours_this_week": round(achieved_val, 2),
            "hours_remaining": round(max(0, contract - achieved_val), 2),
            "contract_hours": contract_str,
        }


def check_rules(available_crew: List[Dict]) -> Dict:
    if not available_crew:
        return {
            "rules_pass": False,
            "rules": {},
            "skill_counts": {"TTR": 0, "LGV": 0, "BA": 0},
            "ba_non_ttr": 0,
        }

    skills = {"TTR": 0, "LGV": 0, "BA": 0}
    ba_non_ttr, ffc_ba = 0, False
    for r in available_crew:
        c_skills = (r["skills"] or "").split()
        role = r["role"]

        # Enhanced skill mapping
        # 1. LGV mapping include ERD
        if "LGV" in c_skills or "ERD" in c_skills:
            skills["LGV"] += 1

        # 2. TTR mapping include IC or CC role
        if "TTR" in c_skills or "IC" in c_skills or role in ["FFC", "CC", "WC", "CM"]:
            skills["TTR"] += 1

        if "BA" in c_skills:
            skills["BA"] += 1
            if (
                "TTR" not in c_skills
                and "IC" not in c_skills
                and role not in ["FFC", "CC", "WC", "CM"]
            ):
                ba_non_ttr += 1
            if role in ["FFC", "CC", "WC", "CM"]:
                ffc_ba = True

    rules = {
        "total_crew_ok": len(available_crew) >= 4,
        "ttr_present": skills["TTR"] > 0,
        "lgv_present": skills["LGV"] > 0,
        "ba_non_ttr_ok": ba_non_ttr >= 2,
        "ffc_with_ba": ffc_ba,
    }
    return {
        "rules_pass": all(rules.values()),
        "rules": rules,
        "skill_counts": skills,
        "ba_non_ttr": ba_non_ttr,
    }


def get_current_max_days() -> int:
    """Determine how many days of data are currently in the database forward from now."""
    try:
        with get_db() as conn:
            c = conn.cursor()
            c.execute(
                "SELECT end_time FROM crew_availability ORDER BY utc_epoch(end_time) DESC LIMIT 1"
            )
            row = c.fetchone()
        if not row or not row[0]:
            return 3  # Default if no data

        max_end_time = row[0]
        if isinstance(max_end_time, str):
            max_end_time = datetime.fromisoformat(max_end_time)
        max_end_time = ensure_london(max_end_time)

        now = get_now()
        delta = as_utc(max_end_time) - as_utc(now)
        days = max(1, delta.days)
        return days
    except Exception as e:
        logger.error(f"Error calculating max days: {e}")
        return 3


def run_scraper_task(max_days: int):
    """Run the scraper in a background thread."""
    global fetch_state

    if ingestion_paused():
        with fetch_lock:
            fetch_state = {"in_progress": False, "error": "Ingestion paused"}
        return

    # Check for authentication lock before starting
    if is_auth_locked():
        logger.error("Cannot start background fetch: Authentication lock is active.")
        with fetch_lock:
            fetch_state = {
                "in_progress": False,
                "error": "Authentication lock active. Check .env and delete lock file.",
            }
        return

    try:
        logger.info(f"Background fetch started for {max_days} days")
        # Inline the command list and ensure static strings to satisfy security scanners
        result = subprocess.run(
            [
                sys.executable,
                "run_bot.py",
                "--max-days",
                shlex.quote(str(int(max_days))),
            ],
            capture_output=True,
            text=True,
            check=False,
        )

        with fetch_lock:
            if result.returncode == 0:
                logger.info("Background fetch completed successfully")
                fetch_state = {"in_progress": False, "error": None}
            else:
                logger.error(f"Background fetch failed: {result.stderr}")
                fetch_state = {"in_progress": False, "error": "Scraper failed"}
    except Exception:
        logger.exception("Error in background fetch task")
        with fetch_lock:
            fetch_state = {"in_progress": False, "error": "Internal error during fetch"}


@app.route("/retrieve_more", methods=["POST"])
def retrieve_more():
    """Trigger a fetch for 7 more days of data."""
    global fetch_state
    with fetch_lock:
        if ingestion_paused():
            return jsonify({"status": "error", "message": "Ingestion paused"}), 503
        if fetch_state["in_progress"]:
            return (
                jsonify({"status": "error", "message": "Fetch already in progress"}),
                400,
            )

        current_days = get_current_max_days()
        new_max_days = current_days + 7
        fetch_state = {"in_progress": True, "error": None}

        thread = threading.Thread(target=run_scraper_task, args=(new_max_days,))
        thread.daemon = True
        thread.start()

        return jsonify(
            {"status": "ok", "message": f"Fetch started for {new_max_days} days"}
        )


@app.route("/fetch_status")
def fetch_status():
    """Return the current status of the background fetch."""
    with fetch_lock:
        return jsonify({**fetch_state, "paused": ingestion_paused()})


# --- Routes ---


@app.route("/health")
def health():
    try:
        with get_db() as conn:
            conn.execute("SELECT 1")
        return jsonify(
            {
                "status": "healthy",
                "database": "connected",
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        )
    except Exception:
        logger.exception("Endpoint error")
        return jsonify({"status": "degraded"}), 503


@app.route("/ready")
def ready():
    """Readiness is separate from liveness; no entity detail is public."""
    try:
        with get_db() as conn:
            state = readiness(conn, get_now())
        return jsonify({"ready": state["ready"]}), 200 if state["ready"] else 503
    except Exception:
        logger.exception("Readiness check failed")
        return jsonify({"ready": False}), 503


def _status_for_display(state):
    seconds = state["duration_seconds"]
    state["duration"] = format_hours(int(seconds / 60)) if seconds else None
    state["end_time_display"] = (
        ensure_london(datetime.fromisoformat(state["end_time"])).strftime(
            "%H:%M on %d/%m/%Y"
        )
        if state["end_time"]
        else None
    )
    return state


@app.route("/")
def root():
    try:
        now = get_now()
        with get_db() as conn:
            rows = conn.execute("SELECT * FROM crew ORDER BY name").fetchall()
            crew_data = [
                {
                    **dict(row),
                    **_status_for_display(entity_status(conn, "crew", row["id"], now)),
                }
                for row in rows
            ]
            state = readiness(conn, now)
            appliance = conn.execute(
                "SELECT id FROM appliance WHERE name='P22P6'"
            ).fetchone()
            appliance_status = (
                _status_for_display(entity_status(conn, "appliance", appliance[0], now))
                if appliance
                else {"freshness": "unknown", "available": None, "duration": None}
            )
        available_crew = [row for row in crew_data if row["available"] is True]
        # Do not infer an all-clear from partially verified crew.
        rules_res = check_rules(available_crew) if state["ready"] else None
        stamp = state["observed_at"]
        last_scrape_time = (
            ensure_london(datetime.fromisoformat(stamp)).strftime("%H:%M on %d/%m/%Y")
            if stamp
            else None
        )
        return render_template_string(
            DASHBOARD_TEMPLATE,
            crew_data=crew_data,
            now=now,
            total_available=len(available_crew) if state["ready"] else None,
            appliance_status=appliance_status,
            rules=rules_res["rules"] if rules_res else None,
            skill_counts=rules_res["skill_counts"] if rules_res else None,
            auth_lock=is_auth_locked(),
            last_scrape_time=last_scrape_time,
            data_state=state["freshness"],
        )
    except Exception:
        logger.exception("Dashboard unavailable")
        return jsonify({"error": "Dashboard unavailable"}), 500


@app.route("/crew/<int:id>/status")
def crew_status(id):
    try:
        with get_db() as conn:
            if not conn.execute("SELECT 1 FROM crew WHERE id=?", (id,)).fetchone():
                return jsonify({"error": "Not found"}), 404
            return jsonify(
                _status_for_display(entity_status(conn, "crew", id, get_now()))
            )
    except Exception:
        logger.exception("Status unavailable")
        return jsonify({"error": "DB error"}), 500


@app.route("/appliances/<name>/status")
def appliance_status(name):
    try:
        with get_db() as conn:
            row = conn.execute(
                "SELECT id FROM appliance WHERE name=?", (name,)
            ).fetchone()
            if not row:
                return jsonify({"error": "Not found"}), 404
            return jsonify(
                _status_for_display(entity_status(conn, "appliance", row[0], get_now()))
            )
    except Exception:
        logger.exception("Status unavailable")
        return jsonify({"error": "DB error"}), 500


@app.route("/crew")
def list_crew():
    try:
        return jsonify(get_crew_list())
    except Exception:
        logger.exception("Endpoint error")
        return jsonify({"error": "DB error"}), 500


@app.route("/crew/<int:id>/available")
def crew_avail(id):
    try:
        res = get_availability(id, "crew_availability", get_now())
        with get_db() as conn:
            if not conn.execute("SELECT 1 FROM crew WHERE id = ?", (id,)).fetchone():
                return jsonify({"error": "Not found"}), 404
        return jsonify(res["available"])
    except Exception:
        logger.exception("Endpoint error")
        return jsonify({"error": "DB error"}), 500


@app.route("/crew/<int:id>/duration")
def crew_dur(id):
    try:
        res = get_availability(id, "crew_availability", get_now())
        with get_db() as conn:
            if not conn.execute("SELECT 1 FROM crew WHERE id = ?", (id,)).fetchone():
                return jsonify({"error": "Not found"}), 404
        return jsonify(res["duration"])
    except Exception:
        logger.exception("Endpoint error")
        return jsonify({"error": "DB error"}), 500


@app.route("/crew/<int:id>/hours-this-week")
def crew_hrs_this(id):
    try:
        res = get_weekly_stats(id)
        return jsonify(res) if "error" not in res else (jsonify(res), 404)
    except Exception:
        logger.exception("Endpoint error")
        return jsonify({"error": "DB error"}), 500


@app.route("/crew/<int:id>/hours-planned-week")
def crew_hrs_planned(id):
    try:
        res = get_weekly_stats(id)
        return (
            jsonify({"hours_planned_week": res["hours_planned_week"]})
            if "error" not in res
            else (jsonify(res), 404)
        )
    except Exception:
        logger.exception("Endpoint error")
        return jsonify({"error": "DB error"}), 500


@app.route("/crew/<int:id>/contract-hours")
def crew_contract(id):
    try:
        res = get_weekly_stats(id)
        return (
            jsonify({"contract_hours": res["contract_hours"]})
            if "error" not in res
            else (jsonify(res), 404)
        )
    except Exception:
        logger.exception("Endpoint error")
        return jsonify({"error": "DB error"}), 500


@app.route("/crew/<int:id>/hours-achieved")
def crew_hrs_achieved(id):
    try:
        res = get_weekly_stats(id)
        return (
            jsonify({"hours_achieved": res["hours_achieved"]})
            if "error" not in res
            else (jsonify(res), 404)
        )
    except Exception:
        logger.exception("Endpoint error")
        return jsonify({"error": "DB error"}), 500


@app.route("/crew/<int:id>/hours-remaining")
def crew_hrs_rem(id):
    try:
        res = get_weekly_stats(id)
        return (
            jsonify({"hours_remaining": res["hours_remaining"]})
            if "error" not in res
            else (jsonify(res), 404)
        )
    except Exception:
        logger.exception("Endpoint error")
        return jsonify({"error": "DB error"}), 500


def _legacy_appliance_status(name, now):
    """Preserve the historic combined estimate, with a consistent rule horizon."""
    now = as_utc(now)
    with get_db() as conn:
        appliance = conn.execute(
            "SELECT id FROM appliance WHERE name = ?", (name,)
        ).fetchone()
        if not appliance:
            return None
        rows = conn.execute(
            "SELECT start_time, end_time FROM appliance_availability WHERE appliance_id=?",
            (appliance[0],),
        ).fetchall()
        current = next(((s, e) for s, e in merge_intervals(rows) if s <= now < e), None)
        if current is None:
            return {"available": False, "duration": None}
        end = current[1]
        if name == "P22P6":
            crew = conn.execute(
                """SELECT c.id, c.role, c.skills, ca.start_time, ca.end_time
                FROM crew c JOIN crew_availability ca ON c.id=ca.crew_id
                WHERE utc_epoch(ca.end_time)>utc_epoch(?)
                  AND utc_epoch(ca.start_time)<utc_epoch(?)""",
                (now, end),
            ).fetchall()
            bounds = {now, end}
            periods = []
            for row in crew:
                start, stop = as_utc(row["start_time"]), as_utc(row["end_time"])
                bounds.update((max(now, start), min(end, stop)))
                periods.append((row, start, stop))
            for point in sorted(bounds)[:-1]:
                active = {row["id"]: row for row, s, e in periods if s <= point < e}
                if not check_rules(list(active.values()))["rules_pass"]:
                    end = point
                    break
        seconds = (end - now).total_seconds()
        return {
            "available": seconds > 0,
            "duration": format_hours(int(seconds / 60)),
        }


@app.route("/appliances/<name>/available")
def app_avail(name):
    try:
        result = _legacy_appliance_status(name, get_now())
        if result is None:
            return jsonify({"error": "Not found"}), 404
        return jsonify(result["available"])
    except Exception:
        logger.exception("Endpoint error")
        return jsonify({"error": "DB error"}), 500


@app.route("/appliances/<name>/duration")
def app_dur(name):
    try:
        result = _legacy_appliance_status(name, get_now())
        if result is None:
            return jsonify({"error": "Not found"}), 404
        return jsonify(result["duration"])
    except Exception:
        logger.exception("Endpoint error")
        return jsonify({"error": "DB error"}), 500


@app.route("/station/now")
def station_now():
    """The old live-feed route never had an authenticated session."""
    return jsonify({"error": "Deprecated; use stored appliance status endpoints"}), 410


# --- Compatibility Helpers for Tests ---
def get_crew_list_data():
    return get_crew_list()


def get_crew_available_data(id):
    return get_availability(id, "crew_availability", get_now())


def get_crew_duration_data(id):
    return get_availability(id, "crew_availability", get_now())


def get_appliance_available_data(name):
    result = _legacy_appliance_status(name, get_now())
    return {"available": result["available"]} if result else {"error": "Not found"}


def get_appliance_duration_data(name):
    return _legacy_appliance_status(name, get_now()) or {"error": "Not found"}


def get_crew_hours_this_week_data(id):
    return get_weekly_stats(id)


def get_crew_hours_planned_week_data(id):
    return get_weekly_stats(id)


@app.after_request
def add_security_headers(response):
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self'; style-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'self'"
    )
    return response


LOGIN_TEMPLATE = """
<!DOCTYPE html>
<html>
<head>
    <title>Login - Gartan Scraper</title>
    <link rel="stylesheet" href="/static/css/styles.css">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
</head>
<body class="auth-page">
    <div class="auth-container">
        <h1>Gartan Scraper</h1>
        <form method="POST" class="auth-form">
            <h2>Login</h2>
            {% with messages = get_flashed_messages(with_categories=true) %}
              {% if messages %}
                {% for category, message in messages %}
                  <div class="flash {{ category }}">{{ message }}</div>
                {% endfor %}
              {% endif %}
            {% endwith %}
            <div class="form-group">
                <label for="username">Username</label>
                <input type="text" id="username" name="username" required autofocus>
            </div>


            <div class="form-group">
                <label for="password">Password</label>
                <div class="password-container">
                    <input type="password" id="password" name="password" required style="padding-right: 40px;">
                    <button type="button" id="toggle-icon" class="password-toggle" data-toggle-for="password" data-toggle-icon="toggle-icon" aria-label="Show password" aria-pressed="false" aria-controls="password">👁️</button>
                </div>
            </div>


            <button type="submit" class="auth-button">Login</button>
        </form>
    </div>





<script src="/static/js/auth.js"></script>
</body>
</html>
"""


CHANGE_PASSWORD_TEMPLATE = """
<!DOCTYPE html>
<html>
<head>
    <title>Change Password - Gartan Scraper</title>
    <link rel="stylesheet" href="/static/css/styles.css">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
</head>
<body class="auth-page">
    <div class="auth-container">
        <h1>Gartan Scraper</h1>
        <form method="POST" class="auth-form">
            <h2>Change Password</h2>
            <p>You must change your password before continuing.</p>
            {% with messages = get_flashed_messages(with_categories=true) %}
              {% if messages %}
                {% for category, message in messages %}
                  <div class="flash {{ category }}">{{ message }}</div>
                {% endfor %}
              {% endif %}
            {% endwith %}


            <div class="form-group">
                <label for="new_password">New Password</label>
                <div class="password-container">
                    <input type="password" id="new_password" name="new_password" required autofocus style="padding-right: 40px;">
                    <button type="button" id="toggle-icon-1" class="password-toggle" data-toggle-for="new_password" data-toggle-icon="toggle-icon-1" aria-label="Show password" aria-pressed="false" aria-controls="new_password">👁️</button>
                </div>
            </div>
            <div class="form-group">
                <label for="confirm_password">Confirm New Password</label>
                <div class="password-container">
                    <input type="password" id="confirm_password" name="confirm_password" required style="padding-right: 40px;">
                    <button type="button" id="toggle-icon-2" class="password-toggle" data-toggle-for="confirm_password" data-toggle-icon="toggle-icon-2" aria-label="Show password" aria-pressed="false" aria-controls="confirm_password">👁️</button>
                </div>
            </div>


            <button type="submit" class="auth-button">Update Password</button>
        </form>
    </div>





<script src="/static/js/auth.js"></script>
</body>
</html>
"""

DASHBOARD_TEMPLATE = """
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Gartan Scraper Bot - Dashboard</title>
    <link rel="stylesheet" href="/static/css/styles.css">
    <script defer src="/static/js/refresh.js"></script>
</head>
<body>
    <div class="container">
        {% if auth_lock %}
        <div class="auth-lock-banner" role="alert" style="background-color: #ff4444; color: white; padding: 15px; border-radius: 8px; margin-bottom: 20px; font-weight: bold; border: 2px solid #cc0000;">
            ⚠️ AUTHENTICATION ERROR: Scraping has been halted due to an incorrect password.
            <br>
            Current data is as of {{ last_scrape_time or "unknown" }} and will not be updated until the password is corrected in .env and the lock file is deleted.
        </div>
        {% endif %}

        <div class="header">
            <div style="display: flex; justify-content: space-between; align-items: center;"><h1>Managing Station: P22</h1><a href="/logout" class="logout-link">Logout</a></div>
            <div class="timestamp-container">
                <span class="live-indicator" aria-hidden="true"></span>
                <span class="timestamp">Viewed: {{ now.strftime('%H:%M:%S on %d/%m/%Y') }}</span>
                <span class="timestamp">Data: {{ data_state }} — observed {{ last_scrape_time or "unknown" }}</span>
                <button id="refresh-btn" class="refresh-button" aria-label="Refresh Dashboard" title="Refresh Dashboard">
                    <span class="refresh-icon">🔄</span>
                </button>
                <button id="retrieve-btn" class="retrieve-button">Retrieve More Data</button>
            </div>
            <div id="fetch-status-container" class="fetch-status-container"></div>
        </div>

        <p>Stored schedule observations only; not for operational decisions.</p>
        {% if skill_counts %}
        <div class="summary-stats" role="status" aria-live="polite">
            <div class="stat"><div class="stat-number">{{ total_available }}</div><div class="stat-label">Crew</div></div>
            <div class="stat"><div class="stat-number">{{ skill_counts.TTR }}</div><div class="stat-label">Officer</div></div>
            <div class="stat"><div class="stat-number">{{ skill_counts.LGV }}</div><div class="stat-label">Driver</div></div>
            <div class="stat"><div class="stat-number">{{ skill_counts.BA }}</div><div class="stat-label">BA</div></div>
        </div>

        {% endif %}
        <div class="appliance-section" role="region" aria-labelledby="appliance-heading">
            <h2 id="appliance-heading">🚒 P22P6 Status</h2>
            <div class="appliance-status" role="status" aria-live="polite">
                Source observation: {{ appliance_status.freshness }}
                {% if appliance_status.available is not none %}
                    — {{ 'AVAILABLE' if appliance_status.available else 'NOT AVAILABLE' }}
                {% endif %}
            </div>
            {% if appliance_status.duration %}<div class="duration-info">Verified interval remaining: {{ appliance_status.duration }}</div>{% endif %}
            {% if rules %}
            <p>Separate local rule estimate (current instant only)</p>
            <div class="business-rules">
                <div class="rule {{ 'pass' if rules.total_crew_ok else 'fail' }}">Min Crew (≥4): {{ 'PASS' if rules.total_crew_ok else 'FAIL' }}</div>
                <div class="rule {{ 'pass' if rules.ttr_present else 'fail' }}">Officer: {{ 'PASS' if rules.ttr_present else 'FAIL' }}</div>
                <div class="rule {{ 'pass' if rules.lgv_present else 'fail' }}">Driver: {{ 'PASS' if rules.lgv_present else 'FAIL' }}</div>
            </div>
            {% endif %}
        </div>

        <div class="section" role="region" aria-labelledby="crew-heading">
            <h2 id="crew-heading">Individual Crew</h2>
            <div class="grid">
                {% for crew in crew_data %}
                <div class="card {{ 'available' if crew.available is sameas true else ('unavailable' if crew.available is sameas false else '') }}">
                    <div class="crew-name">{{ crew.name }}</div>
                    <div class="crew-details">
                        <strong>Role:</strong> {{ crew.role }} | <strong>Skills:</strong> {{ crew.skills }}<br>
                        <strong>Status:</strong> {{ crew.freshness }}{% if crew.available is not none %} — {{ 'AVAILABLE' if crew.available else 'OFF' }}{% endif %}<br>
                        {% if crew.available and crew.duration %}<strong>Until:</strong> {{ crew.end_time_display }}<br>{% endif %}
                        <strong>Contract:</strong> {{ crew.contract_hours }}
                    </div>
                </div>
                {% endfor %}
            </div>
        </div>
    </div>




</body>
</html>
"""


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
