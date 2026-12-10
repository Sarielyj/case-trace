from __future__ import annotations

import json
import time
from pathlib import Path

from teaching_platform.adapters.fake import FakeAdapter
from teaching_platform.adapters.unity import UnityReadOnlyAdapter
from teaching_platform.core.contracts import ContractRegistry
from teaching_platform.core.service import FrameworkService
from teaching_platform.core.store import FrameworkStore


PROJECT_ROOT = r"D:\Example\Unity\TeachingProject"
VERSION = "2022.3.62f3c1"


def _readiness() -> dict:
    return {
        "app_family": "unity",
        "candidate_id": "unity.p2.isolated",
        "status": "ready",
        "connected": True,
        "bound": True,
        "identity_verified": True,
        "read_only": True,
        "write_gate": {"allowed": False, "code": "SCOPE_DENIED", "message": "只读阶段"},
        "session_id": "8f0c1d2e-1111-4222-8333-944455556666",
        "editor": {
            "version": VERSION,
            "project_root": PROJECT_ROOT,
            "instance_id": "unity-p2-action@73f81306a9b9e675",
            "session_id": "8f0c1d2e-1111-4222-8333-944455556666",
            "active_scene": "Assets/Scenes/SampleScene.unity",
            "is_compiling": False,
            "is_domain_reload_pending": False,
            "external_changes_dirty": False,
            "ready_for_tools": True,
        },
        "expected": {"version": VERSION, "project_root": PROJECT_ROOT},
        "capabilities": [],
        "issues": [],
        "observed_at_ms": 1,
    }


class _AllowAllGate:
    """P3 之前的测试替身：只为验证路由，评审用授权由 P3 实现。"""

    def authorize(self, adapter, task_id, steps):
        return None


def _service(project_root: Path, *, extra=None, probes=None, action_gate=None) -> FrameworkService:
    registry = ContractRegistry.load(project_root)
    return FrameworkService(
        registry=registry,
        store=FrameworkStore(":memory:"),
        adapter=FakeAdapter.from_project_samples(project_root),
        action_gate=action_gate,
        extra_adapters=list(extra or []),
        software_probes=dict(probes or {}),
    )


def _planned_task(service: FrameworkService, fixed_cases: dict) -> tuple[str, int]:
    cases = {item["case_id"]: item["instance"]["payload"] for item in fixed_cases["schema_cases"]}
    created = service.call_tool("create_case", cases["valid.request.create_case"])
    task_id = created["task_id"]
    plan = cases["valid.request.submit_plan"]
    plan["task_id"] = task_id
    submitted = service.call_tool("submit_plan", plan)
    return task_id, submitted["control_revision"]


def test_get_capabilities_reports_real_probe_result_in_contract_shape(project_root: Path, fixed_cases):
    service = _service(project_root, probes={"unity": _readiness})
    try:
        cases = {item["case_id"]: item["instance"]["payload"] for item in fixed_cases["schema_cases"]}
        request = cases["valid.request.get_capabilities"]
        response = service.call_tool("get_capabilities", request)

        assert response["outcome"] == "ok"
        data = response["data"]
        assert data["connected"] is True
        assert data["session_id"].startswith("unity:")
        assert data["session_generation"] == 1
        assert data["capability_revision"] == 1
        assert data["issues"] == []
    finally:
        service.close()


def test_get_capabilities_keeps_session_generation_stable_for_same_session(project_root: Path, fixed_cases):
    service = _service(project_root, probes={"unity": _readiness})
    try:
        cases = {item["case_id"]: item["instance"]["payload"] for item in fixed_cases["schema_cases"]}
        request = cases["valid.request.get_capabilities"]
        first = service.call_tool("get_capabilities", request)["data"]
        second = service.call_tool("get_capabilities", request)["data"]

        assert first["session_generation"] == second["session_generation"] == 1
        first_probe = service.software_readiness("unity")
        assert first_probe["session_generation"] == 1
    finally:
        service.close()


