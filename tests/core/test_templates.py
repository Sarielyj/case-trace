from __future__ import annotations

import json
from pathlib import Path

import pytest

from teaching_platform.core.errors import PlatformError
FAILURE_PROBE = "unity.failure_probe.v1"

from teaching_platform.core.templates import (
    acceptance_passed,
    budget_of,
    check_action_availability,
    evaluate_acceptance,
    load_template,
    load_templates,
    render_plan,
    template_actions,
    template_dir,
    validate_template,
)

BUNDLE_ROOT = Path(__file__).resolve().parents[2]


def _template(**overrides):
    base = {
        "template_id": "test.sample.v1",
        "version": 1,
        "app_family": "unity",
        "title": "样例任务",
        "goal": "把一个方块移动到指定位置",
        "constraints": ["只使用白名单动作"],
        "resources": {"scene": "Assets/Scenes/SampleScene.unity"},
        "acceptance": [{"kind": "objects_present", "objects": ["Cube"]}],
        "budget": {"max_steps": 3, "max_tool_calls": 20, "max_retries": 1, "max_seconds": 30},
        "steps": [
            {
                "step_id": "move",
                "action": "unity.transform.set",
                "target": "Cube",
                "parameters": {"position": [1, 2, 3]},
            }
        ],
    }
    base.update(overrides)
    return base


def _state(*objects, is_dirty=False):
    return {
        "active_scene": "Assets/Scenes/SampleScene.unity",
        "is_dirty": is_dirty,
        "objects": [dict(item) for item in objects],
    }


def test_template_dir_points_at_bundle_templates():
    assert template_dir(BUNDLE_ROOT) == BUNDLE_ROOT / "templates" / "unity"


def test_bundled_templates_all_load_and_render():
    templates = load_templates(template_dir(BUNDLE_ROOT))

    assert [item["template_id"] for item in templates] == sorted(item["template_id"] for item in templates)
    # 三份正向样例 + 一份负向失败夹具。
    assert len(templates) == 4
    assert [item["template_id"] for item in templates if item["template_id"] != FAILURE_PROBE] == [
        "unity.recover_after_unknown.v1",
        "unity.rename_and_component.v1",
        "unity.three_cube_row.v1",
    ]
    for template in templates:
        plan = render_plan(template)
        assert plan
        assert [step["step_id"] for step in plan] == [step["step_id"] for step in template["steps"]]
        assert template_actions(template) <= {
            "unity.object.create_primitive",
            "unity.object.rename",
            "unity.transform.set",
            "unity.component.add",
            "unity.scene.save",
            "unity.scene.reopen",
        }


def test_bundled_template_budgets_are_positive():
    for template in load_templates(template_dir(BUNDLE_ROOT)):
        budget = budget_of(template)
        assert budget["max_steps"] >= 1
        assert budget["max_tool_calls"] >= 1
        assert budget["max_seconds"] > 0


def test_valid_template_is_accepted():
    assert validate_template(_template())["template_id"] == "test.sample.v1"


def test_unknown_action_is_rejected_by_schema():
    template = _template(steps=[{"step_id": "move", "action": "unity.not.exists"}])

    with pytest.raises(PlatformError) as excinfo:
        validate_template(template)

    assert excinfo.value.code == "INVALID_ARGUMENT"
    assert "steps/0/action" in excinfo.value.message


def test_missing_budget_is_rejected():
    template = _template()
    del template["budget"]

    with pytest.raises(PlatformError) as excinfo:
        validate_template(template)

    assert excinfo.value.code == "INVALID_ARGUMENT"
    assert "budget" in excinfo.value.message


def test_duplicate_step_ids_are_rejected():
    steps = [
        {"step_id": "move", "action": "unity.transform.set", "target": "Cube"},
        {"step_id": "move", "action": "unity.scene.save"},
    ]

    with pytest.raises(PlatformError) as excinfo:
        validate_template(_template(steps=steps))

    assert excinfo.value.code == "INVALID_ARGUMENT"
    assert "重复步骤" in excinfo.value.message


