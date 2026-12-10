"""P4 测试基线（失败优先骨架）。

本文件是 P4「提示词模板 + 多步骤 AI 制作」的**验收骨架**：
- 标记 `pytest.mark.xfail(strict=True)` 的用例代表 P4 目标行为，当前实现尚未提供，
  因此它们**必须失败**；一旦实现落地，strict 模式会报 XPASS 提醒把标记去掉。
- 未标记 xfail 的用例是已经成立的基线，用来防止后续改动破坏既有语义。

约定见 `docs/02-接口与验证/P4测试基线_2026-11-14.md`。
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from teaching_platform.core.errors import PlatformError
from teaching_platform.core.orchestrator import Orchestrator
from teaching_platform.core.templates import check_action_availability, validate_template

TEMPLATE_DIR = Path(__file__).resolve().parents[2] / "templates" / "unity"
BASE_TEMPLATE = TEMPLATE_DIR / "three-cube-row.json"


# --------------------------------------------------------------------------- 夹具
class _Store:
    def __init__(self) -> None:
        self.records: list[tuple[str, str, dict[str, Any]]] = []

    def append(self, action_id: str, stage: str, payload: dict[str, Any]) -> None:
        self.records.append((action_id, stage, payload))

    def stages(self) -> list[str]:
        return [stage for _action, stage, _payload in self.records]


class _Executor:
    """按顺序吐状态的假执行器；`fail_actions` 里的动作会让状态不再变化。"""

    def __init__(self, *, states: list[dict[str, Any]], fail_actions: set[str] | None = None) -> None:
        self.states = list(states)
        self.fail_actions = fail_actions or set()
        self.applied: list[dict[str, Any]] = []
        self.sequence = 0
        self.last_state: dict[str, Any] = self.states[0] if self.states else {"objects": []}

    def apply(self, action: str, *, target_name: str | None, parameters: dict[str, Any], action_id: str) -> dict[str, Any]:
        self.applied.append({"action": action, "target_name": target_name, "parameters": dict(parameters), "action_id": action_id})
        return {"success": True, "action_id": action_id, "action": action}

    def read_state(self) -> dict[str, Any]:
        if self.states:
            self.last_state = self.states.pop(0)
        return self.last_state

    def collect_changes(self, after_sequence: int) -> dict[str, Any]:
        self.sequence += 1
        return {"entries": [], "last_sequence": self.sequence, "dropped": 0, "epoch": 1}


def _state(*objects: dict[str, Any], is_dirty: bool = False) -> dict[str, Any]:
    return {
        "active_scene": "Assets/Scenes/SampleScene.unity",
        "is_dirty": is_dirty,
        "objects": [dict(item) for item in objects],
    }


def _cube(name: str = "Cube", position: tuple[float, float, float] = (0.0, 0.0, 0.0)) -> dict[str, Any]:
    return {"name": name, "position": list(position), "primitive": "cube", "components": ["Transform"]}


def _base() -> dict[str, Any]:
    return copy.deepcopy(json.loads(BASE_TEMPLATE.read_text(encoding="utf-8")))


# --------------------------------------------------------------- 已成立的基线（防回归）
def test_unavailable_action_is_rejected_before_dispatch() -> None:
    """只向模型暴露可用动作：模板里出现未授权动作时整份拒绝。"""

    template = _base()
    validate_template(template, schema_dir=TEMPLATE_DIR)
    with pytest.raises(PlatformError) as excinfo:
        check_action_availability(template, {"unity.object.create_primitive"})
    assert excinfo.value.code == "UNSUPPORTED_CAPABILITY"


def test_dependency_must_be_declared_before_use() -> None:
    """依赖必须指向更早的步骤，否则整份模板拒绝。"""

    template = _base()
    template["steps"][0]["depends_on"] = ["save"]
    with pytest.raises(PlatformError) as excinfo:
        validate_template(template, schema_dir=TEMPLATE_DIR)
    assert excinfo.value.code == "INVALID_ARGUMENT"


def test_failed_step_stops_plan_and_later_steps_are_not_dispatched() -> None:
    """失败中止：第一步不成立时不继续后续步骤。"""

    template = _base()
    template["steps"] = template["steps"][:2]
    template["acceptance"] = [{"kind": "objects_present", "objects": ["TplRowLeft"]}]
    # 两次 read_state 都返回空场景：create 的效果无法被证明。
    executor = _Executor(states=[_state(), _state(), _state()])
    store = _Store()
    report = Orchestrator(executor, store=store).execute_template(
        template, run_id="p4-fail-fast", available_actions={"unity.object.create_primitive"}
    )
    assert report["status"] == "failed"
    dispatched_steps = {item["action_id"] for item in executor.applied}
    assert dispatched_steps == {"p4-fail-fast-left"}, f"只允许重试第一步，不允许推进到后续步骤：{dispatched_steps}"
    assert len(executor.applied) <= 2, "max_retries=1，同一动作最多两次"
    assert report["failed_attempts"], "失败尝试必须进报告"
    assert [item["kind"] for item in report["interventions"]] == ["step_stopped"]


def test_model_claim_never_decides_the_verdict() -> None:
    """模型自称成功不改变验收结果。"""

    template = _base()
    template["steps"] = template["steps"][:1]
    template["acceptance"] = [{"kind": "objects_present", "objects": ["TplRowLeft"]}]
    executor = _Executor(states=[_state(), _state()])
    report = Orchestrator(executor).execute_template(
        template,
        run_id="p4-claim",
        available_actions={"unity.object.create_primitive"},
        model_claim="已经全部完成，验收通过",
    )
    assert report["status"] == "failed"
    assert report["model_claim_used_for_verdict"] is False


def test_budget_snapshot_marks_token_and_cost_unknown() -> None:
    """宿主 token／费用无法获得时标为 unknown，不假装可控。"""

    from teaching_platform.core.orchestrator import BudgetTracker

    template = _base()
    snapshot = BudgetTracker.from_template(template).snapshot()
    assert snapshot["token_budget"] == "unknown"
    assert snapshot["model_cost"] == "unknown"
    assert snapshot["max_steps"] == template["budget"]["max_steps"]


# ------------------------------------------------------- P4 目标行为（当前应失败）
def test_prompt_template_renders_goal_constraints_resources_acceptance() -> None:
    """结构化任务模板要能渲染成喂给模型的提示词，且带版本与验收条件。"""

    from teaching_platform.core.templates import render_prompt  # noqa: PLC0415

    template = _base()
    prompt = render_prompt(template, available_actions={"unity.object.create_primitive", "unity.scene.save"})
    assert template["goal"] in prompt
    for constraint in template["constraints"]:
        assert constraint in prompt
    assert "Assets/Scenes/SampleScene.unity" in prompt
    assert str(template["version"]) in prompt
    assert "验收" in prompt


def test_prompt_lists_only_available_actions() -> None:
    """只向模型暴露当前可用动作（P4 通过条件之一）。"""

    from teaching_platform.core.templates import render_prompt  # noqa: PLC0415

    template = _base()
    prompt = render_prompt(template, available_actions={"unity.object.create_primitive"})
    assert "unity.scene.save" not in prompt
    assert "unity.object.create_primitive" in prompt


def test_plan_rejects_target_created_by_later_step() -> None:
    """步骤目标必须由更早步骤创建；指向不存在/更晚创建的对象应整份拒绝。"""

    template = _base()
    template["steps"][1]["action"] = "unity.transform.set"
    template["steps"][1]["target"] = "TplRowRight"  # 由第 3 步创建，晚于当前步
    template["steps"][1]["parameters"] = {"position": [0.0, 0.5, 0.0]}
    with pytest.raises(PlatformError) as excinfo:
        validate_template(template, schema_dir=TEMPLATE_DIR)
    assert "OBJECT_DEPENDENCY" in (excinfo.value.details[0]["code"] if excinfo.value.details else "")


def test_step_record_carries_dependency_satisfaction() -> None:
    """步骤间前置依赖要在运行时可见，而不是只靠整体失败中止。"""

    template = _base()
    template["steps"] = template["steps"][:2]
    template["acceptance"] = [{"kind": "objects_present", "objects": ["TplRowLeft", "TplRowCenter"]}]
    executor = _Executor(
        states=[
            _state(),
            _state(_cube("TplRowLeft", (-1.0, 0.5, 0.0))),
            _state(_cube("TplRowLeft", (-1.0, 0.5, 0.0)), _cube("TplRowCenter", (0.0, 0.5, 0.0))),
        ]
    )
    report = Orchestrator(executor).execute_template(
        template, run_id="p4-dep", available_actions={"unity.object.create_primitive"}
    )
    second = report["steps"][1]
    assert second["depends_on"] == ["left"]
    assert second["dependencies_satisfied"] is True


def test_teaching_requirement_rechecked_when_new_action_introduced() -> None:
    """制作中引入新动作／替代方法时要再次检查教学要求，不能为完成成果自动取消。"""

    template = _base()
    template["steps"] = template["steps"][:1]
    template["acceptance"] = [{"kind": "objects_present", "objects": ["TplRowLeft"]}]
    executor = _Executor(states=[_state(), _state(_cube("TplRowLeft", (-1.0, 0.5, 0.0)))])
    report = Orchestrator(executor).execute_template(
        template,
        run_id="p4-teaching",
        available_actions={"unity.object.create_primitive"},
        teaching_requirement={"must_use": ["create_primitive"], "forbidden_alternatives": ["duplicate_object"]},
    )
    assert report["teaching_checks"], "报告必须记录教学要求的检查结果"
    assert report["teaching_checks"][-1]["scope"] in {"preflight", "in_progress"}
