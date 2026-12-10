from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable, Mapping

from jsonschema import Draft7Validator

POSITION_TOLERANCE = 0.01
BUDGET_KEYS = ("max_steps", "max_tool_calls", "max_retries", "max_seconds")
SCHEMA_FILENAME = "template.schema.json"
ACCEPTANCE_LABELS = {
    "objects_present": "对象齐全",
    "position": "位置",
    "scene_saved": "场景已保存",
}


def _platform_error(
    code: str,
    message: str,
    *,
    details: list[dict[str, Any]] | None = None,
) -> Exception:
    from .errors import PlatformError

    return PlatformError(code, message, details=details, side_effect_state="not_started")


def template_dir(bundle_root: str | Path | None = None) -> Path:
    if bundle_root is not None:
        return Path(bundle_root) / "templates" / "unity"
    return Path(__file__).resolve().parents[3] / "templates" / "unity"


def _schema_path(schema_dir: Path | None) -> Path:
    return (schema_dir or template_dir()) / SCHEMA_FILENAME


def validate_template(data: Mapping[str, Any], *, schema_dir: Path | None = None) -> dict[str, Any]:
    payload = json.loads(json.dumps(dict(data), ensure_ascii=False))
    schema = json.loads(_schema_path(schema_dir).read_text(encoding="utf-8"))
    errors = sorted(Draft7Validator(schema).iter_errors(payload), key=lambda item: list(item.path))
    if errors:
        first = errors[0]
        location = "/".join(str(part) for part in first.path) or "template"
        raise _platform_error(
            "INVALID_ARGUMENT",
            f"{location}: {first.message}",
            details=[{"code": "TEMPLATE_SCHEMA", "field": location, "message": first.message}],
        )
    _validate_steps(payload)
    return payload


def _validate_steps(template: Mapping[str, Any]) -> None:
    steps = list(template.get("steps") or [])
    seen: list[str] = []
    declared = [str(step.get("step_id")) for step in steps]
    for step in steps:
        step_id = str(step.get("step_id"))
        if step_id in seen:
            raise _platform_error(
                "INVALID_ARGUMENT",
                f"步骤 {step_id} 重复步骤定义；模板被整份拒绝。",
                details=[{"code": "TEMPLATE_DUPLICATE_STEP", "field": "steps", "message": step_id}],
            )
        dependencies = [str(item) for item in step.get("depends_on") or []]
        unknown = [item for item in dependencies if item not in declared]
        if unknown:
            raise _platform_error(
                "INVALID_ARGUMENT",
                f"步骤 {step_id} 依赖未知步骤：{', '.join(unknown)}。",
                details=[{"code": "TEMPLATE_UNKNOWN_DEPENDENCY", "field": "steps", "message": item} for item in unknown],
            )
        late = [item for item in dependencies if item not in seen]
        if late:
            raise _platform_error(
                "INVALID_ARGUMENT",
                f"步骤 {step_id} 依赖了之后的步骤：{', '.join(late)}；依赖必须先声明。",
                details=[{"code": "TEMPLATE_DEPENDENCY_ORDER", "field": "steps", "message": item} for item in late],
            )
        seen.append(step_id)
    _validate_object_order(template)


def _created_objects(step: Mapping[str, Any]) -> set[str]:
    if str(step.get("action")) != "unity.object.create_primitive":
        return set()
    parameters = step.get("parameters") or {}
    names = {str(parameters.get("name") or ""), str(step.get("target") or "")}
    return {item for item in names if item}


def _validate_object_order(template: Mapping[str, Any]) -> None:
    steps = list(template.get("steps") or [])
    creators: dict[str, int] = {}
    for index, step in enumerate(steps):
        for name in _created_objects(step):
            creators.setdefault(name, index)
    for index, step in enumerate(steps):
        parameters = step.get("parameters") or {}
        for name in {str(step.get("target") or ""), str(parameters.get("name") or "")}:
            creator = creators.get(name)
            if creator is not None and creator > index:
                raise _platform_error(
                    "INVALID_ARGUMENT",
                    f"步骤 {step.get('step_id')} 使用了更晚步骤 {steps[creator].get('step_id')} 才创建的对象 {name}。",
                    details=[{"code": "OBJECT_DEPENDENCY", "field": "steps", "message": name}],
                )


