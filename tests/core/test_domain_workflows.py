from __future__ import annotations

import copy
import json
import time
import threading

import pytest

from teaching_platform.adapters.fake import FakeAdapter
from teaching_platform.core.service import FrameworkService
from teaching_platform.core.store import FrameworkStore


@pytest.fixture(params=range(4))
def domain_case(request, project_root):
    cases = json.loads((project_root / "contracts/p1a-domain-simulation-cases.json").read_text(encoding="utf-8"))
    return cases["cases"][request.param]


def submit_domain_plan(service, sample_payload, case, suffix=""):
    create = sample_payload("valid.request.create_case")
    create["source_resource_id"] = case["sample_id"]
    create["idempotency_key"] += suffix
    created = service.call_tool("create_case", create)
    task_id = created["task_id"]
    plan = sample_payload("valid.request.submit_plan")
    plan["task_id"] = task_id
    plan["plan"]["steps"][0].update(
        operation=copy.deepcopy(case["operation"]), recipe_id="recipe-synthetic-domain-v1"
    )
    submitted = service.call_tool("submit_plan", plan)
    assert submitted["outcome"] == "ok", submitted.get("error")
    assert submitted["data"]["validation"] == "valid"
    run = sample_payload("valid.request.run_segment")
    run.update(task_id=task_id, expected_control_revision=submitted["control_revision"])
    return task_id, run


def query_finished_job(service, sample_payload, job_id):
    query = sample_payload("valid.request.get_job")
    query["job_id"] = job_id
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        result = service.call_tool("get_job", query)
        assert result["outcome"] == "ok", result.get("error")
        if result["data"]["job_state"] in {"completed", "failed", "cancelled", "reconciling"}:
            return result["data"]
        time.sleep(0.01)
    pytest.fail("领域模拟作业未完成。")


def query_evidence(service, sample_payload, task_id):
    query = sample_payload("valid.request.get_evidence")
    query["task_id"] = task_id
    return service.call_tool("get_evidence", query)["data"]["items"]


def test_domain_sample_runs_through_shared_tools_and_persisted_evidence(
    service, sample_payload, project_root, domain_case
):
    task_id, run = submit_domain_plan(service, sample_payload, domain_case)
    accepted = service.call_tool("run_segment", run)
    assert accepted["outcome"] == "accepted", accepted.get("error")
    job = query_finished_job(service, sample_payload, accepted["data"]["job_id"])
    assert job["job_state"] == "completed"

    evidence = query_evidence(service, sample_payload, task_id)
    events = [e for e in evidence if e["message"] == "adapter_observation"]
    assert [e["payload"]["phase"] for e in events] == [
        "request", "before", "execution", "after", "verification", "teaching", "recording"
    ]
    phases = {e["payload"]["phase"]: e for e in events}
    originals = json.loads((project_root / "contracts/p0-domain-samples.json").read_text(encoding="utf-8"))
    before = next(s for s in originals["samples"] if s["sample_id"] == domain_case["sample_id"])
    assert phases["request"]["payload"]["data"] == domain_case["operation"]
    assert phases["before"]["payload"]["data"] == before
    assert phases["after"]["payload"]["data"] == domain_case["expected_after"]
    assert phases["verification"]["payload"]["data"]["state"] == "pass"
    assert phases["verification"]["payload"]["data"]["scope"] == "synthetic"
    assert all(e["payload"]["synthetic"] is True for e in events)
    assert all(e["source_id"] == "adapter.fake" and e["captured_at_ms"] is not None for e in events)
    assert all(e["payload"]["job_id"] == job["job_id"] for e in events)
    assert all(e["attempt_id"] for e in events)
    required_refs = {phases[p]["event_id"] for p in ("before", "after", "verification")}
    teaching = phases["teaching"]["payload"]["data"]["steps"]
    assert teaching
    assert all(required_refs.issubset(step["evidence_refs"]) for step in teaching)
    assert all(step["plan_step_id"] == "step-001" for step in teaching)
    assert phases["recording"]["payload"]["data"]["state"] == "not_started"
    assert all(report["state"] == "needs_review" for report in job["reports"])
    assert all(required_refs.issubset(report["evidence_refs"]) for report in job["reports"])

    assert service.call_tool("run_segment", run) == accepted
    assert service.adapter.side_effect_count == 1
    assert query_evidence(service, sample_payload, task_id) == evidence


