from __future__ import annotations

import copy
import hashlib
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from teaching_platform.adapters.fake import FakeAdapter
from teaching_platform.core.service import FrameworkService
from teaching_platform.core.store import FrameworkStore


def create_planned_task(service, sample_payload):
    created = service.call_tool("create_case", sample_payload("valid.request.create_case"))
    assert created["outcome"] == "ok"
    task_id = created["task_id"]

    plan_request = sample_payload("valid.request.submit_plan")
    plan_request["task_id"] = task_id
    submitted = service.call_tool("submit_plan", plan_request)
    assert submitted["outcome"] == "ok"
    assert submitted["data"]["validation"] == "valid"
    return task_id, plan_request


def run_request(service, sample_payload, task_id):
    request = sample_payload("valid.request.run_segment")
    request["task_id"] = task_id
    return request


def wait_for_job_state(service, job_id, states, timeout=2):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = service.store.get_job(job_id)
        if job and job["job_state"] in states:
            return job
        time.sleep(0.01)
    pytest.fail(f"作业 {job_id} 未在 {timeout} 秒内进入预期状态：{states}")


def test_sem01_same_idempotency_key_reuses_job_without_second_side_effect(service, sample_payload):
    task_id, _ = create_planned_task(service, sample_payload)
    request = run_request(service, sample_payload, task_id)

    first = service.call_tool("run_segment", request)
    second = service.call_tool("run_segment", request)
    wait_for_job_state(service, first["data"]["job_id"], {"completed"})

    assert first["data"]["job_id"] == second["data"]["job_id"]
    assert service.adapter.side_effect_count == 1


def test_sem02_same_key_with_changed_content_is_rejected(service, sample_payload):
    task_id, _ = create_planned_task(service, sample_payload)
    request = run_request(service, sample_payload, task_id)
    started = service.call_tool("run_segment", request)
    wait_for_job_state(service, started["data"]["job_id"], {"completed"})
    changed = copy.deepcopy(request)
    changed["execution_mode"] = "rehearsal"

    response = service.call_tool("run_segment", changed)

    assert response["outcome"] == "error"
    assert response["error"]["code"] == "IDEMPOTENCY_CONFLICT"
    assert service.adapter.side_effect_count == 1


def test_repeated_submit_plan_returns_original_result_after_control_revision_advances(service, sample_payload):
    created = service.call_tool("create_case", sample_payload("valid.request.create_case"))
    request = sample_payload("valid.request.submit_plan")
    request["task_id"] = created["task_id"]

    first = service.call_tool("submit_plan", request)
    repeated = service.call_tool("submit_plan", request)

    assert first["outcome"] == "ok"
    assert repeated == first
    assert service.store.get_task(created["task_id"])["plan_revision"] == 1


def test_sem03_stale_control_revision_causes_no_write(service, sample_payload):
    task_id, _ = create_planned_task(service, sample_payload)
    request = run_request(service, sample_payload, task_id)
    request["expected_control_revision"] = 1

    response = service.call_tool("run_segment", request)

    assert response["outcome"] == "error"
    assert response["error"]["code"] == "CONTROL_CONFLICT"
    assert service.adapter.side_effect_count == 0


def test_c03_concurrent_submissions_with_same_control_revision_only_accept_one(service, sample_payload):
    created = service.call_tool("create_case", sample_payload("valid.request.create_case"))
    requests = [sample_payload("valid.request.submit_plan") for _ in range(2)]
    for index, request in enumerate(requests, start=1):
        request.update(
            task_id=created["task_id"],
            idempotency_key=f"plan-concurrent-{index}",
            request_id=f"req-concurrent-{index}",
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda request: service.call_tool("submit_plan", request), requests))

    assert sorted(response["outcome"] for response in responses) == ["error", "ok"]
    error = next(response for response in responses if response["outcome"] == "error")
    assert error["error"]["code"] == "CONTROL_CONFLICT"
    assert service.store.get_task(created["task_id"])["plan_revision"] == 1


