"""P4 反例集：四类护栏的最小反例（先红后绿）。

覆盖：
1. `render_prompt` 只列可用动作（含 available_actions 为空集的边界）。
2. `check_action_availability` 整份拒绝，且拒绝发生在任何派发之前。
3. `teaching_requirement` 的 `must_use` / `forbidden_alternatives` 两类违规。
4. 预算触顶（`seconds` / `steps` / `tool_calls`）必须 `paused` 而不是继续跑。

约定见 `docs/02-接口与验证/P4反例覆盖_2026-11-14.md`。
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, Callable

import pytest

from teaching_platform.core.errors import PlatformError
from teaching_platform.core.orchestrator import Orchestrator
from teaching_platform.core.templates import check_action_availability, render_prompt, template_actions

TEMPLATE_DIR = Path(__file__).resolve().parents[2] / "templates" / "unity"
ROW_TEMPLATE = TEMPLATE_DIR / "three-cube-row.json"
RENAME_TEMPLATE = TEMPLATE_DIR / "rename-and-component.json"


# --------------------------------------------------------------------------- 夹具
class _Store:
    def __init__(self) -> None:
        self.records: list[tuple[str, str, dict[str, Any]]] = []

    def append(self, action_id: str, stage: str, payload: dict[str, Any]) -> None:
        self.records.append((action_id, stage, payload))


class _Executor:
    """会真正推进场景状态的假执行器：读回状态能证明每一步的效果。

    只有这样，编排器的 fail-fast 才不会提前吞掉后面的预算门。
    """

    def __init__(self, *, objects: list[dict[str, Any]] | None = None, on_apply: Callable[[], None] | None = None) -> None:
        self.objects: dict[str, dict[str, Any]] = {item["name"]: copy.deepcopy(item) for item in (objects or [])}
        self.is_dirty = False
        self.applied: list[str] = []
        self.read_calls = 0
        self.sequence = 0
        self.on_apply = on_apply

    # ---- 观测
    def read_state(self) -> dict[str, Any]:
        self.read_calls += 1
        return {"active_scene": "Assets/Scenes/SampleScene.unity", "is_dirty": self.is_dirty, "objects": [copy.deepcopy(v) for v in self.objects.values()]}

    def collect_changes(self, after_sequence: int) -> dict[str, Any]:
        self.sequence += 1
        return {"entries": [], "last_sequence": self.sequence, "dropped": 0, "epoch": 1}

    # ---- 动作（与 ActionExecutor 的效果语义对齐）
    def apply(
        self,
        action: str,
        *,
        target_name: str | None,
        parameters: dict[str, Any],
        action_id: str,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        self.applied.append(action)
        if self.on_apply is not None:
            self.on_apply()
        if action == "unity.object.create_primitive":
            name = str(parameters.get("name") or "")
            self.objects[name] = {
                "name": name,
                "position": list(parameters.get("position") or [0.0, 0.0, 0.0]),
                "primitive": parameters.get("primitive", "cube"),
                "components": ["Transform"],
            }
            self.is_dirty = True
        elif action == "unity.object.rename":
            new_name = str(parameters.get("name") or "")
            item = self.objects.pop(str(target_name))
            item["name"] = new_name
            self.objects[new_name] = item
            self.is_dirty = True
        elif action == "unity.transform.set":
            self.objects[str(target_name)]["position"] = list(parameters.get("position") or [0.0, 0.0, 0.0])
            self.is_dirty = True
        elif action == "unity.component.add":
            components = self.objects[str(target_name)]["components"]
            component = parameters.get("component_type", "Rigidbody")
            if component not in components:
                components.append(component)
            self.is_dirty = True
        elif action == "unity.scene.save":
            self.is_dirty = False
        return {"success": True, "action_id": action_id, "action": action}


def _cube(name: str, position: list[float] | None = None) -> dict[str, Any]:
    return {"name": name, "position": position or [0.0, 0.0, 0.0], "primitive": "cube", "components": ["Transform"]}


def _load(path: Path) -> dict[str, Any]:
    return copy.deepcopy(json.loads(path.read_text(encoding="utf-8")))


def _all_actions(template: dict[str, Any]) -> set[str]:
    return set(template_actions(template))


# ---------------------------------------------------------------- 1. 提示词只列可用动作
def test_prompt_never_mentions_unavailable_actions() -> None:
    """可用集合只含 create 时，提示词里不得出现 rename/transform/save 任何字样。"""

    template = _load(ROW_TEMPLATE)
    allowed = {"unity.object.create_primitive"}
    prompt = render_prompt(template, available_actions=allowed)

    assert "unity.object.create_primitive" in prompt
    for action in sorted(_all_actions(template) - allowed):
        assert action not in prompt, f"不可用动作泄漏进提示词：{action}"

    section = prompt.split("可用动作：", 1)[1].split("验收条件：", 1)[0]
    bullets = [line for line in section.splitlines() if line.strip().startswith("- ")]
    assert len(bullets) == 1, f"可用动作小节只应有 1 条，实际 {bullets}"


def test_prompt_with_empty_available_set_lists_no_action() -> None:
    """空集是显式“什么都不许”，不能被当成 None（None 表示照模板全列）。"""

    template = _load(ROW_TEMPLATE)
    prompt = render_prompt(template, available_actions=set())
    for action in sorted(_all_actions(template)):
        assert action not in prompt
    section = prompt.split("可用动作：", 1)[1].split("验收条件：", 1)[0]
    assert not [line for line in section.splitlines() if line.strip().startswith("- ")]


# ------------------------------------------------------- 2. 可用性检查：整份拒绝且不派发
def test_availability_rejection_lists_every_missing_action() -> None:
    template = _load(ROW_TEMPLATE)
    allowed = {"unity.object.create_primitive"}
    missing = _all_actions(template) - allowed

    with pytest.raises(PlatformError) as excinfo:
        check_action_availability(template, allowed)

    error = excinfo.value
    assert error.code == "UNSUPPORTED_CAPABILITY"
    codes = {item["code"] for item in error.details}
    assert codes == {"TEMPLATE_ACTION_UNAVAILABLE"}
    reported = {item["message"] for item in error.details}
    assert reported == missing, f"每个缺失动作都要单独列出：{reported} vs {missing}"
    assert "未开始执行" in error.message


def test_availability_rejection_happens_before_any_dispatch() -> None:
    """整份拒绝必须发生在读状态与派发之前——否则会出现“拒了一半”。"""

    template = _load(ROW_TEMPLATE)
    executor = _Executor()
    with pytest.raises(PlatformError) as excinfo:
        Orchestrator(executor).execute_template(
            template, run_id="p4-avail", available_actions={"unity.object.create_primitive"}
        )
    assert excinfo.value.code == "UNSUPPORTED_CAPABILITY"
    assert executor.applied == [], "拒绝时不允许派发任何动作"
    assert executor.read_calls == 0, "拒绝时不允许先读状态"


# ------------------------------------------------- 3. 教学要求：must_use / forbidden
def test_teaching_must_use_violation_fails_at_preflight() -> None:
    """模板里的动作不全在 must_use 内 → 制作前即失败，一步都不派发。"""

    template = _load(ROW_TEMPLATE)
    executor = _Executor()
    report = Orchestrator(executor).execute_template(
        template,
        run_id="p4-teach-must",
        available_actions=_all_actions(template),
        teaching_requirement={"must_use": ["unity.object.create_primitive"]},
    )

    assert report["status"] == "failed"
    assert report["steps"] == []
    assert [item["kind"] for item in report["interventions"]] == ["teaching_violation"]
    assert report["interventions"][0]["step_id"] == ""
    assert report["teaching_checks"][0]["scope"] == "preflight"
    assert report["teaching_checks"][0]["ok"] is False
    assert executor.applied == [], "教学要求不满足时不得开始制作"


def test_teaching_forbidden_alternative_rejects_whole_template() -> None:
    """禁用替代做法在预检阶段整份拒绝：一步都不派发，且不进入步骤级检查。

    注：本用例同时记录了  的步骤级 teaching 守卫对当前两类要求
    （must_use 只在 preflight 核对、forbidden 在 preflight 已覆盖全量动作）均不可达，
    属冗余分支，见 docs/02-接口与验证/P4反例覆盖_2026-11-14.md 的发现 F-2。
    """

    template = _load(RENAME_TEMPLATE)
    actions = _all_actions(template)
    assert "unity.transform.set" in actions, "该模板应包含 transform.set，否则本用例失去意义"

    executor = _Executor(objects=[_cube("TplBody")])
    report = Orchestrator(executor).execute_template(
        template,
        run_id="p4-teach-forbidden",
        available_actions=actions,
        teaching_requirement={"forbidden_alternatives": ["unity.transform.set"]},
    )

    assert report["status"] == "failed"
    assert executor.applied == [], "被禁止的动作不得真正派发"
    assert report["steps"] == []
    violations = [item for item in report["interventions"] if item["kind"] == "teaching_violation"]
    assert len(violations) == 1
    assert violations[0]["step_id"] == "", "预检拒绝归属整份模板，不是某一步"
    assert "unity.transform.set" in violations[0]["detail"]
    assert [item["scope"] for item in report["teaching_checks"]] == ["preflight"], (
        "预检已拒绝，不应再产生步骤级检查记录（说明步骤级守卫未被执行）"
    )


# --------------------------------------------------------------- 4. 预算触顶必须 paused
def test_budget_seconds_exhausted_pauses_before_second_step() -> None:
    template = _load(ROW_TEMPLATE)
    template["budget"]["max_seconds"] = 1.0
    advanced = {"done": False}

    def _tick() -> float:
        return 100.0 if advanced["done"] else 0.0

    def _advance() -> None:
        advanced["done"] = True

    executor = _Executor(on_apply=_advance)
    report = Orchestrator(executor, clock=_tick).execute_template(
        template, run_id="p4-budget-seconds", available_actions=_all_actions(template)
    )

    assert report["status"] == "paused"
    assert report["interventions"][0]["kind"] == "budget_stop"
    assert report["interventions"][0]["detail"] == "seconds"
    assert 0 < len(executor.applied) < len(template["steps"]), "首步应已执行，第二步前必须停下"


def test_budget_steps_exhausted_pauses_with_remaining_steps_unrun() -> None:
    template = _load(ROW_TEMPLATE)
    template["budget"]["max_steps"] = 1
    executor = _Executor()
    report = Orchestrator(executor).execute_template(
        template, run_id="p4-budget-steps", available_actions=_all_actions(template)
    )

    assert report["status"] == "paused"
    assert report["interventions"][0]["detail"] == "steps"
    assert report["budget"]["steps_used"] == 1
    assert len(executor.applied) == 1


def test_budget_tool_calls_exhausted_pauses_without_partial_step() -> None:
    template = _load(ROW_TEMPLATE)
    template["budget"]["max_tool_calls"] = 4  # 初始读 1 次 + 首步 3 次
    executor = _Executor()
    report = Orchestrator(executor).execute_template(
        template, run_id="p4-budget-tools", available_actions=_all_actions(template)
    )

    assert report["status"] == "paused"
    assert report["interventions"][0]["detail"] == "tool_calls"
    assert len(executor.applied) <= 1, "工具调用预算只够首步，不得推进第二步"