def test_domain_wrong_unit_is_rejected_by_public_contract_before_writes(
    service, sample_payload, domain_case
):
    case = copy.deepcopy(domain_case)
    unit_field = next(k for k in case["operation"]["parameters"] if k.endswith("unit"))
    case["operation"]["parameters"][unit_field] = "wrong_unit"
    create = service.call_tool("create_case", sample_payload("valid.request.create_case"))
    plan = sample_payload("valid.request.submit_plan")
    plan["task_id"] = create["task_id"]
    plan["plan"]["steps"][0].update(operation=case["operation"], recipe_id="recipe-synthetic-domain-v1")
    response = service.call_tool("submit_plan", plan)
    assert response["error"]["code"] == "INVALID_ARGUMENT"
    assert service.store.get_task(create["task_id"])["plan"] is None
    assert service.adapter.side_effect_count == 0


def test_domain_new_request_cannot_blindly_repeat_an_unknown_write(service, sample_payload, domain_case):
    task_id, run = submit_domain_plan(service, sample_payload, domain_case)
    service.adapter.lose_next_write_receipt = True
    accepted = service.call_tool("run_segment", run)
    assert accepted["outcome"] == "accepted", accepted.get("error")
    job = query_finished_job(service, sample_payload, accepted["data"]["job_id"])
    assert job["job_state"] == "reconciling"
    assert service.call_tool("run_segment", run) == accepted
    retry = {**run, "request_id": "req-retry", "idempotency_key": "run-retry"}
    response = service.call_tool("run_segment", retry)
    assert response["error"]["code"] == "PRECONDITION_FAILED"
    assert service.adapter.side_effect_count == 1
    assert not any(e["payload"].get("phase") == "verification" for e in query_evidence(service, sample_payload, task_id))


@pytest.mark.parametrize("field,value,code", [
    ("target_logical_id", "missing-entity", "PRECONDITION_FAILED"),
    ("sample_id", "missing-sample", "TARGET_MISSING"),
    ("expected_revision", 2, "PRECONDITION_FAILED"),
])
def test_domain_preconditions_reject_before_job_creation(
    service, sample_payload, domain_case, field, value, code
):
    case = copy.deepcopy(domain_case)
    destination = case["operation"] if field == "target_logical_id" else case["operation"]["parameters"]
    destination[field] = value
    task_id, run = submit_domain_plan(service, sample_payload, case)
    result = service.call_tool("run_segment", run)
    assert result["error"]["code"] == code
    assert result["error"]["side_effect_state"] == "not_started"
    assert service.store.list_jobs_for_task(task_id) == []
    assert service.adapter.side_effect_count == 0


def test_domain_state_is_isolated_between_tasks(service, sample_payload, domain_case):
    first_task, first_run = submit_domain_plan(service, sample_payload, domain_case)
    first = service.call_tool("run_segment", first_run)
    assert query_finished_job(service, sample_payload, first["data"]["job_id"])["job_state"] == "completed"
    second_task, second_run = submit_domain_plan(service, sample_payload, domain_case, suffix="-isolated")
    assert second_task != first_task
    second = service.call_tool("run_segment", second_run)
    assert query_finished_job(service, sample_payload, second["data"]["job_id"])["job_state"] == "completed"
    before = next(e for e in query_evidence(service, sample_payload, second_task) if e["payload"].get("phase") == "before")
    assert before["payload"]["data"]["revision"] == 1
    assert service.adapter.side_effect_count == 2