def load_template(path: str | Path, *, schema_dir: Path | None = None) -> dict[str, Any]:
    text = Path(path).read_text(encoding="utf-8")
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise _platform_error(
            "INVALID_ARGUMENT",
            f"{Path(path).name} 不是合法 JSON：{exc.msg}（第 {exc.lineno} 行第 {exc.colno} 列）。",
            details=[{"code": "TEMPLATE_NOT_JSON", "field": "template", "message": exc.msg}],
        ) from exc
    return validate_template(data, schema_dir=schema_dir)


def load_templates(directory: str | Path | None = None) -> list[dict[str, Any]]:
    root = Path(directory) if directory is not None else template_dir()
    templates = [
        load_template(path, schema_dir=root) for path in sorted(root.glob("*.json")) if path.name != SCHEMA_FILENAME
    ]
    return sorted(templates, key=lambda item: str(item["template_id"]))


def find_template(templates: Iterable[Mapping[str, Any]], template_id: str) -> dict[str, Any] | None:
    for item in templates:
        if str(item.get("template_id")) == template_id:
            return dict(item)
    return None


def render_plan(template: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "step_id": str(step.get("step_id")),
            "action": str(step.get("action")),
            "target_name": step.get("target"),
            "parameters": dict(step.get("parameters") or {}),
            "expect": dict(step.get("expect") or {}),
            "depends_on": [str(item) for item in step.get("depends_on") or []],
        }
        for step in template.get("steps") or []
    ]


def template_actions(template: Mapping[str, Any]) -> set[str]:
    return {str(step.get("action")) for step in template.get("steps") or []}


def check_action_availability(template: Mapping[str, Any], available_actions: Iterable[str]) -> None:
    available = {str(item) for item in available_actions}
    missing = sorted(action for action in template_actions(template) if action not in available)
    if missing:
        raise _platform_error(
            "UNSUPPORTED_CAPABILITY",
            f"模板需要当前不可用的动作：{', '.join(missing)}；未开始执行任何步骤。",
            details=[
                {"code": "TEMPLATE_ACTION_UNAVAILABLE", "field": "steps", "message": action} for action in missing
            ],
        )


def budget_of(template: Mapping[str, Any]) -> dict[str, float]:
    raw = dict(template.get("budget") or {})
    return {key: float(raw.get(key, 0)) for key in BUDGET_KEYS}


def describe_acceptance(template: Mapping[str, Any]) -> list[str]:
    lines = []
    for item in template.get("acceptance") or []:
        kind = str(item.get("kind"))
        label = ACCEPTANCE_LABELS.get(kind, kind)
        if kind == "objects_present":
            names = [str(name) for name in item.get("objects") or []]
            lines.append(f"{label}：{', '.join(names) if names else '（未指定对象，视为不通过）'}")
        elif kind == "position":
            lines.append(f"{label}：{item.get('name')} 应为 {item.get('position')}")
        else:
            lines.append(label)
    return lines


def render_prompt(template: Mapping[str, Any], *, available_actions: Iterable[str] | None = None) -> str:
    """把模板渲染成给模型的说明；`available_actions` 决定清单与步骤可见性。"""

    allowed = {str(item) for item in available_actions} if available_actions is not None else None
    lines = [
        f"# {template.get('title')}",
        "",
        f"模板：{template.get('template_id')} v{template.get('version')}",
        f"目标：{template.get('goal')}",
    ]
    constraints = [str(item) for item in template.get("constraints") or []]
    if constraints:
        lines.append("约束：")
        lines.extend(f"- {item}" for item in constraints)
    resources = template.get("resources") or {}
    lines.append(f"资源场景：{resources.get('scene')}")
    lines.append("")
    actions = sorted(allowed) if allowed is not None else sorted(template_actions(template))
    lines.append("可用动作：")
    lines.extend(f"- {action}" for action in actions)
    lines.append("")
    lines.append("验收条件：")
    lines.extend(f"- {item}" for item in describe_acceptance(template))
    lines.append("")
    lines.append("步骤：")
    plan = render_plan(template)
    visible = [step for step in plan if allowed is None or step["action"] in allowed]
    for index, step in enumerate(visible, start=1):
        target = step.get("target_name") or ""
        lines.append(f"{index}. [{step['step_id']}] {step['action']} {target}".rstrip())
    hidden = len(plan) - len(visible)
    if hidden:
        lines.append(f"（另有 {hidden} 个步骤涉及当前不可用动作，未列出。）")
    teaching = template.get("teaching") or {}
    if teaching.get("recipe") or teaching.get("notes"):
        lines.extend(["", f"教学要求：{teaching.get('recipe') or ''} {teaching.get('notes') or ''}".rstrip()])
    return chr(10).join(lines) + chr(10)


