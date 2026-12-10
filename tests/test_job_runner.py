"""Synthetic process contention and outcome tests; no upstream access."""

import subprocess
import sys
from unittest.mock import Mock

import pytest

import job_runner
from job_runner import BUSY, TIMED_OUT, execute_job, job_lease, read_job_state


def test_concurrent_process_cannot_execute_work(tmp_path):
    path = str(tmp_path / "availability.db")
    marker = tmp_path / "unexpected"
    script = (
        "import sys; from pathlib import Path; "
        "from job_runner import execute_job; "
        "sys.exit(execute_job(sys.argv[1], "
        "lambda: Path(sys.argv[2]).touch()))"
    )
    with job_lease(path):
        proc = subprocess.run(
            [sys.executable, "-c", script, path, str(marker)],
            timeout=10,
            check=False,
        )
        assert proc.returncode == BUSY
        assert not marker.exists()
        assert read_job_state(path) is None
    assert execute_job(path, lambda: None) == 0
    assert read_job_state(path)["status"] == "success"


@pytest.mark.parametrize("code,status", [(1, "failed"), (2, "auth-locked")])
def test_failed_work_records_sanitised_outcome(tmp_path, code, status):
    path = str(tmp_path / "availability.db")

    def work():
        raise SystemExit(code)

    assert execute_job(path, work) == code
    result = read_job_state(path)
    assert result["status"] == status
    assert result["exit_code"] == code
    assert "finished_at" in result


def test_interrupted_job_releases_lease(tmp_path):
    path = str(tmp_path / "availability.db")
    script = (
        "import os,sys; from job_runner import execute_job; "
        "execute_job(sys.argv[1], lambda: os._exit(9))"
    )
    result = subprocess.run(
        [sys.executable, "-c", script, path], timeout=10, check=False
    )
    assert result.returncode == 9
    assert read_job_state(path)["status"] == "interrupted"
    assert not job_runner.job_is_active(path)
    assert execute_job(path, lambda: None) == 0


def test_launcher_timeout_and_day_limit(monkeypatch):
    launch = Mock(side_effect=subprocess.TimeoutExpired("worker", 300))
    monkeypatch.setattr(job_runner.subprocess, "run", launch)
    assert job_runner.launch_job(32) == 1
    launch.assert_not_called()
    assert job_runner.launch_job(3) == TIMED_OUT
    assert launch.call_args.kwargs["timeout"] == 300


def test_corrupt_non_object_job_state(tmp_path):
    path = str(tmp_path / "availability.db")
    job_runner._status_path(path).write_text("[]", encoding="utf-8")
    assert read_job_state(path) is None
