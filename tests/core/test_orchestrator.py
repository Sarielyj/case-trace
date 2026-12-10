from __future__ import annotations

from typing import Any

import pytest

from teaching_platform.core.errors import PlatformError
from teaching_platform.core.orchestrator import (
    BudgetTracker,
    Orchestrator,
    available_actions_from_capabilities,
    require_not_empty_plan,
)


class _Store:
    def __init__(self) -> None:
        self.records: list[tuple[str, str, dict[str, Any]]] = []

    def append(self, action_id: str, stage: str, payload: dict[str, Any]) -> None:
        self.records.append((action_id, stage, payload))

    def stages(self) -> list[str]:
        return [stage for _action, stage, _payload in self.records]


class _Executor:
    def __init__(self, *, states: list[dict[str, Any]], entries: list[dict[str, Any]] | None = None) -> None:
        self.states = list(states)
        self.entries = entries
        self.applied: list[dict[str, Any]] = []
        self.last_state: dict[str, Any] = self.states[0] if self.states else {"objects": []}
        self.sequence = 0
        self.collect_after: list[int] = []

    def apply(self, action: str, *, target_name: str | None, parameters: dict[str, Any], action_id: str) -> dict[str, Any]:
        self.applied.append(
            {"action": action, "target_name": target_name, "parameters": dict(parameters), "action_id": action_id}
        )
        return {"success": True, "action_id": action_id, "action": action}

    def read_state(self) -> dict[str, Any]:
        if self.states:
            self.last_state = self.states.pop(0)
        return self.last_state

    def collect_changes(self, after_sequence: int) -> dict[str, Any]:
        self.collect_after.append(after_sequence)
        self.sequence += 1
        entries = self.entries or []
        return {"entries": entries, "last_sequence": self.sequence, "dropped": 0, "epoch": 1}


def _state(*objects, is_dirty=False):
    return {
        "active_scene": "Assets/Scenes/SampleScene.unity",
        "is_dirty": is_dirty,
        "objects": [dict(item) for item in objects],
    }


def _template(*, steps=None, acceptance=None, budget=None):
    return {
        "template_id": "test.orchestrator.v1",
        "version": 1,
        "app_family": "unity",
        "title": "编排样例",
        "goal": "把一个方块移动到指定位置并保存",
        "constraints": ["只使用白名单动作"],
        "resources": {"scene": "Assets/Scenes/SampleScene.unity"},
        "acceptance": acceptance
        or [
            {"kind": "objects_present", "objects": ["Cube"]},
            {"kind": "position", "name": "Cube", "position": [1, 2, 3], "tolerance": 0.01},
            {"kind": "scene_saved"},
        ],
        "budget": budget or {"max_steps": 4, "max_tool_calls": 40, "max_retries": 1, "max_seconds": 30},
        "steps": steps
        or [
            {
                "step_id": "move",
                "action": "unity.transform.set",
                "target": "Cube",
                "parameters": {"position": [1, 2, 3]},
            },
            {"step_id": "save", "action": "unity.scene.save", "depends_on": ["move"]},
        ],
    }


def _entry(action_id: str, object_name: str, kind: str, sequence: int) -> dict[str, Any]:
    return {
        "sequence": sequence,
        "kind": kind,
        "object_name": object_name,
        "action_id": action_id,
        "epoch": 1,
    }


def test_execute_template_passes_and_records_every_stage():
    before = _state({"name": "Cube", "position": [0, 0, 0]}, is_dirty=True)
    after_move = _state({"name": "Cube", "position": [1, 2, 3]}, is_dirty=True)
    after_save = _state({"name": "Cube", "position": [1, 2, 3]}, is_dirty=False)
    executor = _Executor(
        states=[after_move, after_save],
        entries=[
            _entry("run-move", "Cube", "transformed", 5),
            _entry("run-save", "SampleScene", "scene_saved", 6),
        ],
    )
    store = _Store()
    orchestrator = Orchestrator(executor, store=store)

    report = orchestrator.execute_template(_template(), run_id="run", start_state=before)

    assert report["status"] == "passed", report
    assert [step["verdict"] for step in report["steps"]] == ["applied", "applied"]
    assert report["model_claim_used_for_verdict"] is False
    assert report["budget"]["token_budget"] == "unknown"
    assert report["budget"]["model_cost"] == "unknown"
    assert {step["step_id"] for step in report["steps"]} == {"move", "save"}
    assert executor.applied[0]["action"] == "unity.transform.set"
    assert executor.applied[1]["action"] == "unity.scene.save"
    assert "request" in store.stages()
    assert "reconciliation" in store.stages()
    assert store.stages()[-1] == "template_report"