def _objects_named(state: Mapping[str, Any], name: str) -> list[Mapping[str, Any]]:
    return [
        item
        for item in state.get("objects") or []
        if isinstance(item, Mapping) and str(item.get("name") or "") == name
    ]


def _is_root_object(item: Mapping[str, Any], name: str) -> bool:
    path = item.get("path")
    if not isinstance(path, str) or not path:
        return True  # 缺路径信息时按根级处理，兼容旧载荷。
    return path.strip("/") == name


def _root_object(state: Mapping[str, Any], name: str) -> Mapping[str, Any] | None:
    for item in _objects_named(state, name):
        if _is_root_object(item, name):
            return item
    return None


def _position_matches(actual: Any, expected: Any, tolerance: float) -> bool:
    if not isinstance(actual, (list, tuple)) or not isinstance(expected, (list, tuple)):
        return False
    if len(actual) != 3 or len(expected) != 3:
        return False
    try:
        return all(abs(float(a) - float(e)) <= tolerance for a, e in zip(actual, expected))
    except (TypeError, ValueError):
        return False


def evaluate_acceptance(template: Mapping[str, Any], state: Mapping[str, Any]) -> list[dict[str, Any]]:
    """按模板验收条件核对最终状态；返回逐条结论，任一失败即整体失败。

    只核对"根级对象"（`path` 等于对象名，或载荷没有路径字段）：嵌套同名对象
    不能顶替根级对象，因此结论与对象遍历顺序无关。
    """

    results: list[dict[str, Any]] = []
    for item in template.get("acceptance") or []:
        kind = str(item.get("kind") or "")
        if kind == "objects_present":
            wanted = [str(name) for name in item.get("objects") or []]
            if not wanted:
                results.append(
                    {
                        "kind": kind,
                        "ok": False,
                        "detail": "验收条件没有列出对象；无法据此判定。",
                        "expected": [],
                    }
                )
                continue
            missing = [name for name in wanted if _root_object(state, name) is None]
            results.append(
                {
                    "kind": kind,
                    "ok": not missing,
                    "detail": "对象齐全" if not missing else f"缺少对象：{', '.join(missing)}",
                    "expected": wanted,
                }
            )
        elif kind == "position":
            name = str(item.get("name") or "")
            tolerance = float(item.get("tolerance", POSITION_TOLERANCE))
            expected = list(item.get("position") or [])
            candidates = [obj for obj in _objects_named(state, name) if _is_root_object(obj, name)]
            observed = candidates[0].get("position") if len(candidates) == 1 else None
            ok = len(candidates) == 1 and _position_matches(observed, expected, tolerance)
            detail = (
                f"{name} 位置 {observed}，期望 {expected}（容差 {tolerance}）"
                if len(candidates) == 1
                else f"根级对象 {name} 缺失或同名重复（{len(candidates)} 个）；无法核对位置。"
            )
            results.append(
                {
                    "kind": kind,
                    "ok": ok,
                    "detail": detail,
                    "expected": expected,
                    "observed": observed,
                }
            )
        elif kind == "scene_saved":
            saved = state.get("is_dirty") is False
            results.append(
                {
                    "kind": kind,
                    "ok": saved,
                    "detail": "场景已保存" if saved else f"场景仍有未保存改动（is_dirty={state.get('is_dirty')}）",
                }
            )
        else:  # schema 已保证不会到这里，留一条显式失败而不是静默通过。
            results.append({"kind": kind, "ok": False, "detail": f"未知验收条件：{kind}"})
    return results


def acceptance_passed(results: Iterable[Mapping[str, Any]]) -> bool:
    items = list(results)
    return bool(items) and all(bool(item.get("ok")) for item in items)
