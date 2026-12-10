from __future__ import annotations

import json

import pytest

from teaching_platform.core.errors import PlatformError
from teaching_platform.core.templates import load_template, validate_template
from teaching_platform.teaching import case_source

SCENE = "Assets/Scenes/SampleScene.unity"


def _object(name, *, primitive="cube", position=(0, 0, 0), rotation=None, scale=None, parent="", material=None,
            components=("Transform",)):
    item = {
        "name": name,
        "global_id": f"gid:{name}",
        "position": list(position),
        "components": list(components),
        "primitive": primitive,
        "active": True,
    }
    if rotation is not None:
        item["rotation_euler"] = list(rotation)
    if scale is not None:
        item["scale"] = list(scale)
    if parent:
        item["parent"] = parent
    if material:
        item["material"] = {"name": material}
    return item


def _state(*objects, scene=SCENE):
    return {"objects": [dict(item) for item in objects], "active_scene": scene, "is_dirty": False}


def _reader(state):
    def read():
        return dict(state)

    return read


def test_capture_case_normalises_the_scene_and_names_it_by_digest():
    snapshot = case_source.capture_case(
        _reader(_state(_object("Cube", rotation=(0, 45, 0), scale=(1.5, 1, 0.5)))),
        captured_at="2026-11-15T10:00:00+08:00",
    )

    assert snapshot.case_id.startswith("case-")
    assert snapshot.scene_path == SCENE
    assert snapshot.digest
    assert [item["name"] for item in snapshot.objects] == ["Cube"]
    assert snapshot.objects[0]["rotation_euler"] == [0.0, 45.0, 0.0]
    assert snapshot.objects[0]["scale"] == [1.5, 1.0, 0.5]
    assert snapshot.as_dict()["object_count"] == 1


def test_capture_case_refuses_an_empty_scene():
    with pytest.raises(PlatformError) as error:
        case_source.capture_case(_reader(_state()))

    assert error.value.code == "PRECONDITION_FAILED"
    assert error.value.details[0]["code"] == "CASE_EMPTY"


def test_capture_case_refuses_a_reader_that_returns_no_state():
    with pytest.raises(PlatformError) as error:
        case_source.capture_case(lambda: None)  # type: ignore[arg-type,return-value]

    assert error.value.details[0]["code"] == "CASE_STATE_UNAVAILABLE"


def test_plan_from_case_rebuilds_objects_with_rotation_and_scale_in_one_transform():
    snapshot = case_source.capture_case(
        _reader(_state(_object("Cube", rotation=(0, 45, 0), scale=(1.5, 1, 0.5))))
    )

    plan = case_source.plan_from_case(snapshot)

    kinds = [action["action"] for action in plan["actions"]]
    assert kinds == ["unity.object.create_primitive", "unity.transform.set"]
    create, transform = plan["actions"]
    assert create["parameters"]["primitive"] == "cube"
    assert create["parameters"]["name"] == "Cube"
    assert "position" not in transform["parameters"]
    assert transform["parameters"]["rotation_euler"] == [0.0, 45.0, 0.0]
    assert transform["parameters"]["scale"] == [1.5, 1.0, 0.5]
    assert transform["parameters"]["space"] == "local"
    assert plan["coverage"]["objects_recreatable"] == 1
    assert plan["expressible"] is True


def test_plan_from_case_only_touches_what_differs_in_the_current_scene():
    snapshot = case_source.capture_case(
        _reader(_state(_object("Cube", position=(1, 2, 3), rotation=(0, 45, 0), material="Blue")))
    )
    current = _state(_object("Cube", position=(1, 2, 3), rotation=(0, 0, 0)))

    plan = case_source.plan_from_case(snapshot, current)

    kinds = [action["action"] for action in plan["actions"]]
    assert "unity.object.create_primitive" not in kinds
    assert kinds.count("unity.transform.set") == 1
    assert "unity.material.set" in kinds
    assert plan["coverage"]["objects_recreatable"] == 0


def test_plan_from_case_names_objects_it_cannot_build_instead_of_pretending():
    snapshot = case_source.capture_case(
        _reader(_state(_object("Robot", primitive="", components=("Transform", "Animator"))))
    )

    plan = case_source.plan_from_case(snapshot)

    assert plan["actions"] == []
    assert any(gap.startswith("missing_object:Robot") for gap in plan["gaps"])
    assert plan["unsupported_objects"] == ["Robot"]
    assert plan["expressible"] is False


def test_case_to_template_passes_the_template_schema_and_chains_steps(tmp_path):
    snapshot = case_source.capture_case(
        _reader(_state(_object("Cube", position=(0, 0.5, 0), rotation=(0, 45, 0))))
    )

    template = case_source.case_to_template(snapshot, template_id="unity.case-demo.v1", title="复刻演示")

    validate_template(template)
    assert template["template_id"] == "unity.case-demo.v1"
    assert template["resources"]["scene"] == SCENE
    assert [step["action"] for step in template["steps"]][-1] == "unity.scene.save"
    assert "depends_on" not in template["steps"][0]
    assert template["steps"][1]["depends_on"] == [template["steps"][0]["step_id"]]
    assert template["budget"]["max_steps"] == len(template["steps"])
    assert template["acceptance"][0]["kind"] == "objects_present"

    path = tmp_path / "case.json"
    path.write_text(json.dumps(template, ensure_ascii=False), encoding="utf-8")
    reloaded = load_template(path)

    assert reloaded["template_id"] == "unity.case-demo.v1"


def test_case_to_template_refuses_a_case_with_no_actionable_step():
    snapshot = case_source.capture_case(_reader(_state(_object("Robot", primitive=""))))

    with pytest.raises(PlatformError) as error:
        case_source.case_to_template(snapshot)

    assert error.value.code == "PRECONDITION_FAILED"
    assert error.value.details[0]["code"] == "CASE_NO_ACTIONS"


def test_case_to_template_refuses_an_invalid_template_id():
    snapshot = case_source.capture_case(_reader(_state(_object("Cube"))))

    with pytest.raises(PlatformError) as error:
        case_source.case_to_template(snapshot, template_id="Case Demo")

    assert error.value.details[0]["code"] == "TEMPLATE_ID_INVALID"


def test_case_to_template_requires_a_saved_scene():
    snapshot = case_source.capture_case(_reader(_state(_object("Cube"), scene="")))

    with pytest.raises(PlatformError) as error:
        case_source.case_to_template(snapshot)

    assert error.value.details[0]["code"] == "CASE_SCENE_UNSAVED"


def test_describe_case_reports_coverage_without_claiming_success():
    snapshot = case_source.capture_case(
        _reader(_state(_object("Cube", position=(0, 0.5, 0)), _object("Robot", primitive="")))
    )

    summary = case_source.describe_case(snapshot)

    assert summary["object_count"] == 2
    assert summary["plan"]["expressible"] is False
    assert summary["plan"]["coverage"]["objects_unsupported"] == 1
    assert "missing_object:Robot:primitive_unknown" in summary["plan"]["gaps"]