def test_adapter_without_explicit_simulation_grant_cannot_execute(service, sample_payload):
    task_id, _ = create_planned_task(service, sample_payload)
    service.adapter.simulation_only = False
    request = run_request(service, sample_payload, task_id)

    response = service.call_tool("run_segment", request)

    assert response["outcome"] == "error"
    assert response["error"]["code"] == "AUTH_REQUIRED"
    assert service.adapter.side_effect_count == 0


def test_sem04_stop_is_accepted_with_stale_write_revision(service, sample_payload):
    task_id, _ = create_planned_task(service, sample_payload)
    request = run_request(service, sample_payload, task_id)
    started = service.call_tool("run_segment", request)
    stop = sample_payload("valid.request.request_stop")
    stop["task_id"] = task_id
    stop["job_id"] = started["data"]["job_id"]
    stop["kind"] = "cancel"
    stop["expected_control_revision"] = 0

    response = service.call_tool("request_stop", stop)

    assert response["outcome"] == "ok"
    assert response["data"]["accepted"] is True


def test_repeated_stop_with_same_key_returns_same_stop_request(service, sample_payload):
    task_id, _ = create_planned_task(service, sample_payload)
    run = run_request(service, sample_payload, task_id)
    started = service.call_tool("run_segment", run)
    stop = sample_payload("valid.request.request_stop")
    stop.update(task_id=task_id, job_id=started["data"]["job_id"], idempotency_key="stop-001", kind="cancel")

    first = service.call_tool("request_stop", stop)
    repeated = service.call_tool("request_stop", stop)

    assert first["data"]["stop_request_id"] == repeated["data"]["stop_request_id"]
    assert repeated == first


def test_stop_request_id_is_idempotent_without_an_explicit_key(service, sample_payload):
    task_id, _ = create_planned_task(service, sample_payload)
    started = service.call_tool("run_segment", run_request(service, sample_payload, task_id))
    stop = sample_payload("valid.request.request_stop")
    stop.update(task_id=task_id, job_id=started["data"]["job_id"], kind="cancel")

    first = service.call_tool("request_stop", stop)
    repeated = service.call_tool("request_stop", stop)

    assert repeated == first


def test_pause_request_is_rejected_when_executor_cannot_pause(service, sample_payload):
    created = service.call_tool("create_case", sample_payload("valid.request.create_case"))
    pause = sample_payload("valid.request.request_stop")
    pause.update(task_id=created["task_id"], kind="pause")

    response = service.call_tool("request_stop", pause)

    assert response["outcome"] == "error"
    assert response["error"]["code"] == "UNSUPPORTED_CAPABILITY"
    assert response["error"]["side_effect_state"] == "not_started"


def test_task_level_stop_without_any_job_is_not_accepted_as_a_noop(service, sample_payload):
    created = service.call_tool("create_case", sample_payload("valid.request.create_case"))
    stop = sample_payload("valid.request.request_stop")
    stop.update(task_id=created["task_id"], kind="cancel")
    stop.pop("job_id", None)

    response = service.call_tool("request_stop", stop)

    assert response["outcome"] == "error"
    assert response["error"]["code"] == "TARGET_MISSING"


def test_sem05_cyclic_plan_is_invalid_and_cannot_start(service, sample_payload):
    task_id, plan = create_planned_task(service, sample_payload)
    revised = copy.deepcopy(plan)
    revised["idempotency_key"] = "plan-cycle-001"
    revised["expected_control_revision"] = service.store.get_task(task_id)["control_revision"]
    revised["plan"]["steps"][0]["depends_on"] = ["step-002"]
    second = copy.deepcopy(revised["plan"]["steps"][0])
    second["step_id"] = "step-002"
    second["depends_on"] = ["step-001"]
    revised["plan"]["steps"].append(second)

    response = service.call_tool("submit_plan", revised)

    assert response["outcome"] == "ok"
    assert response["data"]["validation"] == "invalid"


def test_plan_rejects_segment_referencing_an_unknown_step(service, sample_payload):
    created = service.call_tool("create_case", sample_payload("valid.request.create_case"))
    request = sample_payload("valid.request.submit_plan")
    request["task_id"] = created["task_id"]
    request["plan"]["segments"][0]["step_ids"] = ["step-not-in-plan"]

    response = service.call_tool("submit_plan", request)

    assert response["data"]["validation"] == "invalid"
    assert response["data"]["issues"][0]["code"] == "UNKNOWN_SEGMENT_STEP"


