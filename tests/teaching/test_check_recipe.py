"""配方预检脚本的回归测试：不连 Unity、不写工程，只验证预检与证据输出。"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

from teaching_platform.teaching import planner

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "check_recipe.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("check_recipe_script", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_collect_freezes_the_builtin_recipe() -> None:
    module = _load_script()

    report = module.collect(root=ROOT)

    assert report["passed"] is True
    assert report["recipe_count"] == 1
    recipe = report["recipes"][0]
    assert recipe["recipe_id"] == "unity.gui.create_and_rename.v1"
    assert recipe["stage"] == "frozen"
    assert len(recipe["digest"]) == 64
    assert recipe["plan_matches"] is True
    assert len(recipe["expanded_steps"]) > recipe["step_count"]
    assert recipe["precheck"]["unsupported_actions"] == []


def test_unsupported_action_is_reported_not_raised() -> None:
    module = _load_script()
    recipe = module.planner.load_recipe(module.planner.recipe_dir(ROOT) / "unity" / "create-and-rename.json")

    entry = module.inspect_recipe(recipe, actions=frozenset({"unity.object.rename"}))

    assert entry["ok"] is False
    assert entry["stage"] == "precheck"
    assert entry["precheck"]["unsupported_actions"], "不支持的动作必须在预演前列出来"


def test_main_writes_the_evidence_file(tmp_path: Path) -> None:
    module = _load_script()

    code = module.main(["--root", str(ROOT), "--out", str(tmp_path / "p6")])

    assert code == 0
    files = sorted((tmp_path / "p6").glob("precheck-*.json"))
    assert len(files) == 1
    payload = json.loads(files[0].read_text(encoding="utf-8"))
    assert payload["passed"] is True
    assert payload["available_actions"], "证据里要写清按哪些动作判的可用性"


def test_empty_recipe_directory_is_not_a_pass(tmp_path: Path) -> None:
    """一份配方都没有时，"全部通过"是真空通过。"""

    module = _load_script()
    empty = tmp_path / "empty"
    empty.mkdir()

    report = module.collect(root=tmp_path, actions=frozenset({"unity.object.rename"}))
    # recipe_dir(tmp_path) 指向不存在的包内目录时同样应为空且不判通过
    assert report["recipe_count"] == 0
    assert report["empty"] is True
    assert report["passed"] is False


def test_broken_recipe_becomes_a_structured_failure(tmp_path: Path) -> None:
    """schema 校验失败发生在加载期：不能让整轮预检崩栈。"""

    module = _load_script()
    recipes = tmp_path / "src" / "teaching_platform" / "teaching" / "recipes"
    (recipes / "unity").mkdir(parents=True)
    schema = (planner.recipe_dir() / "schema.json").read_text(encoding="utf-8")
    (recipes / "schema.json").write_text(schema, encoding="utf-8")
    recipe = json.loads((planner.recipe_dir() / "unity" / "create-and-rename.json").read_text(encoding="utf-8"))
    recipe.pop("title")  # 缺必填字段：加载期就被 schema 拦
    (recipes / "unity" / "broken.json").write_text(json.dumps(recipe, ensure_ascii=False), encoding="utf-8")

    report = module.collect(root=tmp_path, actions=frozenset({"unity.object.rename"}))

    assert report["recipe_count"] == 1
    item = report["recipes"][0]
    assert item["ok"] is False and item["stage"] == "load"
    assert item["error"]["code"] == "INVALID_ARGUMENT"
    assert report["passed"] is False