def test_unknown_dependency_is_rejected():
    steps = [{"step_id": "move", "action": "unity.transform.set", "target": "Cube", "depends_on": ["ghost"]}]

    with pytest.raises(PlatformError) as excinfo:
        validate_template(_template(steps=steps))

    assert excinfo.value.code == "INVALID_ARGUMENT"
    assert "未知步骤" in excinfo.value.message


def test_out_of_order_dependency_is_rejected():
    steps = [
        {"step_id": "first", "action": "unity.transform.set", "target": "Cube", "depends_on": ["second"]},
        {"step_id": "second", "action": "unity.scene.save"},
    ]

    with pytest.raises(PlatformError) as excinfo:
        validate_template(_template(steps=steps))

    assert excinfo.value.code == "INVALID_ARGUMENT"
    assert "之后的步骤" in excinfo.value.message


def test_load_template_rejects_broken_json(tmp_path):
    path = tmp_path / "broken.json"
    path.write_text("{not json", encoding="utf-8")

    with pytest.raises(PlatformError) as excinfo:
        load_template(path, schema_dir=template_dir(BUNDLE_ROOT))

    assert excinfo.value.code == "INVALID_ARGUMENT"
    assert "不是合法 JSON" in excinfo.value.message


def test_load_template_reads_a_real_file(tmp_path):
    path = tmp_path / "sample.json"
    path.write_text(json.dumps(_template(), ensure_ascii=False), encoding="utf-8")

    template = load_template(path, schema_dir=template_dir(BUNDLE_ROOT))

    assert template["steps"][0]["action"] == "unity.transform.set"


def test_check_action_availability_rejects_missing_actions():
    template = _template(
        steps=[
            {"step_id": "create", "action": "unity.object.create_primitive"},
            {"step_id": "save", "action": "unity.scene.save"},
        ]
    )

    with pytest.raises(PlatformError) as excinfo:
        check_action_availability(template, ["unity.scene.save"])

    assert excinfo.value.code == "UNSUPPORTED_CAPABILITY"
    assert [item["message"] for item in excinfo.value.details] == ["unity.object.create_primitive"]


def test_check_action_availability_accepts_a_superset():
    check_action_availability(_template(), {"unity.transform.set", "unity.scene.save"})


def test_evaluate_acceptance_reports_passing_conditions():
    template = _template(
        acceptance=[
            {"kind": "objects_present", "objects": ["Cube", "Ball"]},
            {"kind": "position", "name": "Cube", "position": [1, 2, 3], "tolerance": 0.01},
            {"kind": "scene_saved"},
        ]
    )
    state = _state(
        {"name": "Cube", "position": [1, 2, 3.004]},
        {"name": "Ball", "position": [0, 0, 0]},
    )

    results = evaluate_acceptance(template, state)

    assert [item["kind"] for item in results] == ["objects_present", "position", "scene_saved"]
    assert all(item["ok"] for item in results)
    assert acceptance_passed(results) is True


def test_evaluate_acceptance_flags_missing_object_and_dirty_scene():
    template = _template(
        acceptance=[
            {"kind": "objects_present", "objects": ["Cube", "Ball"]},
            {"kind": "scene_saved"},
        ]
    )
    state = _state({"name": "Cube", "position": [0, 0, 0]}, is_dirty=True)

    results = evaluate_acceptance(template, state)

    assert results[0]["ok"] is False
    assert "Ball" in results[0]["detail"]
    assert results[1]["ok"] is False
    assert acceptance_passed(results) is False


def test_evaluate_acceptance_flags_position_outside_tolerance():
    template = _template(acceptance=[{"kind": "position", "name": "Cube", "position": [1, 2, 3], "tolerance": 0.01}])
    state = _state({"name": "Cube", "position": [1, 2, 3.5]})

    results = evaluate_acceptance(template, state)

    assert results[0]["ok"] is False
    assert results[0]["observed"] == [1, 2, 3.5]


def test_acceptance_without_conditions_never_passes():
    assert acceptance_passed([]) is False