def test_worker_pre_dispatch_failure_enters_reconciliation_and_cleans_context(service, sample_payload):
    task_id, _ = create_planned_task(service, sample_payload)
    original_append_event = service.store.append_event

    def fail_dispatch_event(event_task_id, event_type, payload, job_id=None):
        if event_type == "segment_dispatched":
            raise RuntimeError("simulated dispatch event write failure")
        return original_append_event(event_task_id, event_type, payload, job_id)

    service.store.append_event = fail_dispatch_event

    started = service.call_tool("run_segment", run_request(service, sample_payload, task_id))
    job_id = started["data"]["job_id"]
    job = wait_for_job_state(service, job_id, {"reconciling"})

    assert job["blocked_reason"] == "worker_state_unknown"
    assert job["next_action"] == "reconcile"
    assert job_id not in service._execution_contexts
    assert service.adapter.side_effect_count == 0


def test_failed_execution_intent_persistence_rolls_back_queued_job(service, sample_payload):
    task_id, _ = create_planned_task(service, sample_payload)
    service.store._db.execute(
        "CREATE TRIGGER reject_execution_intent BEFORE INSERT ON events "
        "WHEN NEW.event_type='execution_intent_persisted' "
        "BEGIN SELECT RAISE(FAIL, 'injected execution intent failure'); END"
    )

    request = run_request(service, sample_payload, task_id)
    response = service.call_tool("run_segment", request)
    repeated = service.call_tool("run_segment", request)

    assert response["error"]["code"] == "NOT_READY"
    assert response["error"]["side_effect_state"] == "not_started"
    assert repeated == response
    assert service.store.list_jobs_for_task(task_id) == []
    assert service.adapter.side_effect_count == 0


def test_executor_submit_failure_cancels_queued_work_before_dispatch(service, sample_payload):
    task_id, _ = create_planned_task(service, sample_payload)
    original_submit = service._executor.submit

    def fail_submit(*args, **kwargs):
        original_submit(*args, **kwargs)
        raise RuntimeError("injected executor submission failure")

    service._executor.submit = fail_submit
    request = run_request(service, sample_payload, task_id)

    response = service.call_tool("run_segment", request)
    repeated = service.call_tool("run_segment", request)
    jobs = service.store.list_jobs_for_task(task_id)
    idempotency = service.store.get_idempotency("run_segment:" + task_id, request["idempotency_key"])
    events = service.store.read_events(task_id)

    assert response["error"]["code"] == "NOT_READY"
    assert response["error"]["side_effect_state"] == "not_started"
    assert repeated == response
    assert len(jobs) == 1
    assert jobs[0]["job_state"] == "cancelled"
    assert idempotency["state"] == "complete"
    assert idempotency["response"] == response
    assert [event["event_type"] for event in events].count("segment_cancelled") == 1
    assert service.adapter.side_effect_count == 0
    assert not service._execution_contexts


def test_executor_cancel_persistence_failure_stays_unknown_after_restart(
    registry, project_root, sample_payload, tmp_path
):
    database = tmp_path / "cancel-persistence.sqlite3"
    first = FrameworkService(registry, FrameworkStore(database), FakeAdapter.from_project_samples(project_root))
    try:
        task_id, _ = create_planned_task(first, sample_payload)
        first.store._db.execute(
            "CREATE TRIGGER reject_cancelled_job BEFORE UPDATE ON jobs "
            "WHEN NEW.job_state='cancelled' "
            "BEGIN SELECT RAISE(FAIL, 'injected cancelled job persistence failure'); END"
        )
        original_submit = first._executor.submit

        def fail_submit(*args, **kwargs):
            original_submit(*args, **kwargs)
            raise RuntimeError("injected executor submission failure")

        first._executor.submit = fail_submit
        request = run_request(first, sample_payload, task_id)

        response = first.call_tool("run_segment", request)
        repeated = first.call_tool("run_segment", request)
        job_id = first.store.get_idempotency("run_segment:" + task_id, request["idempotency_key"])["job_id"]

        assert response["error"]["code"] == "TIMEOUT_UNKNOWN"
        assert repeated == response
        assert first.store.get_job(job_id)["job_state"] == "queued"
        assert not any(event["event_type"] == "segment_cancelled" for event in first.store.read_events(task_id))
        assert first.adapter.side_effect_count == 0
    finally:
        first.close()

    reopened = FrameworkService(registry, FrameworkStore(database), FakeAdapter.from_project_samples(project_root))
    try:
        repeated_after_restart = reopened.call_tool("run_segment", request)

        assert repeated_after_restart["outcome"] == "error"
        assert repeated_after_restart["error"]["code"] == "TIMEOUT_UNKNOWN"
        assert reopened.store.get_job(job_id)["job_state"] == "reconciling"
        assert reopened.adapter.side_effect_count == 0
    finally:
        reopened.close()