def test_execute_template_stops_when_state_does_not_change():
    before = _state({"name": "Cube", "position": [0, 0, 0]})
    unchanged = _state({"name": "Cube", "position": [0, 0, 0]})
    executor = _Executor(states=[unchanged])
    template = _template(
        steps=[
            {
                "step_id": "move",
                "action": "unity.transform.set",
                "target": "Cube",
                "parameters": {"position": [1, 2, 3]},
            }
        ],
        acceptance=[{"kind": "objects_present", "objects": ["Cube"]}],
    )

    report = Orchestrator(executor).execute_template(template, run_id="run", start_state=before)

    assert report["status"] == "failed"
    assert report["steps"][0]["verdict"] == "not_applied"
    assert report["failed_attempts"]
    assert report["interventions"][0]["kind"] == "step_stopped"


def test_execute_template_pauses_when_tool_budget_is_exhausted():
    before = _state({"name": "Cube", "position": [0, 0, 0]})
    after_move = _state({"name": "Cube", "position": [1, 2, 3]}, is_dirty=True)
    after_save = _state({"name": "Cube", "position": [1, 2, 3]}, is_dirty=False)
    executor = _Executor(states=[after_move, after_save])
    # 1 次变更日志基线 + 首步 3 次调用，第二步开始前应因工具预算停下。
    template = _template(budget={"max_steps": 4, "max_tool_calls": 4, "max_retries": 1, "max_seconds": 30})

    report = Orchestrator(executor).execute_template(template, run_id="run", start_state=before)

    assert report["status"] == "paused"
    assert report["stopped_reason"] == "tool_calls"
    assert len(report["steps"]) == 1
    assert report["budget"]["tool_calls"] <= 4


def test_execute_template_refuses_actions_outside_the_available_set():
    executor = _Executor(states=[_state({"name": "Cube", "position": [1, 2, 3]})])

    with pytest.raises(PlatformError) as excinfo:
        Orchestrator(executor).execute_template(
            _template(),
            run_id="run",
            available_actions={"unity.scene.save"},
        )

    assert excinfo.value.code == "UNSUPPORTED_CAPABILITY"
    assert executor.applied == []


def test_model_claim_never_changes_the_verdict():
    before = _state({"name": "Cube", "position": [0, 0, 0]}, is_dirty=True)
    after_move = _state({"name": "Cube", "position": [1, 2, 3]}, is_dirty=True)
    after_save = _state({"name": "Cube", "position": [1, 2, 3]}, is_dirty=False)
    executor = _Executor(states=[after_move, after_save])
    template = _template(
        acceptance=[{"kind": "objects_present", "objects": ["Cube", "Ghost"]}],
    )

    report = Orchestrator(executor).execute_template(
        template,
        run_id="run",
        start_state=before,
        model_claim="全部步骤已完成，验收通过。",
    )

    assert report["status"] == "failed"
    assert report["model_claim"] == "全部步骤已完成，验收通过。"
    assert report["model_claim_used_for_verdict"] is False
    assert report["acceptance"][-1]["ok"] is False
    assert "Ghost" in report["acceptance"][-1]["detail"]


def test_retry_with_lookup_reads_state_before_retrying():
    before = _state({"name": "Anchor", "position": [0, 0, 0]})
    missing = _state({"name": "Anchor", "position": [0, 0, 0]})
    lookup = _state({"name": "Anchor", "position": [0, 0, 0]})
    created = _state(
        {"name": "TplCube", "position": [0, 0, 0], "global_id": "gid:1"},
        {"name": "Anchor", "position": [0, 0, 0]},
    )
    executor = _Executor(states=[missing, lookup, created])
    template = _template(
        steps=[{"step_id": "create", "action": "unity.object.create_primitive", "parameters": {"primitive": "cube", "name": "TplCube"}}],
        acceptance=[{"kind": "objects_present", "objects": ["TplCube"]}],
    )

    report = Orchestrator(executor).execute_template(template, run_id="run", start_state=before)

    assert report["status"] == "passed", report
    assert report["steps"][0]["attempts"] == 2
    assert report["budget"]["retries"] == 1
    assert len(executor.applied) == 2


def test_budget_tracker_reports_elapsed_and_limits():
    clock = iter([100.0, 100.0, 130.0])
    tracker = BudgetTracker(max_steps=2, max_tool_calls=5, max_retries=1, max_seconds=20, _clock=lambda: next(clock, 130.0))

    assert tracker.check_step() == ""
    tracker.steps_used = 2
    assert tracker.check_step() == "steps"
    snapshot = tracker.snapshot()

    assert snapshot["max_steps"] == 2
    assert snapshot["steps_used"] == 2
    assert snapshot["token_budget"] == "unknown"


def test_available_actions_ignore_unsupported_and_read_only_capabilities():
    capabilities = [
        {"action_id": "unity.transform.set", "status": "supported", "native_write": True},
        {"action_id": "unity.scene.save", "status": "experimental"},
        {"action_id": "unity.object.rename", "status": "unsupported", "native_write": True},
        {"action_id": "unity.component.add", "status": "supported", "native_write": False},
    ]

    assert available_actions_from_capabilities(capabilities) == {"unity.transform.set", "unity.scene.save"}