def test_unity_write_is_refused_by_the_read_only_adapter(project_root: Path, fixed_cases):
    adapter = UnityReadOnlyAdapter(
        _readiness,
        candidate_id="unity.p2.isolated",
        expected_version=VERSION,
        expected_project_root=PROJECT_ROOT,
    )
    service = _service(project_root, extra=[adapter], probes={"unity": _readiness})
    try:
        task_id, revision = _planned_task(service, fixed_cases)
        cases = {item["case_id"]: item["instance"]["payload"] for item in fixed_cases["schema_cases"]}
        run = cases["valid.request.run_segment"]
        run.update(task_id=task_id, expected_control_revision=revision)
        response = service.call_tool("run_segment", run)

        assert response["outcome"] == "error"
        assert response["error"]["code"] == "SCOPE_DENIED"
        assert response["error"]["side_effect_state"] == "not_started"
        assert service.store.list_jobs_for_task(task_id) == []
    finally:
        service.close()


class _RecordingAdapter:
    """写入门已开启的最小适配器：验证路由确实把片段交给了对应软件。"""

    app_family = "unity"
    simulation_only = False
    read_only = False
    write_enabled = True
    supported_recipes = frozenset({"recipe-transform-v1"})
    capabilities: list = []

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def supports_recipe(self, recipe_id):
        return recipe_id in self.supported_recipes

    def validate_steps(self, task_id, steps):
        self.calls.append({"task_id": task_id, "validated": [step["step_id"] for step in steps]})

    def execute(self, task_id, segment_id, plan, context):
        self.calls.append({"task_id": task_id, "segment_id": segment_id, "executed": True})
        return {
            "state": "succeeded",
            "side_effect_state": "present",
            "observations": [],
            "message": "适配器执行完成。",
        }

    def simulate(self, sample_id):
        raise AssertionError("真实适配器不参与合成")


def test_write_enabled_adapter_receives_the_segment(project_root: Path, fixed_cases):
    adapter = _RecordingAdapter()
    service = _service(
        project_root, extra=[adapter], probes={"unity": _readiness}, action_gate=_AllowAllGate()
    )
    try:
        task_id, revision = _planned_task(service, fixed_cases)
        cases = {item["case_id"]: item["instance"]["payload"] for item in fixed_cases["schema_cases"]}
        run = cases["valid.request.run_segment"]
        run.update(task_id=task_id, expected_control_revision=revision)
        response = service.call_tool("run_segment", run)

        assert response["outcome"] == "accepted"
        job_id = response["data"]["job_id"]
        deadline = time.monotonic() + 5
        job = None
        while time.monotonic() < deadline:
            job = service.store.get_job(job_id)
            if job and job["job_state"] in {"succeeded", "failed", "cancelled"}:
                break
            time.sleep(0.01)

        assert any(call.get("executed") for call in adapter.calls)
        assert any(call.get("validated") for call in adapter.calls)
    finally:
        service.close()


def test_steps_from_unknown_family_without_simulation_grant_need_authorization(project_root: Path, fixed_cases):
    service = _service(project_root)
    try:
        service.adapter.simulation_only = False
        task_id, revision = _planned_task(service, fixed_cases)
        cases = {item["case_id"]: item["instance"]["payload"] for item in fixed_cases["schema_cases"]}
        run = cases["valid.request.run_segment"]
        run.update(task_id=task_id, expected_control_revision=revision)
        response = service.call_tool("run_segment", run)

        assert response["outcome"] == "error"
        assert response["error"]["code"] == "AUTH_REQUIRED"
    finally:
        service.close()


def test_mixed_family_segment_is_rejected(project_root: Path, fixed_cases):
    service = _service(project_root, probes={"unity": _readiness})
    try:
        with_mixed = [
            {"step_id": "step-001", "operation": {"action": "unity.transform.set"}},
            {"step_id": "step-002", "operation": {"action": "synthetic.three_d.position.set"}},
        ]
        try:
            service._adapter_for_steps(with_mixed)
        except Exception as exc:  # PlatformError
            assert getattr(exc, "code", None) == "UNSUPPORTED_CAPABILITY"
        else:  # pragma: no cover - 混家族必须被拒绝
            raise AssertionError("混用多个软件家族的片段应当被拒绝")
    finally:
        service.close()