def test_sem07_lost_write_receipt_becomes_unknown_without_retry(service, sample_payload):
    task_id, _ = create_planned_task(service, sample_payload)
    request = run_request(service, sample_payload, task_id)
    service.adapter.lose_next_write_receipt = True

    accepted = service.call_tool("run_segment", request)
    repeated = service.call_tool("run_segment", request)
    wait_for_job_state(service, accepted["data"]["job_id"], {"reconciling"})
    job_request = sample_payload("valid.request.get_job")
    job_request["job_id"] = accepted["data"]["job_id"]
    job = service.call_tool("get_job", job_request)

    assert repeated["data"]["job_id"] == accepted["data"]["job_id"]
    assert job["data"]["job_state"] == "reconciling"
    assert service.adapter.side_effect_count == 1


def test_c06_stop_is_still_accepted_while_write_result_is_unknown(service, sample_payload):
    task_id, _ = create_planned_task(service, sample_payload)
    run = run_request(service, sample_payload, task_id)
    service.adapter.lose_next_write_receipt = True
    started = service.call_tool("run_segment", run)
    wait_for_job_state(service, started["data"]["job_id"], {"reconciling"})
    stop = sample_payload("valid.request.request_stop")
    stop.update(task_id=task_id, job_id=started["data"]["job_id"], expected_control_revision=1, kind="cancel")

    response = service.call_tool("request_stop", stop)

    assert response["outcome"] == "ok"
    assert response["data"]["accepted"] is True
    assert response["data"]["stop_state"] == "unknown"
    assert response["data"]["side_effect_state"] == "unknown"


def test_simulated_completion_keeps_real_teaching_reports_unverified(service, sample_payload):
    task_id, _ = create_planned_task(service, sample_payload)
    started = service.call_tool("run_segment", run_request(service, sample_payload, task_id))
    wait_for_job_state(service, started["data"]["job_id"], {"completed"})
    query = sample_payload("valid.request.get_job")
    query["job_id"] = started["data"]["job_id"]

    response = service.call_tool("get_job", query)
    reports = response["data"]["reports"]

    assert {report["category"] for report in reports} == {"engineering", "method", "visibility"}
    assert all(report["state"] == "needs_review" for report in reports)
    assert all(report["issues"][0]["code"] == "SYNTHETIC_ONLY" for report in reports)


def test_sem08_evidence_cursor_cannot_cross_task_scope(service, sample_payload):
    first_id, _ = create_planned_task(service, sample_payload)
    other_payload = sample_payload("valid.request.create_case")
    other_payload["idempotency_key"] = "create-002"
    other_create = service.call_tool("create_case", other_payload)
    evidence = sample_payload("valid.request.get_evidence")
    evidence["task_id"] = other_create["task_id"]
    evidence["cursor"] = f"{first_id}:1"

    response = service.call_tool("get_evidence", evidence)

    assert response["outcome"] == "error"
    assert response["error"]["code"] == "SCOPE_DENIED"