def test_empty_plan_is_rejected():
    with pytest.raises(PlatformError) as excinfo:
        require_not_empty_plan({"steps": []})

    assert excinfo.value.code == "INVALID_ARGUMENT"


class _CapturingExecutor(_Executor):
    """在 _Executor 基础上提供截图能力；可按需让截图失败。"""

    def __init__(self, *, fail: bool = False, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.frames: list[str] = []
        self.fail = fail

    def capture(self, file_name: str) -> dict[str, Any]:
        if self.fail:
            raise PlatformError("DISCONNECTED", "截图时连接中断")
        self.frames.append(file_name)
        return {"ref": f"Assets/Screenshots/{file_name}.png", "file_name": file_name, "captured": True}


def test_frames_are_captured_around_each_step_when_enabled():
    before = _state({"name": "Cube", "position": [0, 0, 0]}, is_dirty=True)
    after_move = _state({"name": "Cube", "position": [1, 2, 3]}, is_dirty=True)
    after_save = _state({"name": "Cube", "position": [1, 2, 3]}, is_dirty=False)
    executor = _CapturingExecutor(
        states=[after_move, after_save],
        entries=[
            _entry("run-move", "Cube", "transformed", 5),
            _entry("run-save", "SampleScene", "scene_saved", 6),
        ],
    )
    store = _Store()
    report = Orchestrator(executor, store=store).execute_template(
        _template(), run_id="run", start_state=before, capture_frames=True
    )

    assert report["status"] == "passed", report
    assert executor.frames == [
        "run-move-before",
        "run-move-after",
        "run-save-before",
        "run-save-after",
    ]
    stages = [stage for _action, stage, _payload in store.records]
    assert stages.count("screenshot_before") == 2
    assert stages.count("screenshot_after") == 2
    frames = [payload for _action, stage, payload in store.records if stage == "screenshot_before"]
    assert frames[0]["ref"].endswith("run-move-before.png")
    # 截图计入工具调用预算，但不改变动作判定。
    assert report["budget"]["tool_calls"] >= 6


def test_frame_capture_failure_is_recorded_without_failing_the_action():
    before = _state({"name": "Cube", "position": [0, 0, 0]}, is_dirty=True)
    after_move = _state({"name": "Cube", "position": [1, 2, 3]}, is_dirty=True)
    after_save = _state({"name": "Cube", "position": [1, 2, 3]}, is_dirty=False)
    executor = _CapturingExecutor(
        fail=True,
        states=[after_move, after_save],
        entries=[
            _entry("run-move", "Cube", "transformed", 5),
            _entry("run-save", "SampleScene", "scene_saved", 6),
        ],
    )
    store = _Store()
    report = Orchestrator(executor, store=store).execute_template(
        _template(), run_id="run", start_state=before, capture_frames=True
    )

    assert report["status"] == "passed", report
    failures = [payload for _action, stage, payload in store.records if stage == "screenshot_before"]
    assert failures and all(item["ref"] == "" and item["error"] == "DISCONNECTED" for item in failures)


def test_frames_are_not_captured_when_executor_cannot_capture():
    before = _state({"name": "Cube", "position": [0, 0, 0]}, is_dirty=True)
    after_move = _state({"name": "Cube", "position": [1, 2, 3]}, is_dirty=True)
    after_save = _state({"name": "Cube", "position": [1, 2, 3]}, is_dirty=False)
    executor = _Executor(
        states=[after_move, after_save],
        entries=[
            _entry("run-move", "Cube", "transformed", 5),
            _entry("run-save", "SampleScene", "scene_saved", 6),
        ],
    )
    store = _Store()

    report = Orchestrator(executor, store=store).execute_template(
        _template(), run_id="run", start_state=before, capture_frames=True
    )

    assert report["status"] == "passed", report
    assert "screenshot_before" not in [stage for _action, stage, _payload in store.records]


def test_run_meta_records_version_and_resources():
    before = _state({"name": "Cube", "position": [0, 0, 0]}, is_dirty=True)
    after_move = _state({"name": "Cube", "position": [1, 2, 3]}, is_dirty=True)
    after_save = _state({"name": "Cube", "position": [1, 2, 3]}, is_dirty=False)
    executor = _Executor(
        states=[after_move, after_save],
        entries=[
            _entry("run-move", "Cube", "transformed", 5),
            _entry("run-save", "SampleScene", "scene_saved", 6),
        ],
    )
    store = _Store()

    Orchestrator(executor, store=store).execute_template(_template(), run_id="run", start_state=before)

    meta = [payload for action, stage, payload in store.records if stage == "run_meta"][0]
    assert meta["template_version"] == 1
    assert meta["resources"] == {"scene": "Assets/Scenes/SampleScene.unity"}
    assert meta["acceptance"] == ["objects_present", "position", "scene_saved"]
    assert meta["frame_capture"] is False
