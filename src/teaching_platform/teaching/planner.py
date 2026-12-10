"""配方展开与预演前检查（P6 任务②③④的机器可读部分）。

一条配方回答三个问题：
1. 这条可见路径由哪些界面子动作组成（`expand_recipe`）；
2. 现在能不能跑——动作是否可用、参数是否齐全、对象创建顺序与依赖是否成立
   （`precheck_recipe`、`evaluate_preconditions`）；
3. 跑之前要不要冻结——`freeze_recipe` 给出摘要与步骤清单，冻结后按摘要比对。

这里不执行界面动作，也不产生"界面好不好用"的结论。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from ..core.errors import PlatformError
from . import visibility as visibility_module

SCHEMA_FILENAME = "schema.json"
DEFAULT_STEP_ACTIONS: dict[str, tuple[str, ...]] = {
    "unity.object.create_primitive": ("open_panel", "input_value", "submit", "read_back", "show_result"),
    "unity.object.rename": ("select_object", "open_panel", "expand_field", "input_value", "submit", "read_back", "show_result"),
    "unity.transform.set": ("select_object", "open_panel", "expand_field", "input_value", "submit", "read_back", "show_result"),
    "unity.component.add": ("select_object", "open_panel", "submit", "read_back", "show_result"),
    "unity.scene.save": ("open_panel", "submit", "read_back", "show_result"),
    "unity.scene.reopen": ("open_panel", "submit", "read_back", "show_result"),
    "unity.object.delete": ("select_object", "open_panel", "submit", "read_back", "show_result"),
    "unity.hierarchy.reparent": ("select_object", "open_panel", "input_value", "submit", "read_back", "show_result"),
    "unity.material.set": ("select_object", "open_panel", "input_value", "submit", "read_back", "show_result"),
}
GUI_CHANNEL = "gui"


def _error(code: str, message: str, *, detail_code: str, field: str, value: str = "") -> PlatformError:
    return PlatformError(
        code,
        message,
        details=[{"code": detail_code, "field": field, "message": value or message}],
    )


def recipe_dir(bundle_root: str | Path | None = None) -> Path:
    """配方目录。

    默认就是本包内的 ``teaching/recipes``（计划书 1214 把 ``teaching/recipes/`` 列为 P6
    输出物，所以配方跟代码同住，不再散落到仓库根）。给 ``bundle_root`` 时优先用它下面的
    ``src/teaching_platform/teaching/recipes``，找不到再退回 ``<bundle_root>/recipes``。
    """

    default = Path(__file__).resolve().parent / "recipes"
    if bundle_root is None:
        return default
    candidate = Path(bundle_root) / "src" / "teaching_platform" / "teaching" / "recipes"
    return candidate if candidate.is_dir() else Path(bundle_root) / "recipes"


def _load_schema(schema_dir: str | Path | None = None) -> dict[str, Any]:
    base = Path(schema_dir) if schema_dir is not None else recipe_dir()
    path = Path(base) / SCHEMA_FILENAME
    if not path.is_file():
        raise _error("INVALID_ARGUMENT", "缺少配方 schema。", detail_code="RECIPE_SCHEMA_MISSING", field="schema")
    return json.loads(path.read_text(encoding="utf-8"))


def _schema_beside(path: Path) -> Path | None:
    """找配方旁边的 schema：先同目录，再上一级（`recipes/` 与 `recipes/unity/` 两种布局）。"""

    for candidate in (path.parent, path.parent.parent):
        if (candidate / SCHEMA_FILENAME).is_file():
            return candidate
    return None


def validate_recipe(data: Mapping[str, Any], *, schema_dir: str | Path | None = None) -> dict[str, Any]:
    """schema 与语义双重校验；返回规范化后的配方。"""

    from jsonschema import Draft7Validator

    schema = _load_schema(schema_dir)
    errors = sorted(Draft7Validator(schema).iter_errors(data), key=lambda item: list(item.absolute_path))
    if errors:
        first = errors[0]
        location = "/".join(str(part) for part in first.absolute_path) or "<root>"
        raise _error(
            "INVALID_ARGUMENT",
            f"配方不符合 schema：{location}: {first.message}",
            detail_code="RECIPE_SCHEMA",
            field=location or "recipe",
        )

    steps = list(data.get("steps") or [])
    seen: list[str] = []
    for index, step in enumerate(steps):
        step_id = str(step.get("step_id") or "")
        if step_id in seen:
            raise _error(
                "INVALID_ARGUMENT",
                f"配方里有重复步骤 {step_id}。",
                detail_code="RECIPE_DUPLICATE_STEP",
                field=f"steps/{index}/step_id",
                value=step_id,
            )
        seen.append(step_id)

    declared = set(seen)
    resolved: set[str] = set()
    for index, step in enumerate(steps):
        for dependency in step.get("depends_on") or []:
            if dependency not in declared:
                raise _error(
                    "INVALID_ARGUMENT",
                    f"步骤 {step['step_id']} 依赖未知步骤 {dependency}。",
                    detail_code="RECIPE_UNKNOWN_DEPENDENCY",
                    field=f"steps/{index}/depends_on",
                    value=str(dependency),
                )
            if dependency not in resolved:
                raise _error(
                    "INVALID_ARGUMENT",
                    f"步骤 {step['step_id']} 依赖了之后的步骤 {dependency}；配方必须按执行顺序排列。",
                    detail_code="RECIPE_DEPENDENCY_ORDER",
                    field=f"steps/{index}/depends_on",
                    value=str(dependency),
                )
        resolved.add(str(step["step_id"]))

    # 创建与使用同名的顺序：先创建再引用，同一步内允许。
    creators: dict[str, int] = {}
    for index, step in enumerate(steps):
        target = step.get("target")
        if step.get("action") == "unity.object.create_primitive" and isinstance(target, str):
            creators.setdefault(target, index)
    for index, step in enumerate(steps):
        target = step.get("target")
        if not isinstance(target, str) or step.get("action") == "unity.object.create_primitive":
            continue
        creator = creators.get(target)
        if creator is not None and creator > index:
            raise _error(
                "INVALID_ARGUMENT",
                f"步骤 {step['step_id']} 使用了之后才创建的对象 {target}。",
                detail_code="RECIPE_OBJECT_DEPENDENCY",
                field=f"steps/{index}/target",
                value=target,
            )

    # 可见性是**每一步**的声明（计划书 9.6）：缺一项就不能预演。
    for index, step in enumerate(steps):
        declared = step.get("visibility") or {}
        missing = [name for name in visibility_module.VISIBILITY_ITEMS if name not in declared]
        if missing:
            raise _error(
                "INVALID_ARGUMENT",
                f"步骤 {step['step_id']} 缺少可见性声明：" + "、".join(missing),
                detail_code="RECIPE_VISIBILITY_MISSING",
                field=f"steps/{index}/visibility",
                value=missing[0],
            )
    return dict(data)


def load_recipe(path: str | Path, *, schema_dir: str | Path | None = None) -> dict[str, Any]:
    file = Path(path)
    if not file.is_file():
        raise _error("INVALID_ARGUMENT", f"配方文件不存在：{file.name}", detail_code="RECIPE_NOT_FOUND", field="recipe")
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise _error(
            "INVALID_ARGUMENT",
            f"配方不是合法 JSON：{exc.msg}",
            detail_code="RECIPE_NOT_JSON",
            field="recipe",
        ) from exc
    if not isinstance(data, Mapping):
        raise _error("INVALID_ARGUMENT", "配方必须是对象。", detail_code="RECIPE_SCHEMA", field="recipe")
    # 默认用配方自己旁边的 schema：把 schema 写死在包内会让"换了 schema 却照样通过"。
    return validate_recipe(data, schema_dir=schema_dir or _schema_beside(file))


def load_recipes(directory: str | Path | None = None, *, schema_dir: str | Path | None = None) -> list[dict[str, Any]]:
    base = Path(directory) if directory is not None else recipe_dir() / "unity"
    if not base.is_dir():
        return []
    paths = sorted(base.glob("*.json"))
    nested = base / "unity"
    if nested.is_dir():
        paths = sorted(paths + list(nested.glob("*.json")))
    recipes = [
        load_recipe(path, schema_dir=schema_dir)
        for path in paths
        # 配方目录里同时放着 schema.json；它不是配方，按配方读会被 schema 自己拒掉。
        if path.name != SCHEMA_FILENAME
    ]
    return sorted(recipes, key=lambda item: str(item["recipe_id"]))


def find_recipe(recipe_id: str, *, directory: str | Path | None = None) -> dict[str, Any] | None:
    for recipe in load_recipes(directory):
        if recipe.get("recipe_id") == recipe_id:
            return recipe
    return None


def expand_recipe(recipe: Mapping[str, Any]) -> list[dict[str, Any]]:
    """把配方展开成有序的可见子动作（界面路径层）。"""

    expanded: list[dict[str, Any]] = []
    order = 0
    for step in recipe.get("steps") or []:
        action = str(step["action"])
        subactions = tuple(step.get("visible_subactions") or DEFAULT_STEP_ACTIONS.get(action, ()))
        for subaction in subactions:
            order += 1
            expanded.append(
                {
                    "order": order,
                    "step_id": str(step["step_id"]),
                    "action": action,
                    "target": step.get("target"),
                    "subaction": str(subaction),
                    "menu_path": list(step.get("menu_path") or []),
                    "parameters": dict(step.get("parameters") or {}),
                    "channel": GUI_CHANNEL,
                }
            )
    return expanded


def recipe_actions(recipe: Mapping[str, Any]) -> list[str]:
    seen: list[str] = []
    for step in recipe.get("steps") or []:
        action = str(step.get("action"))
        if action not in seen:
            seen.append(action)
    return seen


def precheck_recipe(
    recipe: Mapping[str, Any],
    *,
    available_actions: Iterable[str] | None = None,
    state: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """预演前检查：不支持动作、参数缺口、前置条件、依赖顺序。"""

    actions = recipe_actions(recipe)
    available = set(available_actions) if available_actions is not None else None
    unsupported = sorted(action for action in actions if available is not None and action not in available)

    parameter_problems: list[dict[str, Any]] = []
    for index, step in enumerate(recipe.get("steps") or []):
        action = str(step.get("action"))
        parameters = step.get("parameters") or {}
        if action == "unity.object.create_primitive":
            primitive = str(parameters.get("primitive") or "")
            if primitive not in {"cube", "sphere", "cylinder", "capsule", "plane"}:
                parameter_problems.append(
                    {"step_id": step["step_id"], "field": "primitive", "message": f"不支持的图元 {primitive or '<空>'}"}
                )
        if action == "unity.object.rename" and not str(parameters.get("name") or "").strip():
            parameter_problems.append({"step_id": step["step_id"], "field": "name", "message": "缺少新名字"})
        if action == "unity.component.add":
            component = str(parameters.get("component_type") or "")
            if component not in {"Rigidbody", "BoxCollider", "SphereCollider"}:
                parameter_problems.append(
                    {"step_id": step["step_id"], "field": "component_type", "message": f"不支持的组件 {component or '<空>'}"}
                )
        if action == "unity.transform.set" and not isinstance(parameters.get("position"), list):
            # 旋转与缩放同样可以单独改，所以三者至少要出现一个。
            if not any(isinstance(parameters.get(field), list) for field in ("rotation_euler", "scale")):
                parameter_problems.append(
                    {"step_id": step["step_id"], "field": "position", "message": "缺少位置向量"}
                )
        if action == "unity.object.delete" and not str(step.get("target") or "").strip():
            parameter_problems.append({"step_id": step["step_id"], "field": "target", "message": "缺少要删除的对象"})
        # parent_name 允许是空串：那表示移动回场景根节点，此时必须显式出现这个字段。
        if action == "unity.hierarchy.reparent" and "parent_name" not in parameters:
            parameter_problems.append(
                {"step_id": step["step_id"], "field": "parent_name", "message": "缺少新父节点字段"}
            )
        if action == "unity.material.set" and not str(parameters.get("material") or "").strip():
            parameter_problems.append({"step_id": step["step_id"], "field": "material", "message": "缺少材质名"})
        if action in {"unity.scene.save", "unity.scene.reopen"} and not str(parameters.get("scene_resource_id") or "").strip():
            parameter_problems.append({"step_id": step["step_id"], "field": "scene_resource_id", "message": "缺少场景资源"})
        # 创建动作本来就没有既有对象可指（名字在 parameters.name 里），不能按"缺目标"报错。
        if (
            index == 0
            and not step.get("target")
            and action
            not in {"unity.scene.save", "unity.scene.reopen", "unity.object.create_primitive"}
        ):
            parameter_problems.append({"step_id": step["step_id"], "field": "target", "message": "缺少目标对象"})

    preconditions = evaluate_preconditions(recipe, state) if state is not None else []
    unmet = [item for item in preconditions if not item["ok"]]
    ok = not unsupported and not parameter_problems and not unmet
    return {
        "recipe_id": recipe.get("recipe_id"),
        "recipe_version": recipe.get("version"),
        "ok": ok,
        "unsupported_actions": unsupported,
        "parameter_problems": parameter_problems,
        "preconditions": preconditions,
        "unmet_preconditions": [item["id"] for item in unmet],
        "actions": actions,
        "visibility_items": sorted(
            {
                item.name
                for step in recipe.get("steps") or []
                for item in visibility_module.recipe_items(step)
                if item.required
            }
        ),
        "compatible": dict(recipe.get("compatible") or {}),
        "verified_by": dict(recipe.get("verified_by") or {"kind": "not_verified"}),
    }


def _state_objects(state: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    objects = state.get("objects")
    if isinstance(objects, list):
        return {str(item.get("name")): item for item in objects if isinstance(item, Mapping) and item.get("name")}
    others = state.get("others")
    if isinstance(others, Mapping):
        return {str(name): {"name": name} for name in others}
    return {}


def evaluate_preconditions(recipe: Mapping[str, Any], state: Mapping[str, Any]) -> list[dict[str, Any]]:
    """按配方前置条件核对当前状态；不满足的要能说清是哪一条。"""

    names = set(_state_objects(state))
    results: list[dict[str, Any]] = []
    for item in recipe.get("preconditions") or []:
        kind = str(item.get("kind"))
        wanted = [str(value) for value in item.get("objects") or []]
        if kind == "objects_absent":
            present = sorted(name for name in wanted if name in names)
            results.append({"id": item["id"], "kind": kind, "ok": not present, "detail": "已存在：" + "、".join(present) if present else "对象不在场景里"})
        elif kind == "objects_present":
            missing = sorted(name for name in wanted if name not in names)
            results.append({"id": item["id"], "kind": kind, "ok": not missing, "detail": "缺少：" + "、".join(missing) if missing else "对象齐全"})
        elif kind == "scene_saved":
            dirty = state.get("is_dirty")
            results.append({"id": item["id"], "kind": kind, "ok": dirty is False, "detail": "场景已保存" if dirty is False else f"场景未保存（is_dirty={dirty}）"})
        elif kind == "inspector_closed":
            opened = state.get("inspector_open")
            results.append({"id": item["id"], "kind": kind, "ok": opened is False, "detail": "Inspector 已关闭" if opened is False else f"Inspector 状态={opened}"})
        else:
            results.append({"id": item["id"], "kind": kind, "ok": False, "detail": f"未知前置条件 {kind}"})
    return results


def freeze_recipe(recipe: Mapping[str, Any], *, available_actions: Iterable[str] | None = None) -> dict[str, Any]:
    """冻结一条计划：动作不可用或参数不全时拒绝冻结。"""

    report = precheck_recipe(recipe, available_actions=available_actions)
    if report["unsupported_actions"]:
        raise PlatformError(
            "UNSUPPORTED_CAPABILITY",
            "配方里有当前不可用的动作，未开始执行。",
            details=[
                {"code": "RECIPE_ACTION_UNAVAILABLE", "field": "action", "message": action}
                for action in report["unsupported_actions"]
            ],
        )
    if report["parameter_problems"]:
        raise PlatformError(
            "INVALID_ARGUMENT",
            "配方参数不完整，未开始执行。",
            details=[
                {"code": "RECIPE_PARAMETER", "field": item["field"], "message": f"{item['step_id']}: {item['message']}"}
                for item in report["parameter_problems"]
            ],
        )
    steps = expand_recipe(recipe)
    # 可见性现在按步声明（`steps[].visibility`），配方级 `visibility` 是旧位置：
    # 两个位置都进摘要，任何一步的六项被改动都应换摘要。
    declared_visibility = {
        str(step.get("step_id")): dict(step.get("visibility") or {})
        for step in recipe.get("steps") or []
        if isinstance(step, Mapping)
    }
    for step in steps:
        # 冻结计划要自己带着六项：执行期再回查原配方，等于"冻结"只冻了一半。
        step["visibility"] = declared_visibility.get(str(step["step_id"]), {})
    digest = hashlib.sha256(
        json.dumps(
            {
                "recipe_id": recipe.get("recipe_id"),
                "version": recipe.get("version"),
                "steps": steps,
                "visibility": declared_visibility,
                "visibility_legacy": recipe.get("visibility"),
            },
            ensure_ascii=False,
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()
    return {
        "recipe_id": recipe.get("recipe_id"),
        "recipe_version": recipe.get("version"),
        "digest": digest,
        "steps": steps,
        "step_count": len(steps),
        "visibility": declared_visibility,
        "precheck": report,
        "frozen": True,
    }


def plan_matches(frozen: Mapping[str, Any], recipe: Mapping[str, Any]) -> bool:
    """冻结后配方被改动（版本/步骤/可见性）就认为计划过期。"""

    try:
        fresh = freeze_recipe(recipe, available_actions=None)
    except PlatformError:
        return False
    return str(fresh["digest"]) == str(frozen.get("digest"))


def summarize(report: Mapping[str, Any]) -> str:
    if report.get("ok"):
        return f"{report.get('recipe_id')} 预检通过：{len(report.get('actions') or [])} 个动作、前置条件全部满足"
    parts: list[str] = []
    if report.get("unsupported_actions"):
        parts.append("不支持动作：" + "、".join(report["unsupported_actions"]))
    if report.get("parameter_problems"):
        parts.append("参数问题：" + "、".join(item["field"] for item in report["parameter_problems"]))
    if report.get("unmet_preconditions"):
        parts.append("前置未满足：" + "、".join(report["unmet_preconditions"]))
    return "；".join(parts) or "预检未通过"