def test_sem09_unsupported_recipe_is_rejected_before_any_action(service, sample_payload):
    task_id, plan = create_planned_task(service, sample_payload)
    plan["plan"]["steps"][0]["recipe_id"] = "recipe.unsupported.v99"
    plan["idempotency_key"] = "plan-unsupported"
    plan["expected_control_revision"] = service.store.get_task(task_id)["control_revision"]
    service.call_tool("submit_plan", plan)
    run = run_request(service, sample_payload, task_id)
    run["expected_control_revision"] = service.store.get_task(task_id)["control_revision"]
    run["plan_revision"] = service.store.get_task(task_id)["plan_revision"]

    response = service.call_tool("run_segment", run)

    assert response["outcome"] == "error"
    assert response["error"]["code"] == "UNSUPPORTED_CAPABILITY"
    assert service.adapter.side_effect_count == 0


def test_sem06_export_without_finalized_recording_is_blocked(service, sample_payload):
    task_id, _ = create_planned_task(service, sample_payload)
    request = sample_payload("valid.request.export_case")
    request["task_id"] = task_id
    request["expected_control_revision"] = service.store.get_task(task_id)["control_revision"]

    response = service.call_tool("export_case", request)

    assert response["outcome"] == "error"
    assert response["error"]["code"] == "ARTIFACT_NOT_READY"
    assert response["error"]["side_effect_state"] == "not_started"


def test_export_work_record_links_run_and_keeps_host_usage_unknown(service, sample_payload, tmp_path):
    service._export_root = tmp_path
    task_id, _ = create_planned_task(service, sample_payload)
    started = service.call_tool("run_segment", run_request(service, sample_payload, task_id))
    source = wait_for_job_state(service, started["data"]["job_id"], {"completed"})
    request = sample_payload("valid.request.export_case")
    request.update(
        task_id=task_id,
        expected_control_revision=service.store.get_task(task_id)["control_revision"],
        plan_revision=source["plan_revision"],
        run_id=source["run_id"],
        package_type="work_record",
    )
    accepted = service.call_tool("export_case", request)
    assert accepted["outcome"] == "accepted", accepted
    export = service.store.get_job(accepted["data"]["job_id"])
    assert export["job_state"] == "completed"
    artifact = export["artifacts"][0]
    path, = tmp_path.rglob("*.json")
    content = path.read_bytes()
    assert hashlib.sha256(content).hexdigest() == artifact["sha256"]
    record = json.loads(content)
    assert record["run_id"] == source["run_id"]
    assert record["quality"]["reviewed_tutorial"] is False
    assert record["usage"]["host_model_requests"] is None
    assert record["usage"]["local_segment_dispatches"] == 1
    assert all(event["job_id"] == source["job_id"] for event in record["events"])
    assert service.call_tool("export_case", request) == accepted


def test_request_stop_reaches_an_active_synthetic_execution(service, sample_payload):
    task_id, _ = create_planned_task(service, sample_payload)
    run = run_request(service, sample_payload, task_id)
    adapter = service.adapter
    original_execute = adapter.execute
    started = threading.Event()
    release = threading.Event()
    cancellation_received = threading.Event()

    def blocking_execute(task_id, segment_id, plan, context=None):
        started.set()
        release.wait()
        if context is not None and context.cancelled.is_set():
            cancellation_received.set()
            return {"state": "cancelled", "side_effect_state": "absent", "message": "合成任务在执行前停止。"}
        return original_execute(task_id, segment_id, plan)

    adapter.execute = blocking_execute
    stop_response = None
    run_response = None
    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            run_future = executor.submit(service.call_tool, "run_segment", run)
            assert started.wait(timeout=1)
            run_response = run_future.result(timeout=1)
            job_id = run_response["data"]["job_id"]
            stop = sample_payload("valid.request.request_stop")
            stop.update(task_id=task_id, kind="cancel")
            stop.pop("job_id", None)
            stop_future = executor.submit(service.call_tool, "request_stop", stop)
            stop_response = stop_future.result(timeout=0.5)
    finally:
        release.set()

    assert stop_response["outcome"] == "ok", stop_response.get("error")
    assert stop_response["data"]["accepted"] is True
    assert cancellation_received.wait(timeout=1)
    deadline = time.monotonic() + 1
    while service.store.get_job(job_id)["job_state"] not in {"cancelled", "completed", "reconciling"}:
        if time.monotonic() >= deadline:
            pytest.fail("停止后的作业未进入终态或对账状态")
        time.sleep(0.01)
    assert service.store.get_job(job_id)["job_state"] == "cancelled"


