"""Cross-process ingestion lease and sanitised durable job outcomes."""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

MAX_DAYS = 31
JOB_TIMEOUT = 300
BUSY = 4
TIMED_OUT = 5

OUTCOMES = {
    0: "success",
    1: "failed",
    2: "auth-locked",
    3: "paused",
    BUSY: "busy",
    TIMED_OUT: "timed-out",
}


class JobBusy(Exception):
    """An ingestion job owns the shared lease."""


def _lock_path(db_path):
    return Path(db_path).resolve().with_suffix(".ingestion-lock.db")


def _status_path(db_path):
    return Path(db_path).resolve().with_suffix(".ingestion-job.json")


@contextmanager
def job_lease(db_path):
    """An OS-backed SQLite write lock; automatically released on process death."""
    conn = sqlite3.connect(_lock_path(db_path), timeout=0)
    try:
        try:
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise JobBusy from exc
            raise
        yield
    finally:
        conn.close()


def job_is_active(db_path):
    if not _lock_path(db_path).exists():
        return False
    try:
        with job_lease(db_path):
            return False
    except JobBusy:
        return True


def _write_status(db_path, state):
    path = _status_path(db_path)
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", dir=path.parent, encoding="utf-8", delete=False
        ) as stream:
            temp_path = Path(stream.name)
            json.dump(state, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_path, path)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def _timestamp():
    return datetime.now(timezone.utc).isoformat()


def read_job_state(db_path):
    try:
        state = json.loads(_status_path(db_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(state, dict):
        return None
    if state.get("status") == "running" and not job_is_active(db_path):
        # A killed worker cannot write a terminal status. The recorded start
        # plus the released OS lock establish an interrupted job.
        state["status"] = "interrupted"
    return state


def execute_job(db_path, work):
    """Run one CLI ingestion under the shared lease, recording its outcome."""
    try:
        with job_lease(db_path):
            state = {"started_at": _timestamp(), "status": "running"}
            _write_status(db_path, state)
            try:
                work()
                code = 0
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
            except Exception:
                code = 1
            except KeyboardInterrupt:
                code = 1
            state.update(
                status=OUTCOMES.get(code, "failed"),
                finished_at=_timestamp(),
                exit_code=code,
            )
            _write_status(db_path, state)
            return code
    except JobBusy:
        # Do not overwrite the active job's journal.
        return BUSY


def launch_job(max_days):
    """Both the API and scheduler invoke the same bounded subprocess."""
    if not 1 <= max_days <= MAX_DAYS:
        return 1
    try:
        result = subprocess.run(
            [
                sys.executable,
                str(Path(__file__).with_name("run_bot.py")),
                "--max-days",
                str(int(max_days)),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=JOB_TIMEOUT,
            check=False,
        )
        return result.returncode
    except subprocess.TimeoutExpired:
        return TIMED_OUT
    except OSError:
        return 1
