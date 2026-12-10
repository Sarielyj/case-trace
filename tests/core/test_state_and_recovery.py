from __future__ import annotations

from pathlib import Path

import pytest

from teaching_platform.core.models import AttemptState, JobState
from teaching_platform.core.state import InvalidTransition, transition_attempt, transition_job
from teaching_platform.core.store import FrameworkStore


def test_terminal_job_state_cannot_be_rewritten():
    with pytest.raises(InvalidTransition):
        transition_job(JobState.COMPLETED, JobState.RUNNING)


def test_unknown_write_attempt_cannot_be_dispatched_again():
    with pytest.raises(InvalidTransition):
        transition_attempt(AttemptState.UNKNOWN, AttemptState.DISPATCHED)


def test_append_only_events_survive_database_reopen(tmp_path: Path):
    database = tmp_path / "framework.sqlite3"
    store = FrameworkStore(database)
    task = {
        "task_id": "task_store_001",
        "revision": 1,
        "control_revision": 1,
        "plan_revision": 0,
        "phase": "draft",
    }
    store.create_task(task)
    cursor = store.append_event(task["task_id"], "task_created", {"revision": 1})
    store.close()

    reopened = FrameworkStore(database)
    events = reopened.read_events(task["task_id"])

    assert cursor == "1"
    assert len(events) == 1
    assert events[0]["event_type"] == "task_created"


def test_interrupted_running_job_is_reconciled_without_resume(tmp_path: Path):
    store = FrameworkStore(tmp_path / "recovery.sqlite3")
    store.create_task(
        {"task_id": "task_recovery_001", "revision": 1, "control_revision": 1,
         "plan_revision": 1, "phase": "ready"}
    )
    store.create_job(
        {"job_id": "job_recovery_001", "task_id": "task_recovery_001", "job_state": "running",
         "stage_state": "running", "phase": "producing", "plan_revision": 1, "run_id": "run_recovery_001",
         "progress": 0.5, "blocked_reason": None, "next_action": "poll", "attempt_state": "dispatched",
         "artifacts": [], "reports": []}
    )

    store.recover_interrupted_work()
    job = store.get_job("job_recovery_001")

    assert job["job_state"] == "reconciling"
    assert job["attempt_state"] == "unknown"
    assert job["next_action"] == "reconcile"
    assert store.read_events("task_recovery_001")[-1]["event_type"] == "recovery_required"