def test_domain_late_invalid_step_causes_no_partial_mutation(service, sample_payload, project_root):
    cases = json.loads((project_root / "contracts/p1a-domain-simulation-cases.json").read_text(encoding="utf-8"))["cases"]
    task = service.call_tool("create_case", sample_payload("valid.request.create_case"))
    plan = sample_payload("valid.request.submit_plan")
    plan["task_id"] = task["task_id"]
    first = plan["plan"]["steps"][0]
    first.update(operation=copy.deepcopy(cases[0]["operation"]), recipe_id="recipe-synthetic-domain-v1")
    second = copy.deepcopy(first)
    second.update(step_id="step-002", depends_on=["step-001"], operation=copy.deepcopy(cases[2]["operation"]))
    second["operation"]["parameters"]["layer_id"] = "missing-layer"
    plan["plan"]["steps"].append(second)
    plan["plan"]["segments"][0]["step_ids"] = ["step-001", "step-002"]
    safe = copy.deepcopy(plan["plan"]["segments"][0])
    safe.update(segment_id="segment-safe", step_ids=["step-001"])
    plan["plan"]["segments"].append(safe)
    submitted = service.call_tool("submit_plan", plan)
    assert submitted["data"]["validation"] == "valid"
    run = sample_payload("valid.request.run_segment")
    run.update(task_id=task["task_id"], expected_control_revision=submitted["control_revision"])
    rejected = service.call_tool("run_segment", run)
    assert rejected["error"]["code"] == "TARGET_MISSING"
    assert service.adapter.side_effect_count == 0
    safe_run = {**run, "segment_id": "segment-safe", "idempotency_key": "run-safe"}
    accepted = service.call_tool("run_segment", safe_run)
    assert query_finished_job(service, sample_payload, accepted["data"]["job_id"])["job_state"] == "completed"
    before = next(e for e in query_evidence(service, sample_payload, task["task_id"]) if e["payload"].get("phase") == "before")
    assert before["payload"]["data"]["revision"] == 1


def test_domain_actions_match_bundle_and_tool_schema(registry):
    assert registry.bundle_schema["$defs"]["Action"] == registry.tool_schema("submit_plan").input_schema["$defs"]["Action"]


def test_contract_legal_but_unimplemented_action_is_rejected_before_execution(service, sample_payload, project_root):
    case = json.loads((project_root / "contracts/p1a-domain-simulation-cases.json").read_text(encoding="utf-8"))["cases"][0]
    case["operation"] = {"action": "unity.object.rename", "target_logical_id": "demo_cube", "parameters": {"name": "NewName"}}
    task_id, run = submit_domain_plan(service, sample_payload, case)
    result = service.call_tool("run_segment", run)
    assert result["outcome"] == "error"
    assert result["error"]["code"] == "UNSUPPORTED_CAPABILITY"
    assert result["error"]["side_effect_state"] == "not_started"
    assert service.store.list_jobs_for_task(task_id) == []
    assert service.adapter.side_effect_count == 0


def test_domain_unknown_write_still_blocks_new_execution_after_restart(
    registry, project_root, sample_payload, tmp_path
):
    case = json.loads((project_root / "contracts/p1a-domain-simulation-cases.json").read_text(encoding="utf-8"))["cases"][0]
    database = tmp_path / "restart.sqlite3"
    first = FrameworkService(registry, FrameworkStore(database), FakeAdapter.from_project_samples(project_root))
    try:
        task_id, run = submit_domain_plan(first, sample_payload, case)
        first.adapter.lose_next_write_receipt = True
        accepted = first.call_tool("run_segment", run)
        assert query_finished_job(first, sample_payload, accepted["data"]["job_id"])["job_state"] == "reconciling"
    finally:
        first.close()
    reopened = FrameworkService(registry, FrameworkStore(database), FakeAdapter.from_project_samples(project_root))
    try:
        assert reopened.call_tool("run_segment", run) == accepted
        retry = {**run, "request_id": "req-after-restart", "idempotency_key": "run-after-restart"}
        result = reopened.call_tool("run_segment", retry)
        assert result["outcome"] == "error"
        assert result["error"]["code"] == "PRECONDITION_FAILED"
        assert result["error"]["retry_policy"] == "reconcile_first"
        assert len(reopened.store.list_jobs_for_task(task_id)) == 1
        assert reopened.adapter.side_effect_count == 0
    finally:
        reopened.close()