def test_request_stop_cancels_queued_job_before_adapter_dispatch(service, sample_payload):
    worker_started = threading.Event()
    release_worker = threading.Event()

    def occupy_worker():
        worker_started.set()
        release_worker.wait()

    try:
        service._executor.submit(occupy_worker)
        assert worker_started.wait(timeout=1)
        task_id, _ = create_planned_task(service, sample_payload)
        started = service.call_tool("run_segment", run_request(service, sample_payload, task_id))
        stop = sample_payload("valid.request.request_stop")
        stop.update(task_id=task_id, job_id=started["data"]["job_id"], kind="cancel")
        response = service.call_tool("request_stop", stop)
        assert response["data"]["stop_state"] == "stopped"
        assert response["data"]["side_effect_state"] == "absent"
    finally:
        release_worker.set()

    job = wait_for_job_state(service, started["data"]["job_id"], {"cancelled"})
    assert job["job_state"] == "cancelled"
    assert service.adapter.side_effect_count == 0


def test_request_stop_replays_reserved_idempotency_and_stops_queued_job(service, sample_payload):
    worker_started = threading.Event()
    release_worker = threading.Event()

    def occupy_worker():
        worker_started.set()
        release_worker.wait()

    try:
        service._executor.submit(occupy_worker)
        assert worker_started.wait(timeout=1)
        task_id, _ = create_planned_task(service, sample_payload)
        started = service.call_tool("run_segment", run_request(service, sample_payload, task_id))
        stop = sample_payload("valid.request.request_stop")
        stop.update(
            task_id=task_id,
            job_id=started["data"]["job_id"],
            idempotency_key="stop-reserved-replay",
            kind="cancel",
        )
        assert service._begin_idempotency("request_stop", task_id, stop) is None

        response = service.call_tool("request_stop", stop)

        assert response["outcome"] == "ok"
        assert response["data"]["stop_state"] == "stopped"
        replay = service.call_tool("request_stop", stop)
        assert replay == response
    finally:
        release_worker.set()


@pytest.mark.parametrize(
    "receipt",
    [
        {"state": "failed", "side_effect_state": "unknown"},
        {"state": "failed", "side_effect_state": "present"},
        {"state": "failed", "side_effect_state": []},
        {"state": "cancelled", "side_effect_state": "present"},
        {"state": "succeeded", "side_effect_state": "unknown"},
        {"state": "future-state", "side_effect_state": "absent"},
        {"side_effect_state": "unknown"},
        None,
    ],
)
def test_untrusted_adapter_receipts_enter_reconciliation(service, sample_payload, receipt):
    task_id, _ = create_planned_task(service, sample_payload)
    service.adapter.execute = lambda *_args, **_kwargs: receipt

    started = service.call_tool("run_segment", run_request(service, sample_payload, task_id))
    job = wait_for_job_state(service, started["data"]["job_id"], {"reconciling"})

    assert job["job_state"] == "reconciling"
    assert job["next_action"] == "reconcile"
    assert started["data"]["job_id"] not in service._execution_contexts


def test_failed_adapter_receipt_with_absent_side_effect_is_terminal_failure(service, sample_payload):
    task_id, _ = create_planned_task(service, sample_payload)
    service.adapter.execute = lambda *_args, **_kwargs: {
        "state": "failed",
        "side_effect_state": "absent",
    }

    started = service.call_tool("run_segment", run_request(service, sample_payload, task_id))
    job = wait_for_job_state(service, started["data"]["job_id"], {"failed"})

    assert job["attempt_state"] == "failed"


def test_closed_service_rejects_new_calls_without_reading_closed_store(service, sample_payload):
    service.close()

    response = service.call_tool("create_case", sample_payload("valid.request.create_case"))

    assert response["outcome"] == "error"
    assert response["error"]["code"] == "NOT_READY"
