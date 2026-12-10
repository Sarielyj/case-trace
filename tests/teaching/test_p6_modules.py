"""P6 教学路径三件套的回归测试：可见性契约、配方预检、来源溯源。

这些用例只验证"能不能判是/否"——不假装已经有界面执行器。判据都指向计划书
P6 的通过标准：不支持的动作要在预演前报告；界面演示的证据不能混入隐藏 API。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from teaching_platform.core.errors import PlatformError
from teaching_platform.evidence.checkpoints import (
    COPY_ORIGINAL,
    copy_project_tree,
    materialise_copies,
)
from teaching_platform.teaching import planner, provenance, visibility


ALL_ITEMS = {
    "entry": {"observed": True, "evidence": [1]},
    "target": {"observed": True, "evidence": [2]},
    "interaction": {"observed": True, "evidence": [3]},
    "commit": {"observed": True, "evidence": [4]},
    "result": {"observed": True, "evidence": [5]},
    "readability": {"observed": True, "evidence": [6]},
}


def _step(**overrides) -> dict:
    """一个带完整可见性声明的步骤；配方级用例再把它包进 ``steps``。"""

    step = {
        "step_id": "create",
        "action": "unity.object.create_primitive",
        "parameters": {"primitive": "cube", "name": "Cube", "position": [0, 0.5, 0]},
        "visibility": {name: {"required": True} for name in visibility.VISIBILITY_ITEMS},
    }
    step.update(overrides)
    return step


def _recipe(**overrides) -> dict:
    recipe = {
        "recipe_id": "unity.gui.demo.v1",
        "version": 1,
        "app_family": "unity",
        "title": "演示配方",
        "purpose": "测试用",
        "compatible": {"unity_version": "2022.3.62f3c1", "ui_language": "zh-CN"},
        "steps": [
            {
                "step_id": "create",
                "action": "unity.object.create_primitive",
                "parameters": {"primitive": "cube", "name": "Cube", "position": [0, 0.5, 0]},
                "visibility": {name: {"required": True} for name in visibility.VISIBILITY_ITEMS},
            }
        ],
    }
    if "visibility" in overrides:
        recipe["steps"][0]["visibility"] = overrides.pop("visibility")
    if "steps" in overrides:
        recipe["steps"] = overrides.pop("steps")
    recipe.update(overrides)
    return recipe


# ------------------------------------------------------------------ 可见性契约


def test_visibility_passes_only_when_all_six_items_have_gui_evidence() -> None:
    report = visibility.assess_visibility(_step(), ALL_ITEMS, channel="gui")

    assert report["passed"] is True
    assert set(report["states"].values()) == {"pass"}
    assert report["gaps"] == []


def test_interaction_from_editor_api_cannot_count_as_visible_click() -> None:
    """后台改值后把数值展示出来，不满足"交互"这一项——这是 P6 通过标准的核心。"""

    report = visibility.assess_visibility(_step(), ALL_ITEMS, channel="editor_api")

    interaction = next(item for item in report["items"] if item["name"] == "interaction")
    assert interaction["state"] == "fail"
    assert "不是真实点击或键入" in interaction["reason"]
    assert report["passed"] is False


def test_missing_observation_is_not_evaluated_not_pass() -> None:
    observations = dict(ALL_ITEMS)
    observations.pop("commit")

    report = visibility.assess_visibility(_step(), observations, channel="gui")

    assert report["states"]["commit"] == "not_evaluated"
    assert report["passed"] is False
    assert "visibility:commit:not_evaluated" in report["gaps"]


def test_item_declared_not_applicable_without_reason_is_treated_as_required() -> None:
    """只写 ``required: false`` 不给理由，等于想事后删项：按必需处理（缺观测即未评估）。"""

    recipe = _recipe(
        visibility={
            name: ({"required": False} if name == "interaction" else {"required": True})
            for name in visibility.VISIBILITY_ITEMS
        }
    )
    observations = {name: value for name, value in ALL_ITEMS.items() if name != "interaction"}
    report = visibility.assess_visibility(recipe, observations, channel="gui")

    interaction = next(item for item in report["items"] if item["name"] == "interaction")
    assert interaction["state"] == "not_evaluated"
    assert report["declared_not_applicable"] == {}
    assert report["passed"] is False


def test_declared_not_applicable_with_reason_is_reported_separately() -> None:
    step = _step(
        visibility={
            name: (
                {"required": False, "not_applicable_reason": "保存动作没有单独的交互字段"}
                if name == "interaction"
                else {"required": True}
            )
            for name in visibility.VISIBILITY_ITEMS
        }
    )
    observations = {name: value for name, value in ALL_ITEMS.items() if name != "interaction"}

    report = visibility.assess_visibility(step, observations, channel="gui")

    # 四态里没有"不适用"：声明豁免的项记成"本轮未评估"，理由单独可查；
    # 因为豁免是配方事先声明的，它不阻断整步通过，但也不能被当成"通过"。
    assert report["states"]["interaction"] == "not_evaluated"
    assert report["states"]["interaction"] in visibility.VISIBILITY_STATES
    assert report["passed"] is True
    assert report["gaps"] == []
    assert report["declared_not_applicable"]["interaction"].startswith("保存动作")


def test_error_with_manual_review_needs_review_instead_of_fail() -> None:
    observations = dict(ALL_ITEMS)
    observations["result"] = {"observed": False, "error": "截图不可读", "manual_review": True}

    report = visibility.assess_visibility(_step(), observations, channel="gui")

    assert report["states"]["result"] == "needs_review"
    assert report["passed"] is False


# ------------------------------------------------------------------ 配方与预检


def test_builtin_recipe_loads_and_expands_into_visible_subactions() -> None:
    recipe = planner.load_recipe(planner.recipe_dir() / "unity" / "create-and-rename.json")
    steps = planner.expand_recipe(recipe)

    assert recipe["recipe_id"] == "unity.gui.create_and_rename.v1"
    assert len(steps) >= len(recipe["steps"])
    assert all(step["channel"] == "gui" for step in steps)
    # 子动作以配方声明为准：这份配方用 click_menu（需要标定矩形），
    # 与 DEFAULT_STEP_ACTIONS 的 open_panel 不同，展开时必须照配方走。
    expected = list(recipe["steps"][0]["visible_subactions"])
    subactions = [step["subaction"] for step in steps if step["step_id"] == "create"]
    assert subactions == expected
    assert subactions[0] == "click_menu"
    assert recipe["steps"][0]["menu_path"] == ["GameObject", "3D Object", "Cube"]


def test_recipe_without_visibility_block_is_rejected() -> None:
    data = _recipe()
    data["steps"][0].pop("visibility")

    with pytest.raises(PlatformError) as caught:
        planner.validate_recipe(data)

    assert caught.value.code == "INVALID_ARGUMENT"
    codes = [item["code"] for item in caught.value.details]
    assert codes and all(code.startswith("RECIPE_") for code in codes)
    assert "RECIPE_SCHEMA" in codes


def test_recipe_dependency_order_is_enforced() -> None:
    data = _recipe(
        steps=[
            {
                "step_id": "rename",
                "action": "unity.object.rename",
                "target": "Cube",
                "parameters": {"name": "B"},
                "depends_on": ["create"],
                "visibility": {name: {"required": True} for name in visibility.VISIBILITY_ITEMS},
            },
            {
                "step_id": "create",
                "action": "unity.object.create_primitive",
                "parameters": {"primitive": "cube", "name": "Cube"},
                "visibility": {name: {"required": True} for name in visibility.VISIBILITY_ITEMS},
            },
        ]
    )

    with pytest.raises(PlatformError) as caught:
        planner.validate_recipe(data)

    codes = [item["code"] for item in caught.value.details]
    assert "RECIPE_DEPENDENCY_ORDER" in codes


def test_freeze_reports_unavailable_action_before_any_execution() -> None:
    recipe = planner.load_recipe(planner.recipe_dir() / "unity" / "create-and-rename.json")
    available = set(planner.recipe_actions(recipe)) - {"unity.scene.save"}

    with pytest.raises(PlatformError) as caught:
        planner.freeze_recipe(recipe, available_actions=available)

    assert caught.value.code == "UNSUPPORTED_CAPABILITY"
    assert [item["code"] for item in caught.value.details] == ["RECIPE_ACTION_UNAVAILABLE"]
    assert "未开始执行" in caught.value.message


def test_freeze_produces_stable_digest_and_detects_drift() -> None:
    recipe = planner.load_recipe(planner.recipe_dir() / "unity" / "create-and-rename.json")
    frozen = planner.freeze_recipe(recipe, available_actions=planner.recipe_actions(recipe))

    assert frozen["frozen"] is True
    assert planner.plan_matches(frozen, recipe) is True

    drifted = json.loads(json.dumps(recipe, ensure_ascii=False))
    drifted["version"] = 2
    assert planner.plan_matches(frozen, drifted) is False


def test_precheck_reports_unmet_preconditions_and_unsupported_actions() -> None:
    recipe = planner.load_recipe(planner.recipe_dir() / "unity" / "create-and-rename.json")
    state = {
        "is_dirty": True,
        "objects": [
            {"name": "RecipeCube", "path": "RecipeCube", "position": [0, 0, 0]},
            {"name": "Floor", "path": "Floor", "position": [0, 0, 0]},
        ],
    }

    report = planner.precheck_recipe(
        recipe,
        available_actions={"unity.object.rename"},
        state=state,
    )

    assert report["ok"] is False
    assert "unity.scene.save" in report["unsupported_actions"]
    assert "target_absent" in report["unmet_preconditions"]
    assert report["preconditions"], "预检要列出全部前置条件，而不只是没满足的那些"


# ------------------------------------------------------------------ 来源溯源


def _change(sequence: int, channel: str | None, *, action_id: str = "run-1-step") -> dict:
    item = {"sequence": sequence, "kind": "transformed", "object_name": "Cube", "action_id": action_id}
    if channel is not None:
        item["input_channel"] = channel
    return item


def test_gui_only_evidence_has_no_problems() -> None:
    changes = {"entries": [_change(1, "gui"), _change(2, "gui")]}

    assert provenance.gui_only_problems(changes) == []
    provenance.assert_gui_only(changes)  # 不抛异常即通过


def test_hidden_api_change_invalidates_the_whole_segment() -> None:
    changes = {"entries": [_change(1, "gui"), _change(2, "editor_api")]}

    problems = provenance.gui_only_problems(changes)
    assert problems == ["hidden_channel:editor_api@#2"]

    with pytest.raises(PlatformError) as caught:
        provenance.assert_gui_only(changes)

    assert caught.value.code == "EVIDENCE_GAP"
    assert caught.value.details[0]["code"] == "INPUT_CHANNEL_NOT_GUI"
    assert "不能当作界面演示" in caught.value.message


def test_missing_channel_is_unknown_not_gui() -> None:
    changes = {"entries": [_change(3, None)]}

    assert provenance.gui_only_problems(changes) == ["unknown_channel@#3"]
    assert provenance.gui_only_problems(changes, allow_unknown=True) == []


def test_effective_channel_follows_the_evidence_not_the_declaration() -> None:
    """声明 gui、证据里是 API：以证据为准，否则声明就能把交互项混过去。"""

    declared_gui_but_api = {"windows": [{"action_id": "w", "input_channel": "editor_api"}]}
    assert provenance.effective_channel(declared_gui_but_api, "gui") == "editor_api"

    clean = {"windows": [{"action_id": "w", "input_channel": "gui"}], "entries": [_change(4, "gui")]}
    assert provenance.effective_channel(clean, "gui") == "gui"
    # 没有证据时保留调用方声明，不擅自改成 gui。
    assert provenance.effective_channel({}, "editor_api") == "editor_api"


def test_window_channels_uses_the_input_channel_of_the_window() -> None:
    """记录上的通道来自归因窗口；窗口本身也要单独统计，才能看出"这一批由谁发起"。"""

    changes = {
        "entries": [
            {"sequence": 1, "kind": "created", "object_name": "Cube", "action_id": "w", "input_channel": "gui"},
            {"sequence": 2, "kind": "transformed", "object_name": "Cube", "action_id": "w", "input_channel": "script"},
            {"sequence": 3, "kind": "created", "object_name": "Ball", "action_id": "w"},
        ],
        "windows": [
            {"action_id": "w", "target_name": "Cube", "input_channel": "gui"},
            {"action_id": "w2", "target_name": "Ball", "input_channel": "editor_api"},
            {"action_id": "w3", "target_name": "Ball"},
        ],
    }

    assert provenance.channel_counts(changes) == {"gui": 1, "script": 1, "unknown": 1}
    assert provenance.window_channels(changes) == {"gui": 1, "editor_api": 1, "unknown": 1}
    assert provenance.missing_channel_sequences(changes) == [3]
    assert provenance.hidden_channel_sequences(changes) == [2]


# ------------------------------------------------------------------ 工程副本


def _fake_project(root: Path) -> Path:
    (root / "Assets" / "Scenes").mkdir(parents=True)
    (root / "Assets" / "Scenes" / "SampleScene.unity").write_text("scene", encoding="utf-8")
    (root / "Assets" / "Script.cs").write_text("class S {}", encoding="utf-8")
    (root / "Packages").mkdir()
    (root / "Packages" / "manifest.json").write_text("{}", encoding="utf-8")
    (root / "ProjectSettings").mkdir()
    (root / "ProjectSettings" / "ProjectVersion.txt").write_text("m_EditorVersion: 2022.3.62f3c1", encoding="utf-8")
    (root / "Library").mkdir()
    (root / "Library" / "junk.bin").write_text("cache", encoding="utf-8")
    (root / "Logs").mkdir()
    (root / "Logs" / "Editor.log").write_text("log", encoding="utf-8")
    return root


def test_copy_project_tree_carries_only_openable_subdirectories(tmp_path: Path) -> None:
    source = _fake_project(tmp_path / "original")
    target = tmp_path / "copies" / "initial"

    result = copy_project_tree(source_root=source, target_root=target)

    assert result["copied"] == ["Assets", "Packages", "ProjectSettings"]
    assert result["missing"] == []
    assert (target / "Assets" / "Scenes" / "SampleScene.unity").is_file()
    assert not (target / "Library").exists(), "缓存目录不能带进副本，否则副本带着上一次的编辑状态"
    assert not (target / "Logs").exists()
    copied_scene = (target / "Assets" / "Scenes" / "SampleScene.unity").read_text(encoding="utf-8")
    assert copied_scene == "scene"
    assert result["file_count"] == len(result["manifest"])


def test_copy_refuses_to_overwrite_a_non_empty_target(tmp_path: Path) -> None:
    source = _fake_project(tmp_path / "original")
    target = tmp_path / "copies" / "initial"
    copy_project_tree(source_root=source, target_root=target)

    with pytest.raises(FileExistsError):
        copy_project_tree(source_root=source, target_root=target)


def test_materialise_copies_rejects_the_original_as_a_target(tmp_path: Path) -> None:
    source = _fake_project(tmp_path / "original")

    with pytest.raises(ValueError):
        materialise_copies(
            original_root=source,
            copies_root=tmp_path / "copies",
            kinds=(COPY_ORIGINAL,),
            overwrite=True,
        )


def test_materialise_copies_creates_initial_and_working(tmp_path: Path) -> None:
    source = _fake_project(tmp_path / "original")

    result = materialise_copies(original_root=source, copies_root=tmp_path / "copies")

    assert set(result["copies"]) == {"initial", "working"}
    for kind in ("initial", "working"):
        assert (tmp_path / "copies" / kind / "Assets" / "Script.cs").is_file()


# --- 复核反馈的回归：摘要要覆盖逐项可见性、来源检查要看动作窗口、副本要与源工程比对


def test_frozen_digest_covers_per_step_visibility() -> None:
    recipe = planner.load_recipe(planner.recipe_dir() / "unity" / "create-and-rename.json")
    before = planner.freeze_recipe(recipe)["digest"]

    changed = json.loads(json.dumps(recipe))
    changed["steps"][0]["visibility"]["entry"] = {"required": False, "not_applicable_reason": "测试用豁免"}
    after = planner.freeze_recipe(changed)["digest"]

    assert before != after, "改动某一步的可见性必须换摘要"


def test_provenance_checks_action_windows_without_matching_records() -> None:
    changes = {
        "entries": [],
        "windows": [{"action_id": "hidden-window", "input_channel": "editor_api"}],
    }

    problems = provenance.gui_only_problems(changes)

    assert "hidden_channel:editor_api@window:hidden-window" in problems


def test_provenance_unknown_window_is_reported_unless_allowed() -> None:
    changes = {"entries": [], "windows": [{"action_id": "mystery", "input_channel": "unknown"}]}

    assert provenance.gui_only_problems(changes) == ["unknown_channel@window:mystery"]
    assert provenance.gui_only_problems(changes, allow_unknown=True) == []


def test_copy_manifest_check_compares_source_and_copy(tmp_path: Path) -> None:
    source = _fake_project(tmp_path / "original")
    (source / "Assets" / "Materials").mkdir()
    (source / "Assets" / "Materials" / "Blue.mat").write_text("mat", encoding="utf-8")
    (source / "Assets" / "Prefabs").mkdir()
    (source / "Assets" / "Prefabs" / "Cube.prefab").write_text("prefab", encoding="utf-8")

    result = copy_project_tree(source_root=source, target_root=tmp_path / "copies" / "initial")

    assert result["manifest_check"]["identical"] is True
    assert "Assets/Materials/Blue.mat" in result["manifest_check"]["changed"] + list(result["manifest"])
    assert result["file_count"] >= 5


def test_copy_reports_external_file_dependencies(tmp_path: Path) -> None:
    source = _fake_project(tmp_path / "original")
    (source / "Packages" / "manifest.json").write_text(
        json.dumps({"dependencies": {"com.coplaydev.unity-mcp": "file:D:/GitHub/MCP/unity-mcp-beta/MCPForUnity"}}),
        encoding="utf-8",
    )

    result = copy_project_tree(source_root=source, target_root=tmp_path / "copies" / "initial")

    assert result["external_file_dependencies"] == [
        "com.coplaydev.unity-mcp=file:D:/GitHub/MCP/unity-mcp-beta/MCPForUnity"
    ]


# --- 第二轮复核（R1/R2/R3/R5）：真空通过、schema 来源、冻结计划带可见性、通道归一


def test_frozen_steps_carry_their_visibility() -> None:
    recipe = planner.load_recipe(planner.recipe_dir() / "unity" / "create-and-rename.json")

    frozen = planner.freeze_recipe(recipe)

    assert frozen["visibility"], "冻结计划要按步给出可见性声明"
    for step in frozen["steps"]:
        assert set(step["visibility"]) == set(visibility.VISIBILITY_ITEMS)
        for name, spec in step["visibility"].items():
            assert isinstance(spec["required"], bool), (step["step_id"], name, spec)
            if not spec["required"]:
                # 声明不适用必须当场给出理由，否则口径会被读回成「漏判」。
                assert str(spec.get("not_applicable_reason") or "").strip(), (
                    step["step_id"],
                    name,
                    spec,
                )


def test_load_recipe_uses_the_schema_beside_it(tmp_path: Path) -> None:
    directory = tmp_path / "recipes"
    (directory / "unity").mkdir(parents=True)
    schema = json.loads((planner.recipe_dir() / "schema.json").read_text(encoding="utf-8"))
    # 旁边这份 schema 故意把标题要求改严：能被读到就会拒绝这份配方。
    schema["properties"]["title"]["minLength"] = 100
    (directory / "schema.json").write_text(json.dumps(schema, ensure_ascii=False), encoding="utf-8")
    recipe = json.loads((planner.recipe_dir() / "unity" / "create-and-rename.json").read_text(encoding="utf-8"))
    target = directory / "unity" / "recipe.json"
    target.write_text(json.dumps(recipe, ensure_ascii=False), encoding="utf-8")

    with pytest.raises(PlatformError) as caught:
        planner.load_recipe(target)

    assert caught.value.code == "INVALID_ARGUMENT"
    assert any(item["code"] == "RECIPE_SCHEMA" for item in caught.value.details)


def test_window_channel_is_normalised_before_judging() -> None:
    changes = {"entries": [], "windows": [{"action_id": "w1", "input_channel": "banana"}]}

    assert provenance.gui_only_problems(changes) == ["unknown_channel@window:w1"]
    assert provenance.quiet_windows(changes) == []


def test_quiet_gui_window_is_listed_for_review() -> None:
    changes = {"entries": [], "windows": [{"action_id": "w2", "input_channel": "gui"}]}

    assert provenance.gui_only_problems(changes) == []
    assert provenance.quiet_windows(changes) == ["w2"]
    assert provenance.summarize(changes)["quiet_windows"] == ["w2"]