def test_completed_synthetic_domain_state_is_restored_after_restart(
    registry, project_root, sample_payload, tmp_path
):
    case = json.loads((project_root / "contracts/p1a-domain-simulation-cases.json").read_text(encoding="utf-8"))["cases"][0]
    database = tmp_path / "completed-state.sqlite3"
    first = FrameworkService(registry, FrameworkStore(database), FakeAdapter.from_project_samples(project_root))
    try:
        task_id, run = submit_domain_plan(first, sample_payload, case)
        accepted = first.call_tool("run_segment", run)
        assert accepted["outcome"] == "accepted", accepted.get("error")
        job = query_finished_job(first, sample_payload, accepted["data"]["job_id"])
        assert job["job_state"] == "completed"
    finally:
        first.close()

    reopened = FrameworkService(registry, FrameworkStore(database), FakeAdapter.from_project_samples(project_root))
    try:
        next_operation = copy.deepcopy(case["operation"])
        next_operation["parameters"]["expected_revision"] = 2
        reopened.adapter.validate_steps(task_id, [{"step_id": "restore-check", "operation": next_operation}])
    finally:
        reopened.close()


def test_queued_domain_job_cannot_dispatch_after_prior_result_becomes_unknown(service, sample_payload, project_root):
    case = json.loads((project_root / "contracts/p1a-domain-simulation-cases.json").read_text(encoding="utf-8"))["cases"][0]
    task_id, run = submit_domain_plan(service, sample_payload, case)
    started = threading.Event()
    release = threading.Event()
    calls = []

    def unknown_execute(*args):
        calls.append(args)
        started.set()
        release.wait()
        return {"state": "unknown", "side_effect_state": "unknown"}

    service.adapter.execute = unknown_execute
    try:
        first = service.call_tool("run_segment", run)
        assert started.wait(1)
        second = service.call_tool("run_segment", {**run, "idempotency_key": "run-queued"})
        assert second["outcome"] == "accepted"
    finally:
        release.set()
    assert query_finished_job(service, sample_payload, first["data"]["job_id"])["job_state"] == "reconciling"
    blocked = query_finished_job(service, sample_payload, second["data"]["job_id"])
    assert blocked["job_state"] == "failed"
    assert blocked["blocked_reason"] == "prior_result_unknown"
    assert blocked["next_action"] == "reconcile"
    assert len(calls) == 1
    assert second["data"]["job_id"] not in service._execution_contexts
    assert not any(e["message"] == "segment_dispatched" and e["payload"]["job_id"] == blocked["job_id"]
                   for e in query_evidence(service, sample_payload, task_id))
    stop = sample_payload("valid.request.request_stop")
    stop.update(task_id=task_id, job_id=blocked["job_id"], kind="cancel")
    stopped = service.call_tool("request_stop", stop)
    assert stopped["data"]["side_effect_state"] == "absent"


def test_domain_dependencies_are_topologically_executed_with_separate_evidence(service, sample_payload, project_root):
    case = json.loads((project_root / "contracts/p1a-domain-simulation-cases.json").read_text(encoding="utf-8"))["cases"][0]
    task = service.call_tool("create_case", sample_payload("valid.request.create_case"))
    plan = sample_payload("valid.request.submit_plan")
    plan["task_id"] = task["task_id"]
    first = plan["plan"]["steps"][0]
    first.update(operation=copy.deepcopy(case["operation"]), recipe_id="recipe-synthetic-domain-v1")
    second = copy.deepcopy(first)
    second.update(step_id="step-002", depends_on=["step-001"])
    second["operation"]["parameters"].update(expected_revision=2, position=[4, 5, 6])
    plan["plan"]["steps"] = [second, first]
    plan["plan"]["segments"][0]["step_ids"] = ["step-002", "step-001"]
    submitted = service.call_tool("submit_plan", plan)
    assert submitted["data"]["validation"] == "valid"
    run = sample_payload("valid.request.run_segment")
    run.update(task_id=task["task_id"], expected_control_revision=submitted["control_revision"])
    accepted = service.call_tool("run_segment", run)
    assert accepted["outcome"] == "accepted", accepted.get("error")
    assert query_finished_job(service, sample_payload, accepted["data"]["job_id"])["job_state"] == "completed"
    events = [e for e in query_evidence(service, sample_payload, task["task_id"]) if e["message"] == "adapter_observation"]
    assert [e["payload"]["step_id"] for e in events] == ["step-001"] * 7 + ["step-002"] * 7
    assert events[3]["payload"]["data"] == case["expected_after"]
    assert events[8]["payload"]["data"] == case["expected_after"]
    assert events[10]["payload"]["data"]["revision"] == 3
    assert events[10]["payload"]["data"]["domain_extension"]["transform"]["position"]["value"] == [4, 5, 6]
    for group in (events[:7], events[7:]):
        refs = {e["event_id"] for e in group[:5]}
        assert all(set(s["evidence_refs"]) == refs for s in group[5]["payload"]["data"]["steps"])


