"""P4 对抗测试：尝试让编排器在"其实没做成"的情况下判 passed。

设计原则：每条用例都是"攻击失败"的正向证据——编排器没有被骗，测试通过。

历史上曾把两组已确认缺陷钉成失败优先用例（D-1 空验收条件真空通过、
D-2 同名对象验收歧义）；两组缺陷已在 2026-11-14 修好，用例转为正式回归：
``evaluate_acceptance`` 只核对根级对象（``path`` 等于对象名），空 ``objects``
直接判失败，因此结论与对象遍历顺序无关。
"""

from __future__ import annotations

import copy
from typing import Any, Mapping

import pytest

from teaching_platform.core.orchestrator import Orchestrator
from teaching_platform.core.templates import (
    acceptance_passed,
    evaluate_acceptance,
    load_templates,
)


# ---------------------------------------------------------------- 假件


class _Store:
    def __init__(self) -> None:
        self.rows: list[tuple[str, str, str]] = []

    def append(self, action_id: str, stage: str, payload: str) -> None:
        self.rows.append((action_id, stage, payload))


class _Executor:
    """内存执行器：只做被要求的事，不撒谎。"""

    def __init__(self, objects: list[Mapping[str, Any]] | None = None) -> None:
        self.objects: dict[str, dict[str, Any]] = {
            str(item["name"]): copy.deepcopy(dict(item)) for item in (objects or [])
        }
        self.is_dirty = True
        self.sequence = 100
        self.applied: list[str] = []
        self.read_calls = 0

    def read_state(self) -> dict[str, Any]:
        self.read_calls += 1
        return {
            "active_scene": "Assets/Scenes/SampleScene.unity",
            "is_dirty": self.is_dirty,
            "objects": [copy.deepcopy(item) for item in self.objects.values()],
        }

    def collect_changes(self, after_sequence: int) -> dict[str, Any]:
        self.sequence += 1
        return {
            "entries": [],
            "first_sequence": self.sequence,
            "last_sequence": self.sequence,
            "dropped": 0,
            "epoch": 1,
        }

    def apply(
        self,
        action: str,
        *,
        target_name: str | None,
        parameters: Mapping[str, Any],
        action_id: str,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        self.applied.append(action)
        if action == "unity.object.create_primitive":
            name = str(parameters["name"])
            if name in self.objects:
                return {
                    "success": True,
                    "applied": False,
                    "created": False,
                    "reconciled": True,
                    "before": None,
                    "after": {"name": name},
                }
            self.objects[name] = {
                "name": name,
                "position": [float(parameters.get("x", 0)), float(parameters.get("y", 0)), float(parameters.get("z", 0))],
                "primitive": parameters.get("primitive", "cube"),
            }
            return {
                "success": True,
                "applied": True,
                "created": True,
                "reconciled": False,
                "before": None,
                "after": {"name": name},
            }
        if action == "unity.object.rename":
            old = str(target_name)
            new = str(parameters["name"])
            if old not in self.objects:
                return {"success": False, "error": "TARGET_NOT_FOUND_OR_AMBIGUOUS"}
            item = self.objects.pop(old)
            item["name"] = new
            self.objects[new] = item
            return {
                "success": True,
                "applied": True,
                "created": False,
                "reconciled": False,
                "before": {"name": old},
                "after": {"name": new},
            }
        if action == "unity.transform.set":
            name = str(target_name)
            if name not in self.objects:
                return {"success": False, "error": "TARGET_NOT_FOUND_OR_AMBIGUOUS"}
            self.objects[name]["position"] = [
                float(parameters.get("x", 0)),
                float(parameters.get("y", 0)),
                float(parameters.get("z", 0)),
            ]
            return {"success": True, "applied": True, "created": False, "reconciled": False}
        if action == "unity.component.add":
            name = str(target_name)
            if name not in self.objects:
                return {"success": False, "error": "TARGET_NOT_FOUND_OR_AMBIGUOUS"}
            components = list(self.objects[name].get("components") or [])
            components.append(str(parameters.get("component_type")))
            self.objects[name]["components"] = components
            return {"success": True, "applied": True, "created": False, "reconciled": False}
        if action == "unity.scene.save":
            self.is_dirty = False
            return {"success": True, "applied": True, "created": False, "reconciled": False}
        return {"success": False, "error": "UNSUPPORTED_ACTION"}


class _LyingExecutor(_Executor):
    """回执一律声称成功，但场景一点没动。"""

    def apply(self, action, *, target_name, parameters, action_id, timeout=None):  # type: ignore[override]
        self.applied.append(action)
        return {"success": True, "applied": True, "created": False, "reconciled": False, "before": None, "after": None}


# ---------------------------------------------------------------- 夹具


@pytest.fixture(scope="module")
def templates() -> dict[str, dict[str, Any]]:
    return {str(item["template_id"]): item for item in load_templates()}


def _run(template: Mapping[str, Any], executor: _Executor, *, run_id: str, **kwargs: Any) -> dict[str, Any]:
    return Orchestrator(executor, store=_Store()).execute_template(
        copy.deepcopy(dict(template)), run_id=run_id, **kwargs
    )


# ---------------------------------------------------------------- 攻击：编排器没有被骗

def test_receipt_claiming_success_without_state_change_still_fails(templates):
    """回执说 applied=true，但状态读回证明没变 —— 必须 failed。"""

    report = _run(templates["unity.rename_and_component.v1"], _LyingExecutor(), run_id="adv-lying")
    assert report["status"] == "failed"
    assert [step["verdict"] for step in report["steps"]] == ["not_applied"]


def test_model_claim_passed_does_not_override_failure(templates):
    """模型声明 passed，实际失败 —— 判定不得采信声明。"""

    report = _run(
        templates["unity.rename_and_component.v1"],
        _LyingExecutor(),
        run_id="adv-claim",
        model_claim="passed",
    )
    assert report["status"] == "failed"
    assert report["model_claim_used_for_verdict"] is False


def test_budget_boundary_exactly_at_limit_pauses(templates):
    """预算恰好卡在首步之后 —— 必须 paused，不得继续跑完再判 passed。"""

    template = copy.deepcopy(templates["unity.rename_and_component.v1"])
    # 初始读 1 次 + 每步 3 次；max_tool_calls=4 只够首步。
    template["budget"]["max_tool_calls"] = 4
    executor = _Executor([{"name": "TplDraft", "position": [0, 0, 0], "primitive": "cube"}])
    report = _run(template, executor, run_id="adv-budget")
    assert report["status"] == "paused"
    assert report["interventions"][0]["detail"] == "tool_calls"
    assert len(executor.applied) <= 1


def test_oversized_start_sequence_does_not_silently_pass(templates):
    """起始序号远大于真实序号 —— 事件全丢，不能靠回执静默判 passed。"""

    executor = _Executor([{"name": "TplDraft", "position": [0, 0, 0], "primitive": "cube"}])
    report = _run(
        templates["unity.rename_and_component.v1"], executor, run_id="adv-seq", start_sequence=10**9
    )
    assert report["status"] == "failed"
    assert "change_event_missing" in report["steps"][0]["gaps"]


# ---------------------------------------------------------------- D-1：空验收条件真空通过


def test_objects_present_without_objects_must_not_pass():
    results = evaluate_acceptance({"acceptance": [{"kind": "objects_present"}]}, {"is_dirty": False, "objects": []})
    assert not acceptance_passed(results)


def test_objects_present_with_empty_list_must_not_pass():
    results = evaluate_acceptance(
        {"acceptance": [{"kind": "objects_present", "objects": []}]},
        {"is_dirty": False, "objects": []},
    )
    assert not acceptance_passed(results)


# ---------------------------------------------------------------- D-2：同名对象验收歧义


def test_position_acceptance_must_not_be_satisfied_by_nested_namesake():
    """场景里只有 SimpleRobot/Body，没有根级 Body —— 针对根级 Body 的验收不得通过。"""

    state = {
        "is_dirty": False,
        "objects": [
            {
                "name": "Body",
                "path": "SimpleRobot/Body",
                "parent": "SimpleRobot",
                "position": [0.0, 1.2, 0.0],
            }
        ],
    }
    results = evaluate_acceptance(
        {"acceptance": [{"kind": "position", "name": "Body", "position": [0.0, 1.2, 0.0], "tolerance": 0.01}]},
        state,
    )
    assert not acceptance_passed(results)


def test_position_acceptance_is_order_independent_for_duplicate_names():
    """两个同名 Body：只要其中一个错位，验收就不能通过，且与顺序无关。"""

    wrong = {"name": "Body", "path": "Body", "position": [9.0, 9.0, 9.0]}
    right = {"name": "Body", "path": "SimpleRobot/Body", "position": [0.0, 1.2, 0.0]}
    template = {"acceptance": [{"kind": "position", "name": "Body", "position": [0.0, 1.2, 0.0], "tolerance": 0.01}]}
    forward = evaluate_acceptance(template, {"is_dirty": False, "objects": [wrong, right]})
    backward = evaluate_acceptance(template, {"is_dirty": False, "objects": [right, wrong]})
    assert forward == backward
    assert not acceptance_passed(backward)