def test_cross_segment_dependency_requires_prior_verified_completion(service, sample_payload, project_root):
    cases = json.loads((project_root / "contracts/p1a-domain-simulation-cases.json").read_text(encoding="utf-8"))["cases"]
    task = service.call_tool("create_case", sample_payload("valid.request.create_case"))
    plan = sample_payload("valid.request.submit_plan")
    plan["task_id"] = task["task_id"]
    first = plan["plan"]["steps"][0]
    first.update(operation=copy.deepcopy(cases[0]["operation"]), recipe_id="recipe-synthetic-domain-v1")
    second = copy.deepcopy(first)
    second.update(step_id="step-002", depends_on=["step-001"], operation=copy.deepcopy(cases[2]["operation"]))
    plan["plan"]["steps"].append(second)
    first_segment = plan["plan"]["segments"][0]
    second_segment = copy.deepcopy(first_segment)
    second_segment.update(segment_id="segment-second", step_ids=["step-002"])
    plan["plan"]["segments"].append(second_segment)
    submitted = service.call_tool("submit_plan", plan)
    assert submitted["data"]["validation"] == "valid"
    run = sample_payload("valid.request.run_segment")
    run.update(task_id=task["task_id"], expected_control_revision=submitted["control_revision"])
    later = {**run, "segment_id": "segment-second", "idempotency_key": "run-second"}
    blocked = service.call_tool("run_segment", later)
    assert blocked["outcome"] == "error"
    assert blocked["error"]["code"] == "PRECONDITION_FAILED"
    assert service.adapter.side_effect_count == 0
    first_run = service.call_tool("run_segment", run)
    assert query_finished_job(service, sample_payload, first_run["data"]["job_id"])["job_state"] == "completed"
    second_run = service.call_tool("run_segment", later)
    assert second_run["outcome"] == "accepted", second_run.get("error")
    assert query_finished_job(service, sample_payload, second_run["data"]["job_id"])["job_state"] == "completed"
    assert service.adapter.side_effect_count == 2
    revised = copy.deepcopy(plan)
    revised.update(idempotency_key="plan-revised", expected_control_revision=submitted["control_revision"])
    for step in revised["plan"]["steps"]:
        step["operation"]["parameters"]["expected_revision"] = 2
    updated = service.call_tool("submit_plan", revised)
    assert updated["data"]["validation"] == "valid"
    stale_proof_run = {**later, "plan_revision": updated["data"]["plan_revision"],
                       "expected_control_revision": updated["control_revision"], "idempotency_key": "run-revised"}
    assert service.call_tool("run_segment", stale_proof_run)["outcome"] == "error"
    assert service.adapter.side_effect_count == 2


def test_queued_domain_job_cannot_execute_a_replaced_plan(service, sample_payload, project_root):
    case = json.loads((project_root / "contracts/p1a-domain-simulation-cases.json").read_text(encoding="utf-8"))["cases"][0]
    task_id, run = submit_domain_plan(service, sample_payload, case)
    started = threading.Event()
    release = threading.Event()

    def occupy_worker():
        started.set()
        release.wait()

    try:
        service._executor.submit(occupy_worker)
        assert started.wait(1)
        accepted = service.call_tool("run_segment", run)
        revised = sample_payload("valid.request.submit_plan")
        revised.update(task_id=task_id, idempotency_key="plan-new", expected_control_revision=run["expected_control_revision"])
        revised["plan"]["steps"][0].update(operation=case["operation"], recipe_id="recipe-synthetic-domain-v1")
        assert service.call_tool("submit_plan", revised)["data"]["plan_revision"] == 2
    finally:
        release.set()
    job = query_finished_job(service, sample_payload, accepted["data"]["job_id"])
    assert job["job_state"] == "failed"
    assert job["blocked_reason"] == "plan_stale"
    assert service.adapter.side_effect_count == 0
